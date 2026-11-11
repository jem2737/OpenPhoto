import sqlite3
import sqlite_vec
from pathlib import Path
import os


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

                            CREATE VIRTUAL TABLE IF NOT EXISTS photo_embeddings
                            USING vec0(
                                embedding float[{size}] distance_metric=cosine
                            );
                              """)

    def insert_photo(self, path, embedding):
        # Store photo metadata and embedding
        pass

    def search_photos(self, query_embedding, limit=10):
        # Search embeddings using cosine distance
        pass

    def delete_photo(self, photo_id):
        # Delete photo and associated embedding
        pass
