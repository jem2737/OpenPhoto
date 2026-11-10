"""File metadata for the photos table: size, mtime, sha256, pixel size, EXIF capture time.

Only reads image headers/EXIF; no ML here."""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image

from database.repository import PhotoRecord

log = logging.getLogger(__name__)

_EXIF_IFD = 0x8769
_EXIF_DATETIME_ORIGINAL = 0x9003
_EXIF_DATETIME = 0x0132
_EXIF_ORIENTATION = 0x0112

_heif_registered = False


def _register_heif() -> None:
    global _heif_registered
    if not _heif_registered:
        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except ImportError:
            log.warning("pillow-heif not installed: HEIC files will have no width/height/date")
        _heif_registered = True


def file_sha256(path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def _parse_exif_date(raw) -> Optional[str]:
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S").isoformat()
    except ValueError:
        return None


def image_info(path) -> tuple[Optional[int], Optional[int], Optional[str]]:
    """(width, height, taken_at) as displayed (EXIF rotation applied). Nones if unreadable."""
    _register_heif()
    try:
        with Image.open(path) as img:  # lazy: reads header + EXIF, not pixel data
            w, h = img.size
            exif = img.getexif()
            if exif.get(_EXIF_ORIENTATION) in (5, 6, 7, 8):  # rotated 90/270
                w, h = h, w
            raw = None
            try:
                raw = exif.get_ifd(_EXIF_IFD).get(_EXIF_DATETIME_ORIGINAL)
            except Exception:
                pass
            return w, h, _parse_exif_date(raw or exif.get(_EXIF_DATETIME))
    except Exception as e:
        log.warning("could not read image header %s: %s", path, e)
        return None, None, None


def photo_record(path: Path, st=None) -> PhotoRecord:
    st = st or path.stat()
    w, h, taken_at = image_info(path)
    return PhotoRecord(
        path=str(path), sha256=file_sha256(path), size=st.st_size, mtime=st.st_mtime,
        width=w, height=h, taken_at=taken_at,
    )
