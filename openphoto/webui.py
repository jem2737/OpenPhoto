"""Serve the built-in web UI and apply its response headers."""

import os
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.routing import Match, Mount
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .settings import _OFF

WEB_DIR = Path(__file__).resolve().parent / "web"
UI_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' blob: data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def web_ui_enabled(environ: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if environ is None else environ
    return environ.get("OPENPHOTO_WEB_UI", "").strip().lower() not in _OFF


def route_path(scope: Scope) -> str:
    path = scope["path"]
    root = scope.get("root_path", "")
    if root and (path == root or path.startswith(f"{root}/")):
        return path[len(root):]
    return path


class _UIHeadersMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or route_path(scope).startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(UI_HEADERS)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _WebFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope):
        if path == "api" or path.startswith(f"api{os.sep}"):
            raise HTTPException(404)
        return await super().get_response(path, scope)


class _WebMount(Mount):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        # Let the API router handle method errors, slash redirects and JSON 404s.
        path = route_path(scope)
        if path == "/api" or path.startswith("/api/"):
            return Match.NONE, {}
        return super().matches(scope)


def mount_web_ui(app: FastAPI) -> None:
    app.add_middleware(_UIHeadersMiddleware)
    if web_ui_enabled():
        app.router.routes.append(_WebMount("/", app=_WebFiles(directory=WEB_DIR, html=True), name="web-ui"))
