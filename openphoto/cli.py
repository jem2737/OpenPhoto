"""OpenPhoto: index photos and search them by text. Run `python -m openphoto -h`."""
import argparse
import logging
import os
import socket
import sqlite3
import sys
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from traceback import walk_tb
from typing import Optional

from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

from openphoto.database.config import Config
from openphoto.database.photo_db import check_folder
from openphoto.database.repository import MAX_K
from openphoto import Hit, IndexSummary, OpenPhoto, OpenPhotoError, Progress
from openphoto.errors import NotEnoughSpace
from openphoto.importer import ImportSummary
from openphoto.security import api_key, client_networks, is_loopback, key_problem
from openphoto.service import default_embedder_factory
from openphoto.settings import apply_settings, config_dir

log = logging.getLogger(__name__)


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

def _embedding_progress(progress: ExitStack):
    bar = None

    def on_progress(event: Progress) -> None:
        nonlocal bar
        if bar is None:
            bar = progress.enter_context(tqdm(total=event.total, unit="photo", desc="embedding"))
        else:
            bar.update(event.done - bar.n)
            bar.set_postfix(failed=event.failed)

    return on_progress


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
            def on_scan(scan: IndexSummary) -> None:
                pruning = ("pruning skipped: more than half the files are missing" if scan.prune_skipped
                           else f"{scan.removed} missing removed")
                print(f"scan: {scan.added} new, {scan.updated} changed, {scan.unchanged} unchanged, "
                      f"{scan.failed} failed, {scan.with_metadata} with Takeout metadata, "
                      f"{scan.duplicates} duplicates (not embedded), {pruning}", flush=True)

            summary = app.index(folder, _embedding_progress(progress), on_scan=on_scan)

        print(f"done: {summary.embedded} embedded, {summary.failed_embed} failed", flush=True)
        print(asdict(app.stats()), flush=True)
    return 0


def _print_import_summary(summary: ImportSummary) -> None:
    line = (f"copied {summary.copied}, already in library {summary.already_in_library}, "
            f"duplicates in folder {summary.duplicates_in_folder}, in trash {summary.in_trash}, "
            f"not photos {summary.not_photos}, failed {summary.failed}")
    if summary.skipped_links:
        line += f", skipped links {summary.skipped_links}"
    print(line, flush=True)


def cmd_import(args) -> int:
    try:
        cfg = load_config(args)
        with OpenPhoto(cfg, embedder_factory=lambda _: make_embedder(cfg)) as app, logging_redirect_tqdm():
            with ExitStack() as progress:
                bar = None

                def on_copy(done, total):
                    nonlocal bar
                    if bar is None:
                        bar = progress.enter_context(tqdm(total=total, unit="photo", desc="copying"))
                    bar.update(done - bar.n)

                summary = app.import_folder(args.folder, on_copy)

            _print_import_summary(summary)
            if not args.no_embed:
                with ExitStack() as progress:
                    app.embed_pending(_embedding_progress(progress))
    except NotEnoughSpace as exc:
        summary = getattr(exc, "summary", None)
        if summary is not None:
            _print_import_summary(summary)
        raise
    except OpenPhotoError:
        raise
    except Exception as exc:
        if log.isEnabledFor(logging.DEBUG):
            # Exception messages can include private file paths.
            frames = "\n".join(
                f"  {frame.f_globals.get('__name__', '<unknown>')}.{frame.f_code.co_name}, line {line}"
                for frame, line in walk_tb(exc.__traceback__)
            )
            log.debug("Unexpected import error (%s)\nTraceback (most recent call last):\n%s",
                      type(exc).__name__, frames)
        raise OpenPhotoError("could not complete import") from None
    except KeyboardInterrupt:
        raise OpenPhotoError("import interrupted") from None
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

    try:
        networks = client_networks(os.environ.get("OPENPHOTO_ALLOW_CLIENTS", ""))
    except ValueError:
        print("error: OPENPHOTO_ALLOW_CLIENTS must contain valid IP networks", file=sys.stderr)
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
    os.environ["OPENPHOTO_HOST"] = host
    os.environ["OPENPHOTO_PORT"] = str(port)
    if networks and host == "0.0.0.0" and socket.has_dualstack_ipv6():
        # A dual-stack socket keeps selected IPv6 interfaces reachable from the same port.
        with socket.create_server(("::", port), family=socket.AF_INET6, dualstack_ipv6=True) as listener:
            config = uvicorn.Config("openphoto.server:app", host=host, port=port, proxy_headers=False)
            server = uvicorn.Server(config)
            server.run(sockets=[listener])
            if not server.started:
                return 1
    else:
        options = {"proxy_headers": False} if networks else {}
        uvicorn.run("openphoto.server:app", host=host, port=port, workers=1, **options)
    return 0


def cmd_setup(args) -> int:
    from openphoto.database.config import ConfigError

    if args.db is not None:
        raise ConfigError("openphoto setup uses the configured database. Do not pass --db.")
    if args.update:
        from openphoto.setup_update import run_update

        return run_update()
    from openphoto.setup_wizard import run_setup

    return run_setup()


def cmd_managed_service(args) -> int:
    if args.command == "key":
        key = api_key()
        if key is None:
            print("No access key is configured.")
            return 1
        print(key)
        return 0
    if args.command == "status":
        from openphoto.setup_update import show_status

        return show_status()
    from openphoto.system_service import service_command

    if args.command == "logs":
        return service_command(args.command)
    from openphoto.setup_wizard import setup_lock

    with setup_lock(config_dir()):
        return service_command(args.command)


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

    p = sub.add_parser("import", help="copy photos into the photo storage folder")
    p.add_argument("folder", metavar="FOLDER", help="source photo folder")
    p.add_argument("--no-embed", action="store_true", help="leave copied photos pending")
    p.set_defaults(func=cmd_import)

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
    p = sub.add_parser("setup", help="configure OpenPhoto and its user service")
    p.add_argument("--update", action="store_true", help="reinstall and upgrade an existing setup")
    p.set_defaults(func=cmd_setup)

    for command, help_text in (
        ("status", "show the service address, model and indexing status"),
        ("start", "start the OpenPhoto user service"),
        ("stop", "stop the OpenPhoto user service"),
        ("restart", "restart the OpenPhoto user service"),
        ("logs", "follow the OpenPhoto user service journal"),
        ("key", "print the configured access key"),
    ):
        sub.add_parser(command, help=help_text).set_defaults(func=cmd_managed_service)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)  # bad usage: argparse prints usage and exits with 2
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    try:
        if args.command not in {"setup", "start", "stop", "restart", "logs"}:
            apply_settings()
        return args.func(args)
    # User errors get one line, no traceback. Not all RuntimeErrors: that would hide CUDA errors.
    except (OpenPhotoError, OSError, sqlite3.DatabaseError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
