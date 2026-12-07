"""JSON-ready results from the OpenPhoto API."""

from dataclasses import asdict, dataclass, field, replace
from typing import Literal, Optional

from openphoto.database.photo_db import Hit

__all__ = ["Hit", "IndexStatus", "IndexSummary", "Progress", "Stats"]

FAILED_PATH_LIMIT = 200


@dataclass
class IndexSummary:
    folder: str
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    with_metadata: int = 0
    duplicates: int = 0
    embedded: int = 0
    failed_embed: int = 0
    failed_paths: list[str] = field(default_factory=list)
    seconds: float = 0.0
    failed_embed_paths: list[str] = field(default_factory=list)
    failed_embed_total: int = 0
    removed: int = 0
    prune_skipped: bool = False
    in_trash: int = 0


def index_summary_payload(summary: IndexSummary) -> dict:
    payload = asdict(replace(summary, failed_paths=summary.failed_paths[:FAILED_PATH_LIMIT]))
    payload["failed_total"] = summary.failed
    return payload


@dataclass
class Progress:
    done: int
    total: int
    failed: int


@dataclass
class IndexStatus:
    state: Literal["idle", "running", "done", "failed", "cancelled"] = "idle"
    progress: Optional[Progress] = None
    summary: Optional[IndexSummary] = None
    error: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    phase: Optional[Literal["scanning", "embedding"]] = None


@dataclass
class Stats:
    db: str
    model: str
    embedding_dim: int
    photos: int
    embedded: int
    pending: int
    duplicates: int
    with_metadata: int
    labels: int
    labels_with_embeddings: int
    favorites: int = field(default=0, kw_only=True)
    albums: int = field(default=0, kw_only=True)
    trash: int = field(default=0, kw_only=True)
    library_bytes: int = field(default=0, kw_only=True)
    library_photos: int = field(default=0, kw_only=True)
    library_embedded: int = field(default=0, kw_only=True)


@dataclass
class LibraryStats(Stats):
    taken_min: Optional[str]
    taken_max: Optional[str]
    last_index: Optional[dict]
