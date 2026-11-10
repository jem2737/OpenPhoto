import json
import os

import numpy as np
import pytest
from PIL import Image

import main as cli
from database.config import Config
from database.db import SchemaMismatch
from database.photo_db import PhotoDB, to_vector

DIM = 768


def make_photos(folder, n=4):
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(n):
        p = folder / f"img{i}.jpg"
        Image.new("RGB", (40 + i, 30), (i * 40, 0, 0)).save(p)
        paths.append(p)
    return paths


def rand_vec(seed):
    return np.random.default_rng(seed).standard_normal(DIM).astype(np.float32)


@pytest.fixture
def cfg(tmp_path):
    return Config(db_path=tmp_path / "test.db", model_name="test-model", embedding_dim=DIM)


@pytest.fixture
def db(cfg):
    with PhotoDB(cfg) as d:
        yield d


def test_scan_records_metadata_with_empty_embeddings(db, tmp_path):
    make_photos(tmp_path / "photos")
    (tmp_path / "photos" / "notes.txt").write_text("not an image")
    r = db.scan_folder(tmp_path / "photos")
    assert (r.added, r.updated, r.unchanged, r.failed) == (4, 0, 0, 0)

    s = db.stats()
    assert s["photos"] == 4 and s["embedded"] == 0 and s["pending"] == 4
    photo = db.get_photo(str(tmp_path / "photos" / "img1.jpg"))
    assert (photo["width"], photo["height"]) == (41, 30)
    assert len(photo["sha256"]) == 64 and photo["embedded_at"] is None


def test_rescan_skips_unchanged_and_resets_edited(db, tmp_path):
    paths = make_photos(tmp_path / "photos")
    db.scan_folder(tmp_path / "photos")
    db.add_embeddings({str(p): rand_vec(i) for i, p in enumerate(paths)})
    assert db.stats()["pending"] == 0

    Image.new("RGB", (99, 99)).save(paths[0])
    os.utime(paths[0], (1, 1))  # make sure mtime differs
    r = db.scan_folder(tmp_path / "photos")
    assert (r.added, r.updated, r.unchanged) == (0, 1, 3)
    assert db.pending() == [(db.photo_id(str(paths[0])), str(paths[0].resolve()))]


def test_corrupt_image_still_recorded(db, tmp_path):
    folder = tmp_path / "photos"
    folder.mkdir()
    (folder / "broken.jpg").write_bytes(b"not really a jpeg")
    r = db.scan_folder(folder)
    assert r.added == 1
    assert db.get_photo(str(folder / "broken.jpg"))["width"] is None


def test_exif_date_and_rotation(db, tmp_path):
    p = tmp_path / "rot.jpg"
    img = Image.new("RGB", (60, 20))
    exif = Image.Exif()
    exif[0x0112] = 6  # rotated 90 degrees
    exif.get_ifd(0x8769)[0x9003] = "2024:07:04 12:30:00"
    img.save(p, exif=exif)
    db.add_photo(p)
    photo = db.get_photo(str(p))
    assert (photo["width"], photo["height"]) == (20, 60)
    assert photo["taken_at"] == "2024-07-04T12:30:00"


def test_add_embeddings_accepts_paths_ids_and_torch(db, tmp_path):
    paths = make_photos(tmp_path / "photos", 3)
    db.scan_folder(tmp_path / "photos")
    pid = db.photo_id(str(paths[0]))

    db.add_embedding(pid, rand_vec(0).tolist())          # by id, list
    db.add_embeddings({paths[1]: rand_vec(1)})          # by Path, numpy
    torch = pytest.importorskip("torch")
    db.add_embeddings({str(paths[2]): torch.tensor(rand_vec(2)).half()})  # fp16 tensor

    assert db.stats()["embedded"] == 3
    stored = db.get_embedding(pid)
    assert np.allclose(stored, to_vector(rand_vec(0)), atol=1e-6)
    assert abs(np.linalg.norm(stored) - 1) < 1e-5


def test_add_embedding_for_unscanned_path_records_it(db, tmp_path):
    (p,) = make_photos(tmp_path / "new", 1)
    pid = db.add_embedding(str(p), rand_vec(5))
    assert db.get_photo(pid)["path"] == str(p.resolve())


def test_bad_embeddings_rejected_and_nothing_written(db, tmp_path):
    paths = make_photos(tmp_path / "photos", 2)
    db.scan_folder(tmp_path / "photos")
    with pytest.raises(ValueError):
        db.add_embeddings({str(paths[0]): rand_vec(0), str(paths[1]): np.zeros(10)})
    assert db.stats()["embedded"] == 0
    with pytest.raises(ValueError):
        db.add_embedding(str(paths[0]), np.zeros(DIM))


def test_similar_orders_by_cosine(db, tmp_path):
    paths = make_photos(tmp_path / "photos", 4)
    db.scan_folder(tmp_path / "photos")
    base = rand_vec(0)
    noise = rand_vec(99)
    db.add_embeddings({
        str(paths[0]): base,
        str(paths[1]): base + 0.1 * noise,   # very close
        str(paths[2]): base + 1.0 * noise,   # less close
        str(paths[3]): -base,                # opposite
    })
    hits = db.similar(str(paths[0]), k=3)
    assert [h.path for h in hits] == [str(p.resolve()) for p in paths[1:]]
    assert hits[0].score > hits[1].score > hits[2].score
    assert hits[2].score == pytest.approx(-1, abs=1e-4)

    with pytest.raises(LookupError):
        db.similar("does-not-exist.jpg")


def test_similar_needs_embedding(db, tmp_path):
    (p,) = make_photos(tmp_path / "photos", 1)
    db.scan_folder(tmp_path / "photos")
    with pytest.raises(LookupError, match="no embedding"):
        db.similar(str(p))


def test_labels_and_classify(db, tmp_path):
    paths = make_photos(tmp_path / "photos", 3)
    db.scan_folder(tmp_path / "photos")
    dog, cat = rand_vec(10), rand_vec(11)
    db.add_embeddings({str(paths[0]): dog + 0.2 * rand_vec(1),
                       str(paths[1]): cat + 0.2 * rand_vec(2),
                       str(paths[2]): rand_vec(3)})

    # seeded defaults exist with empty embeddings
    assert {"dog", "cat"} <= {l.name for l in db.labels_missing_embeddings()}
    r = db.classify()
    assert r["labels"] == 0 and "dog" in r["skipped_labels"]

    db.set_label_embedding("dog", dog)
    db.set_label_embedding("Cat", cat)
    r = db.classify()
    assert r == {"labels": 2, "photos": 3, "skipped_labels": r["skipped_labels"]}

    assert db.tagged("dog")[0].path == str(paths[0].resolve())
    assert db.tagged("cat")[0].path == str(paths[1].resolve())
    assert db.photo_labels(str(paths[0]))[0]["label"] == "dog"
    assert len(db.tagged("dog", min_score=0.9)) == 1

    # changing a prompt clears that label's embedding and scores
    db.add_label("dog", "a photo of a puppy")
    assert db.tagged("dog") == []
    assert any(l.name == "dog" for l in db.labels_missing_embeddings())

    assert db.remove_label("cat") and db.tagged("cat") == []
    with pytest.raises(LookupError):
        db.set_label_embedding("nope", dog)


def test_prune_removes_deleted_files(db, tmp_path):
    paths = make_photos(tmp_path / "photos", 2)
    db.scan_folder(tmp_path / "photos")
    db.add_embeddings({str(p): rand_vec(i) for i, p in enumerate(paths)})
    paths[0].unlink()
    assert db.prune() == 1
    assert db.stats()["photos"] == 1
    assert db.conn.execute("SELECT COUNT(*) FROM photo_vec").fetchone()[0] == 1


def test_pending_batches(db, tmp_path):
    make_photos(tmp_path / "photos", 5)
    db.scan_folder(tmp_path / "photos")
    batches = list(db.pending_batches(2))
    assert [len(b) for b in batches] == [2, 2, 1]
    for batch in db.pending_batches(2):  # writing while iterating is fine
        db.add_embeddings({pid: rand_vec(pid) for pid, _ in batch})
    assert db.stats()["pending"] == 0


def test_model_mismatch_refused(cfg):
    PhotoDB(cfg).close()
    other = Config(db_path=cfg.db_path, model_name="other-model", embedding_dim=512)
    with pytest.raises(SchemaMismatch):
        PhotoDB(other)


def test_cli_end_to_end(tmp_path, monkeypatch, capsys):
    make_photos(tmp_path / "photos", 3)
    monkeypatch.setenv("OPENPHOTO_MODEL", "test-model")
    dbp = str(tmp_path / "cli.db")

    assert cli.main(["--db", dbp, "scan", str(tmp_path / "photos")]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "stats"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["photos"] == 3 and stats["pending"] == 3

    assert cli.main(["--db", dbp, "similar", "1"]) == 1  # no embedding yet -> clean error
    assert "no embedding" in capsys.readouterr().err

    with PhotoDB(Config(db_path=tmp_path / "cli.db", model_name="test-model")) as db:
        db.add_embeddings({pid: rand_vec(pid) for pid, _ in db.pending()})
    assert cli.main(["--db", dbp, "--json", "similar", "1", "-k", "2"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2

    assert cli.main(["--db", dbp, "labels", "add", "christmas tree"]) == 0
    assert cli.main(["--db", dbp, "classify"]) == 0
    assert cli.main(["--db", dbp, "show", "1"]) == 0
    assert cli.main(["--db", dbp, "scan", str(tmp_path / "missing")]) == 1
