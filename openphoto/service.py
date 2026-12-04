"""In-process service for one file-backed database.

Each database operation opens and closes a PhotoDB in the calling thread. Indexing
keeps its connection for the run, and short transactions in WAL mode let readers
see committed work on separate connections while indexing continues.
"""

import logging
import os
import stat
import threading
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Optional, Union

from openphoto.database.config import Config
from openphoto.database.photo_db import PathLike, PhotoDB, check_folder
from openphoto.database.repository import MAX_K, now_iso

from .errors import FolderNotAllowed, IndexBusy, InvalidArgument, InvalidFolder, PhotoNotFound, ServiceClosed
from .model import ModelHost, default_embedder_factory as default_embedder_factory
from .pipeline import ProgressCallback, ScanCallback, ScanProgressCallback, index_folder
from .results import Hit, IndexStatus, IndexSummary, LibraryStats, Progress, Stats, index_summary_payload

log = logging.getLogger(__name__)


def _check_k(k: int) -> None:
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= MAX_K:
        raise InvalidArgument(f"k must be an integer between 1 and {MAX_K}, got {k!r}")


class OpenPhoto:
    def __init__(
        self, config: Optional[Config] = None, embedder_factory=None, *, model: ModelHost | None = None,
    ):
        if embedder_factory is not None and model is not None:
            raise InvalidArgument("embedder_factory and model cannot both be provided")
        cfg = config if config is not None else Config()
        if model is not None and (model.model_name, model.embedding_dim) != (cfg.model_name, cfg.embedding_dim):
            raise InvalidArgument(
                f"ModelHost uses {model.model_name!r} (dim {model.embedding_dim}), "
                f"but library config uses {cfg.model_name!r} (dim {cfg.embedding_dim})"
            )
        self._db_display = str(cfg.db_path)
        if self._db_display == ":memory:":
            raise InvalidArgument("OpenPhoto requires a file-backed database")
        self._cfg = replace(cfg, db_path=Path(os.path.abspath(cfg.db_path)))
        self._allowed_roots = [Path(root).expanduser().resolve() for root in cfg.allowed_roots]
        self._owns_model = model is None
        self._model = ModelHost(self._cfg, embedder_factory) if model is None else model
        self._job_lock = threading.Lock()
        self._index_thread = None
        self._index_status = IndexStatus()
        self._index_folder = None
        self._scanned = None
        self._closed = False
        with PhotoDB(self._cfg):
            pass  # Create or validate the database before any model can be loaded.

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise ServiceClosed("OpenPhoto is closed")

    @property
    def _model_lock(self):
        return self._model.model_lock

    @_model_lock.setter
    def _model_lock(self, lock) -> None:
        self._model.model_lock = lock

    def _embed_images(self, paths: list[str]):
        with self._model_lock:
            self._ensure_open()
            return self._model.embedder().embed_images(paths)

    @property
    def has_allowed_roots(self) -> bool:
        return bool(self._allowed_roots)

    def _check_folder(self, path: PathLike, *, require_roots: bool = False) -> Path:
        if require_roots:
            if not self.has_allowed_roots:
                raise FolderNotAllowed("no allowed roots configured")
            if str(path).startswith("~"):
                raise FolderNotAllowed("folder outside allowed roots")
        return check_folder(path, allowed_roots=self._allowed_roots, expand_user=not require_roots)

    def index(
        self,
        folder: PathLike,
        on_progress: Optional[ProgressCallback] = None,
        *,
        on_scan: Optional[ScanCallback] = None,
        on_scan_progress: Optional[ScanProgressCallback] = None,
    ) -> IndexSummary:
        self._ensure_open()
        folder = self._check_folder(folder)
        with self._job_lock:
            self._acquire_index()
        try:
            return self._run_index(folder, on_progress, on_scan=on_scan, on_scan_progress=on_scan_progress)
        finally:
            self._model.index_lock.release()

    def _acquire_index(self) -> None:
        """Claim the index lock while holding the job lock."""
        self._ensure_open()
        if not self._model.index_lock.acquire(blocking=False):
            raise IndexBusy("an indexing job is already running")

    def _run_index(
        self,
        folder: Path,
        on_progress: Optional[ProgressCallback],
        *,
        on_scan: Optional[ScanCallback] = None,
        on_scan_progress: Optional[ScanProgressCallback] = None,
    ) -> IndexSummary:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return index_folder(
                db, folder, lambda: self._embed_images, self._cfg.batch_size, on_progress,
                on_scan=on_scan, on_scan_progress=on_scan_progress,
                allowed_roots=self._allowed_roots, should_stop=lambda: self._closed,
            )

    def start_index(self, folder: PathLike, *, require_roots: bool = False) -> None:
        self._ensure_open()
        folder = self._check_folder(folder, require_roots=require_roots)
        thread = threading.Thread(target=self._index_worker, args=(folder,), name="openphoto-index", daemon=False)
        with self._job_lock:
            self._acquire_index()
            try:
                status = IndexStatus(state="running", started_at=now_iso(), phase="scanning")
                thread.start()
            except BaseException:
                self._model.index_lock.release()
                raise
            self._index_thread = thread
            self._index_status = status
            self._index_folder = str(folder)
            self._scanned = 0

    def _record_progress(self, progress: Progress) -> None:
        with self._job_lock:
            self._index_status.progress = progress

    def _record_scan_complete(self, _summary: IndexSummary) -> None:
        with self._job_lock:
            self._index_status.phase = "embedding"

    def _record_scan_progress(self, scanned: int) -> None:
        with self._job_lock:
            self._scanned = scanned

    def _index_worker(self, folder: Path) -> None:
        result = IndexStatus(state="failed", error="indexing job interrupted")
        try:
            summary = self._run_index(
                folder, self._record_progress, on_scan=self._record_scan_complete,
                on_scan_progress=self._record_scan_progress,
            )
        except ServiceClosed as exc:
            result = IndexStatus(state="cancelled", error=str(exc))
        except Exception as exc:
            log.exception("background indexing failed")
            result.error = str(exc) or type(exc).__name__
        else:
            result = IndexStatus(state="done", summary=summary)
        finally:
            with self._job_lock:
                finished_at = now_iso()
                try:
                    if result.summary is not None:
                        payload = index_summary_payload(result.summary)
                        with PhotoDB(self._cfg) as db:
                            db.save_last_index(dict(payload, finished_at=finished_at))
                except Exception as exc:
                    log.exception("could not save the completed index summary")
                    result = IndexStatus(state="failed", error=str(exc) or type(exc).__name__)
                finally:
                    result.progress = self._index_status.progress
                    result.phase = self._index_status.phase
                    result.started_at = self._index_status.started_at
                    result.finished_at = finished_at
                    self._index_status = result
                    self._model.index_lock.release()

    def index_status(self) -> IndexStatus:
        with self._job_lock:
            self._ensure_open()
            return deepcopy(self._index_status)

    def index_status_detail(self) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            last_index = db.last_index()
        with self._job_lock:
            self._ensure_open()
            status = replace(self._index_status)
            folder, scanned = self._index_folder, self._scanned
        payload = asdict(replace(status, summary=None))
        if status.summary is not None:
            payload["summary"] = index_summary_payload(status.summary)
            # This job may have committed after the initial DB read.
            if last_index is None or status.finished_at >= last_index["finished_at"]:
                last_index = dict(payload["summary"], finished_at=status.finished_at)
        return dict(payload, folder=folder, scanned=scanned, last_index=last_index)

    def search(self, text: str, k: int = 10) -> list[Hit]:
        self._ensure_open()
        _check_k(k)
        if not isinstance(text, str) or not text.strip():
            raise InvalidArgument("query text must not be empty")
        with PhotoDB(self._cfg) as db:
            with self._model_lock:
                self._ensure_open()
                vector = self._model.embedder().embed_text([text])[0]
            return db.search_vector(vector, k=k)

    def similar(self, ref: Union[int, PathLike], k: int = 10) -> list[Hit]:
        self._ensure_open()
        _check_k(k)
        with PhotoDB(self._cfg) as db:
            return db.similar(ref, k=k)

    def stats(self, *, include_index: bool = False) -> Stats:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            stats = db.stats(include_index=include_index)
        stats["db"] = self._db_display
        return LibraryStats(**stats) if include_index else Stats(**stats)

    def get_photo(self, photo_id: int, *, detail: bool = False) -> dict:
        self._ensure_open()
        if isinstance(photo_id, bool) or not isinstance(photo_id, int):
            raise InvalidArgument("photo id must be an integer")
        with PhotoDB(self._cfg) as db:
            photo = db.photo_detail(photo_id) if detail else db.get_photo(photo_id)
        if photo is None:
            raise PhotoNotFound(f"photo not in database: {photo_id}")
        if detail:
            path = Path(photo["path"])
            photo.update(filename=path.name, folder=str(path.parent), embedded=photo["embedded_at"] is not None)
        return photo

    def photo_file(self, photo_id: int) -> Path:
        path = Path(self.get_photo(photo_id)["path"])
        missing = f"photo file not found: {photo_id}"
        if self._allowed_roots and not any(path.is_relative_to(root) for root in self._allowed_roots):
            raise PhotoNotFound(missing)
        try:
            # Scans store resolved paths. A path replaced with a symlink can now point
            # at a different file, including one that was never indexed.
            if path.resolve(strict=True) == path and stat.S_ISREG(path.stat().st_mode):
                return path
        except (OSError, RuntimeError, ValueError):
            pass
        raise PhotoNotFound(missing)

    @property
    def model_loaded(self) -> bool:
        return self.model_state == "ready"

    def warm_up(self) -> None:
        with self._model_lock:
            self._ensure_open()
            self._model.embedder()

    @property
    def model_state(self) -> str:
        self._ensure_open()
        return self._model.state

    def start_warm_up(self) -> str:
        self._ensure_open()
        return self._model.start_warm_up()

    def list_folders(self, path: PathLike, *, require_roots: bool = False) -> list[str]:
        self._ensure_open()
        folder = self._check_folder(path, require_roots=require_roots)
        children = set()
        try:
            for child in folder.iterdir():
                try:
                    children.add(str(self._check_folder(child)))
                except (InvalidFolder, FolderNotAllowed):
                    continue
        except OSError as exc:
            raise InvalidFolder(f"not a readable directory: {folder}") from exc
        return sorted(children)

    def folder_browser(self, path: Optional[str]) -> dict:
        self._ensure_open()
        folder = parent = None
        if path is None:
            folders = set(self._allowed_roots)
        else:
            folder = self._check_folder(path, require_roots=True)
            folders = map(Path, self.list_folders(folder, require_roots=True))
            if folder != folder.parent and any(folder.parent.is_relative_to(root) for root in self._allowed_roots):
                parent = str(folder.parent)
        return {
            "path": str(folder) if folder is not None else None,
            "parent": parent,
            "folders": [
                {"name": child.name or str(child), "path": str(child)}
                for child in sorted(folders, key=lambda child: (child.name, str(child)))
            ],
            "roots_configured": self.has_allowed_roots,
        }

    def close(self) -> None:
        with self._job_lock:
            self._closed = True
            thread = self._index_thread
        try:
            if self._owns_model:
                self._model.close()
        finally:
            if thread is not None:
                thread.join()
