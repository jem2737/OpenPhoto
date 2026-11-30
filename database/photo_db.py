import sqlite3
import sqlite_vec
from pathlib import Path
import os
from 


class Database:
    def __init__(self, db_path=None,size=None):
        if db_path:
            self.conn = sqlite3.connect(db_path)
        else:
            cwd = Path.cwd()
            path = os.path.join(cwd, "photodb.db")
            self.conn = sqlite3.connect(path)
        self.conn.enable_load_extension(True)
        sqlite_vec.load(self.conn)
        self.conn.enable_load_extension(False)
        if size:
            self.init_database(size)
        else:
            self.init_database(512)
    
    def close(self) -> None:
        self.conn.close()
    
    # this is for context managers it will auto connect and disconect to the database 
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self.close()

    def init_database(self,size):
        with self.conn:
            self.conn.executescript(f"""
                            CREATE TABLE IF NOT EXISTS photos (
                                id INTEGER PRIMARY KEY,
                                path TEXT NOT NULL UNIQUE,
                                size_bytes INTEGER NOT NULL,
                                modified_at_ns INTEGER NOT NULL
                            );

                            CREATE TABLE IF NOT EXISTS metadata (
                                id INTEGER PRIMARY KEY,
                                description TEXT NOT NULL,
                                photo_added INTEGER NOT NULL,
                                photo_added_UTC TEXT NOT NULL,
                                photo_taken INTEGER NOT NULL,
                                photo_taken_UTC TEXT NOT NULL,
                                latitude REAL NOT NULL,
                                longitude REAL NOT NULL,
                                altitude REAL NOT NULL,
                                latitudeSpan REAL NOT NULL,
                                longitudeSpan REAL NOT NULL,
                                deviceType TEXT 
                            );

                            CREATE VIRTUAL TABLE IF NOT EXISTS photo_embeddings
                            USING vec0(
                                embedding float[{size}] distance_metric=cosine
                            );
                              """)

    def insert_photo(self, path, embedding, fromBackup = False):

        self.conn.executescript(f"""
        INSERT INTO photos (id,path,size_bytes,modified_at_ns)
        VALUES (?,?,?,?);
        """), (
            id,
            path
        )
        pass

    def search_photos(self, query_embedding, limit=10):
        # Search embeddings using cosine distance
        pass

    def delete_photo(self, photo_id):
        # Delete photo and associated embedding
        pass
    
    def add_table(self, name: str, columns: dict[str, str]) -> None:
        column_definitions = ", ".join(f"{col} {datatype}" for col, datatype in columns.items())

        with self.conn:
            self.conn.execute(
                f"CREATE TABLE IF NOT EXISTS {name} ({column_definitions})"
            )
