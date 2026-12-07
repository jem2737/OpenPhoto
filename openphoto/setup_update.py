"""Update an existing installation and report the running service status."""
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from openphoto.database.config import ConfigError, default_db_path
from openphoto.security import api_key, client_networks
from openphoto.settings import config_dir, load_settings, read_key
from openphoto.setup_client import request, wait_ready


def run_update() -> int:
    from openphoto.setup_wizard import setup_lock
    from openphoto.system_service import install_service, stop_installed_service

    directory = config_dir()
    with setup_lock(directory):
        if not (directory / "config.toml").is_file():
            raise ConfigError("Run openphoto setup before updating an installation.")
        settings = load_settings()
        db = settings.db or default_db_path()
        if not db.is_file():
            raise ConfigError(f"No existing database at {db}. Restore the database before updating.")
        checkout = Path(sys.prefix).parent
        if not (checkout / "pyproject.toml").is_file():
            raise ConfigError("Run setup --update with .venv/bin/openphoto from the OpenPhoto checkout.")

        stop_installed_service()
        print("Reinstalling OpenPhoto from the local checkout…", flush=True)
        _run_update_step([sys.executable, "-m", "pip", "install", "."], "Package installation", cwd=checkout)
        print("Checking and upgrading the database…", flush=True)
        # Start a new interpreter so the migration uses the newly installed package.
        env = {name: value for name, value in os.environ.items() if not name.startswith("OPENPHOTO_")}
        _run_update_step(
            [sys.executable, "-I", "-m", "openphoto", "--db", str(db), "stats"],
            "Database upgrade", env=env, stdout=subprocess.DEVNULL, cwd=Path(sys.prefix),
        )
        install_service()
        wait_ready(settings, read_key())
        print("OpenPhoto is updated and running.")
    return 0


def _run_update_step(argv, label, **options):
    try:
        subprocess.run(argv, check=True, **options)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ConfigError(f"{label} failed. The OpenPhoto service remains stopped.") from exc


def show_status() -> int:
    from openphoto.setup_wizard import setup_addresses

    settings = load_settings()
    try:
        settings = replace(
            settings,
            host=os.environ.get("OPENPHOTO_HOST", "").strip() or "127.0.0.1",
            port=int(os.environ.get("OPENPHOTO_PORT", "").strip() or "8000"),
            allow_clients=[str(network) for network in client_networks(os.environ.get("OPENPHOTO_ALLOW_CLIENTS", ""))],
        )
        if not 1 <= settings.port <= 65535:
            raise ValueError
    except ValueError as exc:
        raise ConfigError("The configured service port or client networks are invalid.") from exc
    try:
        index = request(settings, api_key(), "/index/status")
        health = request(settings, api_key(), "/health")
    except (OSError, ConfigError) as exc:
        print(f"OpenPhoto is unavailable. {exc}")
        return 1

    print("OpenPhoto is running.")
    for address in setup_addresses(settings):
        print(address)
    print(f"Search model: {health['model']}")
    status = index["state"]
    if status == "running":
        status = index.get("phase") or status
        if progress := index.get("progress"):
            status += f" ({progress['done']}/{progress['total']} embedded)"
    print(f"Index: {status}")
    return 0
