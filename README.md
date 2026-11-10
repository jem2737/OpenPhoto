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
| `main.py` | Command line |
| `tests/` | `pytest` tests for the database |

## Database

- `photos`: path, sha256, size, mtime, width/height, EXIF capture time, `embedded_at`
  (NULL until the model has processed the photo).
- `photo_vec`: sqlite-vec table of `float[768]` embeddings (cosine distance), keyed by photo id.
- `labels`: classification labels (name, text prompt, and the prompt's text embedding
  from the model). A set of common labels (dog, beach, receipt, ...) is seeded.
- `photo_labels`: each photo's cosine score against each label, written by `classify`.
- `meta`: model name and embedding size. A database refuses to open with a different
  model, so vectors from two models never get mixed.

## Command line

```bash
python main.py scan /home/open-photo/Photos   # record photos (new/changed only); embeddings empty
python main.py stats                          # totals, how many still need embeddings
python main.py pending                        # photos waiting for the model
python main.py similar 42                     # photos most like #42 (id or path)
python main.py labels list | add NAME [--prompt TEXT] | remove NAME
python main.py classify                       # score embedded photos against labels
python main.py tagged dog --min 0.1           # photos for a label, best first
python main.py show 42                        # one photo's details + top labels
python main.py prune                          # forget photos whose files were deleted
```

Add `--json` to any command for machine-readable output, and `--db PATH` (or `OPENPHOTO_DB`)
to choose the database file.

## Connecting the model

The database doesn't run the model. The ML code hands its output to `PhotoDB`:

```python
from database.photo_db import PhotoDB

with PhotoDB() as db:
    for batch in db.pending_batches(8):              # [(photo_id, path), ...]
        vectors = ...                                # model output, one vector per path
        db.add_embeddings({path: v for (_, path), v in zip(batch, vectors)})

    for label in db.labels_missing_embeddings():     # text embeddings for classification
        db.set_label_embedding(label.name, ...)      # model's text embedding of label.prompt
    db.classify()

    db.search_vector(query_vector, k=20)             # any image/text embedding -> photos
```

`add_embeddings` takes `{path or photo_id: vector}`, the same shape `image_processor.embed`
returns. Vectors can be numpy arrays, torch tensors (GPU and fp16 are fine) or lists. They
are L2-normalised and stored as float32.

## Install

```bash
pip install -r requirements-dev.txt
pytest
```

On a Jetson, install PyTorch from NVIDIA's JetPack wheels first, not from PyPI. The
requirements file skips torch on linux/aarch64 for that reason. sqlite-vec needs a Python
whose `sqlite3` allows extension loading. Ubuntu's system Python and python.org/Homebrew
builds do; some pyenv builds don't.

Settings (environment variables): `OPENPHOTO_DB`, `OPENPHOTO_MODEL`, `OPENPHOTO_EMBED_DIM`
(default 768 for `google/siglip2-base-patch16-224`), `OPENPHOTO_LABEL_THRESHOLD` (only store
label scores at or above this; default stores all).
