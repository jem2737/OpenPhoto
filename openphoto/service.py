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
from time import monotonic
from typing import Optional, Union

from openphoto.database import library_repo
from openphoto.database.config import Config
from openphoto.database.metadata import image_info
from openphoto.database.photo_db import PathLike, PhotoDB, check_folder
from openphoto.database.repository import MAX_K, find_photo_by_sha256, now_iso

from . import library
from .errors import (
    AlbumNotFound, FolderNotAllowed, IndexBusy, InvalidArgument, InvalidFolder, PhotoInTrash, PhotoNotFound,
    ServiceClosed, StorageNotConfigured, UnsupportedFile,
)
from .importer import ImportSummary, import_folder
from .model import ModelHost, default_embedder_factory as default_embedder_factory
from .pipeline import ProgressCallback, ScanCallback, ScanProgressCallback, embed_pending, index_folder
from .results import Hit, IndexStatus, IndexSummary, LibraryStats, Progress, Stats, index_summary_payload
from .settings import current_trash_days
from .storage import cleanup_unrecorded_placement, incoming_path, inside_storage, place_file
from .trash import DeleteResult, purge_expired
from .uploads import UploadGroups, remove_stale_parts

log = logging.getLogger(__name__)
_image_embed_log = logging.getLogger("openphoto.image_processor.embed")
_NO_STORAGE = "no photo storage folder: run openphoto setup, or set storage in config.toml"
_INDEX_ACTIVITY_COUNTS = (
    "added", "updated", "unchanged", "removed", "failed", "duplicates", "in_trash", "embedded", "failed_embed",
)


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
        self._upload_lock = threading.Lock()
        self._upload_groups = UploadGroups()
        self._embed_again = False
        self._index_thread = None
        self._index_status = IndexStatus()
        self._index_folder = None
        self._scanned = None
        self._closed = False
        with PhotoDB(self._cfg):
            pass  # Create or validate the database before any model can be loaded.
        if self.storage_dir is not None:
            remove_stale_parts(self.storage_dir)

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
            with self._job_lock:
                self._release_index()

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
        with self._job_lock:
            self._acquire_index()
            self._start_index_thread(folder, scanning=True)

    def _start_index_thread(self, folder: Optional[Path], *, scanning: bool) -> None:
        """Start a job while holding the job lock and owning the index lock."""
        try:
            phase = "scanning" if scanning else "embedding"
            status = IndexStatus(state="running", started_at=now_iso(), phase=phase)
            thread = threading.Thread(
                target=self._index_worker, args=(folder, scanning),
                name="openphoto-index" if scanning else "openphoto-embed", daemon=False,
            )
            thread.start()
        except BaseException:
            self._model.index_lock.release()
            raise
        self._index_thread = thread
        self._index_status = status
        self._index_folder = str(folder) if folder is not None else None
        self._scanned = 0 if scanning else None

    def request_embedding(self) -> None:
        with self._job_lock:
            self._request_embedding()

    def _request_embedding(self) -> None:
        self._ensure_open()
        if self._model.index_lock.acquire(blocking=False):
            self._start_index_thread(self.storage_dir, scanning=False)
        else:
            self._embed_again = True

    def _release_index(self) -> None:
        """Release the index lock and service a queued embed request under the job lock."""
        self._model.index_lock.release()
        if self._embed_again:
            self._embed_again = False
            if not self._closed:
                self._request_embedding()

    def _embed_pending_images(self, paths: list[str]):
        # The decoder can log errors from its pool threads. Only suppress records for
        # this batch, leaving ordinary index logging alone.
        private_paths = set(paths)

        def hide_paths(record):
            return not (record.msg == "Skipping unreadable image %s: %s" and record.args[0] in private_paths)

        _image_embed_log.addFilter(hide_paths)
        try:
            return self._embed_images(paths)
        finally:
            _image_embed_log.removeFilter(hide_paths)

    def _run_embed_pending(self, on_progress: Optional[ProgressCallback]) -> IndexSummary:
        self._ensure_open()
        folder = str(self.storage_dir) if self.storage_dir is not None else ""
        with PhotoDB(self._cfg) as db:
            return embed_pending(
                db, lambda: self._embed_pending_images, self._cfg.batch_size, on_progress,
                allowed_roots=self._allowed_roots, should_stop=lambda: self._closed, summary=IndexSummary(folder),
            )

    def embed_pending(self, on_progress=None) -> IndexSummary:
        with self._job_lock:
            self._acquire_index()
        try:
            return self._run_embed_pending(on_progress)
        finally:
            with self._job_lock:
                self._release_index()

    def _record_progress(self, progress: Progress) -> None:
        with self._job_lock:
            self._index_status.progress = progress

    def _record_scan_complete(self, _summary: IndexSummary) -> None:
        with self._job_lock:
            self._index_status.phase = "embedding"

    def _record_scan_progress(self, scanned: int) -> None:
        with self._job_lock:
            self._scanned = scanned

    def _index_worker(self, folder: Optional[Path], scanning: bool) -> None:
        result = IndexStatus(state="failed", error="indexing job interrupted")
        try:
            if scanning:
                summary = self._run_index(
                    folder, self._record_progress, on_scan=self._record_scan_complete,
                    on_scan_progress=self._record_scan_progress,
                )
            else:
                summary = self._run_embed_pending(self._record_progress)
                summary.failed_embed_paths.clear()
        except ServiceClosed as exc:
            result = IndexStatus(state="cancelled", error=str(exc))
        except Exception as exc:
            if scanning:
                log.exception("background indexing failed")
                result.error = str(exc) or type(exc).__name__
            else:
                log.error("background embedding failed")
                result.error = "embedding failed"
        else:
            result = IndexStatus(state="done", summary=summary)
        finally:
            with self._job_lock:
                finished_at = now_iso()
                try:
                    if scanning:
                        result = self._finish_scan(result, finished_at)
                finally:
                    result.progress = self._index_status.progress
                    result.phase = self._index_status.phase
                    result.started_at = self._index_status.started_at
                    result.finished_at = finished_at
                    self._index_status = result
                    self._release_index()

    def _finish_scan(self, result: IndexStatus, finished_at: str) -> IndexStatus:
        """Save the scan summary and add its activity row in one database open. Returns the final result."""
        try:
            with PhotoDB(self._cfg) as db:
                try:
                    if result.summary is not None:
                        payload = index_summary_payload(result.summary)
                        db.save_last_index(dict(payload, finished_at=finished_at))
                except Exception as exc:
                    log.exception("could not save the completed index summary")
                    result = IndexStatus(state="failed", error=str(exc) or type(exc).__name__)
                self._record_index_activity(db, result)
        except Exception as exc:
            # The database could not be opened, so neither the summary nor the activity row was saved.
            if result.summary is not None:
                log.exception("could not save the completed index summary")
                result = IndexStatus(state="failed", error=str(exc) or type(exc).__name__)
            log.warning("Could not record index activity (%s)", type(exc).__name__)
        return result

    def _record_index_activity(self, db: PhotoDB, result: IndexStatus) -> None:
        """Add one activity row for a finished scan. Rows hold counts only, never paths or errors."""
        detail = None
        if result.state == "done" and result.summary is not None:
            summary = result.summary
            text = f"Indexed a folder: {summary.added} new, {summary.updated} changed, {summary.removed} removed"
            detail = {name: getattr(summary, name) for name in _INDEX_ACTIVITY_COUNTS}
        elif result.state == "cancelled":
            text = "Indexing stopped"
        else:
            text = "Indexing failed"
        try:
            db.add_activity("index", text, detail)
        except Exception as exc:
            log.warning("Could not record index activity (%s)", type(exc).__name__)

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
            if scanned is not None and (last_index is None or status.finished_at >= last_index["finished_at"]):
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

    @property
    def storage_dir(self) -> Optional[Path]:
        return self._cfg.storage_dir

    @property
    def upload_max_bytes(self) -> int:
        return self._cfg.upload_max_mb * 1024 * 1024

    def _require_storage(self) -> Path:
        self._ensure_open()
        storage = self.storage_dir
        if storage is None:
            raise StorageNotConfigured(_NO_STORAGE)
        return storage

    def import_folder(self, source, on_progress=None) -> ImportSummary:
        storage = self._require_storage()
        with PhotoDB(self._cfg) as db:
            return import_folder(
                db, source, storage, on_progress=on_progress, should_stop=lambda: self._closed,
                file_lock=self._upload_lock,
            )

    def new_upload_path(self) -> Path:
        return incoming_path(self._require_storage())

    def check_album(self, album_id) -> None:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            library._require_album(db.conn, album_id)

    @staticmethod
    def _existing_upload(db: PhotoDB, sha256: str) -> tuple[str, Optional[int]]:
        with db.conn:
            db.conn.execute("BEGIN IMMEDIATE")
            if library_repo.is_trashed(db.conn, sha256):
                photo_id = library_repo.photo_id_by_hash(db.conn, sha256)
                if photo_id is not None:
                    library_repo.restore_from_trash(db.conn, {sha256})
                    return "restored", photo_id
                return "duplicate", None  # add_photo handles orphan trash entries.
            return "duplicate", find_photo_by_sha256(db.conn, sha256, "")

    @staticmethod
    def _place_upload(db, storage, temp, sha256, name, taken_at, last_modified_ms) -> int:
        def place() -> Path:
            placed = place_file(storage, temp, name, taken_at)
            if not inside_storage(placed, storage):
                raise InvalidArgument("file placement is outside the photo storage folder")
            if last_modified_ms is not None:
                t = last_modified_ms / 1000
                os.utime(placed, (t, t))
            return placed

        def is_recorded(path: Path) -> bool:
            photo = db.get_photo(path)
            return photo is not None and photo["sha256"] == sha256

        with cleanup_unrecorded_placement(temp, is_recorded):
            return db.add_photo(temp, sha256=sha256, if_trashed="restore_orphan", place=place)

    def add_upload(
        self, temp: Path, sha256: str, name: str, *, last_modified_ms: Optional[int] = None,
        album_id: Optional[int] = None, batch: Optional[str] = None,
    ) -> dict:
        storage = self._require_storage()
        if not inside_storage(temp, storage):
            raise InvalidArgument("upload temporary file is outside the photo storage folder")
        status = None
        try:
            with PhotoDB(self._cfg) as db:
                try:
                    with self._upload_lock:
                        try:
                            status, photo_id = self._existing_upload(db, sha256)
                            if photo_id is None:
                                width, _, taken_at = image_info(temp)
                                if width is None:
                                    raise UnsupportedFile("not a photo OpenPhoto can read")
                                try:
                                    photo_id = self._place_upload(
                                        db, storage, temp, sha256, name, taken_at, last_modified_ms,
                                    )
                                    status = "added"
                                except PhotoInTrash:
                                    # Re-check and restore in one transaction under the upload lock.
                                    existing_status, photo_id = self._existing_upload(db, sha256)
                                    if photo_id is None:
                                        raise
                                    status = existing_status
                        finally:
                            temp.unlink(missing_ok=True)
                        if album_id is not None:
                            try:
                                library.add_to_album(db, album_id, [photo_id])
                            except AlbumNotFound:
                                log.info("album %d disappeared during upload of photo %d", album_id, photo_id)
                except UnsupportedFile:
                    self._upload_groups.record(db, batch, "failed", monotonic())
                    raise
                else:
                    self._upload_groups.record(db, batch, status, monotonic())
        finally:
            if status == "added":
                self.request_embedding()
        return {"status": status, "id": photo_id}

    def known_hashes(self, shas: list[str]) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library_repo.known_hashes(db.conn, shas)

    def upload_status(self) -> Optional[dict]:
        return self._upload_groups.current(monotonic())

    def add_activity(self, kind: str, summary: str, detail: Optional[dict] = None) -> int:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return db.add_activity(kind, summary, detail)

    def recent_activity(self, limit: int = 20) -> list[dict]:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return db.recent_activity(limit)

    def list_photos(self, cursor=None, limit=100, month=None) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.list_photos(db, cursor=cursor, limit=limit, month=month)

    def list_favorites(self, cursor=None, limit=100) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.list_photos(db, cursor=cursor, limit=limit, favorites_only=True)

    def timeline(self) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.timeline(db)

    def set_favorite(self, photo_id, on) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.set_favorite(db, photo_id, on)

    def trash_photos(self, ids) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.trash_photos(db, ids)

    def restore_photos(self, ids) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.restore_photos(db, ids)

    def list_trash(self, cursor=None, limit=100) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.list_trash(db, trash_days=current_trash_days(), cursor=cursor, limit=limit)

    def delete_from_trash(self, ids, thumb_cache=None) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.delete_from_trash(db, self._cfg.storage_dir, ids, thumb_cache=thumb_cache)

    def empty_trash(self, thumb_cache=None) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.empty_trash(db, self._cfg.storage_dir, thumb_cache=thumb_cache)

    def purge_trash(self, trash_days: int, thumb_cache=None) -> DeleteResult:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return purge_expired(db, self._cfg.storage_dir, trash_days, thumb_cache=thumb_cache)

    def create_album(self, name: str, description: str = "") -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.create_album(db, name, description)

    def list_albums(self, sort: str = "recent") -> list[dict]:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.list_albums(db, sort)

    def get_album(self, album_id) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.get_album(db, album_id)

    def update_album(self, album_id, changes: dict) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.update_album(db, album_id, changes)

    def delete_album(self, album_id) -> None:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            library.delete_album(db, album_id)

    def album_photos(self, album_id, *, sort="oldest", cursor=None, limit=100) -> dict:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.album_photos(db, album_id, sort=sort, cursor=cursor, limit=limit)

    def add_to_album(self, album_id, ids: list[int]) -> int:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.add_to_album(db, album_id, ids)

    def remove_from_album(self, album_id, ids: list[int]) -> int:
        self._ensure_open()
        with PhotoDB(self._cfg) as db:
            return library.remove_from_album(db, album_id, ids)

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
