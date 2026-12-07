"""Manage the OpenPhoto systemd user unit for the current account."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from openphoto.database.config import ConfigError

_UNIT = "openphoto.service"
_MARKER = "# Managed by OpenPhoto\n"
_SERVICE_ENV = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "HF_HOME", "HF_HUB_CACHE",
                "HF_HUB_OFFLINE", "OPENPHOTO_THUMB_CACHE")


def _unit_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    return config_home / "systemd" / "user" / _UNIT


def _quote(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigError("Service paths and settings must not contain control characters.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _unit_text() -> str:
    lines = [
        _MARKER.rstrip(),
        "[Unit]",
        "Description=OpenPhoto photo library",
        "After=network.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart=:{_quote(os.path.abspath(sys.executable))} -I -m openphoto serve",
        "Restart=on-failure",
        "RestartSec=3",
    ]
    for name in _SERVICE_ENV:
        value = os.environ.get(name)
        if value:
            lines.append(f"Environment={_quote(f'{name}={value}')}")
    lines.extend(("", "[Install]", "WantedBy=default.target", ""))
    return "\n".join(lines)


def _systemctl(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", "--user", *args], check=True, text=True, capture_output=capture)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ConfigError(f"systemctl --user {args[0]} failed. Check the systemd user session.") from exc


def _write_unit(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ConfigError(f"Refusing to overwrite a service unit symlink at {path}.")
    try:
        current = path.read_text()
    except FileNotFoundError:
        current = None
    if current == text:
        return
    if current is not None and not current.startswith(_MARKER):
        raise ConfigError(f"An unmanaged service unit already exists at {path}.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def install_service() -> None:
    """Install, enable and (re)start the managed user service."""
    path = _unit_path()
    _write_unit(path, _unit_text())
    _systemctl("enable", str(path))
    _systemctl("restart", _UNIT)


def stop_if_running() -> bool:
    """Stop an active or starting managed service and indicate if it was running."""
    status = _systemctl(
        "show", "--property=LoadState", "--property=ActiveState", "--property=FragmentPath", _UNIT, capture=True,
    )
    properties = dict(line.split("=", 1) for line in status.stdout.splitlines() if "=" in line)
    state = properties.get("ActiveState")
    if properties.get("LoadState") == "not-found" or state in {"inactive", "failed"}:
        return False
    if state not in {"active", "activating", "reloading", "deactivating", "maintenance", "refreshing"}:
        raise ConfigError("Could not determine whether the OpenPhoto service is running.")
    fragment = properties.get("FragmentPath")
    if not fragment or not Path(fragment).read_text().startswith(_MARKER):
        raise ConfigError("An unmanaged OpenPhoto service is running. Stop it before running setup.")
    _systemctl("stop", _UNIT)
    return state in {"active", "activating", "reloading", "refreshing"}


def stop_installed_service() -> None:
    """Ensure the OpenPhoto user service is stopped before a package/database update."""
    stop_if_running()


def service_command(command: str) -> int:
    if command == "logs":
        try:
            return subprocess.run(["journalctl", "--user", "-u", _UNIT, "-f"], check=False).returncode
        except KeyboardInterrupt:
            return 0
    if command not in {"start", "stop", "restart"}:
        raise ValueError(f"Unknown service command: {command}")
    _systemctl(command, _UNIT)
    return 0
