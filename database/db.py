"""SQLite + sqlite-vec connection and schema.

One file on disk, no server: suits the Jetson's limited RAM. Photo originals stay
where they are; the DB stores path + metadata in `photos`, and the model's embedding
(once it has been computed) in the `photo_vec` vector table, keyed by photo id.
A photo with no row in `photo_vec` simply hasn't been through the model yet.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = "1"

# (name, prompt) pairs seeded into a fresh database. Prompts follow the
# "a photo of ..." template that SigLIP-style models respond best to.
DEFAULT_LABELS = [
    ("person", "a photo of a person"),
    ("group", "a photo of a group of people"),
    ("selfie", "a selfie"),
    ("baby", "a photo of a baby"),
    ("dog", "a photo of a dog"),
    ("cat", "a photo of a cat"),
    ("bird", "a photo of a bird"),
    ("food", "a photo of food"),
    ("drink", "a photo of a drink"),
    ("beach", "a photo of a beach"),
    ("mountain", "a photo of mountains"),
    ("forest", "a photo of a forest"),
    ("city", "a photo of a city"),
    ("building", "a photo of a building"),
    ("car", "a photo of a car"),
    ("boat", "a photo of a boat"),
    ("flower", "a photo of flowers"),
    ("sunset", "a photo of a sunset"),
    ("snow", "a photo of snow"),
    ("night", "a photo taken at night"),
    ("document", "a photo of a document"),
    ("receipt", "a photo of a receipt"),
    ("screenshot", "a screenshot of a phone or computer screen"),
    ("sports", "a photo of people playing sports"),
    ("party", "a photo of a party or celebration"),
]


class SchemaMismatch(RuntimeError):
    pass


def _load_vec(conn: sqlite3.Connection) -> None:
    import sqlite_vec

    if not hasattr(conn, "enable_load_extension"):
        raise RuntimeError(
            "This Python's sqlite3 was built without extension loading, which sqlite-vec needs. "
            "Use the system Python on the Jetson (Ubuntu) or a python.org / Homebrew build."
        )
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)


def connect(db_path, model_name: str, embedding_dim: int) -> sqlite3.Connection:
    """Open (and create if needed) the database. Refuses to open a DB built with a
    different model or embedding size, so vectors from two models are never mixed."""
    db_path = str(db_path)
    if db_path != ":memory:":
        Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    _load_vec(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    if db_path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    _init_schema(conn, model_name, embedding_dim)
    return conn


def _init_schema(conn: sqlite3.Connection, model_name: str, embedding_dim: int) -> None:
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}

        if meta:
            if meta.get("model_name") != model_name or int(meta.get("embedding_dim", 0)) != embedding_dim:
                raise SchemaMismatch(
                    f"database was built with {meta.get('model_name')} "
                    f"(dim {meta.get('embedding_dim')}), but config is {model_name} (dim {embedding_dim}). "
                    "Use a different OPENPHOTO_DB or re-index into a fresh database."
                )
            return

        conn.executescript(
            f"""
            CREATE TABLE photos(
                id          INTEGER PRIMARY KEY,
                path        TEXT UNIQUE NOT NULL,
                sha256      TEXT,
                size        INTEGER,
                mtime       REAL,
                width       INTEGER,
                height      INTEGER,
                taken_at    TEXT,
                added_at    TEXT,
                embedded_at TEXT             -- NULL until the model has produced an embedding
            );
            CREATE INDEX photos_sha256 ON photos(sha256);
            CREATE INDEX photos_taken_at ON photos(taken_at);
            CREATE INDEX photos_pending ON photos(id) WHERE embedded_at IS NULL;

            CREATE VIRTUAL TABLE photo_vec USING vec0(
                photo_id  INTEGER PRIMARY KEY,
                embedding float[{int(embedding_dim)}] distance_metric=cosine
            );

            CREATE TABLE labels(
                id         INTEGER PRIMARY KEY,
                name       TEXT UNIQUE NOT NULL,
                prompt     TEXT NOT NULL,
                embedding  BLOB              -- text embedding of prompt from the model (float32), NULL until set
            );

            CREATE TABLE photo_labels(
                photo_id  INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                label_id  INTEGER NOT NULL REFERENCES labels(id) ON DELETE CASCADE,
                score     REAL NOT NULL,
                PRIMARY KEY(photo_id, label_id)
            );
            CREATE INDEX photo_labels_label ON photo_labels(label_id, score);
            """
        )
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [("schema_version", SCHEMA_VERSION), ("model_name", model_name), ("embedding_dim", str(embedding_dim))],
        )
        conn.executemany("INSERT INTO labels(name, prompt) VALUES (?, ?)", DEFAULT_LABELS)
