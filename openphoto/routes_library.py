"""HTTP routes for browsing and organizing the library."""
import errno
import hashlib
import logging
import os
import re
import secrets
from threading import Lock
from typing import Annotated, Literal

from fastapi import APIRouter, Body, FastAPI, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from . import __version__
from .database.config import ConfigError
from .errors import FileTooLarge, InvalidArgument, KeyNotChangeable, NotEnoughSpace
from .library import PAGE_DEFAULT, PAGE_MAX
from .netinfo import list_interfaces, server_addresses
from .power import read_power_watts
from .security import bearer_matches
from .settings import (effective_settings, filled_from_file, mark_filled_from_file, read_key, settings_write_failed,
                       update_settings, write_key)
from .uploads import BATCH_RE, check_upload_name

log = logging.getLogger(__name__)

_SQLITE_MIN_ID = -(2**63)
_SQLITE_MAX_ID = 2**63 - 1


def _integer_id(value):
    if isinstance(value, str) and not re.fullmatch(r"-?[0-9]+", value):
        raise ValueError("photo id must be an integer")
    return value


PhotoId = Annotated[int, BeforeValidator(_integer_id), Path(ge=_SQLITE_MIN_ID, le=_SQLITE_MAX_ID)]
AlbumId = Annotated[int, BeforeValidator(_integer_id), Path(ge=1)]
PageLimit = Annotated[int, Query(ge=1, le=PAGE_MAX)]


class AlbumCreate(BaseModel):
    name: str
    description: str = ""


class AlbumUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    cover_id: StrictInt | None = None


class PhotoIds(BaseModel):
    ids: list[StrictInt] = Field(min_length=1, max_length=1000)


class AlbumMembers(PhotoIds):
    """Keep the request schema name used by the album routes."""


class SettingsUpdate(BaseModel):
    """Only the settings the web UI may change. A field left out keeps its value; null is refused."""
    model_config = ConfigDict(extra="forbid")

    warm_up: StrictBool = Field(default=None)
    trash_days: Literal[7, 14, 30, 60] = Field(default=None)
    show_power: StrictBool = Field(default=None)


def _port() -> int:
    try:
        return int(os.environ.get("OPENPHOTO_PORT") or 8000)
    except ValueError:
        return 8000


class UploadCheck(BaseModel):
    sha256: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(min_length=1, max_length=1000)


def _write_upload_chunk(file, chunk: bytes) -> None:
    remaining = memoryview(chunk)
    while remaining:
        written = file.write(remaining)
        if not written:
            raise OSError(errno.EIO, "could not write upload data")
        remaining = remaining[written:]


class _PrivateUploadQuery:
    """Keep upload metadata out of the server's access log, even on early errors."""

    def __init__(self, app, path: str):
        self.app = app
        self.path = path

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == self.path:
            # The ASGI server uses the original scope to format its access log.
            private_scope = scope.copy()
            scope["query_string"] = b""
            scope = private_scope
        await self.app(scope, receive, send)


def _key_file_holds(key: str) -> bool:
    try:
        return read_key() == key
    except (OSError, ConfigError):
        return False


def build_library_router(router: APIRouter, photos_dep, app: FastAPI) -> None:
    app.add_middleware(_PrivateUploadQuery, path=f"{router.prefix}/uploads")
    app.state.power_reader = read_power_watts
    app.state.key_lock = Lock()

    def settings_view(photos, settings: dict) -> dict:
        storage = photos.storage_dir
        host = os.environ.get("OPENPHOTO_HOST") or "127.0.0.1"
        return dict(
            settings,
            storage=str(storage) if storage is not None else None,
            version=__version__,
            host=host,
            port=_port(),
            addresses=server_addresses(
                host, _port(), list_interfaces(),
                networks=app.state.client_networks,
            ),
            upload_max_mb=photos.upload_max_bytes // (1024 * 1024),
        )

    @router.get("/activity")
    def activity(photos: photos_dep):
        job = photos.index_status_detail()
        return {
            "job": job if job["state"] == "running" else None,
            "uploads": photos.upload_status(),
            "recent": photos.recent_activity(20),
        }

    @router.get("/power")
    def power():
        watts = app.state.power_reader()
        if watts is None:
            return {"available": False}
        return {"available": True, "watts": watts, "rail": "VDD_IN"}

    @router.get("/settings")
    def get_settings(photos: photos_dep):
        return settings_view(photos, effective_settings())

    @router.patch("/settings")
    def patch_settings(body: SettingsUpdate, photos: photos_dep):
        settings = update_settings(body.model_dump(include=body.model_fields_set))
        return settings_view(photos, settings)

    @router.post("/key")
    def replace_key(request: Request, photos: photos_dep):
        with app.state.key_lock:
            if app.state.api_key is None:
                raise KeyNotChangeable(
                    "key_not_configured",
                    "no access key is configured, so this server only accepts local connections",
                )
            # Another rotation may have finished after this request passed the key check.
            if not bearer_matches(request.headers.get("Authorization"), app.state.api_key):
                raise KeyNotChangeable("key_changed", "the access key was just replaced; sign in with the new key")
            if "OPENPHOTO_API_KEY" not in filled_from_file():
                raise KeyNotChangeable(
                    "key_managed_elsewhere",
                    "the access key comes from OPENPHOTO_API_KEY, not the key file; change it there",
                )
            new = secrets.token_urlsafe(32)
            try:
                # Refuse to rotate when the key file cannot be read back, e.g. it is readable by others.
                read_key()
                write_key(new)
            except (OSError, ConfigError) as exc:
                if not _key_file_holds(new):
                    raise settings_write_failed(exc) from exc
                # The file was replaced, but a later step (such as the folder fsync) failed.
                # Adopt the new key so the server and the file agree.
                log.warning("Saved the new access key, but a later step failed (%s)",
                            type(exc.__cause__ or exc).__name__)
            app.state.api_key = new
            os.environ["OPENPHOTO_API_KEY"] = new
            mark_filled_from_file("OPENPHOTO_API_KEY")
        try:
            photos.add_activity("key_replaced", "Access key replaced")
        except Exception as exc:
            log.warning("Could not record key replacement (%s)", type(exc).__name__)
        return JSONResponse({"key": new}, headers={"Cache-Control": "no-store"})

    @router.post("/uploads")
    async def upload(
        request: Request, photos: photos_dep, name: str,
        last_modified: Annotated[int | None, Query(ge=0, le=4102444800000)] = None,
        album_id: Annotated[int | None, Query(ge=1, le=_SQLITE_MAX_ID)] = None,
        batch: Annotated[str | None, Query(pattern=BATCH_RE)] = None,
        relative_path: Annotated[str | None, Query(max_length=1024)] = None,
    ):
        name = check_upload_name(name)
        if album_id is not None:
            await run_in_threadpool(photos.check_album, album_id)
        limit = photos.upload_max_bytes
        too_large = f"upload exceeds the {limit}-byte limit"
        try:
            content_length = int(request.headers.get("content-length", "0"))
        except ValueError:
            raise InvalidArgument("invalid content length") from None
        if content_length > limit:
            raise FileTooLarge(too_large)

        temp = None
        try:
            temp = await run_in_threadpool(photos.new_upload_path)
            digest = hashlib.sha256()
            size = 0
            with await run_in_threadpool(temp.open, "xb", buffering=0) as file:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise FileTooLarge(too_large)
                    if chunk:
                        await run_in_threadpool(_write_upload_chunk, file, chunk)
                        digest.update(chunk)
            return await run_in_threadpool(
                photos.add_upload, temp, digest.hexdigest(), name,
                last_modified_ms=last_modified, album_id=album_id, batch=batch,
            )
        except ClientDisconnect:
            raise HTTPException(400, "upload interrupted") from None
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise NotEnoughSpace("not enough space in the photo storage folder") from None
            return JSONResponse({"error": "internal", "message": "could not store upload"}, status_code=500)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    @router.post("/uploads/check")
    def uploads_check(body: UploadCheck, photos: photos_dep):
        return photos.known_hashes(body.sha256)

    @router.get("/photos")
    def list_photos(photos: photos_dep, cursor: str | None = None, limit: PageLimit = PAGE_DEFAULT,
                    month: str | None = None):
        return photos.list_photos(cursor=cursor, limit=limit, month=month)

    @router.get("/timeline")
    def timeline(photos: photos_dep):
        return photos.timeline()

    @router.put("/photos/{id}/favorite")
    def favorite(id: PhotoId, photos: photos_dep):
        return photos.set_favorite(id, True)

    @router.delete("/photos/{id}/favorite")
    def unfavorite(id: PhotoId, photos: photos_dep):
        return photos.set_favorite(id, False)

    @router.get("/favorites")
    def list_favorites(photos: photos_dep, cursor: str | None = None, limit: PageLimit = PAGE_DEFAULT):
        return photos.list_favorites(cursor=cursor, limit=limit)

    @router.post("/photos/trash")
    def trash_photos(body: PhotoIds, photos: photos_dep):
        return photos.trash_photos(body.ids)

    @router.post("/photos/restore")
    def restore_photos(body: PhotoIds, photos: photos_dep):
        return photos.restore_photos(body.ids)

    @router.get("/trash")
    def list_trash(photos: photos_dep, cursor: str | None = None, limit: PageLimit = PAGE_DEFAULT):
        return photos.list_trash(cursor=cursor, limit=limit)

    @router.post("/trash/delete")
    def delete_from_trash(body: PhotoIds, photos: photos_dep):
        return photos.delete_from_trash(body.ids, thumb_cache=app.state.thumbnail_cache_dir)

    @router.post("/trash/empty")
    def empty_trash(photos: photos_dep, body: Annotated[dict, Body(max_length=0)] | None = None):
        return photos.empty_trash(thumb_cache=app.state.thumbnail_cache_dir)

    @router.get("/albums")
    def list_albums(photos: photos_dep, sort: str = "recent"):
        return photos.list_albums(sort=sort)

    @router.post("/albums", status_code=201)
    def create_album(body: AlbumCreate, photos: photos_dep):
        return photos.create_album(body.name, body.description)

    @router.get("/albums/{album_id}")
    def get_album(album_id: AlbumId, photos: photos_dep):
        return photos.get_album(album_id)

    @router.patch("/albums/{album_id}")
    def update_album(album_id: AlbumId, body: AlbumUpdate, photos: photos_dep):
        return photos.update_album(album_id, body.model_dump(include=body.model_fields_set))

    @router.delete("/albums/{album_id}", status_code=204, response_class=Response)
    def delete_album(album_id: AlbumId, photos: photos_dep) -> None:
        photos.delete_album(album_id)

    @router.get("/albums/{album_id}/photos")
    def album_photos(album_id: AlbumId, photos: photos_dep, sort: str = "oldest",
                     cursor: str | None = None, limit: PageLimit = PAGE_DEFAULT):
        return photos.album_photos(album_id, sort=sort, cursor=cursor, limit=limit)

    @router.post("/albums/{album_id}/photos")
    def add_to_album(album_id: AlbumId, body: AlbumMembers, photos: photos_dep):
        return {"added": photos.add_to_album(album_id, body.ids)}

    @router.delete("/albums/{album_id}/photos")
    def remove_from_album(album_id: AlbumId, body: AlbumMembers, photos: photos_dep):
        return {"removed": photos.remove_from_album(album_id, body.ids)}
