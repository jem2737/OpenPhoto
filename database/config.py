"""Database settings, overridable with OPENPHOTO_* environment variables."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def _env(name, default):
    return os.environ.get(f"OPENPHOTO_{name}", default)


def _opt_float(v) -> Optional[float]:
    return None if v in (None, "", "none") else float(v)


@dataclass
class Config:
    db_path: Path = field(default_factory=lambda: Path(_env("DB", "openphoto.db")).expanduser())
    # Recorded in the DB on creation; a DB refuses to open with a different model/dim,
    # so embeddings from two different models are never mixed in one vector table.
    model_name: str = field(default_factory=lambda: _env("MODEL", "google/siglip2-base-patch16-224"))
    embedding_dim: int = field(default_factory=lambda: int(_env("EMBED_DIM", "768")))
    # Only store photo/label scores at or above this cosine similarity (unset = store all).
    label_threshold: Optional[float] = field(default_factory=lambda: _opt_float(_env("LABEL_THRESHOLD", None)))
