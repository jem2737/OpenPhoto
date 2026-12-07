"""All SQL lives here. Functions take an open connection from openphoto.database.db.connect();
callers own the transaction (`with conn:`)."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Iterator, Optional, Sequence

import numpy as np

from openphoto.database import library_repo
from openphoto.errors import InvalidArgument

ACTIVITY_KINDS: tuple[str, ...] = (
    "index", "upload", "import", "trash_emptied", "trash_purged", "key_replaced", "db_upgraded",
)
ACTIVITY_KEEP = 500


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_blob(vec: np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


@dataclass
class PhotoRecord:
    path: str
    sha256: Optional[str]
    size: int
    mtime: float
    width: Optional[int]
    height: Optional[int]
    taken_at: Optional[str]
    duplicate_of: Optional[int] = None   # id of the photo this is a byte-identical copy of


@dataclass
class TakeoutMetadata:
    """The useful fields of one Google Takeout sidecar, already normalised:
    ISO-8601 UTC dates, None for empty strings and for an unknown (0, 0) location."""
    sidecar_path: str
    title: Optional[str] = None
    description: Optional[str] = None
    taken_at: Optional[str] = None      # ISO UTC, from photoTakenTime
    created_at: Optional[str] = None    # ISO UTC, from creationTime
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    altitude: Optional[float] = None
    device_type: Optional[str] = None


@dataclass
class Label:
    id: int
    name: str
    prompt: str
    embedding: Optional[np.ndarray]


# ---------------------------------------------------------------- meta

def get_meta(conn, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# ---------------------------------------------------------------- activity

def _encode_activity_detail(detail: Optional[dict]) -> Optional[str]:
    try:
        return json.dumps(detail) if detail is not None else None
    except (TypeError, ValueError, RecursionError) as e:
        raise InvalidArgument("activity detail must be JSON-serializable") from e


def add_activity(conn, kind: str, summary: str, detail: Optional[dict] = None) -> int:
    if kind not in ACTIVITY_KINDS:
        raise InvalidArgument(f"unknown activity kind {kind!r}")
    encoded_detail = _encode_activity_detail(detail)
    row = conn.execute(
        "INSERT INTO activity(at, kind, summary, detail) VALUES (?, ?, ?, ?) RETURNING id",
        (now_iso(), kind, summary, encoded_detail),
    ).fetchone()
    conn.execute(
        """
        DELETE FROM activity WHERE id IN (
            SELECT id FROM activity ORDER BY id DESC LIMIT -1 OFFSET ?
        )
        """,
        (ACTIVITY_KEEP,),
    )
    return row[0]


def update_activity(conn, activity_id: int, summary: str, detail: Optional[dict]) -> bool:
    result = conn.execute(
        "UPDATE activity SET summary = ?, detail = ? WHERE id = ?",
        (summary, _encode_activity_detail(detail), activity_id),
    )
    return result.rowcount > 0


def recent_activity(conn, limit: int = 20) -> list[dict]:
    if limit < 1:
        raise InvalidArgument("activity limit must be at least 1")
    rows = conn.execute(
        "SELECT id, at, kind, summary, detail FROM activity ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return [
        {"id": row_id, "at": at, "kind": kind, "summary": summary,
         "detail": json.loads(detail) if detail is not None else None}
        for row_id, at, kind, summary, detail in rows
    ]


# ---------------------------------------------------------------- photos

def is_unchanged(conn, path: str, size: int, mtime: float) -> bool:
    """True if this path is already recorded with the same size and mtime."""
    return conn.execute(
        "SELECT 1 FROM photos WHERE path = ? AND size = ? AND mtime = ?", (path, size, mtime)
    ).fetchone() is not None


def find_photo_by_sha256(conn, sha256: str, exclude_path: str) -> Optional[int]:
    """The id of the first photo (lowest id) with this hash at a different path that is not
    itself a duplicate, or None. Every copy therefore points at the same original."""
    row = conn.execute(
        "SELECT id FROM photos WHERE sha256 = ? AND path != ? AND duplicate_of IS NULL ORDER BY id LIMIT 1",
        (sha256, exclude_path),
    ).fetchone()
    return row[0] if row else None


def upsert_photo(conn, rec: PhotoRecord) -> int:
    """Insert or update a photo row, including duplicate_of (a changed file can stop, or start,
    being a copy). If the file changed (size/mtime differ) its old embedding and label scores
    are dropped so the model re-processes it. Returns the id."""
    old = conn.execute("SELECT id, size, mtime FROM photos WHERE path = ?", (rec.path,)).fetchone()
    if old is not None and (old["size"], old["mtime"]) != (rec.size, rec.mtime):
        clear_embedding(conn, old["id"])
    row = conn.execute(
        """
        INSERT INTO photos(path, sha256, size, mtime, width, height, taken_at, added_at, duplicate_of)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            sha256 = excluded.sha256, size = excluded.size, mtime = excluded.mtime,
            width = excluded.width, height = excluded.height, taken_at = excluded.taken_at,
            duplicate_of = excluded.duplicate_of
        RETURNING id
        """,
        (rec.path, rec.sha256, rec.size, rec.mtime, rec.width, rec.height, rec.taken_at, now_iso(),
         rec.duplicate_of),
    ).fetchone()
    return row[0]


def get_photo(conn, photo_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()


def photos_by_sha256(conn, sha256: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, path, size, mtime FROM photos WHERE sha256 = ? ORDER BY id", (sha256,),
    ).fetchall()


def photo_copies(conn, photo_id: int) -> list[str]:
    return [
        row["path"] for row in conn.execute(
            "SELECT path FROM photos WHERE duplicate_of = ? ORDER BY path LIMIT 50", (photo_id,)
        )
    ]


def get_photo_id_by_path(conn, path: str) -> Optional[int]:
    row = conn.execute("SELECT id FROM photos WHERE path = ?", (path,)).fetchone()
    return row[0] if row else None


def pending_photos(conn, limit: Optional[int] = None) -> list[sqlite3.Row]:
    """Photos that still need an embedding (oldest first). Duplicates never do."""
    sql = "SELECT id, path FROM photos WHERE embedded_at IS NULL AND duplicate_of IS NULL ORDER BY id"
    if limit is not None:
        return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
    return conn.execute(sql).fetchall()


def all_paths(conn) -> Iterator[tuple[int, str]]:
    for r in conn.execute("SELECT id, path FROM photos").fetchall():
        yield r[0], r[1]


def delete_photos(conn, photo_ids: Iterable[int]) -> int:
    n = 0
    affected_hashes = set()
    for pid in photo_ids:
        conn.execute("DELETE FROM photo_vec WHERE photo_id = ?", (pid,))
        row = conn.execute("DELETE FROM photos WHERE id = ? RETURNING sha256", (pid,)).fetchone()
        if row is not None:
            n += 1
            if row["sha256"] is not None:
                affected_hashes.add(row["sha256"])
    # Repair the links after all deletions, including those cleared by ON DELETE SET NULL.
    conn.executemany("""
        UPDATE photos
        SET duplicate_of = NULLIF((
            SELECT id FROM photos WHERE sha256 = ? ORDER BY embedded_at IS NULL, id LIMIT 1
        ), id)
        WHERE sha256 = ?
        """, ((sha, sha) for sha in affected_hashes))
    return n


def counts(conn) -> dict:
    """pending counts exactly the rows pending_photos returns: not embedded and not a duplicate."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS total, COUNT(embedded_at) AS embedded, COUNT(duplicate_of) AS duplicates,
               SUM(embedded_at IS NULL AND duplicate_of IS NULL) AS pending
        FROM photos
        """
    ).fetchone()
    with_metadata = conn.execute("SELECT COUNT(*) FROM google_metadata").fetchone()[0]
    return {"photos": row["total"], "embedded": row["embedded"], "pending": row["pending"] or 0,
            "duplicates": row["duplicates"], "with_metadata": with_metadata, **library_repo.library_counts(conn)}


def taken_range(conn) -> dict:
    return dict(conn.execute(
        "SELECT MIN(taken_at) AS taken_min, MAX(taken_at) AS taken_max FROM photos WHERE duplicate_of IS NULL"
    ).fetchone())


# ---------------------------------------------------------------- Google Takeout metadata

def upsert_google_metadata(conn, photo_id: int, md: TakeoutMetadata) -> None:
    """Insert or replace the photo's google_metadata row."""
    conn.execute(
        """
        INSERT INTO google_metadata(photo_id, sidecar_path, title, description, taken_at, created_at,
                                    latitude, longitude, altitude, device_type)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(photo_id) DO UPDATE SET
            sidecar_path = excluded.sidecar_path, title = excluded.title,
            description = excluded.description, taken_at = excluded.taken_at,
            created_at = excluded.created_at, latitude = excluded.latitude,
            longitude = excluded.longitude, altitude = excluded.altitude,
            device_type = excluded.device_type
        """,
        (photo_id, md.sidecar_path, md.title, md.description, md.taken_at, md.created_at,
         md.latitude, md.longitude, md.altitude, md.device_type),
    )


def delete_google_metadata(conn, photo_id: int) -> None:
    conn.execute("DELETE FROM google_metadata WHERE photo_id = ?", (photo_id,))


def get_google_metadata(conn, photo_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM google_metadata WHERE photo_id = ?", (photo_id,)).fetchone()


def photo_with_takeout(conn, photo_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        """
        SELECT p.*, g.photo_id AS takeout_id, g.title, g.description, g.taken_at AS takeout_taken_at,
               g.created_at, g.latitude, g.longitude, g.altitude, g.device_type
        FROM photos p LEFT JOIN google_metadata g ON g.photo_id = p.id
        WHERE p.id = ?
        """,
        (photo_id,),
    ).fetchone()


# ---------------------------------------------------------------- embeddings

def set_embedding(conn, photo_id: int, embedding: np.ndarray) -> None:
    # vec0 virtual tables don't support UPSERT, so replace explicitly.
    conn.execute("DELETE FROM photo_vec WHERE photo_id = ?", (photo_id,))
    conn.execute("INSERT INTO photo_vec(photo_id, embedding) VALUES (?, ?)", (photo_id, to_blob(embedding)))
    conn.execute("UPDATE photos SET embedded_at = ? WHERE id = ?", (now_iso(), photo_id))


def clear_embedding(conn, photo_id: int) -> None:
    conn.execute("DELETE FROM photo_vec WHERE photo_id = ?", (photo_id,))
    conn.execute("DELETE FROM photo_labels WHERE photo_id = ?", (photo_id,))
    conn.execute("UPDATE photos SET embedded_at = NULL WHERE id = ?", (photo_id,))


def get_embedding(conn, photo_id: int) -> Optional[np.ndarray]:
    row = conn.execute("SELECT embedding FROM photo_vec WHERE photo_id = ?", (photo_id,)).fetchone()
    return from_blob(row[0]) if row else None


def iter_embeddings(conn, chunk: int = 1024) -> Iterator[tuple[list[int], np.ndarray]]:
    """Yield (photo_ids, [n, dim] matrix) chunks of all stored embeddings, bounded memory."""
    cur = conn.execute("SELECT photo_id, embedding FROM photo_vec ORDER BY photo_id")
    while rows := cur.fetchmany(chunk):
        yield [r[0] for r in rows], np.stack([from_blob(r[1]) for r in rows])


MAX_K = 4096  # sqlite-vec allows at most 4096 neighbours per KNN query


def knn(conn, query: np.ndarray, k: int, exclude_id: Optional[int] = None) -> list[sqlite3.Row]:
    """Nearest photos to `query` by cosine distance (0 = identical, 2 = opposite).
    Rows have id, path, taken_at, width, height, distance, similarity (= 1 - distance), and favorite."""
    if k <= 0:
        return []
    sql = f"""
        WITH hits AS (
            SELECT photo_id, distance FROM photo_vec
            WHERE embedding MATCH ? AND k = min(? + ({{extra}}), ?)
        )
        SELECT p.id, p.path, p.taken_at, p.width, p.height, h.distance, 1.0 - h.distance AS similarity,
               {library_repo.FAVORITE} AS favorite
        FROM hits h JOIN photos p ON p.id = h.photo_id
        WHERE {library_repo.VISIBLE}
        ORDER BY h.distance
        """
    params = to_blob(query), min(k + (exclude_id is not None), MAX_K), MAX_K

    def fetch(extra_sql):
        return [row for row in conn.execute(sql.format(extra=extra_sql), params) if row["id"] != exclude_id]

    # Start at the small sets instead of letting SQLite scan photos for either count.
    rows = fetch("""
        (SELECT count(*) FROM trash t CROSS JOIN photos p ON p.sha256 = t.sha256
         WHERE p.embedded_at IS NOT NULL) +
        (SELECT count(*) FROM photos INDEXED BY photos_duplicate_of
         WHERE duplicate_of IS NOT NULL AND embedded_at IS NOT NULL)
        """)
    if len(rows) < k and params[1] < MAX_K:
        # Legacy rows can have multiple originals for one hash without a duplicate_of link.
        rows = fetch(f"SELECT count(*) FROM photos p WHERE p.embedded_at IS NOT NULL AND NOT ({library_repo.VISIBLE})")
    return rows[:k]


# ---------------------------------------------------------------- labels

def list_labels(conn) -> list[Label]:
    return [
        Label(r["id"], r["name"], r["prompt"], from_blob(r["embedding"]) if r["embedding"] is not None else None)
        for r in conn.execute("SELECT id, name, prompt, embedding FROM labels ORDER BY name")
    ]


def add_label(conn, name: str, prompt: str) -> int:
    """Add a label, or change an existing label's prompt (which clears its embedding and scores)."""
    old = conn.execute("SELECT id, prompt FROM labels WHERE name = ?", (name,)).fetchone()
    if old is None:
        return conn.execute("INSERT INTO labels(name, prompt) VALUES (?, ?)", (name, prompt)).lastrowid
    if old["prompt"] != prompt:
        conn.execute("UPDATE labels SET prompt = ?, embedding = NULL WHERE id = ?", (prompt, old["id"]))
        conn.execute("DELETE FROM photo_labels WHERE label_id = ?", (old["id"],))
    return old["id"]


def remove_label(conn, name: str) -> bool:
    return conn.execute("DELETE FROM labels WHERE name = ?", (name,)).rowcount > 0


def set_label_embedding(conn, name: str, embedding: np.ndarray) -> bool:
    return conn.execute(
        "UPDATE labels SET embedding = ? WHERE name = ?", (to_blob(embedding), name)
    ).rowcount > 0


def write_label_scores(conn, photo_ids: Sequence[int], label_ids: Sequence[int],
                       scores: np.ndarray, threshold: Optional[float]) -> int:
    """Replace stored scores for these photos x labels with scores[i, j]
    (only those >= threshold, or all when threshold is None)."""
    if not photo_ids or not label_ids:
        return 0
    pq = ",".join("?" * len(photo_ids))
    lq = ",".join("?" * len(label_ids))
    conn.execute(
        f"DELETE FROM photo_labels WHERE photo_id IN ({pq}) AND label_id IN ({lq})",
        [*photo_ids, *label_ids],
    )
    rows = [
        (pid, lid, float(scores[i, j]))
        for i, pid in enumerate(photo_ids)
        for j, lid in enumerate(label_ids)
        if threshold is None or scores[i, j] >= threshold
    ]
    conn.executemany("INSERT INTO photo_labels(photo_id, label_id, score) VALUES (?, ?, ?)", rows)
    return len(rows)


def photos_with_label(conn, name: str, min_score: float, limit: int) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT p.id, p.path, p.taken_at, pl.score, {library_repo.FAVORITE} AS favorite
        FROM photo_labels pl
        JOIN labels l ON l.id = pl.label_id
        JOIN photos p ON p.id = pl.photo_id
        WHERE l.name = ? AND pl.score >= ? AND {library_repo.NOT_TRASHED}
        ORDER BY pl.score DESC
        LIMIT ?
        """,
        (name, min_score, limit),
    ).fetchall()


def labels_for_photo(conn, photo_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT l.name, pl.score FROM photo_labels pl JOIN labels l ON l.id = pl.label_id
        WHERE pl.photo_id = ? ORDER BY pl.score DESC
        """,
        (photo_id,),
    ).fetchall()
