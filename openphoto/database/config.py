"""Database settings, overridable with OPENPHOTO_* environment variables."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from openphoto.errors import InvalidArgument


def _env(name, default):
    return os.environ.get(f"OPENPHOTO_{name}", default)


class ConfigError(InvalidArgument):
    """An OPENPHOTO_* setting has an unusable value."""


def _env_int(name, default, minimum=None) -> int:
    raw = _env(name, default)
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"OPENPHOTO_{name} must be a whole number, got {raw!r}") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"OPENPHOTO_{name} must be at least {minimum}, got {value}")
    return value


def _env_choice(name, default, choices) -> str:
    raw = str(_env(name, default)).strip().lower()
    if raw not in choices:
        raise ConfigError(f"OPENPHOTO_{name} must be one of {', '.join(choices)}, got {raw!r}")
    return raw


DECODE_THREADS_CAP = 2


def default_decode_threads() -> int:
    return max(1, min(DECODE_THREADS_CAP, os.cpu_count() or 1))


def _env_decode_threads() -> int:
    raw = str(_env("DECODE_THREADS", "auto")).strip().lower()
    if raw == "auto":
        return default_decode_threads()
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ConfigError(f"OPENPHOTO_DECODE_THREADS must be 'auto' or a whole number of at least 1, got {raw!r}")
    return value


_BOOL_WORDS = {"on": True, "1": True, "true": True, "off": False, "0": False, "false": False}


def _env_bool(name, default) -> bool:
    raw = str(_env(name, default)).strip().lower()
    if raw not in _BOOL_WORDS:
        raise ConfigError(f"OPENPHOTO_{name} must be on, off, 1, 0, true or false, got {raw!r}")
    return _BOOL_WORDS[raw]


def _opt_float(v) -> Optional[float]:
    return None if v in (None, "", "none") else float(v)


def _opt_path(v) -> Optional[Path]:
    return None if v in (None, "") else Path(v).expanduser()


def default_db_path() -> Path:
    """Return the database path under the user's XDG data directory."""
    data_home = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not data_home.is_absolute():
        data_home = Path.home() / ".local" / "share"
    return data_home / "openphoto" / "openphoto.db"


def _env_db_path() -> Path:
    override = _env("DB", None)
    return default_db_path() if override is None else Path(override).expanduser()


def _env_storage_dir() -> Optional[Path]:
    path = _opt_path(_env("STORAGE", None))
    if path is not None and not path.is_absolute():
        raise ConfigError("OPENPHOTO_STORAGE must be an absolute path")
    return path


@dataclass
class Config:
    db_path: Path = field(default_factory=_env_db_path)
    # Recorded in the DB on creation; a DB refuses to open with a different model/dim,
    # so embeddings from two different models are never mixed in one vector table.
    model_name: str = field(default_factory=lambda: _env("MODEL", "google/siglip2-base-patch16-224"))
    embedding_dim: int = field(default_factory=lambda: _env_int("EMBED_DIM", "768", 1))
    # Only store photo/label scores at or above this cosine similarity (unset = store all).
    label_threshold: Optional[float] = field(default_factory=lambda: _opt_float(_env("LABEL_THRESHOLD", None)))
    # Default folder for `index` when --photos is not given. Unset = no default.
    photo_dir: Optional[Path] = field(default_factory=lambda: _opt_path(_env("PHOTOS", None)))
    # How many images go through the model at once.
    batch_size: int = field(default_factory=lambda: _env_int("BATCH_SIZE", "8", 1))
    # Where the model runs and at what precision ("auto" lets the embedder decide).
    device: str = field(default_factory=lambda: _env_choice("DEVICE", "auto", ("auto", "cuda", "cpu")))
    precision: str = field(default_factory=lambda: _env_choice("PRECISION", "auto", ("auto", "fp16", "fp32")))
    # Threads used to decode images ahead of the model.
    decode_threads: int = field(default_factory=_env_decode_threads)
    # Decode JPEGs at reduced size (PIL draft mode): faster, cosine vs full-size decoding >= 0.99.
    fast_jpeg_decode: bool = field(default_factory=lambda: _env_bool("FAST_JPEG_DECODE", "on"))
    # An empty list allows any readable folder.
    allowed_roots: list[str | Path] = field(
        default_factory=lambda: _env("ROOTS", "").split(os.pathsep)
    )
    storage_dir: Optional[Path] = field(default_factory=_env_storage_dir)
    upload_max_mb: int = field(default_factory=lambda: _env_int("UPLOAD_MAX_MB", "200", 1))

    def __post_init__(self) -> None:
        self.allowed_roots = [Path(root) for root in self.allowed_roots if str(root).strip()]
