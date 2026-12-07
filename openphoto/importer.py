"""Copy a folder of photos into configured storage, leaving the source untouched."""
import logging
import os
import shutil
import stat
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Callable, ContextManager, Optional

from .database import library_repo
from .database.metadata import file_sha256, find_takeout_sidecar, image_info, parse_takeout_sidecar
from .database.photo_db import PathLike, PhotoDB, check_folder
from .errors import InvalidArgument, InvalidFolder, NotEnoughSpace
from .image_processor.image_loader import IMAGE_EXTENSIONS
from .results import FAILED_PATH_LIMIT
from .storage import cleanup_unrecorded_placement, incoming_path, inside_storage, place_file

IMPORT_SPACE_MARGIN = 512 * 1024 * 1024
STOP_CHECK_EVERY = 200
log = logging.getLogger(__name__)
_metadata_log = logging.getLogger("openphoto.database.metadata")


@dataclass
class ImportSummary:
    found: int = 0
    copied: int = 0
    already_in_library: int = 0
    duplicates_in_folder: int = 0
    in_trash: int = 0
    not_photos: int = 0
    failed: int = 0
    failed_paths: list[str] = field(default_factory=list)
    bytes_copied: int = 0
    skipped_links: int = 0


class _Stopped(Exception):
    pass


def _candidates(
    source: Path, storage: Path, summary: ImportSummary,
    should_stop: Optional[Callable[[], bool]] = None,
) -> list[tuple[Path, Optional[int], Optional[Path]]]:
    candidates = []
    seen_files = 0

    def check_stop() -> None:
        nonlocal seen_files
        seen_files += 1
        if seen_files % STOP_CHECK_EVERY == 0 and should_stop is not None and should_stop():
            raise _Stopped

    def onerror(error: OSError) -> None:
        _record_failure(summary, Path(error.filename) if error.filename else source)

    for root, dirs, files in os.walk(source, onerror=onerror):
        folder = Path(root)
        subfolders = []
        for name in sorted(dirs):
            path = folder / name
            if path.is_symlink():
                summary.skipped_links += 1
            elif not path.is_relative_to(storage):
                subfolders.append(name)
        dirs[:] = subfolders
        for name in sorted(files):
            check_stop()
            path = folder / name
            if path.is_symlink():
                summary.skipped_links += 1
                continue
            suffix = path.suffix.lower()
            if suffix == ".json":
                continue
            if suffix not in IMAGE_EXTENSIONS:
                summary.not_photos += 1
                continue
            try:
                info = path.lstat()
            except OSError:
                candidates.append((path, None))
                continue
            if stat.S_ISLNK(info.st_mode):
                summary.skipped_links += 1
            elif stat.S_ISREG(info.st_mode):
                candidates.append((path, info.st_size))
            else:
                summary.not_photos += 1
    found = []
    with _hide_metadata_paths():
        for path, size in candidates:
            check_stop()
            sidecar = None
            if size is not None:
                try:
                    sidecar = find_takeout_sidecar(path)
                except OSError:
                    pass
            found.append((path, size, sidecar))
    return sorted(found, key=lambda c: (c[2] is None, c[0]))


@contextmanager
def _hide_metadata_paths():
    # The scanner's diagnostics include paths. Suppress those messages for this call only.
    thread = threading.get_ident()

    def hide_paths(record):
        return record.thread != thread

    _metadata_log.addFilter(hide_paths)
    try:
        yield
    finally:
        _metadata_log.removeFilter(hide_paths)


def _read_takeout(sidecar: Optional[Path]):
    if sidecar is None:
        return None
    with _hide_metadata_paths():
        return parse_takeout_sidecar(sidecar)


def _skip_existing(db: PhotoDB, digest: str, summary: ImportSummary) -> bool:
    if library_repo.is_trashed(db.conn, digest):
        summary.in_trash += 1
        return True
    if library_repo.photo_id_by_hash(db.conn, digest) is not None:
        summary.already_in_library += 1
        return True
    return False


def _copy_and_hash(source: Path, temp: Path) -> str:
    digest = sha256()
    with source.open("rb") as src, temp.open("xb") as dest:
        while chunk := src.read(1024 * 1024):
            dest.write(chunk)
            digest.update(chunk)
    shutil.copystat(source, temp)
    return digest.hexdigest()


def _copy_candidate(
    db: PhotoDB, source: Path, storage: Path, seen: set[str], summary: ImportSummary,
    file_lock: ContextManager, sidecar: Optional[Path] = None,
) -> None:
    digest = file_sha256(source)
    if digest in seen:
        summary.duplicates_in_folder += 1
        return
    with file_lock:
        if _skip_existing(db, digest, summary):
            seen.add(digest)
            return
    width, _, taken_at = image_info(source)
    if width is None:
        summary.not_photos += 1
        seen.add(digest)
        return

    takeout = _read_takeout(sidecar)
    if taken_at is None and takeout is not None:
        taken_at = takeout.taken_at

    def is_recorded(path: Path) -> bool:
        photo = db.get_photo(path)
        return photo is not None and photo["sha256"] == digest

    _check_space(storage, source.stat().st_size + IMPORT_SPACE_MARGIN)
    temp = incoming_path(storage)
    try:
        if _copy_and_hash(source, temp) != digest:
            log.warning("photo changed while copying")
            _record_failure(summary, source)
            return
        size = temp.stat().st_size
        with file_lock, cleanup_unrecorded_placement(temp, is_recorded):
            # An upload may have registered the same content during the copy.
            if _skip_existing(db, digest, summary):
                seen.add(digest)
                return
            placed = place_file(storage, temp, source.name, taken_at)
            if not inside_storage(placed, storage):
                placed.unlink(missing_ok=True)
                raise InvalidArgument("file placement is outside the photo storage folder")
            photo_id = db.add_photo(placed, sha256=digest, takeout=takeout, if_trashed="skip")
            if photo_id is None:
                placed.unlink(missing_ok=True)
        if photo_id is None:
            summary.in_trash += 1
        else:
            summary.copied += 1
            summary.bytes_copied += size
        seen.add(digest)
    finally:
        temp.unlink(missing_ok=True)


def _record_failure(summary: ImportSummary, source: Path) -> None:
    summary.failed += 1
    if len(summary.failed_paths) < FAILED_PATH_LIMIT:
        summary.failed_paths.append(str(source))


def _check_space(storage: Path, required: int) -> None:
    free = shutil.disk_usage(storage).free
    if required > free:
        gb = 1024**3
        raise NotEnoughSpace(
            f"need about {required / gb:.1f} GB free in the photo storage folder, only {free / gb:.1f} GB free"
        )


def import_folder(
    db: PhotoDB, source: PathLike, storage: Path, *,
    on_progress: Optional[Callable[[int, int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    file_lock: Optional[ContextManager] = None,
) -> ImportSummary:
    try:
        source = check_folder(source)
    except InvalidFolder:
        raise InvalidFolder("source must be a readable directory") from None
    try:
        storage_root = storage.resolve()
    except (OSError, RuntimeError):
        raise InvalidArgument("invalid photo storage folder") from None
    if source.is_relative_to(storage_root):
        raise InvalidArgument("this folder is already inside the photo storage folder")

    summary = ImportSummary()
    try:
        candidates = _candidates(source, storage_root, summary, should_stop)
    except _Stopped:
        return summary
    summary.found = len(candidates)
    known_sizes = {size for (size,) in db.conn.execute("SELECT DISTINCT size FROM photos")}
    # Count each new candidate: different photos often share a size.
    required = sum(
        size for _, size, _ in candidates if size is not None and size not in known_sizes
    ) + IMPORT_SPACE_MARGIN
    try:
        if not storage.exists():
            incoming_path(storage)  # Initialize storage without creating a temporary file.
        _check_space(storage, required)
    except OSError as exc:
        raise OSError(exc.errno, "could not check space in the photo storage folder") from None
    if file_lock is None:
        file_lock = nullcontext()
    seen: set[str] = set()
    stopped = False
    for done, (path, size, sidecar) in enumerate(candidates, 1):
        if should_stop is not None and should_stop():
            stopped = True
            break
        try:
            if size is None:
                _record_failure(summary, path)
            else:
                _copy_candidate(db, path, storage, seen, summary, file_lock, sidecar)
        except NotEnoughSpace as exc:
            exc.summary = summary
            raise
        except OSError:
            _record_failure(summary, path)
        if on_progress is not None:
            on_progress(done, summary.found)

    if stopped and summary.copied == 0:
        return summary
    detail = asdict(summary)
    del detail["failed_paths"]
    noun = "photo" if summary.copied == 1 else "photos"
    db.add_activity("import", f"Imported {summary.copied} {noun}", detail)
    return summary
