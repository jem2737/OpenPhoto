"""PhotoDB: the one object the CLI and the ML code use to talk to the database.

The model is not called from here. The database just stores what the model produces:

    from database.photo_db import PhotoDB

    with PhotoDB() as db:
        db.scan_folder("/home/open-photo/Photos")          # record files (no embeddings yet)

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

import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional, Union

import numpy as np

from database import db as _db, repository as repo
from database.config import Config
from database.metadata import photo_record

log = logging.getLogger(__name__)

PathLike = Union[str, Path]


@dataclass
class Hit:
    id: int
    path: str
    score: float
    taken_at: Optional[str] = None

    def to_dict(self):
        return asdict(self)


@dataclass
class ScanResult:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    failed_paths: list[str] = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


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

    # ------------------------------------------------------------ photos

    def scan_folder(self, root: PathLike,
                    progress: Optional[Callable[[ScanResult], None]] = None) -> ScanResult:
        """Record every image under root (path, size, mtime, sha256, width/height, EXIF date).
        Unchanged files are skipped, so re-running only picks up new or edited photos.
        Edited photos lose their old embedding so the model re-processes them."""
        from image_processor.image_loader import load_images

        root = Path(root).expanduser()
        if not root.is_dir():
            raise NotADirectoryError(f"not a directory: {root}")

        result = ScanResult()
        for i, p in enumerate(load_images(root), 1):
            path = Path(p).resolve()
            try:
                st = path.stat()
                if repo.is_unchanged(self.conn, str(path), st.st_size, st.st_mtime):
                    result.unchanged += 1
                else:
                    rec = photo_record(path, st)
                    existed = repo.get_photo_id_by_path(self.conn, rec.path) is not None
                    with self.conn:
                        repo.upsert_photo(self.conn, rec)
                    if existed:
                        result.updated += 1
                    else:
                        result.added += 1
            except OSError as e:
                log.warning("could not read %s: %s", path, e)
                result.failed += 1
                result.failed_paths.append(str(path))
            if progress and i % 50 == 0:
                progress(result)
        return result

    def add_photo(self, path: PathLike) -> int:
        """Record a single file (or refresh its metadata). Returns the photo id."""
        rec = photo_record(Path(_resolve(path)))
        with self.conn:
            return repo.upsert_photo(self.conn, rec)

    def photo_id(self, ref: Union[int, str, Path]) -> Optional[int]:
        """Photo id from an id or a file path; None if not in the database."""
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            return int(ref) if repo.get_photo(self.conn, int(ref)) else None
        return repo.get_photo_id_by_path(self.conn, _resolve(ref))

    def get_photo(self, ref) -> Optional[dict]:
        pid = self.photo_id(ref)
        return dict(repo.get_photo(self.conn, pid)) if pid is not None else None

    def prune(self) -> int:
        """Remove photos whose files no longer exist on disk."""
        gone = [pid for pid, path in repo.all_paths(self.conn) if not os.path.exists(path)]
        with self.conn:
            return repo.delete_photos(self.conn, gone)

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
        """Store one photo's embedding. ref is a photo id or a file path (a path not yet
        in the database is recorded first). Returns the photo id."""
        return next(iter(self.add_embeddings({ref: embedding}).values()))

    def add_embeddings(self, embeddings: Mapping) -> dict:
        """Store many embeddings in one transaction: {photo_id or path: vector}.
        This matches the {path: vector} dict shape image_processor.embed is meant to return.
        Returns {key: photo_id}."""
        prepared = [(key, self._vec(vec)) for key, vec in embeddings.items()]  # validate all first
        ids = {}
        with self.conn:
            for key, vec in prepared:
                pid = self.photo_id(key)
                if pid is None:
                    if isinstance(key, int):
                        raise LookupError(f"no photo with id {key}")
                    pid = repo.upsert_photo(self.conn, photo_record(Path(_resolve(key))))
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
        return [Hit(r["id"], r["path"], float(r["similarity"]), r["taken_at"]) for r in rows]

    def similar(self, ref, k: int = 20) -> list[Hit]:
        """Photos that look most like an already-embedded photo (id or path)."""
        pid = self.photo_id(ref)
        if pid is None:
            raise LookupError(f"photo not in database: {ref}")
        q = repo.get_embedding(self.conn, pid)
        if q is None:
            raise LookupError(f"photo {pid} has no embedding yet; run it through the model first")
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
        return [Hit(r["id"], r["path"], float(r["score"]), r["taken_at"]) for r in rows]

    def photo_labels(self, ref, top: int = 10) -> list[dict]:
        pid = self.photo_id(ref)
        if pid is None:
            raise LookupError(f"photo not in database: {ref}")
        return [{"label": r["name"], "score": r["score"]} for r in repo.labels_for_photo(self.conn, pid)[:top]]

    # ------------------------------------------------------------ stats

    def stats(self) -> dict:
        labels = self.labels()
        return {
            "db": str(self.cfg.db_path),
            "model": self.cfg.model_name,
            "embedding_dim": self.cfg.embedding_dim,
            **repo.counts(self.conn),
            "labels": len(labels),
            "labels_with_embeddings": sum(l.embedding is not None for l in labels),
        }
