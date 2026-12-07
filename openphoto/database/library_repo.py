"""SQL for the library views and state keyed by photo hash."""
from __future__ import annotations

import sqlite3
from typing import Optional

SORT_KEY = "COALESCE(substr(p.taken_at, 1, 19), strftime('%Y-%m-%dT%H:%M:%S', p.mtime, 'unixepoch'))"
NOT_TRASHED = "NOT EXISTS (SELECT 1 FROM trash t WHERE t.sha256 = p.sha256)"
VISIBLE = (
    f"p.duplicate_of IS NULL AND {NOT_TRASHED} "
    "AND NOT EXISTS (SELECT 1 FROM photos q WHERE q.sha256 = p.sha256 AND q.duplicate_of IS NULL AND q.id < p.id)"
)
FAVORITE = "EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256)"
ALBUM_ORDERS = {
    "recent": "a.updated_at DESC, a.id DESC",
    "name": "a.name COLLATE NOCASE, a.id",
    "newest": "date_to DESC NULLS LAST, a.id DESC",
}


def photo_id_by_hash(conn, sha256: str) -> Optional[int]:
    row = conn.execute(
        "SELECT id FROM photos WHERE sha256 = ? ORDER BY duplicate_of IS NOT NULL, id LIMIT 1",
        (sha256,),
    ).fetchone()
    return row[0] if row else None


def known_hashes(conn, shas: list[str]) -> dict:
    shas = list(dict.fromkeys(shas))
    if not shas:
        return {"known": [], "in_trash": []}
    rows = conn.execute(f"""
        WITH requested(sha256) AS (VALUES {", ".join("(?)" for _ in shas)})
        SELECT p.sha256, 0 AS trashed FROM photos p
        WHERE p.sha256 IN (SELECT sha256 FROM requested) AND {VISIBLE}
        UNION ALL
        SELECT sha256, 1 AS trashed FROM trash WHERE sha256 IN (SELECT sha256 FROM requested)
        """, shas)
    found = {sha: trashed for sha, trashed in rows}
    return {
        "known": [sha for sha in shas if found.get(sha) == 0],
        "in_trash": [sha for sha in shas if found.get(sha) == 1],
    }


def list_photos(conn, *, after: Optional[tuple[str, int]], limit: int,
                before_key: Optional[str] = None, favorites_only: bool = False) -> list[sqlite3.Row]:
    conditions = [VISIBLE]
    params = []
    if favorites_only:
        conditions.append(FAVORITE)
    if before_key is not None:
        conditions.append(f"{SORT_KEY} < ?")
        params.append(before_key)
    if after is not None:
        # A client-supplied cursor can contain an id larger than a SQLite integer.
        conditions.append(f"({SORT_KEY}, p.id) < (?, CAST(? AS NUMERIC))")
        params.extend((after[0], str(after[1])))
    return conn.execute(f"""
        SELECT p.id, {SORT_KEY} AS sort_key, p.taken_at IS NULL AS estimated,
               p.width, p.height, {FAVORITE} AS favorite
        FROM photos p WHERE {' AND '.join(conditions)}
        ORDER BY sort_key DESC, p.id DESC LIMIT ?
        """, (*params, limit)).fetchall()


def month_counts(conn) -> list[sqlite3.Row]:
    return conn.execute(f"""
        WITH visible_photos AS (
            SELECT p.id, {SORT_KEY} AS sort_key, substr({SORT_KEY}, 1, 7) AS month
            FROM photos p WHERE {VISIBLE}
        ), ranked AS (
            SELECT month, id, count(*) OVER (PARTITION BY month) AS count,
                   row_number() OVER (PARTITION BY month ORDER BY sort_key DESC, id DESC) AS rank
            FROM visible_photos
        )
        SELECT month, count, id AS cover_id FROM ranked WHERE rank = 1 ORDER BY month DESC
        """).fetchall()


def sha_of(conn, photo_id) -> Optional[str]:
    row = conn.execute("SELECT sha256 FROM photos WHERE id = ?", (photo_id,)).fetchone()
    return row[0] if row else None


def set_favorite(conn, sha256, on: bool) -> None:
    if on:
        from openphoto.database.repository import now_iso

        conn.execute("INSERT OR IGNORE INTO favorites (sha256, added_at) VALUES (?, ?)", (sha256, now_iso()))
    else:
        conn.execute("DELETE FROM favorites WHERE sha256 = ?", (sha256,))


def is_favorite(conn, sha256) -> bool:
    return conn.execute("SELECT 1 FROM favorites WHERE sha256 = ?", (sha256,)).fetchone() is not None


def is_trashed(conn, sha256) -> bool:
    return trashed_at(conn, sha256) is not None


def photo_albums(conn, sha256) -> list[dict]:
    return [dict(row) for row in conn.execute("""
        SELECT a.id, a.name FROM album_photos ap JOIN albums a ON a.id = ap.album_id
        WHERE ap.sha256 = ? ORDER BY a.name, a.id
        """, (sha256,))]


def trashed_at(conn, sha256) -> Optional[str]:
    row = conn.execute("SELECT trashed_at FROM trash WHERE sha256 = ?", (sha256,)).fetchone()
    return row[0] if row else None


def add_to_trash(conn, shas: set[str], at: str) -> int:
    return conn.executemany("INSERT OR IGNORE INTO trash (sha256, trashed_at) VALUES (?, ?)",
                            ((sha, at) for sha in shas)).rowcount


def restore_from_trash(conn, shas: set[str]) -> int:
    return conn.executemany("DELETE FROM trash WHERE sha256 = ?", ((sha,) for sha in shas)).rowcount


def delete_trashed_state(conn, sha256: str) -> None:
    conn.execute("DELETE FROM favorites WHERE sha256 = ?", (sha256,))
    conn.execute("DELETE FROM album_photos WHERE sha256 = ?", (sha256,))
    conn.execute("UPDATE albums SET cover_sha256 = NULL WHERE cover_sha256 = ?", (sha256,))
    conn.execute("DELETE FROM trash WHERE sha256 = ?", (sha256,))


def trash_rows(conn, *, after: Optional[tuple[str, int]], limit: int) -> list[sqlite3.Row]:
    paging = ""
    params = []
    if after is not None:
        # Trash timestamps are UTC seconds. Cursors omit the fixed UTC suffix.
        paging = "WHERE (t.trashed_at, p.id) < (?, CAST(? AS NUMERIC))"
        params.extend((after[0] + "+00:00", str(after[1])))
    return conn.execute(f"""
        SELECT p.id, t.trashed_at, {SORT_KEY} AS sort_key, p.taken_at IS NULL AS estimated,
               p.width, p.height
        FROM trash t JOIN photos p ON p.id = (
            SELECT q.id FROM photos q WHERE q.sha256 = t.sha256
            ORDER BY q.duplicate_of IS NOT NULL, q.id LIMIT 1
        )
        {paging}
        ORDER BY t.trashed_at DESC, p.id DESC LIMIT ?
        """, (*params, limit)).fetchall()


def library_counts(conn) -> dict:
    return dict(conn.execute(f"""
        SELECT (SELECT count(*) FROM favorites f WHERE EXISTS (
                   SELECT 1 FROM photos p WHERE p.sha256 = f.sha256 AND {VISIBLE}
               )) AS favorites,
               (SELECT count(*) FROM albums) AS albums,
               (SELECT count(*) FROM trash) AS trash,
               COALESCE(SUM(p.size), 0) AS library_bytes,
               count(*) AS library_photos,
               count(p.embedded_at) AS library_embedded
        FROM photos p WHERE {VISIBLE}
        """).fetchone())


def album_rows(conn, *, sort: str = "recent", album_id: Optional[int] = None) -> list[sqlite3.Row]:
    where = "" if album_id is None else "WHERE id = ?"
    params = () if album_id is None else (album_id,)
    return conn.execute(f"""
        WITH selected AS (SELECT * FROM albums {where}),
        members AS (
            SELECT a.id AS album_id, p.id, {SORT_KEY} AS sort_key,
                   row_number() OVER (
                       PARTITION BY a.id
                       ORDER BY (p.sha256 = a.cover_sha256) DESC, {SORT_KEY} DESC, p.id DESC
                   ) AS cover_rank
            FROM selected a JOIN album_photos ap ON ap.album_id = a.id
            JOIN photos p ON p.sha256 = ap.sha256 WHERE {VISIBLE}
        )
        SELECT a.id, a.name, a.description, count(m.id) AS count,
               max(CASE WHEN m.cover_rank = 1 THEN m.id END) AS cover_id,
               min(m.sort_key) AS date_from, max(m.sort_key) AS date_to, a.created_at, a.updated_at
        FROM selected a LEFT JOIN members m ON m.album_id = a.id
        GROUP BY a.id ORDER BY {ALBUM_ORDERS[sort]}
        """, params).fetchall()


def album_record(conn, album_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()


def insert_album(conn, name: str, description: str, at: str) -> int:
    return conn.execute(
        "INSERT INTO albums (name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (name, description, at, at),
    ).lastrowid


def update_album_record(conn, album_id: int, name: str, description: str, cover_sha256: Optional[str], at: str) -> None:
    conn.execute("""
        UPDATE albums SET name = ?, description = ?, cover_sha256 = ?, updated_at = ? WHERE id = ?
        """, (name, description, cover_sha256, at, album_id))


def delete_album(conn, album_id: int) -> None:
    conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))


def album_has_sha(conn, album_id: int, sha256: str) -> bool:
    return conn.execute("SELECT 1 FROM album_photos WHERE album_id = ? AND sha256 = ?",
                        (album_id, sha256)).fetchone() is not None


def album_photo_rows(conn, album_id: int, *, sort: str, after: Optional[tuple[str, int]],
                     limit: int) -> list[sqlite3.Row]:
    # Membership timestamps use UTC seconds. Accept rows with a UTC offset suffix as well.
    page_key = "substr(ap.added_at, 1, 19)" if sort == "added" else SORT_KEY
    direction, comparison = ("ASC", ">") if sort == "oldest" else ("DESC", "<")
    paging = ""
    params = [album_id]
    if after is not None:
        paging = f"AND ({page_key}, p.id) {comparison} (?, CAST(? AS NUMERIC))"
        params.extend((after[0], str(after[1])))
    return conn.execute(f"""
        SELECT p.id, {SORT_KEY} AS sort_key, p.taken_at IS NULL AS estimated,
               p.width, p.height, {FAVORITE} AS favorite, {page_key} AS page_key
        FROM album_photos ap JOIN photos p ON p.sha256 = ap.sha256
        WHERE ap.album_id = ? AND {VISIBLE} {paging}
        ORDER BY page_key {direction}, p.id {direction} LIMIT ?
        """, (*params, limit)).fetchall()


def add_album_members(conn, album_id: int, shas: set[str], at: str) -> int:
    return conn.executemany("""
        INSERT OR IGNORE INTO album_photos (album_id, sha256, added_at) VALUES (?, ?, ?)
        """, ((album_id, sha, at) for sha in shas)).rowcount


def remove_album_members(conn, album_id: int, shas: set[str]) -> int:
    return conn.executemany("DELETE FROM album_photos WHERE album_id = ? AND sha256 = ?",
                            ((album_id, sha) for sha in shas)).rowcount


def touch_album(conn, album_id: int, at: str, *, clear_cover: bool = False) -> None:
    conn.execute("""
        UPDATE albums SET updated_at = ?, cover_sha256 = CASE WHEN ? THEN NULL ELSE cover_sha256 END
        WHERE id = ?
        """, (at, clear_cover, album_id))
