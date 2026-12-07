"""SQLite + sqlite-vec connection and schema.

One file on disk, no server: suits the Jetson's limited RAM. Photo originals stay
where they are; the DB stores path + metadata in `photos`, and the model's embedding
(once it has been computed) in the `photo_vec` vector table, keyed by photo id.
A photo with no row in `photo_vec` simply hasn't been through the model yet.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from openphoto.errors import SchemaMismatch

# Bump this whenever the tables change and provide an upgrade step for supported older schemas.
# v2: google_metadata (Phase 4); v3: photos.duplicate_of (Phase 5);
# v4: favorites, albums, album_photos, trash, activity (v1.1).
SCHEMA_VERSION = "4"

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
    """Open, create or upgrade the database. Refuse unsupported schema versions and databases
    built with a different model or embedding size, so vectors from two models are never mixed."""
    db_path = str(db_path)
    if db_path != ":memory:":
        from openphoto.database import upgrade

        path = Path(db_path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        upgrade.ensure_current(path, model_name, embedding_dim)
        db_path = str(path)
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        _load_vec(conn)
        conn.execute("PRAGMA foreign_keys = ON")
        if db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        _init_schema(conn, model_name, embedding_dim)
    except BaseException:
        conn.close()
        raise
    return conn


def _db_file(conn: sqlite3.Connection) -> str:
    """The main database's absolute file path, for error messages (":memory:" if in memory)."""
    row = conn.execute("SELECT file FROM pragma_database_list WHERE name = 'main'").fetchone()
    return (row["file"] if row else "") or ":memory:"


def _read_meta(conn: sqlite3.Connection) -> dict:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta' COLLATE NOCASE"
    ).fetchone()
    return dict(conn.execute("SELECT key, value FROM meta")) if has_meta else {}


def _check_model(meta: dict, model_name: str, embedding_dim: int) -> None:
    if meta.get("model_name") != model_name or int(meta.get("embedding_dim", 0)) != embedding_dim:
        raise SchemaMismatch(
            f"database was built with {meta.get('model_name')} "
            f"(dim {meta.get('embedding_dim')}), but config is {model_name} (dim {embedding_dim}). "
            "Use a different OPENPHOTO_DB or re-index into a fresh database."
        )


def _init_schema(conn: sqlite3.Connection, model_name: str, embedding_dim: int) -> None:
    with conn:
        meta = _read_meta(conn)

        if meta:
            # Check the schema version before the model or dimension.
            stored = meta.get("schema_version")
            if stored != SCHEMA_VERSION:
                path = _db_file(conn)
                try:
                    newer = int(stored) > int(SCHEMA_VERSION)
                except (TypeError, ValueError):
                    newer = False
                if newer:
                    raise SchemaMismatch(
                        f"database {path} was made by a newer version of OpenPhoto (schema v{stored}); "
                        f"this version understands v{SCHEMA_VERSION}. "
                        "Update OpenPhoto (git pull, then openphoto setup --update)."
                    )
                raise SchemaMismatch(
                    f"database {path} has schema v{stored}, but this version of OpenPhoto needs "
                    f"v{SCHEMA_VERSION}. Delete {path} and re-index."
                )
            _check_model(meta, model_name, embedding_dim)
            return

        create_schema(conn, embedding_dim)
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [("schema_version", SCHEMA_VERSION), ("model_name", model_name), ("embedding_dim", str(embedding_dim))],
        )
        conn.executemany("INSERT INTO labels(name, prompt) VALUES (?, ?)", DEFAULT_LABELS)


def create_schema(conn: sqlite3.Connection, embedding_dim: int) -> None:
    """Create the current schema without seeding metadata or labels."""
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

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
            embedded_at TEXT,            -- NULL until the model has produced an embedding
            -- A byte-identical copy (same sha256) of an earlier photo points at it and is never
            -- embedded. If that original is deleted, this becomes NULL and the copy is embedded.
            duplicate_of INTEGER NULL REFERENCES photos(id) ON DELETE SET NULL
        );
        CREATE INDEX photos_sha256 ON photos(sha256);
        CREATE INDEX photos_taken_at ON photos(taken_at);
        CREATE INDEX photos_pending ON photos(id) WHERE embedded_at IS NULL AND duplicate_of IS NULL;
        -- lets ON DELETE SET NULL find a deleted photo's copies without scanning the table
        CREATE INDEX photos_duplicate_of ON photos(duplicate_of);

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

        -- One row per photo that has a Google Takeout sidecar. Every column but the key is
        -- nullable; timestamps are ISO-8601 UTC; an unknown (0, 0) location is stored as NULL.
        CREATE TABLE google_metadata(
            photo_id     INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
            sidecar_path TEXT,
            title        TEXT,
            description  TEXT,
            taken_at     TEXT,       -- photoTakenTime
            created_at   TEXT,       -- creationTime (upload time)
            latitude     REAL,
            longitude    REAL,
            altitude     REAL,
            device_type  TEXT        -- googlePhotosOrigin.mobileUpload.deviceType
        );

        CREATE TABLE favorites(sha256 TEXT PRIMARY KEY, added_at TEXT NOT NULL);
        CREATE TABLE albums(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            cover_sha256 TEXT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE album_photos(
            album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
            sha256 TEXT NOT NULL, added_at TEXT NOT NULL, PRIMARY KEY(album_id, sha256));
        CREATE INDEX album_photos_sha256 ON album_photos(sha256);
        CREATE TABLE trash(sha256 TEXT PRIMARY KEY, trashed_at TEXT NOT NULL);
        CREATE TABLE activity(
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL,
            summary TEXT NOT NULL, detail TEXT NULL);
        CREATE INDEX activity_at ON activity(at);
        """
    )
