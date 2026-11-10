"""All SQL lives here. Functions take an open connection from database.db.connect();
callers own the transaction (`with conn:`)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Iterator, Optional, Sequence

import numpy as np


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


# ---------------------------------------------------------------- photos

def is_unchanged(conn, path: str, size: int, mtime: float) -> bool:
    """True if this path is already recorded with the same size and mtime."""
    return conn.execute(
        "SELECT 1 FROM photos WHERE path = ? AND size = ? AND mtime = ?", (path, size, mtime)
    ).fetchone() is not None


def upsert_photo(conn, rec: PhotoRecord) -> int:
    """Insert or update a photo row. If the file changed (size/mtime differ) its old
    embedding and label scores are dropped so the model re-processes it. Returns the id."""
    old = conn.execute("SELECT id, size, mtime FROM photos WHERE path = ?", (rec.path,)).fetchone()
    if old is not None and (old["size"], old["mtime"]) != (rec.size, rec.mtime):
        clear_embedding(conn, old["id"])
    row = conn.execute(
        """
        INSERT INTO photos(path, sha256, size, mtime, width, height, taken_at, added_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            sha256 = excluded.sha256, size = excluded.size, mtime = excluded.mtime,
            width = excluded.width, height = excluded.height, taken_at = excluded.taken_at
        RETURNING id
        """,
        (rec.path, rec.sha256, rec.size, rec.mtime, rec.width, rec.height, rec.taken_at, now_iso()),
    ).fetchone()
    return row[0]


def get_photo(conn, photo_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()


def get_photo_id_by_path(conn, path: str) -> Optional[int]:
    row = conn.execute("SELECT id FROM photos WHERE path = ?", (path,)).fetchone()
    return row[0] if row else None


def pending_photos(conn, limit: Optional[int] = None) -> list[sqlite3.Row]:
    """Photos that don't have an embedding yet (oldest first)."""
    sql = "SELECT id, path FROM photos WHERE embedded_at IS NULL ORDER BY id"
    if limit is not None:
        return conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
    return conn.execute(sql).fetchall()


def all_paths(conn) -> Iterator[tuple[int, str]]:
    for r in conn.execute("SELECT id, path FROM photos").fetchall():
        yield r[0], r[1]


def delete_photos(conn, photo_ids: Iterable[int]) -> int:
    n = 0
    for pid in photo_ids:
        conn.execute("DELETE FROM photo_vec WHERE photo_id = ?", (pid,))
        n += conn.execute("DELETE FROM photos WHERE id = ?", (pid,)).rowcount
    return n


def counts(conn) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS total, COUNT(embedded_at) AS embedded FROM photos"
    ).fetchone()
    return {"photos": row["total"], "embedded": row["embedded"], "pending": row["total"] - row["embedded"]}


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


def knn(conn, query: np.ndarray, k: int, exclude_id: Optional[int] = None) -> list[sqlite3.Row]:
    """Nearest photos to `query` by cosine distance (0 = identical, 2 = opposite).
    Rows have id, path, taken_at, distance, similarity (= 1 - distance)."""
    if k <= 0:
        return []
    fetch = k + (1 if exclude_id is not None else 0)
    rows = conn.execute(
        """
        WITH hits AS (
            SELECT photo_id, distance FROM photo_vec
            WHERE embedding MATCH ? AND k = ?
        )
        SELECT p.id, p.path, p.taken_at, h.distance, 1.0 - h.distance AS similarity
        FROM hits h JOIN photos p ON p.id = h.photo_id
        ORDER BY h.distance
        """,
        (to_blob(query), fetch),
    ).fetchall()
    if exclude_id is not None:
        rows = [r for r in rows if r["id"] != exclude_id]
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
        """
        SELECT p.id, p.path, p.taken_at, pl.score
        FROM photo_labels pl
        JOIN labels l ON l.id = pl.label_id
        JOIN photos p ON p.id = pl.photo_id
        WHERE l.name = ? AND pl.score >= ?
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
