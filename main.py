"""OpenPhoto command line (database side; the ML model is not run from here).

    python main.py scan /home/open-photo/Photos   # record photos in the DB (embeddings empty for now)
    python main.py stats                          # how many photos, how many still need embeddings
    python main.py pending                        # list photos waiting for the model
    python main.py similar 42                     # photos most like photo #42 (or a path)
    python main.py labels list                    # classification labels
    python main.py labels add "christmas tree"
    python main.py classify                       # score embedded photos against labels
    python main.py tagged dog --min 0.1
    python main.py show 42                        # one photo's metadata + top labels
    python main.py prune                          # forget photos whose files were deleted

The model stores its output through database.photo_db.PhotoDB (add_embeddings,
set_label_embedding); see that module's docstring.
Database location: --db or OPENPHOTO_DB (default ./openphoto.db).
"""
import argparse
import json
import logging
import sys
from pathlib import Path

from database.config import Config
from database.db import SchemaMismatch
from database.photo_db import PhotoDB


def _print_hits(hits, as_json):
    if as_json:
        print(json.dumps([h.to_dict() for h in hits], indent=2))
    elif not hits:
        print("no results")
    else:
        for h in hits:
            print(f"{h.score:7.4f}  #{h.id:<6} {h.path}")


def build_parser():
    ap = argparse.ArgumentParser(prog="openphoto", description="OpenPhoto photo database")
    ap.add_argument("--db", help="database file (overrides OPENPHOTO_DB)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="record all photos under a folder (new/changed files only)")
    p.add_argument("folder")

    sub.add_parser("stats", help="database summary")

    p = sub.add_parser("pending", help="photos that still need an embedding from the model")
    p.add_argument("-n", type=int, default=None, help="max rows")

    p = sub.add_parser("similar", help="photos most similar to an embedded photo (id or path)")
    p.add_argument("photo")
    p.add_argument("-k", type=int, default=20)

    p = sub.add_parser("show", help="one photo's details and top labels")
    p.add_argument("photo")

    p = sub.add_parser("labels", help="manage classification labels")
    lsub = p.add_subparsers(dest="action", required=True)
    lsub.add_parser("list")
    la = lsub.add_parser("add")
    la.add_argument("name")
    la.add_argument("--prompt", help='text the model embeds for this label (default: "a photo of <name>")')
    lr = lsub.add_parser("remove")
    lr.add_argument("name")

    sub.add_parser("classify", help="score embedded photos against labels that have embeddings")

    p = sub.add_parser("tagged", help="photos with a label, best match first")
    p.add_argument("label")
    p.add_argument("--min", type=float, default=0.0, help="minimum cosine score")
    p.add_argument("-n", type=int, default=100)

    sub.add_parser("prune", help="remove photos whose files no longer exist")
    return ap


def run(args) -> int:
    cfg = Config()
    if args.db:
        cfg.db_path = Path(args.db).expanduser()
    out_json = args.json

    with PhotoDB(cfg) as db:
        if args.cmd == "scan":
            def progress(r):
                print(f"\rnew {r.added}  updated {r.updated}  unchanged {r.unchanged}  failed {r.failed}",
                      end="", file=sys.stderr, flush=True)

            r = db.scan_folder(args.folder, progress=None if out_json else progress)
            if out_json:
                print(json.dumps(r.to_dict(), indent=2))
            else:
                print(f"\rnew {r.added}  updated {r.updated}  unchanged {r.unchanged}  failed {r.failed}",
                      file=sys.stderr)
                for f in r.failed_paths:
                    print(f"  failed: {f}", file=sys.stderr)

        elif args.cmd == "stats":
            s = db.stats()
            if out_json:
                print(json.dumps(s, indent=2))
            else:
                for k, v in s.items():
                    print(f"{k + ':':<24}{v}")

        elif args.cmd == "pending":
            rows = db.pending(args.n)
            if out_json:
                print(json.dumps([{"id": i, "path": p} for i, p in rows], indent=2))
            else:
                for i, p in rows:
                    print(f"#{i:<6} {p}")

        elif args.cmd == "similar":
            _print_hits(db.similar(args.photo, args.k), out_json)

        elif args.cmd == "show":
            photo = db.get_photo(args.photo)
            if photo is None:
                raise LookupError(f"photo not in database: {args.photo}")
            photo["labels"] = db.photo_labels(photo["id"])
            if out_json:
                print(json.dumps(photo, indent=2))
            else:
                for k, v in photo.items():
                    if k != "labels":
                        print(f"{k + ':':<13}{v}")
                print("labels:" + ("" if photo["labels"] else "       (none yet)"))
                for l in photo["labels"]:
                    print(f"  {l['score']:7.4f}  {l['label']}")

        elif args.cmd == "labels":
            if args.action == "list":
                labels = db.labels()
                if out_json:
                    print(json.dumps([{"id": l.id, "name": l.name, "prompt": l.prompt,
                                       "has_embedding": l.embedding is not None} for l in labels], indent=2))
                else:
                    for l in labels:
                        mark = "" if l.embedding is not None else "  (no embedding yet)"
                        print(f"{l.name:<16} {l.prompt}{mark}")
            elif args.action == "add":
                db.add_label(args.name, args.prompt)
                print(f"added {args.name!r} (needs a text embedding from the model before classify uses it)")
            elif args.action == "remove":
                if not db.remove_label(args.name):
                    raise LookupError(f"no label {args.name!r}")
                print("removed")

        elif args.cmd == "classify":
            r = db.classify()
            if out_json:
                print(json.dumps(r, indent=2))
            else:
                print(f"scored {r['photos']} photo(s) against {r['labels']} label(s)")
                if r["skipped_labels"]:
                    print(f"skipped {len(r['skipped_labels'])} label(s) with no embedding yet", file=sys.stderr)

        elif args.cmd == "tagged":
            _print_hits(db.tagged(args.label, args.min, args.n), out_json)

        elif args.cmd == "prune":
            print(f"removed {db.prune()} missing photo(s)")
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        return run(args)
    except (LookupError, NotADirectoryError, SchemaMismatch, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
