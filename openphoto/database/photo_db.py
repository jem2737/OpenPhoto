"""PhotoDB: how the ML pipeline stores its output in the database.

The model is not called from here. The database just stores what the model produces
(see openphoto/pipeline.py for the pipeline):

    from openphoto.database.photo_db import PhotoDB

    with PhotoDB() as db:
        db.scan_folder("/photos")                          # record files (no embeddings yet)

        for batch in db.pending_batches(8):                 # [(photo_id, path), ...] needing embeddings
            vectors = my_model([path for _, path in batch]) # whatever the model returns, one per path
            db.add_embeddings({path: vec for (_, path), vec in zip(batch, vectors)})

        # Labels for classification: store each prompt's text embedding from the model
        for label in db.labels_missing_embeddings():
            db.set_label_embedding(label.name, my_text_model(label.prompt))
        db.classify()                                       # score every photo against every label

        db.similar(photo_id, k=20)                          # photo -> similar photos
        db.search_vector(my_text_model("dog on a beach"))   # any query vector -> photos

Vectors can be numpy arrays, torch tensors (any device/dtype) or plain lists; they are
L2-normalised and stored as float32.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Literal, Mapping, Optional, Sequence, Union

import numpy as np

from openphoto.database import db as _db, library_repo, repository as repo
from openphoto.database.config import Config
from openphoto.database.metadata import (
    TakeoutMetadata, file_sha256, find_takeout_sidecar, image_info, parse_takeout_sidecar, photo_record,
)
from openphoto.errors import FolderNotAllowed, InvalidFolder, NotEmbedded, PhotoInTrash, PhotoNotFound, ServiceClosed
from openphoto.library import photo_extras

log = logging.getLogger(__name__)

PathLike = Union[str, Path]


@dataclass
class Hit:
    id: int
    path: str
    score: float
    taken_at: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    favorite: bool = False


@dataclass
class ScanResult:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    failed_paths: list[str] = field(default_factory=list)
    with_metadata: int = 0   # new or changed photos whose Takeout sidecar was found and parsed
    duplicates: int = 0      # new or changed photos that are byte-identical copies of another photo
    in_trash: int = 0


def to_vector(vec, dim: Optional[int] = None) -> np.ndarray:
    """numpy / torch tensor / list -> L2-normalised float32 1-D array."""
    if hasattr(vec, "detach"):  # torch tensor, possibly on GPU or fp16
        vec = vec.detach().float().cpu().numpy()
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if dim is not None and arr.shape[0] != dim:
        raise ValueError(f"embedding has {arr.shape[0]} values, database expects {dim}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("embedding contains NaN or inf")
    norm = float(np.linalg.norm(arr))
    if norm == 0.0:
        raise ValueError("embedding is all zeros")
    return arr / norm


def _resolve(path: PathLike) -> str:
    return str(Path(path).expanduser().resolve())


def check_folder(path: PathLike, *, allowed_roots: Sequence[Path] = (), expand_user: bool = True) -> Path:
    """Resolve a directory that can be listed and traversed."""
    folder = Path(path)
    try:
        if expand_user and not folder.is_absolute():
            folder = folder.expanduser()
        try:
            resolved = folder.resolve(strict=not allowed_roots)
        except (OSError, RuntimeError, ValueError) as exc:
            if allowed_roots:
                raise FolderNotAllowed("folder outside allowed roots") from exc
            raise
        if allowed_roots and not any(resolved.is_relative_to(root) for root in allowed_roots):
            raise FolderNotAllowed("folder outside allowed roots")
        is_dir = resolved.is_dir()
    except FolderNotAllowed:
        raise
    except PermissionError as exc:
        raise InvalidFolder(f"not a readable directory: {folder}") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise InvalidFolder(f"not a directory: {folder}") from exc
    if not is_dir:
        raise InvalidFolder(f"not a directory: {folder}")
    if not os.access(resolved, os.R_OK | os.X_OK):
        raise InvalidFolder(f"not a readable directory: {folder}")
    return resolved


class PhotoDB:
    def __init__(self, config: Optional[Config] = None):
        self.cfg = config or Config()
        self.conn = _db.connect(self.cfg.db_path, self.cfg.model_name, self.cfg.embedding_dim)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _vec(self, v) -> np.ndarray:
        return to_vector(v, self.cfg.embedding_dim)

    # ------------------------------------------------------------ activity

    def add_activity(self, kind: str, summary: str, detail: Optional[dict] = None) -> int:
        with self.conn:
            return repo.add_activity(self.conn, kind, summary, detail)

    def update_activity(self, activity_id: int, summary: str, detail: Optional[dict]) -> bool:
        with self.conn:
            return repo.update_activity(self.conn, activity_id, summary, detail)

    def recent_activity(self, limit: int = 20) -> list[dict]:
        with self.conn:
            return repo.recent_activity(self.conn, limit)

    # ------------------------------------------------------------ photos

    def _mark_duplicate(self, rec: repo.PhotoRecord) -> repo.PhotoRecord:
        """Point rec at the first recorded photo with the same sha256 (at another path), if any.
        Copies are recorded but never embedded."""
        rec.duplicate_of = repo.find_photo_by_sha256(self.conn, rec.sha256, rec.path) if rec.sha256 else None
        return rec

    def scan_folder(
        self,
        root: PathLike,
        *,
        allowed_roots: Sequence[Path] = (),
        should_stop: Optional[Callable[[], bool]] = None,
        on_scan_progress: Optional[Callable[[int], None]] = None,
    ) -> ScanResult:
        """Record every image under root (path, size, mtime, sha256, width/height, EXIF date),
        plus its Google Takeout sidecar, if any, in google_metadata. When EXIF has no date,
        taken_at comes from the sidecar's photoTakenTime (UTC, where EXIF dates are local time).
        Unchanged files are skipped, so re-running only picks up new or edited photos (a sidecar
        added later is picked up only when the photo itself changes).
        Edited photos lose their old embedding so the model re-processes them.
        A byte-identical copy of a photo already recorded gets duplicate_of = that photo's id and
        is never embedded. Files are scanned in sorted path order, so the first copy by path wins.
        If resolved allowed roots are supplied, targets outside them count as scan failures.
        If should_stop returns true, raise ServiceClosed and keep previously committed rows."""
        from openphoto.image_processor.image_loader import load_images

        root = check_folder(root, allowed_roots=allowed_roots)

        result = ScanResult()
        scanned = 0
        for scanned, p in enumerate(load_images(root, should_stop=should_stop), start=1):
            if should_stop is not None and should_stop():
                raise ServiceClosed("OpenPhoto is closed")
            if on_scan_progress is not None and scanned > 1:
                on_scan_progress(scanned - 1)
            path = Path(p).resolve()
            if allowed_roots and not any(path.is_relative_to(root) for root in allowed_roots):
                log.warning("photo target outside allowed roots: %s", p)
                result.failed += 1
                result.failed_paths.append(p)
                continue
            try:
                st = path.stat()
                if repo.is_unchanged(self.conn, str(path), st.st_size, st.st_mtime):
                    result.unchanged += 1
                else:
                    rec = photo_record(path, st)
                    # Parse the sidecar before the write, so taken_at can be filled in one write.
                    sidecar = find_takeout_sidecar(path)
                    md = parse_takeout_sidecar(sidecar) if sidecar else None
                    if rec.taken_at is None and md is not None and md.taken_at:
                        rec.taken_at = md.taken_at
                    with self.conn:  # one transaction: the photo and its metadata together
                        self.conn.execute("BEGIN IMMEDIATE")
                        if library_repo.is_trashed(self.conn, rec.sha256):
                            result.in_trash += 1
                            continue
                        # A purge may have removed the file while its metadata was being read.
                        if not path.is_file():
                            continue
                        self._mark_duplicate(rec)
                        existed = repo.get_photo_id_by_path(self.conn, rec.path) is not None
                        pid = repo.upsert_photo(self.conn, rec)
                        if md is not None:
                            repo.upsert_google_metadata(self.conn, pid, md)
                        elif existed:
                            repo.delete_google_metadata(self.conn, pid)  # its sidecar is gone
                    if md is not None:
                        result.with_metadata += 1
                    if rec.duplicate_of is not None:
                        result.duplicates += 1
                    if existed:
                        result.updated += 1
                    else:
                        result.added += 1
            except OSError as e:
                log.warning("could not read %s: %s", path, e)
                result.failed += 1
                result.failed_paths.append(str(path))
        if should_stop is not None and should_stop():
            raise ServiceClosed("OpenPhoto is closed")
        if on_scan_progress is not None:
            on_scan_progress(scanned)
        return result

    def add_photo(
        self, path: PathLike, *, sha256: Optional[str] = None, takeout: Optional[TakeoutMetadata] = None,
        if_trashed: Literal["raise", "skip", "restore_orphan"] = "raise",
        place: Optional[Callable[[], Path]] = None,
    ) -> Optional[int]:
        """Record a photo, optionally placing its staged file after the trash check."""
        path = Path(_resolve(path))
        width, height, taken_at = image_info(path)
        digest = sha256 if sha256 is not None else file_sha256(path)
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if library_repo.is_trashed(self.conn, digest):
                if if_trashed == "skip":
                    return None
                if if_trashed != "restore_orphan" or library_repo.photo_id_by_hash(self.conn, digest) is not None:
                    raise PhotoInTrash("photo is in trash")
                library_repo.restore_from_trash(self.conn, {digest})
            if place is not None:
                path = Path(_resolve(place()))
            st = path.stat()
            rec = repo.PhotoRecord(
                path=str(path), sha256=digest,
                size=st.st_size, mtime=st.st_mtime, width=width, height=height,
                taken_at=takeout.taken_at if taken_at is None and takeout is not None else taken_at,
            )
            self._mark_duplicate(rec)
            photo_id = repo.upsert_photo(self.conn, rec)
            if takeout is not None:
                repo.upsert_google_metadata(self.conn, photo_id, takeout)
            return photo_id

    def photo_id(self, ref: Union[int, str, Path]) -> Optional[int]:
        """Photo id from an id or a file path; None if not in the database."""
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            return int(ref) if repo.get_photo(self.conn, int(ref)) else None
        return repo.get_photo_id_by_path(self.conn, _resolve(ref))

    def get_photo(self, ref) -> Optional[dict]:
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            pid = int(ref)
        else:
            pid = self.photo_id(ref)
        row = repo.get_photo(self.conn, pid) if pid is not None else None
        return dict(row) if row is not None else None

    def photo_detail(self, photo_id: int) -> Optional[dict]:
        row = repo.photo_with_takeout(self.conn, photo_id)
        if row is None:
            return None
        photo = dict(row)
        takeout_id = photo.pop("takeout_id")
        takeout = {
            key: photo.pop(key) for key in
            ("title", "description", "created_at", "latitude", "longitude", "altitude", "device_type")
        }
        takeout["taken_at"] = photo.pop("takeout_taken_at")
        photo["takeout"] = takeout if takeout_id is not None else None
        photo["copies"] = repo.photo_copies(self.conn, photo_id)
        photo.update(photo_extras(self, photo_id))
        return photo

    def prune(self) -> int:
        """Remove photos whose files no longer exist on disk."""
        gone = [pid for pid, path in repo.all_paths(self.conn) if not os.path.exists(path)]
        with self.conn:
            return repo.delete_photos(self.conn, gone)

    def prune_folder(self, folder: Path) -> tuple[int, bool]:
        """Remove missing rows under a readable folder, with an unmounted-drive guard."""
        try:
            folder = check_folder(folder)
        except InvalidFolder:
            return 0, True
        known = [(pid, path) for pid, path in repo.all_paths(self.conn) if Path(path).is_relative_to(folder)]
        missing = [(pid, path) for pid, path in known if not os.path.exists(path)]
        if len(missing) * 2 > len(known):
            return 0, True
        if not missing:
            return 0, False
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            still_missing = [pid for pid, path in missing
                             if repo.get_photo_id_by_path(self.conn, path) == pid and not os.path.exists(path)]
            return repo.delete_photos(self.conn, still_missing), False

    # ------------------------------------------------------------ embeddings (filled by the model)

    def pending(self, limit: Optional[int] = None) -> list[tuple[int, str]]:
        """(photo_id, path) for photos that don't have an embedding yet."""
        return [(r["id"], r["path"]) for r in repo.pending_photos(self.conn, limit)]

    def pending_batches(self, batch_size: int = 8) -> Iterator[list[tuple[int, str]]]:
        """Yield batches of photos still needing embeddings. Reads the work list up front,
        so it is safe to call add_embeddings() while iterating."""
        todo = self.pending()
        for i in range(0, len(todo), batch_size):
            yield todo[i:i + batch_size]

    def add_embedding(self, ref: Union[int, PathLike], embedding) -> int:
        """Store an embedding for a recorded photo and return its id."""
        return next(iter(self.add_embeddings({ref: embedding}).values()))

    def add_embeddings(self, embeddings: Mapping) -> dict:
        """Store many embeddings in one transaction: {photo_id or path: vector}.
        This matches the {path: vector} dict shape image_processor.embed is meant to return.
        Returns {key: photo_id}."""
        prepared = [(key, self._vec(vec)) for key, vec in embeddings.items()]  # validate all first
        ids = {}
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            for key, vec in prepared:
                pid = self.photo_id(key)
                if pid is None:
                    if isinstance(key, int):
                        raise LookupError(f"no photo with id {key}")
                    raise PhotoNotFound("photo path is not in the database")
                repo.set_embedding(self.conn, pid, vec)
                ids[key] = pid
        return ids

    def get_embedding(self, ref) -> Optional[np.ndarray]:
        pid = self.photo_id(ref)
        return repo.get_embedding(self.conn, pid) if pid is not None else None

    def clear_embeddings(self) -> int:
        """Drop every photo embedding and score (e.g. before re-running a changed model)."""
        with self.conn:
            ids = [r[0] for r in self.conn.execute("SELECT id FROM photos WHERE embedded_at IS NOT NULL")]
            for pid in ids:
                repo.clear_embedding(self.conn, pid)
        return len(ids)

    # ------------------------------------------------------------ similarity search

    def search_vector(self, query, k: int = 20, exclude: Optional[int] = None) -> list[Hit]:
        """Photos nearest to any query vector (an image or text embedding from the same model).
        score = cosine similarity."""
        rows = repo.knn(self.conn, self._vec(query), k, exclude_id=exclude)
        return [
            Hit(r["id"], r["path"], float(r["similarity"]), r["taken_at"], r["width"], r["height"], bool(r["favorite"]))
            for r in rows
        ]

    def similar(self, ref, k: int = 20) -> list[Hit]:
        """Photos that look most like an already-embedded photo (id or path)."""
        pid = self.photo_id(ref)
        if pid is None:
            raise PhotoNotFound(f"photo not in database: {ref}")
        q = repo.get_embedding(self.conn, pid)
        if q is None:
            raise NotEmbedded(f"photo {pid} has no embedding yet; run it through the model first")
        return self.search_vector(q, k, exclude=pid)

    # ------------------------------------------------------------ labels / classification

    def labels(self) -> list[repo.Label]:
        return repo.list_labels(self.conn)

    def labels_missing_embeddings(self) -> list[repo.Label]:
        """Labels whose prompt still needs a text embedding from the model."""
        return [l for l in self.labels() if l.embedding is None]

    def add_label(self, name: str, prompt: Optional[str] = None, embedding=None) -> int:
        name = name.strip().lower()
        if not name:
            raise ValueError("label name must not be empty")
        with self.conn:
            lid = repo.add_label(self.conn, name, prompt or f"a photo of {name}")
            if embedding is not None:
                repo.set_label_embedding(self.conn, name, self._vec(embedding))
        return lid

    def set_label_embedding(self, name: str, embedding) -> None:
        with self.conn:
            if not repo.set_label_embedding(self.conn, name.strip().lower(), self._vec(embedding)):
                raise LookupError(f"no label {name!r}")

    def remove_label(self, name: str) -> bool:
        with self.conn:
            return repo.remove_label(self.conn, name.strip().lower())

    def classify(self) -> dict:
        """Score every embedded photo against every label that has an embedding
        (score = cosine similarity) and store the scores. Uses stored vectors only.
        Returns {"labels": n scored, "photos": n scored, "skipped_labels": [names without embeddings]}."""
        labels = self.labels()
        ready = [l for l in labels if l.embedding is not None]
        skipped = [l.name for l in labels if l.embedding is None]
        if not ready:
            return {"labels": 0, "photos": 0, "skipped_labels": skipped}
        label_ids = [l.id for l in ready]
        text = np.stack([l.embedding for l in ready])
        n_photos = 0
        for ids, embs in repo.iter_embeddings(self.conn):
            with self.conn:
                repo.write_label_scores(self.conn, ids, label_ids, embs @ text.T, self.cfg.label_threshold)
            n_photos += len(ids)
        return {"labels": len(ready), "photos": n_photos, "skipped_labels": skipped}

    def tagged(self, name: str, min_score: float = 0.0, limit: int = 100) -> list[Hit]:
        rows = repo.photos_with_label(self.conn, name.strip().lower(), min_score, limit)
        return [Hit(r["id"], r["path"], float(r["score"]), r["taken_at"], favorite=bool(r["favorite"])) for r in rows]

    def photo_labels(self, ref, top: int = 10) -> list[dict]:
        pid = self.photo_id(ref)
        if pid is None:
            raise PhotoNotFound(f"photo not in database: {ref}")
        return [{"label": r["name"], "score": r["score"]} for r in repo.labels_for_photo(self.conn, pid)[:top]]

    # ------------------------------------------------------------ stats

    def stats(self, *, include_index: bool = False) -> dict:
        labels = self.labels()
        stats = {
            "db": str(self.cfg.db_path),
            "model": self.cfg.model_name,
            "embedding_dim": self.cfg.embedding_dim,
            **repo.counts(self.conn),
            "labels": len(labels),
            "labels_with_embeddings": sum(l.embedding is not None for l in labels),
        }
        if include_index:
            stats.update(repo.taken_range(self.conn), last_index=self.last_index())
        return stats

    def last_index(self) -> Optional[dict]:
        value = repo.get_meta(self.conn, "last_index")
        return json.loads(value) if value is not None else None

    def save_last_index(self, summary: dict) -> None:
        with self.conn:
            repo.set_meta(self.conn, "last_index", json.dumps(summary))
