"""Interactive first-time setup and reconfiguration for OpenPhoto."""

from __future__ import annotations

import fcntl
import grp
import os
import platform
import pwd
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import time
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from itertools import count
from pathlib import Path
from urllib.parse import urlsplit

from openphoto import OpenPhoto
from openphoto.database.config import Config, ConfigError, default_db_path
from openphoto.database.db import SCHEMA_VERSION
from openphoto.database.photo_db import check_folder
from openphoto.model import ModelHost
from openphoto.netinfo import Interface, list_interfaces, server_addresses
from openphoto.security import client_networks, key_problem
from openphoto.settings import Settings, config_dir, load_settings, read_key, save_settings, write_key

_HOME_NETWORKS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "fe80::/10")
_TAILSCALE_NETWORKS = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
_DEFAULT_STORAGE = Path("/srv/openphoto/photos")


def _ask(label: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    return input(f"{label}{hint}: ").strip() or default


def _yes(label: str, *, default: bool = False) -> bool:
    while True:
        reply = _ask(f"{label} (yes/no)", "yes" if default else "no").lower()
        if reply in ("yes", "y", "no", "n"):
            return reply in ("yes", "y")
        print("Enter yes or no.")


def _absolute_directory(value: str) -> Path:
    try:
        folder = Path(value).expanduser()
        if folder.is_absolute():
            return folder.resolve()
    except (OSError, RuntimeError, ValueError):
        pass
    raise ConfigError("enter an absolute photo storage path")


def _sudo(*args: str) -> None:
    command = ["sudo", *args]
    print(shlex.join(command), flush=True)
    try:
        subprocess.run(["sudo", "-k"], check=True)
        subprocess.run(command, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise ConfigError(f"ask an administrator to run: {shlex.join(command)}") from None


def _ensure_storage(path: Path, username: str, group: str) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        # Create the requested folder as this user; avoid chown on an existing folder.
        if path.is_dir():
            raise ConfigError(f"photo storage is not writable: {path}") from None
        _sudo("install", "-d", "-o", username, "-g", group, "--", str(path))
    if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise ConfigError(f"photo storage must be a readable, writable directory: {path}")


@contextmanager
def setup_lock(folder: Path):
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(folder / "setup.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigError("another setup is already running") from None
        yield


def _sync_directory(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _archive_existing(path: Path) -> Path | None:
    """Preserve all committed WAL contents and publish a backup without overwriting one."""
    if not os.path.lexists(path):
        if any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")):
            raise ConfigError("Database sidecar files exist without the database. Move them to a backup and retry.")
        return None
    if path.is_symlink() or not path.is_file():
        raise ConfigError(f"the default database path must be a regular file: {path}")
    source = path.stat()
    tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = path.with_name(f"{path.name}.pre-setup-{tag}")
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=1, isolation_level=None)) as db:
            if db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise sqlite3.OperationalError("could not checkpoint the database")
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
            if not os.path.samestat(source, path.lstat()):
                raise ConfigError("The default database changed during setup. Retry setup.")
            for index in count(1):
                target = base if index == 1 else base.with_name(f"{base.name}-{index}")
                try:
                    os.link(path, target, follow_symlinks=False)
                except FileExistsError:
                    continue
                break
            _sync_directory(path.parent)
            path.unlink()  # The dated hard link keeps the database and its contents.
            _sync_directory(path.parent)
            return target
    except sqlite3.Error as exc:
        raise ConfigError(f"Could not archive the existing database ({exc}). Close any process using it and retry.") from exc


def _require_current_schema(path: Path) -> None:
    if not path.exists():
        return
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        try:
            version = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlite3.Error as exc:
            raise ConfigError("Could not read the existing database schema. Run openphoto setup --update.") from exc
    if version != (SCHEMA_VERSION,):
        raise ConfigError("The database uses a different schema. Run openphoto setup --update.")


def _guard_storage_change(path: Path, previous: Path | None, proposed: Path) -> None:
    if previous == proposed or not path.exists():
        return
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        populated = db.execute("SELECT 1 FROM photos LIMIT 1").fetchone() is not None
    if populated:
        raise ConfigError("cannot change the storage folder of a library that already contains photos")


def setup_addresses(settings: Settings, interfaces: list[Interface] | None = None) -> list[str]:
    interfaces = list_interfaces() if interfaces is None else interfaces
    networks = client_networks(",".join(settings.allow_clients or []))
    return server_addresses(settings.host or "127.0.0.1", settings.port or 8000, interfaces, networks=networks)


def _network_settings(current: Settings, interfaces: list[Interface]) -> tuple[str, int, list[str] | None]:
    print("\nNetwork access")
    print("  1. This machine only")
    print("  2. Home network")
    print("  3. Home network + Tailscale")
    print("  4. Selected interfaces only")
    modes = {"1": [], "2": list(_HOME_NETWORKS), "3": [*_HOME_NETWORKS, *_TAILSCALE_NETWORKS], "4": []}
    old_networks = current.allow_clients or []
    if current.host is not None:
        print(f"  0. Keep current access ({current.host})")
        modes["0"] = current.allow_clients
    default_mode = "0" if current.host is not None else "1"
    while (mode := _ask("Access mode", default_mode)) not in modes:
        print("Choose an access mode from the list.")
    networks = modes[mode]
    if mode in ("2", "3", "4"):
        print("Select extra interfaces by number, separated by commas. Enter none to clear the selection.")
        preset = set()
        for number, interface in enumerate(interfaces, start=1):
            print(f"  {number}. {interface.name} ({interface.kind})  {' '.join(interface.addresses)}")
            non_preset = set(interface.networks) - set(networks)
            if non_preset and non_preset <= set(old_networks):
                preset.add(number)
        if interfaces:
            default = ",".join(str(number) for number in sorted(preset)) or "none"
            while True:
                answer = _ask("Interfaces", default)
                try:
                    selected = set() if answer.lower() == "none" else {int(number) for number in answer.split(",")}
                except ValueError:
                    selected = {-1}
                if all(1 <= number <= len(interfaces) for number in selected):
                    break
                print("Choose interface numbers from the list, or enter none.")
            for number in sorted(selected):
                interface = interfaces[number - 1]
                networks.extend(interface.networks)
                if interface.kind == "tailscale":
                    networks.extend(_TAILSCALE_NETWORKS)
        if mode == "4" and not networks:
            print("No client networks selected. Using this machine only.")
    while True:
        value = _ask("Port", str(current.port or 8000))
        if value.isascii() and value.isdecimal() and len(value) <= 5 and 1 <= int(value) <= 65535:
            if mode == "0":
                return current.host, int(value), networks
            return ("0.0.0.0" if networks else "127.0.0.1"), int(value), list(dict.fromkeys(networks))
        print("Enter a port between 1 and 65535.")


def _cors_origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (
            not any(char.isspace() or ord(char) < 32 for char in value)
            and parsed.scheme in ("http", "https")
            and parsed.hostname
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
        ):
            host = parsed.hostname
            host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
            default_port = 80 if parsed.scheme == "http" else 443
            port = f":{parsed.port}" if parsed.port not in (None, default_port) else ""
            return f"{parsed.scheme}://{host}{port}"
    except ValueError:
        pass
    raise ValueError("enter an HTTP or HTTPS front-end origin, without a path")


def _ui_settings(current: Settings) -> tuple[bool, list[str] | None]:
    web_ui = _yes("Use the built-in web interface", default=current.web_ui is not False)
    if web_ui:
        return True, None if current.web_ui is False else current.cors_origins
    while True:
        value = _ask("Front-end origins separated by commas", ", ".join(current.cors_origins or []))
        try:
            origins = list(dict.fromkeys(_cors_origin(origin.strip()) for origin in value.split(",")))
        except ValueError as exc:
            print(str(exc))
            continue
        return False, origins


def _linger(username: str) -> None:
    try:
        active = subprocess.run(
            ["loginctl", "show-user", username, "--property=Linger", "--value"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        active = None
    if active is not None and active.returncode == 0 and active.stdout.strip() == "yes":
        print("Start at boot is already enabled for this user.")
    elif _yes("Start OpenPhoto at boot"):
        _sudo("loginctl", "enable-linger", username)


def _check_machine(config: Config, model: ModelHost, *, first_setup: bool) -> None:
    if platform.system() != "Linux" or sys.version_info[:2] not in ((3, 11), (3, 12)):
        raise ConfigError("setup requires Linux and Python 3.11 or 3.12")
    from openphoto.image_processor.embed import resolve_device

    device = resolve_device(config.device)
    parent = config.db_path.parent
    while not parent.is_dir():
        parent = parent.parent
    free_gib = shutil.disk_usage(parent).free / 1024**3
    print(f"Python {platform.python_version()} · search device: {device.upper()} · {free_gib:.1f} GiB free")
    if first_setup:
        print(f"Preparing search model {config.model_name} …", flush=True)
        try:
            embedder = model.embedder()
        except Exception:
            raise ConfigError("Could not load the search model. Check your internet connection, cache and device.") from None
        if embedder.dim != config.embedding_dim:
            raise ConfigError("the search model dimension differs from OPENPHOTO_EMBED_DIM")


def _print_import_progress(done: int, total: int) -> None:
    # Emit progress sparingly so the configuration prompts remain usable on slow imports.
    if done == 1 or done == total or done % 100 == 0:
        print(f"Import: checked {done}/{total} photos.", flush=True)


def _copy_initial_photos(app: OpenPhoto, source: Path):
    summary = app.import_folder(source, on_progress=_print_import_progress)
    if summary.copied:
        app.request_embedding()
    return summary


def _key_for_setup() -> tuple[str, bool]:
    key = read_key()
    if key is None:
        return secrets.token_urlsafe(32), True
    if problem := key_problem(key):
        raise ConfigError(f"The saved access key {problem}. Fix the key file and retry.")
    return key, False


def _check_overrides() -> None:
    names = (
        "DB", "STORAGE", "ROOTS", "HOST", "PORT", "API_KEY", "ALLOW_CLIENTS", "ALLOWED_HOSTS",
        "CORS_ORIGINS", "WEB_UI", "MODEL", "EMBED_DIM", "DEVICE",
    )
    overrides = [f"OPENPHOTO_{name}" for name in names if f"OPENPHOTO_{name}" in os.environ]
    if overrides:
        raise ConfigError(f"unset these environment overrides for setup: {', '.join(overrides)}")


def _watch_index(settings: Settings, key: str, status: dict) -> bool:
    from openphoto.setup_client import request, wait_ready

    job = status
    if job.get("state") != "running":
        job = request(settings, key, "/index", method="POST", body={"folder": str(settings.storage)})
    print("Indexing continues in the OpenPhoto service.")
    try:
        while job.get("state") == "running":
            if progress := job.get("progress"):
                print(f"Indexing: {progress['done']}/{progress['total']} photos", end="\r", flush=True)
            time.sleep(1)
            try:
                job = request(settings, key, "/index/status")
            except TimeoutError:
                # Model startup can briefly slow the service. Retry status without resubmitting the job.
                job = wait_ready(settings, key)
    except KeyboardInterrupt:
        print("\nIndexing is still running. Use openphoto status to check progress.")
        return False
    if job.get("state") == "failed":
        raise ConfigError("The service could not finish indexing. See openphoto logs and retry from Check library.")
    print(f"Indexing: {job.get('state', 'unknown')}.")
    return job.get("state") == "done"


def _run_setup(folder: Path) -> int:
    from openphoto.setup_client import wait_ready
    from openphoto.system_service import install_service, service_command, stop_if_running

    config_file = folder / "config.toml"
    recovery_file = folder / "setup-in-progress.toml"
    index_pending = folder / "setup-index-pending"
    configured = config_file.exists()
    recovering = not configured and recovery_file.exists()
    current = load_settings(recovery_file if recovering else config_file)
    db_path = current.db or default_db_path()
    cfg = Config(db_path=db_path)
    account = pwd.getpwuid(os.geteuid())
    group = grp.getgrgid(account.pw_gid).gr_name
    was_running = False
    saved = False
    try:
        with closing(ModelHost(cfg)) as model:
            _check_machine(cfg, model, first_setup=not configured)
            storage = _absolute_directory(_ask("Photo storage folder", str(current.storage or _DEFAULT_STORAGE)))
            if configured or recovering:
                _require_current_schema(db_path)
                if current.storage != storage:
                    was_running = stop_if_running()
                    _guard_storage_change(db_path, current.storage, storage)
            _ensure_storage(storage, account.pw_name, group)
            free_gib = shutil.disk_usage(storage).free / 1024**3
            print(f"Photo storage: {free_gib:.1f} GiB free")
            _linger(account.pw_name)
            source = _ask("Optional starter photo folder, or Enter to start without importing")
            source = check_folder(source) if source else None
            if source is not None and source.is_relative_to(storage):
                raise ConfigError("choose a starter folder outside the photo storage folder")

            if not was_running and (not configured or source is not None):
                was_running = stop_if_running()
            if not configured:
                if not recovering:
                    if backup := _archive_existing(db_path):
                        print(f"Previous database saved to {backup}")
                save_settings(Settings(db=db_path, storage=storage), recovery_file)

            # A running service keeps its database on reconfigure without initial import.
            app = None
            worker = None
            copy = None
            if not configured or source is not None:
                library = replace(cfg, storage_dir=storage, allowed_roots=[storage])
                app = OpenPhoto(library, model=model)
            try:
                if source is not None:
                    marker_fd = os.open(index_pending, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                    os.close(marker_fd)
                    _sync_directory(folder)
                    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openphoto-setup-import")
                    copy = worker.submit(_copy_initial_photos, app, source)

                interfaces = list_interfaces()
                host, port, allow_clients = _network_settings(current, interfaces)
                web_ui, cors_origins = _ui_settings(current)
                key, generated = _key_for_setup()
                settings = replace(current, db=db_path, storage=storage, host=host, port=port,
                                   allow_clients=allow_clients, web_ui=web_ui, cors_origins=cors_origins)
                if copy is not None:
                    summary = copy.result()  # Finish copying originals before handing off the database.
                    print(f"Imported {summary.copied} photos. Skipped or failed: {summary.found - summary.copied}.")
            finally:
                try:
                    if app is not None:
                        # Signals cancellation to both jobs and joins the embedding worker.
                        app.close()
                finally:
                    if worker is not None:
                        # Copying has its own connection, so wait for that worker as well.
                        worker.shutdown(wait=True)

        if generated:
            write_key(key)
        save_settings(settings)
        saved = True
        recovery_file.unlink(missing_ok=True)
        if not configured or generated:
            print(f"Access key: {key}", flush=True)
        install_service()
        status = wait_ready(settings, key)
        print("\nOpenPhoto is running:")
        for address in setup_addresses(settings, interfaces):
            print(f"  {address if web_ui else address + '/api/v1/docs'}")
        print("Commands: openphoto status, start, stop, restart, key, logs.")
        if index_pending.exists() and _watch_index(settings, key, status):
            index_pending.unlink()
        return 0
    except BaseException:
        if was_running and configured and not saved:
            try:
                service_command("start")
            except (OSError, ConfigError) as exc:
                print(f"Could not restart the previous service: {exc}", file=sys.stderr)
        raise


def run_setup() -> int:
    """Guide the user through initial setup and update previously saved answers."""
    try:
        _check_overrides()
        folder = config_dir()
        with setup_lock(folder):
            return _run_setup(folder)
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled.", file=sys.stderr)
        return 1
