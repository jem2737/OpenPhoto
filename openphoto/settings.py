"""Load and save OpenPhoto settings and the access key outside the repository."""
import ipaddress
import json
import logging
import os
import stat
import tempfile
import threading
import tomllib
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Optional

from openphoto.database.config import ConfigError
from openphoto.errors import SettingLocked, SettingsUnreadable, SettingsWriteFailed
from openphoto.security import key_problem

log = logging.getLogger(__name__)


def current_trash_days(environ=None) -> int:
    environ = os.environ if environ is None else environ
    value = environ.get("OPENPHOTO_TRASH_DAYS")
    if value in ("7", "14", "30", "60"):
        return int(value)
    if value is not None:
        log.warning("OPENPHOTO_TRASH_DAYS must be 7, 14, 30 or 60; using 30")
    return 30


def config_dir(environ: Optional[Mapping[str, str]] = None) -> Path:
    environ = os.environ if environ is None else environ
    xdg = Path(environ.get("XDG_CONFIG_HOME", ""))
    return (xdg if xdg.is_absolute() else Path.home() / ".config") / "openphoto"


@dataclass
class Settings:
    db: Optional[Path] = None
    storage: Optional[Path] = None
    host: Optional[str] = None
    port: Optional[int] = None
    allow_clients: Optional[list[str]] = None
    cors_origins: Optional[list[str]] = None
    web_ui: Optional[bool] = None
    warm_up: Optional[bool] = None
    trash_days: Optional[int] = None
    show_power: Optional[bool] = None
    upload_max_mb: Optional[int] = None


_SETTING_NAMES = {field.name for field in fields(Settings)}


def _reject_control_characters(path: Path, name: str, value: str) -> None:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigError(f"{path}: {name} contains a control character")


def _validate(path: Path, name: str, value):
    if name not in _SETTING_NAMES:
        raise ConfigError(f"{path}: unknown setting {name!r}")
    if isinstance(value, str):
        _reject_control_characters(path, name, value)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                _reject_control_characters(path, name, item)
                if name in ("cors_origins", "allow_clients") and "," in item:
                    raise ConfigError(f"{path}: {name} items must not contain commas")

    if name in ("db", "storage"):
        if isinstance(value, str):
            try:
                expanded = Path(value).expanduser()
            except RuntimeError as e:
                raise ConfigError(f"{path}: {name} must be an absolute path") from e
            if expanded.is_absolute():
                return expanded
        problem = "an absolute path"
    elif name == "host":
        if isinstance(value, str) and value:
            return value
        problem = "a non-empty string"
    elif name == "port":
        if type(value) is int and 1 <= value <= 65535:
            return value
        problem = "a whole number from 1 to 65535"
    elif name == "allow_clients":
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            try:
                for item in value:
                    ipaddress.ip_network(item, strict=False)
            except ValueError:
                pass
            else:
                return value
        problem = "a list of IP networks"
    elif name == "cors_origins":
        if isinstance(value, list) and all(
            isinstance(item, str) and item.startswith(("http://", "https://")) for item in value
        ):
            return value
        problem = "a list of strings starting with http:// or https://"
    elif name in ("web_ui", "warm_up", "show_power"):
        if isinstance(value, bool):
            return value
        problem = "true or false"
    elif name == "trash_days":
        if type(value) is int and value in (7, 14, 30, 60):
            return value
        problem = "one of 7, 14, 30 or 60"
    elif name == "upload_max_mb":
        if type(value) is int and value >= 1:
            return value
        problem = "a whole number of at least 1"
    else:
        raise AssertionError(f"no validation for {name}")
    raise ConfigError(f"{path}: {name} must be {problem}")


def load_settings(path: Optional[Path] = None) -> Settings:
    path = config_dir() / "config.toml" if path is None else path
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        return Settings()
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror}") from e
    except (tomllib.TOMLDecodeError, UnicodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    return Settings(**{name: _validate(path, name, value) for name, value in data.items()})


def _write_private_file(path: Path, content: str) -> Path:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder_stat = path.parent.stat()
        if folder_stat.st_uid == os.geteuid() and stat.S_IMODE(folder_stat.st_mode) != 0o700:
            path.parent.chmod(0o700)
        fd, temp_path = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)
            folder_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(folder_fd)
            finally:
                os.close(folder_fd)
        finally:
            Path(temp_path).unlink(missing_ok=True)
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror}") from e
    except UnicodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return path


def _toml_string(value: str) -> str:
    # TOML rejects JSON's surrogate pairs.
    return json.dumps(value, ensure_ascii=False)


def _toml_value(value: Path | str | list[str] | bool | int) -> str:
    if isinstance(value, (str, Path)):
        return _toml_string(str(value))
    if isinstance(value, list):
        return "[" + ", ".join(_toml_string(item) for item in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def save_settings(settings: Settings, path: Optional[Path] = None) -> Path:
    path = config_dir() / "config.toml" if path is None else path
    lines = ["# Written by OpenPhoto. OPENPHOTO_* environment variables override these settings."]
    for field in fields(settings):
        value = getattr(settings, field.name)
        if value is None:
            continue
        if field.name in ("db", "storage") and isinstance(value, Path):
            value = str(value)
        _validate(path, field.name, value)
        lines.append(f"{field.name} = {_toml_value(value)}")
    return _write_private_file(path, "\n".join(lines) + "\n")


def read_key(path: Optional[Path] = None) -> Optional[str]:
    path = config_dir() / "key" if path is None else path
    try:
        with path.open("rb") as file:
            if os.fstat(file.fileno()).st_mode & 0o077:
                raise ConfigError(f"{path} can be read by other users; run chmod 600 {path}")
            key = file.readline().decode("utf-8").rstrip("\r\n")
            _reject_control_characters(path, "key", key)
            return key.strip() or None
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror}") from e
    except UnicodeError as e:
        raise ConfigError(f"{path}: {e}") from e


def write_key(key: str, path: Optional[Path] = None) -> Path:
    path = config_dir() / "key" if path is None else path
    _reject_control_characters(path, "key", key)
    if (problem := key_problem(key)) is not None:
        raise ConfigError(f"access key {problem}")
    return _write_private_file(path, key + "\n")


def settings_env(settings: Settings) -> dict[str, str]:
    env = {}
    for field in fields(settings):
        name = field.name
        value = getattr(settings, name)
        if value is None:
            continue
        if name == "warm_up":
            text = "1" if value else "0"
        elif isinstance(value, bool):
            text = "on" if value else "off"
        elif isinstance(value, list):
            text = ",".join(value)
        else:
            text = str(value)
        env[f"OPENPHOTO_{name.upper()}"] = text
        if name == "storage":
            env["OPENPHOTO_ROOTS"] = text
    return env


# Internal: the OPENPHOTO_* variables that apply_settings filled from the settings files,
# comma-separated and sorted. Only these can be changed from the web UI or the API.
FROM_FILE = "OPENPHOTO_FROM_FILE"
_marker_lock = threading.Lock()


def filled_from_file(environ: Optional[Mapping[str, str]] = None) -> set[str]:
    """Return the names of the variables that came from config.toml or the key file."""
    environ = os.environ if environ is None else environ
    return {name for name in environ.get(FROM_FILE, "").split(",") if name}


def mark_filled_from_file(name: str, environ: Optional[MutableMapping[str, str]] = None) -> None:
    """Record that the settings files now manage `name`, after writing its value there."""
    environ = os.environ if environ is None else environ
    with _marker_lock:
        environ[FROM_FILE] = ",".join(sorted(filled_from_file(environ) | {name}))


def apply_settings(environ: Optional[MutableMapping[str, str]] = None) -> None:
    environ = os.environ if environ is None else environ
    folder = config_dir(environ)
    values = settings_env(load_settings(folder / "config.toml"))
    if "OPENPHOTO_API_KEY" not in environ:
        key = read_key(folder / "key")
        if key is not None:
            values["OPENPHOTO_API_KEY"] = key
    filled = []
    for name, value in values.items():
        if name not in environ:
            environ[name] = value
            filled.append(name)
    # Always overwrite: a marker set outside the process must not unlock anything.
    environ[FROM_FILE] = ",".join(sorted(filled))


UI_SETTINGS = ("warm_up", "trash_days", "show_power")
_UI_DEFAULTS = {"warm_up": False, "trash_days": 30, "show_power": True}
_ON = ("on", "1", "true")
_OFF = ("off", "0", "false")
_update_lock = threading.Lock()


def _variable(name: str) -> str:
    return f"OPENPHOTO_{name.upper()}"


def _parse_ui_setting(name: str, text: Optional[str]):
    if text is None:
        return _UI_DEFAULTS[name]
    if name == "warm_up":
        return text == "1"
    if name == "trash_days":
        return current_trash_days({"OPENPHOTO_TRASH_DAYS": text})
    word = text.strip().lower()
    if word in _ON:
        return True
    if word in _OFF:
        return False
    return _UI_DEFAULTS[name]


def _locked_settings(environ: Mapping[str, str]) -> list[str]:
    """UI settings whose variable is set outside the settings files, whatever its value."""
    managed = filled_from_file(environ)
    return [name for name in UI_SETTINGS if _variable(name) in environ and _variable(name) not in managed]


def settings_write_failed(exc: BaseException) -> SettingsWriteFailed:
    """Log why a settings or key file operation failed, without its path, and return the API error."""
    log.warning("Could not save the settings file (%s)", type(exc.__cause__ or exc).__name__)
    return SettingsWriteFailed()


def _load_ui_settings(path: Optional[Path]) -> Settings:
    try:
        return load_settings(path)
    except (OSError, ConfigError) as exc:
        log.warning("%s", type(exc.__cause__ or exc).__name__)
        raise SettingsUnreadable() from None


def _effective_ui_settings(environ: Mapping[str, str], settings: Settings) -> dict:
    from_file = settings_env(settings)
    result: dict = {}
    for name in UI_SETTINGS:
        variable = _variable(name)
        text = environ.get(variable)
        result[name] = _parse_ui_setting(name, text if text is not None else from_file.get(variable))
    result["locked"] = _locked_settings(environ)
    return result


def effective_settings(environ: Optional[Mapping[str, str]] = None, path: Optional[Path] = None) -> dict:
    """Return the web UI settings in effect, and which of them the environment overrides."""
    environ = os.environ if environ is None else environ
    return _effective_ui_settings(environ, _load_ui_settings(path))


def update_settings(
    changes: dict, environ: Optional[MutableMapping[str, str]] = None, path: Optional[Path] = None,
) -> dict:
    """Write web UI settings to the settings file and apply them to the running process."""
    environ = os.environ if environ is None else environ
    path = config_dir() / "config.toml" if path is None else path
    for name, value in changes.items():
        if name not in UI_SETTINGS:
            raise ConfigError(f"{name} cannot be changed here")
        _validate(path, name, value)
    with _update_lock:
        settings = _load_ui_settings(path)
        locked = _locked_settings(environ)
        for name in changes:
            if name in locked:
                raise SettingLocked(f"{_variable(name)} is set in the environment; change it there")
        if changes:
            settings = replace(settings, **changes)
            try:
                save_settings(settings, path)
            except (OSError, ConfigError) as exc:
                raise settings_write_failed(exc) from exc
            values = settings_env(settings)
            for name in changes:
                environ[_variable(name)] = values[_variable(name)]
                mark_filled_from_file(_variable(name), environ)
        return _effective_ui_settings(environ, settings)

