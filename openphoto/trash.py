"""Permanent deletion of photos already in trash."""
from __future__ import annotations

import glob
import json
import logging
import os
import sqlite3
import stat
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Literal, Optional

from openphoto.database import library_repo, repository as repo
from openphoto.storage import inside_storage

if TYPE_CHECKING:
    from openphoto.database.photo_db import PhotoDB

log = logging.getLogger(__name__)


@dataclass
class DeleteResult:
    photos: int = 0
    files: int = 0
    missing: int = 0
    refused: int = 0
    failed: int = 0
    changed: int = 0
    orphaned: int = 0


def parse_trashed_at(value: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def retention_cutoff(now: datetime, trash_days: int) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc) - timedelta(days=trash_days)


def _expired_at(sha: str, at: str, cutoff: datetime) -> Optional[datetime]:
    parsed = parse_trashed_at(at)
    if parsed is None:
        log.warning("Invalid trash timestamp for photo hash %.12s", sha)
    elif parsed <= cutoff:
        return parsed
    return None


def _storage_entries(rows, storage: Optional[Path]) -> Optional[list[Path]]:
    if storage is None:
        return None
    try:
        root = storage.resolve()
        entries = []
        for row in rows:
            path = Path(row["path"])
            if not inside_storage(path, storage):
                return None
            # Preserve the leaf name so the no-follow stat can reject symlinks.
            parent = path.parent.resolve()
            if not parent.is_relative_to(root) or not path.resolve().is_relative_to(root):
                return None
            entries.append(parent / path.name)
        return entries
    except (OSError, RuntimeError, ValueError):
        return None


@contextmanager
def _open_directory(path: Path):
    """Open a canonical directory path without following replacement symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        # A directory can be renamed even while its descriptor is open.
        try:
            still_in_place = (path.resolve(strict=True) == path
                              and os.path.samestat(path.stat(follow_symlinks=False), os.fstat(fd)))
        except (OSError, RuntimeError, ValueError) as exc:
            raise OSError("directory changed while opening") from exc
        if not still_in_place:
            raise OSError("directory changed while opening")
        yield fd
    finally:
        os.close(fd)


def _clear_thumbnails(cache: Path, ids: list[int]) -> None:
    # Allow symlinked ancestors while still refusing a symlink in place of the cache itself.
    with suppress(OSError, ValueError):
        cache = Path(os.path.abspath(cache))
        canonical = Path(os.path.realpath(cache.parent)) / cache.name
        with _open_directory(canonical) as fd:
            for photo_id in ids:
                for name in glob.glob(f"{photo_id}-*.jpg", dir_fd=fd):
                    with suppress(OSError):
                        if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                            os.unlink(name, dir_fd=fd)


def _stat_matching_photo(parent: int, name: str, row: sqlite3.Row) -> Optional[os.stat_result]:
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (stat.S_ISREG(current.st_mode) and current.st_size == row["size"]
            and current.st_mtime == row["mtime"]):
        return current
    return None


def _unlink_entries(rows: list[sqlite3.Row], entries: list[Path], result: DeleteResult) -> Optional[int]:
    """Validate all copies before unlinking. Return the missing count, or None for a changed file."""
    with ExitStack() as stack:
        directories = {}
        checked = []
        for row, entry in zip(rows, entries, strict=True):
            try:
                if entry.parent not in directories:
                    directories[entry.parent] = stack.enter_context(_open_directory(entry.parent))
                parent = directories[entry.parent]
                initial = _stat_matching_photo(parent, entry.name, row)
                if initial is None:
                    return None
            except FileNotFoundError:
                continue
            checked.append((parent, entry.name, row, initial))

        missing = len(entries) - len(checked)
        for parent, name, row, initial in checked:
            try:
                # Catch edits or replacements that occurred while other copies were being checked.
                current = _stat_matching_photo(parent, name, row)
                if current is None or not os.path.samestat(initial, current):
                    return None
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                missing += 1
            else:
                result.files += 1
    return missing


def _record_activity(conn, reason: str, result: DeleteResult, stuck: set[str], trash_days: Optional[int]) -> None:
    try:
        counts = asdict(result)
        has_counts = any(counts.values())
        if reason == "purged":
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                current = json.dumps(sorted(stuck))
                previous = repo.get_meta(conn, "trash_stuck") or "[]"
                repo.set_meta(conn, "trash_stuck", current)
                if has_counts and (result.photos or current != previous):
                    summary = f"Removed {result.photos} photo(s) kept in trash over {trash_days} days"
                    repo.add_activity(conn, "trash_purged", summary, counts)
        elif has_counts:
            summary = (f"Deleted {result.photos} photo(s) for good" if reason == "deleted"
                       else f"Emptied trash: {result.photos} photo(s)")
            with conn:
                repo.add_activity(conn, "trash_emptied", summary, counts)
    except Exception:
        log.warning("Could not record trash activity")


def delete_for_good(
    db: PhotoDB,
    storage: Optional[Path],
    shas: Iterable[str],
    *,
    reason: Literal["deleted", "emptied", "purged"],
    cutoff: Optional[datetime] = None,
    trash_days: Optional[int] = None,
    thumb_cache: Optional[Path] = None,
) -> DeleteResult:
    result = DeleteResult()
    conn = db.conn
    stuck = set()
    try:
        for sha in dict.fromkeys(shas):
            ids = []
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    at = library_repo.trashed_at(conn, sha)
                    if at is None or (cutoff is not None and _expired_at(sha, at, cutoff) is None):
                        continue
                    rows = repo.photos_by_sha256(conn, sha)
                    ids = [row["id"] for row in rows]
                    if ids:
                        entries = _storage_entries(rows, storage)
                        if entries is None:
                            conn.rollback()
                            result.refused += 1
                            stuck.add(sha)
                            log.warning("Refused permanent deletion for photo IDs %s", ids)
                            continue
                        missing = _unlink_entries(rows, entries, result)
                        if missing is None:
                            conn.rollback()
                            result.changed += 1
                            stuck.add(sha)
                            log.warning("Kept changed files for photo IDs %s", ids)
                            continue
                        repo.delete_photos(conn, ids)
                        library_repo.delete_trashed_state(conn, sha)
                    else:
                        library_repo.restore_from_trash(conn, {sha})
            except (OSError, sqlite3.OperationalError):
                result.failed += 1
                stuck.add(sha)
                log.warning("Permanent deletion failed for photo IDs %s", ids)
                continue

            if ids:
                result.photos += 1
                result.missing += missing
                if thumb_cache is not None:
                    _clear_thumbnails(thumb_cache, ids)
            else:
                result.orphaned += 1
    finally:
        _record_activity(conn, reason, result, stuck, trash_days)
    return result


def purge_expired(db, storage, trash_days: int, *, now: Optional[datetime] = None, thumb_cache=None) -> DeleteResult:
    now = datetime.now(timezone.utc) if now is None else now
    cutoff = retention_cutoff(now, trash_days)
    expired = []
    for sha, at in db.conn.execute("SELECT sha256, trashed_at FROM trash"):
        if (parsed := _expired_at(sha, at, cutoff)) is not None:
            expired.append((parsed, sha))
    shas = [sha for _, sha in sorted(expired)]
    return delete_for_good(db, storage, shas, reason="purged", cutoff=cutoff, trash_days=trash_days,
                           thumb_cache=thumb_cache)
