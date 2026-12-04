"""Scan a photo folder and store embeddings for pending photos."""

import logging
from dataclasses import replace
from itertools import islice
from pathlib import Path
from time import perf_counter
from typing import Callable, Mapping, Optional, Sequence

from openphoto.database.photo_db import PathLike, PhotoDB

from .errors import InvalidArgument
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
    summary = IndexSummary(
        folder=str(Path(folder).expanduser().resolve()),
        added=scan.added,
        updated=scan.updated,
        unchanged=scan.unchanged,
        failed=scan.failed,
        with_metadata=scan.with_metadata,
        duplicates=scan.duplicates,
        failed_paths=scan.failed_paths.copy(),
    )
    log.info("scan: %d new, %d changed, %d unchanged, %d failed, %d with Takeout metadata, "
             "%d duplicates (not embedded)", scan.added, scan.updated, scan.unchanged,
             scan.failed, scan.with_metadata, scan.duplicates)
    if on_scan is not None:
        on_scan(replace(summary, failed_paths=summary.failed_paths.copy(), failed_embed_paths=[]))

    pending = [path for _, path in db.pending()]
    if allowed_roots:
        # The database may contain pending photos from earlier unrestricted scans.
        allowed_pending = []
        for path in pending:
            try:
                resolved = Path(path).resolve()
            except (OSError, RuntimeError):
                continue
            if any(resolved.is_relative_to(root) for root in allowed_roots):
                allowed_pending.append(path)
        pending = allowed_pending
    total = len(pending)
    if total:
        embed = get_embed_fn()
        if on_progress is not None:
            on_progress(Progress(0, total, 0))
        for start_index in range(0, total, batch_size):
            paths = pending[start_index:start_index + batch_size]
            vectors = embed(paths)
            db.add_embeddings(vectors)
            summary.embedded += len(vectors)
            summary.failed_embed += len(paths) - len(vectors)
            remaining = FAILED_PATH_LIMIT - len(summary.failed_embed_paths)
            if remaining and len(vectors) < len(paths):
                summary.failed_embed_paths.extend(islice((path for path in paths if path not in vectors), remaining))
            if on_progress is not None:
                on_progress(Progress(summary.embedded + summary.failed_embed, total, summary.failed_embed))

    summary.failed_embed_total = summary.failed_embed
    summary.seconds = perf_counter() - start
    log.info("done: %d embedded, %d failed", summary.embedded, summary.failed_embed)
    return summary
