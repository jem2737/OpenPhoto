"""FastAPI entry point for a single OpenPhoto service."""

import asyncio
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from html import escape
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import perf_counter
from typing import Annotated, Callable

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
from pydantic import BaseModel, BeforeValidator, Field, TypeAdapter, ValidationError
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (
    __version__,
    AlbumNotFound,
    FolderNotAllowed,
    IndexBusy,
    InvalidArgument,
    InvalidFolder,
    NotEmbedded,
    OpenPhoto,
    OpenPhotoError,
    PhotoInTrash,
    PhotoNotFound,
    SchemaMismatch,
)
from .errors import (
    FileTooLarge, KeyNotChangeable, NotEnoughSpace, NotInTrash, SettingLocked, SettingsUnreadable, SettingsWriteFailed,
    StorageNotConfigured, UnreadableImage, UnsupportedFile,
)
from .routes_library import PhotoId, _SQLITE_MAX_ID, _SQLITE_MIN_ID, _integer_id, build_library_router
from .security import api_key, bearer_matches, client_allowed, client_networks, is_loopback, key_problem
from .settings import current_trash_days
from .webui import UI_HEADERS, WEB_DIR, mount_web_ui, route_path

log = logging.getLogger(__name__)

register_heif_opener()

API_PREFIX = "/api/v1"
_SWAGGER_CDN = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
_SWAGGER_JS_SRI = "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
_SWAGGER_CSS_SRI = "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc"
_DOCS_CSP = (
    f"default-src 'none'; script-src 'self' {_SWAGGER_CDN}/swagger-ui-bundle.js; "
    f"style-src 'self' {_SWAGGER_CDN}/swagger-ui.css 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)

_DOCS_INIT = """
window.addEventListener("DOMContentLoaded", () => {
    const target = document.getElementById("swagger-ui");
    SwaggerUIBundle({
        url: target.dataset.openapiUrl,
        dom_id: "#swagger-ui",
        layout: "BaseLayout",
        deepLinking: true,
        showExtensions: true,
        showCommonExtensions: true,
        validatorUrl: null,
        presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
    });
});
"""

_ERRORS = {
    InvalidFolder: (400, "invalid_folder"),
    FolderNotAllowed: (403, "folder_not_allowed"),
    PhotoNotFound: (404, "photo_not_found"),
    AlbumNotFound: (404, "album_not_found"),
    NotEmbedded: (409, "not_embedded"),
    PhotoInTrash: (409, "photo_in_trash"),
    NotInTrash: (409, "not_in_trash"),
    StorageNotConfigured: (409, "storage_not_configured"),
    SettingLocked: (409, "setting_locked"),
    KeyNotChangeable: (409, "key_not_configured"),
    IndexBusy: (409, "index_busy"),
    InvalidArgument: (422, "invalid_request"),
    UnreadableImage: (422, "unreadable_image"),
    UnsupportedFile: (422, "unsupported_file"),
    FileTooLarge: (413, "file_too_large"),
    NotEnoughSpace: (507, "not_enough_space"),
    SchemaMismatch: (500, "schema_mismatch"),
    SettingsUnreadable: (500, "settings_unreadable"),
    SettingsWriteFailed: (500, "settings_write_failed"),
}
_DISK_SIZES = {256, 1600}
_MEMORY_CACHE_BYTES = 32 * 1024 * 1024
_DISK_CACHE_WRITE_LOCK = Lock()


PhotoRef = Annotated[int, BeforeValidator(_integer_id), Query(ge=_SQLITE_MIN_ID, le=_SQLITE_MAX_ID)]
HitCount = Annotated[int, Query(ge=1, le=200)]
_hit_count = TypeAdapter(HitCount)


class IndexRequest(BaseModel):
    folder: str = Field(min_length=1)


def _exact_values(name: str) -> list[str]:
    values = (value.strip() for value in os.environ.get(name, "").split(","))
    return [value for value in values if value and "*" not in value and value != "null"]


def _error_response(
    status: int, code: str, message: str, headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


def _handle_error(_request: Request, exc: Exception) -> JSONResponse:
    headers = None
    if isinstance(exc, RequestValidationError):
        first = exc.errors()[0]
        location = ".".join(map(str, first["loc"]))
        status, code, message = 422, "invalid_request", f"{location}: {first['msg']}"
    elif isinstance(exc, HTTPException) and exc.status_code < 500:
        status, headers = exc.status_code, exc.headers
        code = {401: "unauthorized", 404: "not_found", 405: "method_not_allowed"}.get(status, "invalid_request")
        message = str(exc.detail)
    else:
        for error, (status, code) in _ERRORS.items():
            if isinstance(exc, error):
                code = getattr(exc, "code", None) or code
                message = str(exc)
                break
        else:
            log.error("OpenPhoto request failed", exc_info=exc)
            status, code, message = 500, "internal", "internal server error"
    response = _error_response(status, code, message, headers)
    # The server error handler can run outside the UI headers middleware.
    if status >= 500 and not route_path(_request.scope).startswith("/api/"):
        response.headers.update(UI_HEADERS)
    return response


def _page(
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    k: str | None = None,
) -> tuple[int, int]:
    if limit is None:
        try:
            limit = 60 if k is None else _hit_count.validate_python(k)
        except ValidationError as exc:
            raise InvalidArgument("k must be an integer between 1 and 200") from exc
    if offset + limit > 1000:
        raise InvalidArgument("offset + limit must be at most 1000")
    return offset, limit


def _hit_page(hits, offset: int, limit: int, started: float) -> dict:
    return {
        "hits": [asdict(hit) for hit in hits[offset:offset + limit]],
        "offset": offset,
        "limit": limit,
        "has_more": len(hits) > offset + limit,
        "took_ms": int((perf_counter() - started) * 1000),
    }


def _make_thumbnail(path: Path, size: int, photo_id: int) -> bytes:
    try:
        with Image.open(path) as image:
            image.draft("RGB", (size * 2, size * 2))
            thumbnail = ImageOps.exif_transpose(image)
            thumbnail.thumbnail((size, size))
            output = BytesIO()
            thumbnail.convert("RGB").save(output, format="JPEG")
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise PhotoNotFound(f"photo file not found: {photo_id}") from exc
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise UnreadableImage("could not read photo as an image") from exc
    return output.getvalue()


def _disk_thumbnail(cache_dir: Path, path: Path, size: int, photo_id: int, mtime: int) -> bytes:
    cache_path = cache_dir / f"{photo_id}-{size}-{mtime}.jpg"
    try:
        return cache_path.read_bytes()
    except OSError:
        pass
    content = _make_thumbnail(path, size, photo_id)
    temporary_path = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=cache_dir, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
        with _DISK_CACHE_WRITE_LOCK:
            # A request for an older version may finish after a newer one.
            if path.stat().st_mtime_ns == mtime:
                temporary_path.replace(cache_path)
                with suppress(OSError):
                    for stale in cache_dir.glob(f"{photo_id}-{size}-*.jpg"):
                        if stale != cache_path:
                            with suppress(OSError):
                                stale.unlink()
    except OSError:
        log.warning("Could not write thumbnail cache for photo %d", photo_id)
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)
    return content


def create_app(
    service_factory: Callable[[], OpenPhoto] = OpenPhoto, *,
    testing: bool = False,
    purge_interval: float = 3600,
) -> FastAPI:
    key = api_key()
    if key is not None and (problem := key_problem(key)):
        log.warning("OPENPHOTO_API_KEY %s", problem)
    networks = client_networks(os.environ.get("OPENPHOTO_ALLOW_CLIENTS", ""))
    thumbnail_cache_lock = Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cache_dir = Path(os.environ.get("OPENPHOTO_THUMB_CACHE", "~/.cache/openphoto/thumbs")).expanduser()
        if not cache_dir.is_absolute():
            raise ValueError("OPENPHOTO_THUMB_CACHE must be an absolute path after expanding ~")
        app.state.thumbnail_cache_dir = cache_dir.resolve()
        app.state.thumbnail_cache = OrderedDict()
        app.state.thumbnail_cache_bytes = 0
        app.state.schema_error = None
        try:
            service = app.state.photos = service_factory()
        except SchemaMismatch as exc:
            app.state.schema_error = str(exc)
            yield
            return

        async def purge_once():
            try:
                await asyncio.to_thread(service.purge_trash, current_trash_days(), app.state.thumbnail_cache_dir)
            except Exception as exc:
                log.warning("Trash purge failed (%s)", type(exc).__name__)

        async def purge_loop():
            if service._cfg.storage_dir is None:
                log.info("Trash purge skipped because photo storage is not configured")
                return
            while True:
                run = asyncio.create_task(purge_once())
                try:
                    await asyncio.shield(run)
                except asyncio.CancelledError:
                    # Cancelling to_thread does not stop the worker. Let its transaction finish.
                    await run
                    raise
                await asyncio.sleep(purge_interval)

        purge_task = None
        try:
            if not service.has_allowed_roots:
                log.warning("OPENPHOTO_ROOTS is unset or empty. HTTP indexing and folder browsing are disabled.")
            if os.environ.get("OPENPHOTO_WARM_UP") == "1":
                service.start_warm_up()
            purge_task = asyncio.create_task(purge_loop())
            yield
        finally:
            if purge_task is not None:
                purge_task.cancel()
                with suppress(asyncio.CancelledError):
                    await purge_task
            await asyncio.to_thread(service.close)

    app = FastAPI(
        title="OpenPhoto",
        version=__version__,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=None,
        swagger_ui_oauth2_redirect_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.client_networks = networks
    # Middleware added later runs first, so the client-address and Host checks cover preflight too.
    origins = _exact_values("OPENPHOTO_CORS_ORIGINS")
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "If-None-Match"],
            expose_headers=["ETag", "Content-Disposition"],
        )
    if key is None or os.environ.get("OPENPHOTO_ALLOWED_HOSTS", "").strip():
        hosts = ["127.0.0.1", "localhost", "[::1]"]
        hosts.extend(
            f"[{host}]" if ":" in host and not host.startswith("[") else host
            for host in _exact_values("OPENPHOTO_ALLOWED_HOSTS") if host != "testserver"
        )
        if testing:
            hosts.append("testserver")
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)
    if key is None:
        @app.middleware("http")
        async def loopback_only(request: Request, call_next):
            client = request.client
            if client is not None and (is_loopback(client.host) or (testing and client.host == "testclient")):
                return await call_next(request)
            return _error_response(
                403,
                "remote_access_disabled",
                "remote access is disabled: set OPENPHOTO_API_KEY to allow other machines",
            )

    if networks:
        @app.middleware("http")
        async def allowed_client(request: Request, call_next):
            client = request.client
            if client is not None and client_allowed(client.host, networks):
                return await call_next(request)
            return _error_response(403, "client_not_allowed", "This network is not allowed.")

    for error in (OpenPhotoError, RequestValidationError, HTTPException, Exception):
        app.add_exception_handler(error, _handle_error)

    # POST /key replaces the live key. A server started without a key stays local-only.
    app.state.api_key = key

    class KeyProtectedRoute(APIRoute):
        def get_route_handler(self):
            handle = super().get_route_handler()
            if key is None:
                return handle

            # FastAPI parses the request body before resolving dependencies.
            async def check_key(request: Request) -> Response:
                if not bearer_matches(request.headers.get("Authorization"), app.state.api_key):
                    raise HTTPException(401, "valid Bearer access key required", headers={"WWW-Authenticate": "Bearer"})
                return await handle(request)

            return check_key

    def service() -> OpenPhoto:
        if app.state.schema_error is not None:
            raise SchemaMismatch(app.state.schema_error)
        return app.state.photos

    Photos = Annotated[OpenPhoto, Depends(service)]
    Page = Annotated[tuple[int, int], Depends(_page)]
    router = APIRouter(
        prefix=API_PREFIX,
        route_class=KeyProtectedRoute,
        dependencies=[Depends(HTTPBearer(auto_error=False))],
    )

    @app.get(f"{API_PREFIX}/health")
    def health(photos: Photos):
        return {"ok": True, "model": photos.model_state}

    @app.get(f"{API_PREFIX}/docs", include_in_schema=False)
    def docs(request: Request) -> HTMLResponse:
        prefix = escape(request.scope.get("root_path", "").rstrip("/") + API_PREFIX)
        return HTMLResponse(f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>OpenPhoto - Swagger UI</title>
    <script src="{prefix}/docs/init.js"></script>
    <script defer src="{_SWAGGER_CDN}/swagger-ui-bundle.js" integrity="{_SWAGGER_JS_SRI}" crossorigin="anonymous"></script>
    <link rel="stylesheet" href="{_SWAGGER_CDN}/swagger-ui.css" integrity="{_SWAGGER_CSS_SRI}" crossorigin="anonymous">
    <link rel="icon" href="data:,">
</head>
<body>
    <div id="swagger-ui" data-openapi-url="{prefix}/openapi.json"></div>
</body>
</html>
""", headers={"Content-Security-Policy": _DOCS_CSP})

    docs_script = (WEB_DIR / "js" / "boot.js").read_text(encoding="utf-8") + _DOCS_INIT

    @app.get(f"{API_PREFIX}/docs/init.js", include_in_schema=False)
    def docs_init() -> Response:
        return Response(docs_script, media_type="text/javascript")

    @router.post("/warm-up", status_code=202)
    def warm_up(photos: Photos):
        return {"model": photos.start_warm_up()}

    @router.get("/stats")
    def stats(photos: Photos):
        return asdict(photos.stats(include_index=True))

    @router.get("/search")
    def search(q: Annotated[str, Query(pattern=re.compile(r"\S"))], page: Page, photos: Photos):
        offset, limit = page
        started = perf_counter()
        hits = photos.search(q, k=offset + limit + 1)
        return {"query": q, **_hit_page(hits, offset, limit, started)}

    @router.get("/similar")
    def similar(ref: PhotoRef, page: Page, photos: Photos):
        offset, limit = page
        started = perf_counter()
        hits = photos.similar(ref, k=offset + limit + 1)
        return {"ref": ref, **_hit_page(hits, offset, limit, started)}

    @router.post("/index", status_code=202)
    def start_index(body: IndexRequest, photos: Photos):
        photos.start_index(body.folder, require_roots=True)
        return photos.index_status_detail()

    @router.get("/index/status")
    def index_status(photos: Photos):
        return photos.index_status_detail()

    @router.get("/photos/{id}")
    def photo(id: PhotoId, photos: Photos):
        return photos.get_photo(id, detail=True)

    @router.get("/photos/{id}/file", response_class=FileResponse)
    def original(id: PhotoId, photos: Photos, download: bool = False):
        path = photos.photo_file(id)
        return FileResponse(path, filename=path.name if download else None)

    @router.get("/photos/{id}/thumb", response_class=Response, responses={200: {"content": {"image/jpeg": {}}}})
    def thumb(id: PhotoId, request: Request, photos: Photos, size: int = 256):
        path = photos.photo_file(id)
        size = min(2048, max(64, size))
        try:
            mtime = path.stat().st_mtime_ns
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise PhotoNotFound(f"photo file not found: {id}") from exc
        cache_key = f"{id}-{size}-{mtime}"
        etag = f'"{cache_key}"'
        headers = {"Cache-Control": "private, max-age=86400", "ETag": etag}
        matches = request.headers.get("If-None-Match", "").split(",")
        if any(tag.strip().removeprefix("W/") in {etag, "*"} for tag in matches):
            return Response(status_code=304, headers=headers)

        if size in _DISK_SIZES:
            content = _disk_thumbnail(app.state.thumbnail_cache_dir, path, size, id, mtime)
        else:
            cache = app.state.thumbnail_cache
            with thumbnail_cache_lock:
                content = cache.get(cache_key)
                if content is not None:
                    cache.move_to_end(cache_key)
            if content is None:
                content = _make_thumbnail(path, size, id)
                if len(content) <= _MEMORY_CACHE_BYTES:
                    with thumbnail_cache_lock:
                        # Another request may have filled this entry during decoding.
                        previous = cache.pop(cache_key, b"")
                        cache[cache_key] = content
                        app.state.thumbnail_cache_bytes += len(content) - len(previous)
                        while app.state.thumbnail_cache_bytes > _MEMORY_CACHE_BYTES:
                            _, evicted = cache.popitem(last=False)
                            app.state.thumbnail_cache_bytes -= len(evicted)
        return Response(content, media_type="image/jpeg", headers=headers)

    @router.get("/folders")
    def folders(photos: Photos, path: Annotated[str | None, Query(min_length=1)] = None):
        return photos.folder_browser(path)

    build_library_router(router, Photos, app)
    app.include_router(router)
    mount_web_ui(app)
    return app


app = create_app()
