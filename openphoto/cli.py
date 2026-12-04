"""OpenPhoto: index photos and search them by text. Run `python -m openphoto -h`."""
import argparse
import logging
import os
import sqlite3
import sys
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

from openphoto.database.config import Config
from openphoto.database.photo_db import check_folder
from openphoto.database.repository import MAX_K
from openphoto import Hit, IndexSummary, OpenPhoto, OpenPhotoError, Progress
from openphoto.security import api_key, is_loopback, key_problem
from openphoto.service import default_embedder_factory


# ---------------------------------------------------------------- CLI helpers

def make_embedder(cfg: Config):
    """Load the configured model. Tests replace this function with a fake embedder."""
    return default_embedder_factory(cfg)


def load_config(args) -> Config:
    """Config from the OPENPHOTO_* environment, with --db taking precedence over OPENPHOTO_DB."""
    if args.db:
        return Config(db_path=Path(args.db).expanduser())
    return Config()


def print_hits(hits: list[Hit]) -> None:
    if not hits:
        print("no matching photos (is anything embedded yet? try `stats`)")
        return
    for rank, hit in enumerate(hits, 1):
        print(f"{rank:>3}  {hit.score:.3f}  {hit.taken_at or '-'}  {hit.path}")


# ---------------------------------------------------------------- commands

def cmd_index(args) -> int:
    cfg = load_config(args)
    folder = args.photos or cfg.photo_dir
    if not folder:
        print("error: no photo folder: pass --photos DIR or set OPENPHOTO_PHOTOS", file=sys.stderr)
        return 1
    folder = check_folder(folder)  # Reject bad paths before creating the database.
    db_path = cfg.db_path.resolve()
    new_database = not db_path.exists()
    with OpenPhoto(cfg, embedder_factory=lambda _: make_embedder(cfg)) as app:
        suffix = " (new)" if new_database else ""
        print(f"database: {db_path}{suffix}", flush=True)
        with logging_redirect_tqdm(), ExitStack() as progress:
            bar = None

            def on_scan(scan: IndexSummary) -> None:
                print(f"scan: {scan.added} new, {scan.updated} changed, {scan.unchanged} unchanged, "
                      f"{scan.failed} failed, {scan.with_metadata} with Takeout metadata, "
                      f"{scan.duplicates} duplicates (not embedded)", flush=True)

            def on_progress(event: Progress) -> None:
                nonlocal bar
                if bar is None:
                    bar = progress.enter_context(tqdm(total=event.total, unit="photo", desc="embedding"))
                else:
                    bar.update(event.done - bar.n)
                    bar.set_postfix(failed=event.failed)

            summary = app.index(folder, on_progress, on_scan=on_scan)

        print(f"done: {summary.embedded} embedded, {summary.failed_embed} failed", flush=True)
        print(asdict(app.stats()), flush=True)
    return 0


def require_db(cfg: Config) -> None:
    """Read-only commands must not create a database (and its folders) from a mistyped --db."""
    if not cfg.db_path.is_file():
        raise FileNotFoundError(f"database not found: {cfg.db_path} (run 'index' first)")


def cmd_search(args) -> int:
    cfg = load_config(args)
    require_db(cfg)
    with OpenPhoto(cfg, embedder_factory=lambda _: make_embedder(cfg)) as app:
        print_hits(app.search(args.query, k=args.k))
    return 0


def cmd_similar(args) -> int:
    # No model here: the query photo's stored embedding is the query vector.
    cfg = load_config(args)
    require_db(cfg)
    with OpenPhoto(cfg) as app:
        print_hits(app.similar(args.ref, k=args.k))
    return 0


def cmd_stats(args) -> int:
    cfg = load_config(args)
    require_db(cfg)
    with OpenPhoto(cfg) as app:
        for key, value in asdict(app.stats()).items():
            print(f"{key}: {value}")
    return 0


def cmd_serve(args) -> int:
    host = args.host if args.host is not None else os.environ.get("OPENPHOTO_HOST", "").strip() or "127.0.0.1"
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    port_value = args.port if args.port is not None else os.environ.get("OPENPHOTO_PORT", "").strip() or "8000"
    try:
        port = int(port_value)
    except ValueError:
        port = None
    if port is None or not 1 <= port <= 65535:
        print("error: --port or OPENPHOTO_PORT must be an integer from 1 to 65535", file=sys.stderr)
        return 2

    local = is_loopback(host)
    key = api_key()
    if key is None and not local:
        print("error: set OPENPHOTO_API_KEY to bind to a network host", file=sys.stderr)
        return 2
    if key is not None and (problem := key_problem(key)):
        print(f'error: OPENPHOTO_API_KEY {problem}. Generate a key with '
              'python3 -c "import secrets; print(secrets.token_urlsafe(32))"', file=sys.stderr)
        return 2

    import uvicorn

    if args.db is not None:
        os.environ["OPENPHOTO_DB"] = str(Path(args.db).expanduser())
    if local and host.lower() not in ("127.0.0.1", "localhost", "::1"):
        allowed_hosts = os.environ.get("OPENPHOTO_ALLOWED_HOSTS", "")
        if host.lower() not in (value.strip().lower() for value in allowed_hosts.split(",")):
            os.environ["OPENPHOTO_ALLOWED_HOSTS"] = f"{allowed_hosts},{host}" if allowed_hosts.strip() else host

    url_host = f"[{host}]" if ":" in host else host
    mode = "local only" if local else "network"
    if key is not None:
        mode += ", API key required"
    print(f"OpenPhoto ({mode}) http://{url_host}:{port}/api/v1/docs", flush=True)
    uvicorn.run("openphoto.server:app", host=host, port=port, workers=1)
    return 0


def _positive_int(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {n}")
    if n > MAX_K:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_K}, got {n}")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openphoto", description="Index photos and search them by text.")
    parser.add_argument(
        "--db", metavar="PATH",
        help="database file (default: $OPENPHOTO_DB, then openphoto/openphoto.db under "
             "$XDG_DATA_HOME or ~/.local/share)",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("index", help="scan a folder and embed new or changed photos")
    p.add_argument("--photos", metavar="DIR", help="photo folder (default: $OPENPHOTO_PHOTOS)")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("search", help="find photos matching a text description")
    p.add_argument("query", help='e.g. "a beach at sunset"')
    p.add_argument("-k", type=_positive_int, default=10, help="number of results (default 10)")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("similar", help="find photos that look like an indexed photo")
    p.add_argument("ref", metavar="PATH_OR_ID", help="a photo's path or its database id")
    p.add_argument("-k", type=_positive_int, default=10, help="number of results (default 10)")
    p.set_defaults(func=cmd_similar)

    p = sub.add_parser("stats", help="show database counts")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("serve", help="start the photo-search HTTP API")
    p.add_argument("--host", help="bind address (default: $OPENPHOTO_HOST or 127.0.0.1)")
    p.add_argument("--port", help="bind port (default: $OPENPHOTO_PORT or 8000)")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)  # bad usage: argparse prints usage and exits with 2
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    try:
        return args.func(args)
    # User errors get one line, no traceback. Not all RuntimeErrors: that would hide CUDA errors.
    except (OpenPhotoError, OSError, sqlite3.DatabaseError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
