"""Pipeline: find photos -> run them through the model -> store the embeddings in the database."""
from image_processor.image_loader import CHUNK_SIZE
from image_processor.embed import embed
from database.photo_db import PhotoDB

PHOTO_DIR = "/home/open-photo/Photos"


def run(photo_dir=PHOTO_DIR, embed_fn=embed, db=None):
    db = db or PhotoDB()
    # 1. record every photo (path, hash, size, dimensions, date); embeddings start empty
    scan = db.scan_folder(photo_dir)
    print(f"scan: {scan.added} new, {scan.updated} changed, {scan.unchanged} unchanged, {scan.failed} failed")

    # 2. feed photos that don't have an embedding yet through the model, one batch at a time
    for batch in db.pending_batches(CHUNK_SIZE):
        paths = [path for _, path in batch]
        db.add_embeddings(embed_fn(paths))  # embed() returns {path: vector}

    # 3. score every embedded photo against the labels that have text embeddings
    db.classify()
    print(db.stats())
    return db


if __name__ == "__main__":
    run().close()
