"""Place staged photos in the storage folder without overwriting existing files."""
import os
import re
import unicodedata
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional
from uuid import uuid4

from openphoto.errors import InvalidArgument

UNDATED = "undated"
INCOMING = ".incoming"
_MONTH = re.compile(r"([0-9]{4})-([0-9]{2})")


def month_folder(taken_at: Optional[str]) -> str:
    match = _MONTH.match(taken_at or "")
    return f"{match[1]}/{match[2]}" if match else UNDATED


def safe_name(name: str) -> str:
    try:
        encoded = name.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        encoded = name.encode("utf-8", errors="replace")
    name = encoded.decode("utf-8", "replace")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if unicodedata.category(char) not in {"Cc", "Cf", "Zl", "Zp"})
    name = name.rstrip(" .")
    stem, dot, extension = name.rpartition(".")
    if not dot:
        stem, extension = name, ""
    suffix = dot + extension
    budget = max(0, 200 - len(suffix.encode("utf-8")))
    stem = stem.strip(" .").encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip(" .")
    if not stem:
        raise InvalidArgument("file name is empty")
    return stem + suffix


_remember_claim: ContextVar[Optional[Callable[[Path, os.stat_result], None]]] = ContextVar(
    "_remember_claim", default=None,
)


@contextmanager
def cleanup_unrecorded_placement(temp: Path, is_recorded: Callable[[Path], bool]):
    """Track the claimed path even if an interrupt prevents place_file from returning."""
    staged = temp.lstat()
    claimed = None

    def remember(path: Path, placeholder: os.stat_result) -> None:
        nonlocal claimed
        claimed = path, placeholder

    token = _remember_claim.set(remember)
    try:
        yield
    finally:
        _remember_claim.reset(token)
        if claimed is not None:
            path, placeholder = claimed
            with suppress(FileNotFoundError):
                current = path.lstat()
                if os.path.samestat(current, placeholder) or (
                    os.path.samestat(current, staged) and not is_recorded(path)
                ):
                    path.unlink()


def claim_path(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    stem, extension = os.path.splitext(name)
    for number in range(1, 10_001):
        candidate = folder / (name if number == 1 else f"{stem} ({number}){extension}")
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        try:
            remember = _remember_claim.get()
            if remember is not None:
                remember(candidate, os.fstat(fd))
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)
        return candidate
    raise FileExistsError("could not claim a unique file name after 10000 tries")


def incoming_path(storage: Path) -> Path:
    folder = storage / INCOMING
    path = folder / f"{uuid4().hex}.part"
    _check_destination(folder, storage)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_destination(path, storage)
    return path


def place_file(storage: Path, temp: Path, name: str, taken_at: Optional[str]) -> Path:
    folder = storage / month_folder(taken_at)
    name = safe_name(name)
    _check_destination(folder, storage)
    claimed = claim_path(folder, name)
    placeholder = claimed.lstat()
    replaced = False
    try:
        _check_destination(claimed, storage)
        os.replace(temp, claimed)
        replaced = True
    except BaseException:
        if not replaced:
            # The rename can complete before Python receives the interrupt.
            with suppress(FileNotFoundError):
                if os.path.samestat(placeholder, claimed.lstat()):
                    claimed.unlink()
        raise
    return claimed


def inside_storage(path: Path, storage: Path) -> bool:
    try:
        storage_real = storage.resolve()
        normal_path = Path(os.path.normpath(path))
        normal_storage = Path(os.path.normpath(storage))
        if not (normal_path.is_relative_to(storage_real) or normal_path.is_relative_to(normal_storage)):
            return False
        resolved_path = Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved_path != storage_real and resolved_path.is_relative_to(storage_real)


def _check_destination(path: Path, storage: Path) -> None:
    if not inside_storage(path, storage):
        raise InvalidArgument("file placement is outside the photo storage folder")
