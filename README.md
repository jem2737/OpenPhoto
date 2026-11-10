# OpenPhoto

Self-hosted photo classifier meant to run on an NVIDIA Jetson. Photos stay where they
are on disk. A single SQLite file (`openphoto.db`) records each photo and the embedding
the ML model produces for it. [sqlite-vec](https://github.com/asg017/sqlite-vec) runs
the similarity search inside the same database file.

## Layout

| Path | What it is |
|---|---|
| `image_processor/` | Finds images and embeds them with SigLIP2 (the ML side) |
| `database/` | SQLite + sqlite-vec storage, similarity search, labels/classification |
| `main.py` | Pipeline: scan photos → model → store embeddings → classify |

## Database

- `photos`: path, sha256, size, mtime, width/height, EXIF capture time, `embedded_at`
  (NULL until the model has processed the photo).
- `photo_vec`: sqlite-vec table of `float[768]` embeddings (cosine distance), keyed by photo id.
- `labels`: classification labels (name, text prompt, and the prompt's text embedding
  from the model). A set of common labels (dog, beach, receipt, ...) is seeded.
- `photo_labels`: each photo's cosine score against each label, written by `classify()`.
- `meta`: model name and embedding size. A database refuses to open with a different
  model, so vectors from two models never get mixed.

## How model output gets into the database

`main.py` runs the pipeline:

```python
with PhotoDB() as db:
    db.scan_folder(PHOTO_DIR)                    # record photos; embeddings empty
    for batch in db.pending_batches(CHUNK_SIZE): # [(photo_id, path), ...] still needing embeddings
        db.add_embeddings(embed([p for _, p in batch]))   # {path: vector} from the model
    db.classify()                                # score photos against labels
```

Re-running only processes new or changed photos. `add_embeddings` takes `{path or photo_id: vector}`.
Vectors can be numpy arrays, torch tensors (GPU and fp16 are fine) or lists. They are
L2-normalised and stored as float32.

Other `PhotoDB` methods:
- `similar(photo, k)` and `search_vector(vector, k)`: similarity search.
- `set_label_embedding(name, vector)`: stores a label prompt's text embedding.
- `tagged(label)` and `photo_labels(photo)`: classification results.
- `pending()`, `stats()` and `prune()`.

## Install

```bash
pip install -r requirements.txt
```

On a Jetson, install PyTorch from NVIDIA's JetPack wheels first, not from PyPI. The
requirements file skips torch on linux/aarch64 for that reason. sqlite-vec needs a Python
whose `sqlite3` allows extension loading. Ubuntu's system Python does.

Settings (environment variables): `OPENPHOTO_DB`, `OPENPHOTO_MODEL`, `OPENPHOTO_EMBED_DIM`
(default 768 for `google/siglip2-base-patch16-224`), `OPENPHOTO_LABEL_THRESHOLD` (only store
label scores at or above this; default stores all).
