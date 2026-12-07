"""Upload names, activity grouping and cleanup of stale staging files."""
import logging
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import time
from typing import Optional

from .database.repository import now_iso
from .errors import UnsupportedFile
from .image_processor.image_loader import IMAGE_EXTENSIONS
from .storage import INCOMING, inside_storage, safe_name

UPLOAD_GROUP_SECONDS = 600
BATCH_RE = r"^[A-Za-z0-9_-]{1,64}$"
_STATUS_LABELS = {
    "duplicate": "already in library",
    "restored": "restored from trash",
    "failed": "failed",
}
log = logging.getLogger(__name__)


def check_upload_name(name: str) -> str:
    name = safe_name(name)
    if Path(name).suffix.lower() not in IMAGE_EXTENSIONS:
        raise UnsupportedFile("unsupported photo file extension")
    return name


@dataclass
class _UploadGroup:
    batch: Optional[str]
    last_monotonic: float
    last_at: str
    activity_id: int
    counts: dict[str, int]


class UploadGroups:
    def __init__(self):
        self._lock = Lock()
        self._group: Optional[_UploadGroup] = None

    def record(self, db, batch: Optional[str], status: str, now: float) -> None:
        with self._lock:
            group = self._group
            if group is not None and group.batch == batch and now - group.last_monotonic < UPLOAD_GROUP_SECONDS:
                counts = group.counts.copy()
            else:
                group = None
                counts = dict.fromkeys(("added", *_STATUS_LABELS), 0)
            counts[status] += 1
            added = counts["added"]
            noun = "photo" if added == 1 else "photos"
            summary = f"Uploaded {added} {noun}" if added else "No photos uploaded"
            parts = [f"{counts[key]} {label}" for key, label in _STATUS_LABELS.items() if counts[key]]
            if parts:
                summary += f" ({', '.join(parts)})"
            if group is not None and db.update_activity(group.activity_id, summary, counts):
                activity_id = group.activity_id
            else:
                activity_id = db.add_activity("upload", summary, counts)
            self._group = _UploadGroup(batch, now, now_iso(), activity_id, counts)

    def current(self, now: float) -> Optional[dict]:
        with self._lock:
            group = self._group
            if group is None or now - group.last_monotonic >= UPLOAD_GROUP_SECONDS:
                return None
            return dict(group.counts, last_at=group.last_at)


def remove_stale_parts(storage: Path) -> None:
    cutoff = time() - 24 * 3600
    incoming = storage / INCOMING
    if not inside_storage(incoming, storage):
        return
    try:
        for part in incoming.glob("*.part"):
            try:
                if not part.is_symlink() and part.is_file() and part.stat().st_mtime < cutoff:
                    part.unlink(missing_ok=True)
            except OSError:
                log.warning("could not remove a stale upload part")
    except OSError:
        log.warning("could not list stale upload parts")
