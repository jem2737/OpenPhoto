"""File metadata for the database: size, mtime, sha256, pixel size and capture time
for the photos table, and Google Takeout sidecars for the google_metadata table.

Only reads image headers/EXIF and JSON files; no ML here, and nothing is written to the
database (callers store the records this module builds)."""
from __future__ import annotations

import glob
import hashlib
import json
import logging
import re
from string import whitespace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from PIL import Image

from openphoto.database.repository import PhotoRecord, TakeoutMetadata

log = logging.getLogger(__name__)

_EXIF_IFD = 0x8769
_EXIF_DATETIME_ORIGINAL = 0x9003
_EXIF_DATETIME_DIGITIZED = 0x9004
_EXIF_DATETIME = 0x0132
_EXIF_ORIENTATION = 0x0112
_EXIF_OFFSET_TIME = 0x9010
_EXIF_OFFSET_ORIGINAL = 0x9011
_EXIF_OFFSET_DIGITIZED = 0x9012
_OFFSET = re.compile(r"[+-]([0-9]{2}):([0-9]{2})")
_XMP_CREATE_DATE = re.compile(
    r'''\bxmp:CreateDate\s*=\s*(["'])(.*?)\1|<xmp:CreateDate(?:\s+[^<>]*)?>([^<]*)</xmp:CreateDate\s*>''',
)
_XMP_DATE = re.compile(r"(\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?)?)(?:\.\d+)?(Z|[+-]\d\d:\d\d)?")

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


def _parse_exif_date(raw, offset=None) -> Optional[str]:
    if not raw:
        return None
    try:
        date = datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S").isoformat()
    except ValueError:
        return None
    if isinstance(offset, str):
        offset = offset.strip(whitespace + "\x00")
        match = _OFFSET.fullmatch(offset)
        if match and int(match[1]) <= 14 and int(match[2]) <= 59:
            return date + offset
    return date


def _xmp_date(raw) -> Optional[str]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    for match in _XMP_CREATE_DATE.finditer(raw):
        value = match.group(2) if match.group(1) else match.group(3)
        date = _XMP_DATE.fullmatch(value.strip())
        if date:
            base, offset = date.groups()
            try:
                parsed = datetime.fromisoformat(base).isoformat(timespec="seconds")
            except ValueError:
                continue
            return parsed + ("+00:00" if offset == "Z" else offset or "")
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
            try:
                exif_ifd = exif.get_ifd(_EXIF_IFD)
            except Exception:
                exif_ifd = {}
            taken_at = (
                _parse_exif_date(exif_ifd.get(_EXIF_DATETIME_ORIGINAL), exif_ifd.get(_EXIF_OFFSET_ORIGINAL))
                or _parse_exif_date(exif_ifd.get(_EXIF_DATETIME_DIGITIZED), exif_ifd.get(_EXIF_OFFSET_DIGITIZED))
                or _parse_exif_date(exif.get(_EXIF_DATETIME), exif_ifd.get(_EXIF_OFFSET_TIME))
                or _xmp_date(img.info.get("xmp") or img.info.get("XML:com.adobe.xmp"))
            )
            return w, h, taken_at
    except Exception:
        log.warning("could not read image header")
        return None, None, None


def photo_record(path: Path, st=None) -> PhotoRecord:
    st = st or path.stat()
    w, h, taken_at = image_info(path)
    return PhotoRecord(
        path=str(path), sha256=file_sha256(path), size=st.st_size, mtime=st.st_mtime,
        width=w, height=h, taken_at=taken_at,
    )


# ---------------------------------------------------------------- Google Takeout sidecars
#
# Takeout writes one JSON file next to each photo. The name patterns handled here:
#   IMG_1.HEIC          -> IMG_1.HEIC.supplemental-metadata.json      (exact)
#   IMG_1(2).HEIC       -> IMG_1.HEIC.supplemental-metadata(2).json   ("(n)" duplicate: the number
#                                                                     moves to the end)
#   a very long name    -> a shortened name ending in .json           (truncated; also matches the
#                                                                     older "IMG_1.HEIC.json" form)
#   IMG_1-edited.HEIC   -> IMG_1.HEIC.supplemental-metadata.json      (Google Photos edit: shares
#                                                                     the original's sidecar)
# The album/print-order "metadata.json" in each folder is not a photo sidecar and is never returned.

_SIDECAR = ".supplemental-metadata"
_ALBUM_JSON = "metadata.json"
_DUPLICATE = re.compile(r"^(.*)\((\d+)\)$")   # "IMG_1(2)" -> ("IMG_1", "2")
_EDITED = "-edited"
# A truncated sidecar name that is shorter than the photo's own name must still be at least this
# long, so a short unrelated .json can't claim a photo. Takeout cuts names at about 46 characters.
_MIN_TRUNCATED = 30


def _epoch_to_iso(value) -> Optional[str]:
    """Takeout epoch seconds (a string such as "1690000000", or a number) -> ISO-8601 UTC.
    None, "", non-numeric or out-of-range values give None."""
    if value is None or value == "":
        return None
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _split_duplicate(path: Path) -> tuple[str, Optional[str]]:
    """("IMG_1.HEIC", "2") for IMG_1(2).HEIC; (name, None) for a name without "(n)"."""
    m = _DUPLICATE.match(path.stem)
    if m:
        return f"{m.group(1)}{path.suffix}", m.group(2)
    return path.name, None


def _truncated_sidecar(path: Path, base_name: str, n: Optional[str]) -> Optional[Path]:
    """The one .json in the photo's folder whose name is a cut-short version of the full sidecar
    name (`<base_name>.supplemental-metadata`, plus "(n)" for a duplicate). None when there is
    no such file, or more than one."""
    full = base_name + _SIDECAR
    prefix = glob.escape(base_name[:_MIN_TRUNCATED])
    matches = []
    for cand in path.parent.glob(f"{prefix}*.json"):
        if cand.name == _ALBUM_JSON or not cand.is_file():
            continue
        stem = cand.name[: -len(".json")]
        m = _DUPLICATE.match(stem)
        if n is not None:  # a duplicate's sidecar must end in the same "(n)"
            if not m or m.group(2) != n:
                continue
            stem = m.group(1)
        elif m and not full.startswith(stem):
            continue  # another photo's "(n)" sidecar
        if len(stem) < len(full) and full.startswith(stem) and (
                len(stem) >= len(base_name) or len(stem) >= _MIN_TRUNCATED):
            matches.append(cand)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        log.debug("ambiguous truncated sidecar for %s: %s", path, [m.name for m in matches])
    return None


def find_takeout_sidecar_match(path: Path) -> tuple[Optional[Path], Optional[str]]:
    """(sidecar, how) for a photo; how is "exact", "duplicate", "truncated" or "edited".
    (None, None) when there is no sidecar. See find_takeout_sidecar."""
    path = Path(path)
    folder = path.parent

    # 1. The exact name. Tried first: IMG_1.HEIC and IMG_1(1).HEIC can share a folder, and each
    #    must get its own sidecar.
    exact = folder / f"{path.name}{_SIDECAR}.json"
    if exact.is_file():
        return exact, "exact"

    # 2. The "(n)" duplicate: IMG_1(2).HEIC -> IMG_1.HEIC.supplemental-metadata(2).json
    base_name, n = _split_duplicate(path)
    if n is not None:
        dup = folder / f"{base_name}{_SIDECAR}({n}).json"
        if dup.is_file():
            return dup, "duplicate"

    # 3. Truncated names: a prefix glob in the same folder, accepted only if exactly one fits.
    cut = _truncated_sidecar(path, base_name, n)
    if cut is not None:
        return cut, "truncated"

    # 4. An edited copy shares the original's sidecar: IMG_1-edited.HEIC -> IMG_1.HEIC's.
    stem = Path(base_name).stem
    if stem.endswith(_EDITED):
        original = folder / (stem[: -len(_EDITED)] + Path(base_name).suffix)
        sidecar, _ = find_takeout_sidecar_match(original)
        if sidecar is not None:
            return sidecar, "edited"

    return None, None


def find_takeout_sidecar(path: Path) -> Optional[Path]:
    """The Google Takeout JSON sidecar for a photo, or None. Handles the exact name, Takeout's
    "(n)" duplicate numbering, truncated long names and "-edited" copies. Never returns an
    album's metadata.json."""
    return find_takeout_sidecar_match(path)[0]


def _float(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _geo(block) -> Optional[tuple[float, float, Optional[float]]]:
    """(latitude, longitude, altitude) from a geoData/geoDataExif block. None if the block is
    missing or malformed, or if latitude and longitude are both 0 (Takeout's "unknown")."""
    if not isinstance(block, dict):
        return None
    lat, lon = _float(block.get("latitude")), _float(block.get("longitude"))
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    return lat, lon, _float(block.get("altitude"))


def _timestamp(block) -> Optional[str]:
    return _epoch_to_iso(block.get("timestamp")) if isinstance(block, dict) else None


def _text(value) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() else None


def parse_takeout_sidecar(sidecar: Path) -> Optional[TakeoutMetadata]:
    """Read a Takeout sidecar into TakeoutMetadata: epoch strings become ISO-8601 UTC, an all-zero
    geoData becomes None (falling back to geoDataExif), and empty strings become None.
    Returns None for unreadable JSON and for files that are not photo sidecars, such as an
    album's metadata.json (no photoTakenTime)."""
    try:
        with open(sidecar, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:  # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
        log.warning("could not read Takeout sidecar %s: %s", sidecar, e)
        return None
    if not isinstance(data, dict) or "photoTakenTime" not in data:
        return None

    lat, lon, alt = _geo(data.get("geoData")) or _geo(data.get("geoDataExif")) or (None, None, None)
    origin = data.get("googlePhotosOrigin")
    upload = origin.get("mobileUpload") if isinstance(origin, dict) else None
    device = upload.get("deviceType") if isinstance(upload, dict) else None
    return TakeoutMetadata(
        sidecar_path=str(sidecar),
        title=_text(data.get("title")),
        description=_text(data.get("description")),
        taken_at=_timestamp(data.get("photoTakenTime")),
        created_at=_timestamp(data.get("creationTime")),
        latitude=lat,
        longitude=lon,
        altitude=alt,
        device_type=_text(device),
    )
