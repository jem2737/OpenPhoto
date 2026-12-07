"""Scan a photo folder and store embeddings for pending photos."""

import logging
from dataclasses import replace
from itertools import islice
from pathlib import Path
from time import perf_counter
from typing import Callable, Mapping, Optional, Sequence

from openphoto.database.repository import get_photo_id_by_path
from openphoto.database.photo_db import PathLike, PhotoDB

from .errors import InvalidArgument, ServiceClosed
from .results import FAILED_PATH_LIMIT, IndexSummary, Progress

log = logging.getLogger(__name__)

ProgressCallback = Callable[[Progress], None]
ScanCallback = Callable[[IndexSummary], None]
ScanProgressCallback = Callable[[int], None]


def index_folder(
    db: PhotoDB,
    folder: PathLike,
    get_embed_fn: Callable[[], Callable[[list[str]], Mapping]],
    batch_size: int = 8,
    on_progress: Optional[ProgressCallback] = None,
    *,
    on_scan: Optional[ScanCallback] = None,
    on_scan_progress: Optional[ScanProgressCallback] = None,
    allowed_roots: Sequence[Path] = (),
    should_stop: Optional[Callable[[], bool]] = None,
) -> IndexSummary:
    if batch_size < 1:
        raise InvalidArgument(f"batch_size must be at least 1, got {batch_size}")
    start = perf_counter()
    scan = db.scan_folder(
        folder, allowed_roots=allowed_roots, should_stop=should_stop, on_scan_progress=on_scan_progress,
    )
    if should_stop is not None and should_stop():
        raise ServiceClosed("OpenPhoto is closed")
    folder = Path(folder).expanduser().resolve()
    removed, prune_skipped = db.prune_folder(folder)
    summary = IndexSummary(
        folder=str(folder),
        added=scan.added,
        updated=scan.updated,
        unchanged=scan.unchanged,
        failed=scan.failed,
        with_metadata=scan.with_metadata,
        duplicates=scan.duplicates,
        failed_paths=scan.failed_paths.copy(),
        removed=removed,
        prune_skipped=prune_skipped,
        in_trash=scan.in_trash,
    )
    log.info("scan: %d new, %d changed, %d unchanged, %d failed, %d with Takeout metadata, "
             "%d duplicates (not embedded)", scan.added, scan.updated, scan.unchanged,
             scan.failed, scan.with_metadata, scan.duplicates)
    if on_scan is not None:
        on_scan(replace(summary, failed_paths=summary.failed_paths.copy(), failed_embed_paths=[]))

    summary = embed_pending(
        db, get_embed_fn, batch_size, on_progress, allowed_roots=allowed_roots, summary=summary,
    )
    summary.seconds = perf_counter() - start
    return summary


def embed_pending(
    db: PhotoDB,
    get_embed_fn: Callable[[], Callable[[list[str]], Mapping]],
    batch_size: int,
    on_progress: Optional[ProgressCallback] = None,
    *,
    allowed_roots: Sequence[Path] = (),
    should_stop: Optional[Callable[[], bool]] = None,
    summary: Optional[IndexSummary] = None,
) -> IndexSummary:
    if batch_size < 1:
        raise InvalidArgument(f"batch_size must be at least 1, got {batch_size}")
    start = perf_counter()
    if summary is None:
        summary = IndexSummary(folder="")
    if should_stop is not None and should_stop():
        raise ServiceClosed("OpenPhoto is closed")

    pending = db.pending()
    if allowed_roots:
        # The database may contain pending photos from earlier unrestricted scans.
        allowed_pending = []
        for photo_id, path in pending:
            try:
                resolved = Path(path).resolve()
            except (OSError, RuntimeError):
                continue
            if any(resolved.is_relative_to(root) for root in allowed_roots):
                allowed_pending.append((photo_id, path))
        pending = allowed_pending
    total = len(pending)
    if total:
        embed = get_embed_fn()
        if on_progress is not None:
            on_progress(Progress(0, total, 0))
        for start_index in range(0, total, batch_size):
            if should_stop is not None and should_stop():
                raise ServiceClosed("OpenPhoto is closed")
            batch = pending[start_index:start_index + batch_size]
            vectors = embed([path for _, path in batch])
            with db.conn:
                db.conn.execute("BEGIN IMMEDIATE")
                # A purge can remove rows while the model is processing this batch.
                current = {path: photo_id for photo_id, path in batch
                           if get_photo_id_by_path(db.conn, path) == photo_id}
                stored = db.add_embeddings({photo_id: vectors[path] for path, photo_id in current.items()
                                            if path in vectors})
            summary.embedded += len(stored)
            summary.failed_embed += len(current) - len(stored)
            remaining = FAILED_PATH_LIMIT - len(summary.failed_embed_paths)
            if remaining and len(stored) < len(current):
                summary.failed_embed_paths.extend(islice((path for path in current if path not in vectors), remaining))
            if on_progress is not None:
                on_progress(Progress(start_index + len(batch), total, summary.failed_embed))

    summary.failed_embed_total = summary.failed_embed
    summary.seconds = perf_counter() - start
    log.info("done: %d embedded, %d failed", summary.embedded, summary.failed_embed)
    return summary
