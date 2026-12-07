"""Copy an older database into the current schema and keep the original as a backup."""
from __future__ import annotations

import errno
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from glob import escape
from itertools import count
from math import ceil
from pathlib import Path
from typing import BinaryIO, Callable, Optional

from openphoto.database import db, repository
from openphoto.errors import DatabaseInUse, SchemaMismatch, UpgradeFailed

logger = logging.getLogger(__name__)

_READONLY_BUSY_CODES = (264, 776, 1288)


class _InsufficientSpace(UpgradeFailed):
    pass


@dataclass(frozen=True)
class UpgradeResult:
    from_version: str
    to_version: str
    backup: Path
    rows: dict[str, int]


def _sqlite_primary_code(exc: sqlite3.Error) -> int:
    return (getattr(exc, "sqlite_errorcode", None) or 0) & 0xff


def upgrade_v3_to_v4(conn: sqlite3.Connection) -> dict[str, int]:
    columns = {
        "meta": "key, value",
        "photos": "id, path, sha256, size, mtime, width, height, taken_at, added_at, embedded_at, duplicate_of",
        "labels": "id, name, prompt, embedding",
        "photo_labels": "photo_id, label_id, score",
        "google_metadata": "photo_id, sidecar_path, title, description, taken_at, created_at, "
                           "latitude, longitude, altitude, device_type",
    }
    for table, names in columns.items():
        conn.execute(f"INSERT INTO new.{table}({names}) SELECT {names} FROM main.{table}")
        if table == "meta":
            conn.execute("UPDATE new.meta SET value='4' WHERE key='schema_version'")

    # The attached vec0 insert works with the tested sqlite-vec build. Roll back any
    # partial insert before streaming vectors through Python on builds that reject it.
    conn.execute("SAVEPOINT copy_vectors")
    try:
        conn.execute("INSERT INTO new.photo_vec(photo_id, embedding) SELECT photo_id, embedding FROM main.photo_vec")
    except sqlite3.Error as exc:
        error_name = getattr(exc, "sqlite_errorname", None) or ""
        if (
            not conn.in_transaction
            or error_name == "SQLITE_FULL"
            or error_name.startswith("SQLITE_IOERR")
            or _sqlite_primary_code(exc) in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR)
        ):
            raise
        try:
            conn.execute("ROLLBACK TO copy_vectors")
        except sqlite3.Error:
            raise exc from None
        vectors = conn.execute("SELECT photo_id, embedding FROM main.photo_vec")
        while batch := vectors.fetchmany(1000):
            conn.executemany("INSERT INTO new.photo_vec(photo_id, embedding) VALUES (?, ?)", batch)
    conn.execute("RELEASE copy_vectors")

    return {
        table: conn.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
        for table in (*columns, "photo_vec")
    }


STEPS: dict[str, tuple[str, Callable]] = {"3": ("4", upgrade_v3_to_v4)}


def _database_in_use(path: Path) -> DatabaseInUse:
    return DatabaseInUse(
        f"another OpenPhoto process is using the database {path}; "
        "stop it (openphoto stop) and try again"
    )


def _lock_source(src: sqlite3.Connection, path: Path) -> None:
    src.execute("PRAGMA foreign_keys=OFF")
    src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    journal_mode = src.execute("PRAGMA journal_mode=DELETE").fetchone()
    if journal_mode != ("delete",):
        raise _database_in_use(path)
    src.execute("PRAGMA locking_mode=EXCLUSIVE")
    src.execute("BEGIN EXCLUSIVE")
    src.execute("COMMIT")


def _remove_temp_files(tmp: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{tmp}{suffix}").unlink(missing_ok=True)


def _verify(src: sqlite3.Connection, tmp: Path, rows: dict[str, int]) -> None:
    with closing(sqlite3.connect(tmp)) as dest:
        db._load_vec(dest)
        integrity = dest.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise UpgradeFailed(f"integrity check failed: {integrity}")
        for table, expected in rows.items():
            source_count = src.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
            dest_count = dest.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if dest_count != expected or source_count != expected:
                raise UpgradeFailed(
                    f"row count mismatch for {table}: expected {expected}, "
                    f"source has {source_count}, copy has {dest_count}"
                )


def _read_meta(uri: str) -> dict:
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return db._read_meta(conn)


def _check_space(path: Path, needed: float) -> None:
    if shutil.disk_usage(path.parent).free < needed:
        megabytes = ceil(needed / (1024 * 1024))
        raise _InsufficientSpace(f"not enough free space to upgrade {path}: need about {megabytes} MB free next to it")


def _backup_name(path: Path, version: str, source_stat: os.stat_result) -> tuple[Path, bool]:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{path}.v{version}-backup-{timestamp}"
    for number in count(1):
        candidate = Path(base if number == 1 else f"{base}-{number}")
        try:
            existing = candidate.lstat()
        except FileNotFoundError:
            return candidate, False
        # A symlink to the live path would follow the new database after the swap.
        if os.path.samestat(source_stat, existing):
            return candidate, True


def _fsync_folder(path: Path) -> None:
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _match_permissions(path: Path, source_stat: os.stat_result) -> None:
    with suppress(OSError):
        os.chown(path, source_stat.st_uid, source_stat.st_gid)
    os.chmod(path, stat.S_IMODE(source_stat.st_mode))


@contextmanager
def _copy_backup(source: BinaryIO, backup: Path, source_stat: os.stat_result):
    fd, name = tempfile.mkstemp(dir=backup.parent, prefix=f".{backup.name}-")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as dest:
            shutil.copyfileobj(source, dest)
            dest.flush()
            _match_permissions(temp, source_stat)
            os.fsync(dest.fileno())
            yield temp, os.fstat(dest.fileno())
    finally:
        temp.unlink(missing_ok=True)


def _check_foreign_keys(src: sqlite3.Connection) -> None:
    violations = src.execute("PRAGMA new.foreign_key_check")
    sample = violations.fetchmany(5)
    if sample:
        total = len(sample) + sum(1 for _ in violations)
        details = ", ".join(f"{table} rowid {rowid} parent {parent}" for table, rowid, parent, _ in sample)
        raise UpgradeFailed(f"foreign key check failed ({total} violations): {details}")


def _read_only_message(path: Path, old: str, new: str, cause: Exception) -> str:
    return (
        f"{path} needs upgrading from v{old} to v{new}, but OpenPhoto can't write to it "
        f"or to its folder ({cause}). The database was not changed."
    )


def _can_write_database(path: Path) -> bool:
    return os.access(path, os.W_OK) and os.access(path.parent, os.W_OK)


def ensure_current(db_path: Path, model_name: str, embedding_dim: int) -> Optional[UpgradeResult]:
    if db_path == Path(":memory:") or not db_path.exists():
        return None
    db_path = db_path.expanduser().resolve()
    uri = db_path.as_uri()
    probe_error = None
    try:
        try:
            meta = _read_meta(f"{uri}?mode=ro")
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) not in _READONLY_BUSY_CODES:
                raise
            time.sleep(0.2)
            meta = _read_meta(f"{uri}?mode=ro")
    except sqlite3.Error as exc:
        code = _sqlite_primary_code(exc)
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (
            getattr(exc, "sqlite_errorcode", None) in _READONLY_BUSY_CODES
        ):
            raise _database_in_use(db_path) from exc
        if code != sqlite3.SQLITE_READONLY or _can_write_database(db_path):
            raise
        # SQLite may need to create WAL sidecars even for a read-only connection.
        # Use an immutable probe only to diagnose a database we cannot upgrade.
        probe_error = exc
        meta = _read_meta(f"{uri}?mode=ro&immutable=1")
    from_version = meta.get("schema_version")
    if from_version not in STEPS:
        if probe_error is not None:
            raise probe_error
        return None
    to_version, step = STEPS[from_version]
    db._check_model(meta, model_name, embedding_dim)
    if probe_error is not None or not _can_write_database(db_path):
        cause = probe_error or PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        raise UpgradeFailed(_read_only_message(db_path, from_version, to_version, cause)) from probe_error

    source_stat = db_path.stat()
    size = source_stat.st_size
    with suppress(FileNotFoundError):
        size += Path(f"{db_path}-wal").stat().st_size
    needed = 1.2 * size
    _check_space(db_path, needed)

    tmp = Path(f"{db_path}.upgrading")
    backup = None
    locked = False
    replaced = False
    try:
        # Keep any raw source handle open until SQLite closes its connection.
        # Closing another descriptor for the same inode can release SQLite's POSIX locks.
        with ExitStack() as files, closing(sqlite3.connect(f"{uri}?mode=rw", uri=True, isolation_level=None)) as src:
            db._load_vec(src)
            # Another upgrader may have made the read-only probe stale.
            if db._read_meta(src).get("schema_version") != from_version:
                return None
            _lock_source(src, db_path)
            if not os.path.samestat(source_stat, db_path.stat()):
                if _read_meta(f"{uri}?mode=ro").get("schema_version") == db.SCHEMA_VERSION:
                    return None
                raise _database_in_use(db_path)
            locked = True

            _remove_temp_files(tmp)
            for stale in db_path.parent.glob(f".{escape(db_path.name)}.v*-backup-*"):
                with suppress(FileNotFoundError):
                    if stat.S_ISREG(stale.lstat().st_mode):
                        stale.unlink()
            tmp.touch(mode=0o600, exist_ok=False)
            _match_permissions(tmp, source_stat)
            with closing(sqlite3.connect(tmp)) as dest:
                db._load_vec(dest)
                db.create_schema(dest, embedding_dim)
                dest.commit()

            backup_name, backup_exists = _backup_name(db_path, from_version, source_stat)
            src.execute("ATTACH ? AS new", (str(tmp),))
            src.execute("BEGIN")
            logger.warning(
                "upgrading database %s from v%s to v%s (this can take a minute; don't stop OpenPhoto)",
                db_path, from_version, to_version,
            )
            rows = step(src)
            # Only the attached v4 database has an activity table.
            repository.add_activity(
                src, "db_upgraded", f"Upgraded the database from v{from_version} to v{to_version}",
                {"backup": backup_name.name},
            )
            _check_foreign_keys(src)
            src.execute("COMMIT")
            src.execute("DETACH new")

            _verify(src, tmp, rows)
            with closing(sqlite3.connect(tmp)) as dest:
                if dest.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                    raise UpgradeFailed("could not enable WAL on the upgraded database")
            staged_stat = tmp.stat()
            backup = backup_name
            backup_stat = None
            try:
                if not backup_exists:
                    # Record the expected inode before publishing the backup, so an
                    # interrupt immediately after link or rename can still clean it up.
                    backup_stat = source_stat
                    try:
                        os.link(db_path, backup)
                    except FileExistsError:
                        backup_stat = None
                        raise
                    except OSError as exc:
                        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
                            raise
                        backup_stat = None
                        # Free space already excludes the staged v4 database.
                        remaining = max(db_path.stat().st_size, 2.2 * size - staged_stat.st_size)
                        _check_space(db_path, remaining)
                        source = files.enter_context(db_path.open("rb"))
                        if not os.path.samestat(source_stat, os.fstat(source.fileno())):
                            raise _database_in_use(db_path)
                        with _copy_backup(source, backup, source_stat) as (copy, copied_stat):
                            if os.path.lexists(backup):
                                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), backup)
                            backup_stat = copied_stat
                            os.rename(copy, backup)
                        _fsync_folder(db_path.parent)
                os.replace(tmp, db_path)
                replaced = True
            except BaseException:
                with suppress(OSError):
                    live_stat = db_path.stat()
                    replaced = os.path.samestat(staged_stat, live_stat)
                    if (
                        backup_stat is not None
                        and os.path.samestat(source_stat, live_stat)
                        and os.path.samestat(backup_stat, backup.lstat())
                    ):
                        backup.unlink()
                        backup = None
                raise
            logger.warning(
                "upgraded database %s from v%s to v%s; the old copy is kept at %s",
                db_path, from_version, to_version, backup,
            )
            try:
                _fsync_folder(db_path.parent)
            except OSError as exc:
                logger.warning("could not sync the database folder %s after upgrading: %s", db_path.parent, exc)
    except BaseException as exc:
        if replaced:
            raise
        if locked:
            with suppress(OSError):
                _remove_temp_files(tmp)
            with suppress(OSError, sqlite3.Error):
                if os.path.samestat(source_stat, db_path.stat()):
                    with closing(sqlite3.connect(f"{uri}?mode=rw", uri=True)) as conn:
                        conn.execute("PRAGMA journal_mode=WAL")
        if not isinstance(exc, Exception) or isinstance(exc, (DatabaseInUse, SchemaMismatch, _InsufficientSpace)):
            raise
        code = _sqlite_primary_code(exc) if isinstance(exc, sqlite3.Error) else None
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and not locked:
            raise _database_in_use(db_path) from exc
        if code == sqlite3.SQLITE_READONLY or isinstance(exc, PermissionError) or (
            isinstance(exc, OSError) and exc.errno == errno.EROFS
        ):
            message = _read_only_message(db_path, from_version, to_version, exc)
        else:
            message = (
                f"could not upgrade {db_path} from v{from_version} to v{to_version}: {exc}. "
                "The database was not changed."
            )
        if backup is not None and os.path.lexists(backup):
            message += f" The backup was kept at {backup}."
        if locked:
            with suppress(OSError):
                free = shutil.disk_usage(db_path.parent).free
                if free < needed:
                    message += f" (only {free // (1024 * 1024)} MB free next to it)"
        raise UpgradeFailed(message) from exc

    return UpgradeResult(from_version, to_version, backup, rows)
