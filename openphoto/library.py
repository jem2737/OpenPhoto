"""Validation and paging for the photo library."""
import re
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Optional

from openphoto.database import library_repo as repo
from openphoto.database.repository import now_iso
from openphoto.errors import AlbumNotFound, InvalidArgument, NotInTrash, PhotoInTrash, PhotoNotFound
from openphoto.trash import DeleteResult, delete_for_good, parse_trashed_at, retention_cutoff

PAGE_DEFAULT = 100
PAGE_MAX = 500
_CURSOR = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)~(\d+)")
_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")


def encode_cursor(key: str, photo_id: int) -> str:
    return f"{key}~{photo_id}"


def decode_cursor(text: str) -> tuple[str, int]:
    match = _CURSOR.fullmatch(text) if isinstance(text, str) else None
    if match:
        try:
            return match[1], int(match[2])
        except ValueError:
            pass
    raise InvalidArgument("invalid cursor")


def photo_item(row) -> dict:
    return {
        "id": row["id"], "sort_date": row["sort_key"], "date_estimated": bool(row["estimated"]),
        "width": row["width"], "height": row["height"], "favorite": bool(row["favorite"]),
    }


def _check_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= PAGE_MAX:
        raise InvalidArgument(f"limit must be an integer between 1 and {PAGE_MAX}")


def _photo_page(rows, limit: int, cursor_column: str = "sort_key") -> dict:
    photos = [photo_item(row) for row in rows[:limit]]
    next_cursor = encode_cursor(rows[limit - 1][cursor_column], rows[limit - 1]["id"]) if len(rows) > limit else None
    return {"photos": photos, "next_cursor": next_cursor}


def list_photos(db, *, cursor=None, limit=PAGE_DEFAULT, month=None, favorites_only=False) -> dict:
    _check_limit(limit)
    before_key = None
    if month is not None:
        if cursor is not None:
            raise InvalidArgument("use cursor or month, not both")
        match = _MONTH.fullmatch(month) if isinstance(month, str) else None
        if not match:
            raise InvalidArgument("month must be YYYY-MM")
        year, number = map(int, match.groups())
        if number < 12:
            before_key = f"{year:04d}-{number + 1:02d}-01T00:00:00"
        elif year < 9999:
            before_key = f"{year + 1:04d}-01-01T00:00:00"
    after = decode_cursor(cursor) if cursor is not None else None
    rows = repo.list_photos(db.conn, after=after, limit=limit + 1,
                            before_key=before_key, favorites_only=favorites_only)
    return _photo_page(rows, limit)


def timeline(db) -> dict:
    months = [dict(row) for row in repo.month_counts(db.conn)]
    years = {}
    for month in months:
        year = int(month["month"][:4])
        entry = years.setdefault(year, {"year": year, "count": 0, "cover_id": month["cover_id"]})
        entry["count"] += month["count"]
    return {"years": list(years.values()), "months": months, "total": sum(m["count"] for m in months)}


def _photo_sha(conn, photo_id: int) -> str | None:
    if isinstance(photo_id, int) and not isinstance(photo_id, bool) and -(2**63) <= photo_id < 2**63:
        return repo.sha_of(conn, photo_id)
    return None


def _require_photo_sha(conn, photo_id: int) -> str:
    sha = _photo_sha(conn, photo_id)
    if sha is None:
        raise PhotoNotFound(f"photo not in database: {photo_id}")
    return sha


def set_favorite(db, photo_id: int, on: bool) -> dict:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        sha = _require_photo_sha(db.conn, photo_id)
        if on and repo.is_trashed(db.conn, sha):
            raise PhotoInTrash(f"photo {photo_id} is in trash")
        repo.set_favorite(db.conn, sha, on)
    return {"id": photo_id, "favorite": on}


def photo_extras(db, photo_id) -> dict:
    sha = repo.sha_of(db.conn, photo_id)
    return {
        "favorite": repo.is_favorite(db.conn, sha),
        "albums": repo.photo_albums(db.conn, sha),
        "trashed_at": repo.trashed_at(db.conn, sha),
    }


def _album_name(name: str) -> str:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200 or any(ord(c) < 32 for c in name):
        raise InvalidArgument("album name must be 1 to 200 characters without control characters")
    return name.strip()


def _album_description(description: str) -> str:
    if (not isinstance(description, str) or len(description) > 2000
            or any(ord(c) < 32 and c != "\n" for c in description)):
        raise InvalidArgument("album description must be at most 2000 characters with no controls except newlines")
    return description


def _check_album_id(album_id: int) -> None:
    if not isinstance(album_id, int) or isinstance(album_id, bool) or not 1 <= album_id < 2**63:
        raise AlbumNotFound(f"album not in database: {album_id}")


def _require_album(conn, album_id):
    _check_album_id(album_id)
    album = repo.album_record(conn, album_id)
    if album is None:
        raise AlbumNotFound(f"album not in database: {album_id}")
    return album


def create_album(db, name: str, description: str = "") -> dict:
    name, description = _album_name(name), _album_description(description)
    with db.conn:
        album_id = repo.insert_album(db.conn, name, description, now_iso())
        return get_album(db, album_id)


def list_albums(db, sort: str = "recent") -> list[dict]:
    if not isinstance(sort, str) or sort not in repo.ALBUM_ORDERS:
        raise InvalidArgument("invalid album sort")
    return [dict(row) for row in repo.album_rows(db.conn, sort=sort)]


def get_album(db, album_id) -> dict:
    _check_album_id(album_id)
    rows = repo.album_rows(db.conn, album_id=album_id)
    if not rows:
        raise AlbumNotFound(f"album not in database: {album_id}")
    return dict(rows[0])


def update_album(db, album_id, changes: dict) -> dict:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        album = _require_album(db.conn, album_id)
        if changes.keys() - {"name", "description", "cover_id"}:
            raise InvalidArgument("album changes must be name, description or cover_id")
        name = _album_name(changes["name"]) if "name" in changes else album["name"]
        description = _album_description(changes["description"]) if "description" in changes else album["description"]
        cover = album["cover_sha256"]
        if "cover_id" in changes:
            cover = None
            if changes["cover_id"] is not None:
                cover = _photo_sha(db.conn, changes["cover_id"])
                if cover is None or not repo.album_has_sha(db.conn, album_id, cover):
                    raise InvalidArgument("cover photo is not in this album")
        if (name, description, cover) != (album["name"], album["description"], album["cover_sha256"]):
            repo.update_album_record(db.conn, album_id, name, description, cover, now_iso())
        return get_album(db, album_id)


def delete_album(db, album_id) -> None:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        _require_album(db.conn, album_id)
        repo.delete_album(db.conn, album_id)


def album_photos(db, album_id, *, sort="oldest", cursor=None, limit=100) -> dict:
    _check_limit(limit)
    if sort not in ("oldest", "newest", "added"):
        raise InvalidArgument("invalid album photo sort")
    after = decode_cursor(cursor) if cursor is not None else None
    with db.conn:
        db.conn.execute("BEGIN")
        _require_album(db.conn, album_id)
        rows = repo.album_photo_rows(db.conn, album_id, sort=sort, after=after, limit=limit + 1)
    return _photo_page(rows, limit, "page_key")


def add_to_album(db, album_id, ids: list[int]) -> int:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        _require_album(db.conn, album_id)
        shas = set()
        for photo_id in ids:
            sha = _require_photo_sha(db.conn, photo_id)
            if repo.is_trashed(db.conn, sha):
                raise PhotoInTrash(f"photo {photo_id} is in trash")
            shas.add(sha)
        at = now_iso()
        added = repo.add_album_members(db.conn, album_id, shas, at[:19])
        if added:
            repo.touch_album(db.conn, album_id, at)
        return added


def remove_from_album(db, album_id, ids: list[int]) -> int:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        album = _require_album(db.conn, album_id)
        shas = {_require_photo_sha(db.conn, photo_id) for photo_id in ids}
        cover = album["cover_sha256"]
        clear_cover = cover in shas and repo.album_has_sha(db.conn, album_id, cover)
        removed = repo.remove_album_members(db.conn, album_id, shas)
        if removed:
            repo.touch_album(db.conn, album_id, now_iso(), clear_cover=clear_cover)
        return removed


def trash_photos(db, ids: list[int]) -> dict:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        shas = {_require_photo_sha(db.conn, photo_id) for photo_id in ids}
        return {"trashed": repo.add_to_trash(db.conn, shas, now_iso())}


def restore_photos(db, ids) -> dict:
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        shas = {_require_photo_sha(db.conn, photo_id) for photo_id in ids}
        return {"restored": repo.restore_from_trash(db.conn, shas)}


def days_left(trashed_at: str, trash_days: int, now: datetime) -> Optional[int]:
    trashed = parse_trashed_at(trashed_at)
    if trashed is None:
        return None
    return max(0, ceil((trashed - retention_cutoff(now, trash_days)) / timedelta(days=1)))


def list_trash(db, *, trash_days: int, cursor=None, limit=100, now: Optional[datetime] = None) -> dict:
    _check_limit(limit)
    after = decode_cursor(cursor) if cursor is not None else None
    rows = repo.trash_rows(db.conn, after=after, limit=limit + 1)
    now = datetime.now(timezone.utc) if now is None else now
    photos = [{
        "id": row["id"], "trashed_at": row["trashed_at"],
        "days_left": days_left(row["trashed_at"], trash_days, now),
        "sort_date": row["sort_key"], "date_estimated": bool(row["estimated"]),
        "width": row["width"], "height": row["height"],
    } for row in rows[:limit]]
    next_cursor = encode_cursor(photos[-1]["trashed_at"][:19], photos[-1]["id"]) if len(rows) > limit else None
    return {"photos": photos, "next_cursor": next_cursor}


def _delete_response(result: DeleteResult) -> dict:
    return {"deleted": result.photos, "files_deleted": result.files, "refused": result.refused,
            "failed": result.failed, "changed": result.changed, "orphaned": result.orphaned}


def delete_from_trash(db, storage, ids, *, thumb_cache=None) -> dict:
    shas = []
    with db.conn:
        db.conn.execute("BEGIN")
        for photo_id in ids:
            sha = _photo_sha(db.conn, photo_id)
            if sha is None or not repo.is_trashed(db.conn, sha):
                raise NotInTrash(f"photo {photo_id} is not in trash")
            shas.append(sha)
    return _delete_response(delete_for_good(db, storage, shas, reason="deleted", thumb_cache=thumb_cache))


def empty_trash(db, storage, *, thumb_cache=None) -> dict:
    shas = [row[0] for row in db.conn.execute("SELECT sha256 FROM trash ORDER BY trashed_at, sha256")]
    return _delete_response(delete_for_good(db, storage, shas, reason="emptied", thumb_cache=thumb_cache))
