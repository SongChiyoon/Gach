"""UI 정적 파일 서버. 백엔드가 꺼져 있어도 화면이 열려 안내를 보여 줄 수 있다 (FR-UI-10)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .config import Config

VENDOR = {
    "marked.js": "marked/lib/marked.umd.js",
    "purify.js": "dompurify/dist/purify.min.js",
}


def create_ui(config: Config) -> Starlette:
    csp = (
        f"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        f"connect-src {config.backend_url}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    headers = {"Content-Security-Policy": csp, "Cache-Control": "no-cache"}

    def page(name: str) -> Callable[[Request], Awaitable[Response]]:
        async def show(_request: Request) -> Response:
            return FileResponse(config.root / "ui" / name, headers=headers)

        return show

    async def settings(_request: Request) -> Response:
        body = f"window.BACKEND_URL = {json.dumps(config.backend_url)};"
        return Response(body, media_type="text/javascript", headers=headers)

    async def vendor(request: Request) -> Response:
        path = VENDOR.get(request.path_params["name"])
        if path is None:
            return Response(status_code=404)
        return FileResponse(config.root / "node_modules" / path, media_type="text/javascript")

    return Starlette(
        routes=[
            Route("/", page("index.html")),
            Route("/demo", page("demo.html")),
            Route("/config.js", settings),
            Route("/vendor/{name}", vendor),
            Mount("/", StaticFiles(directory=config.root / "ui")),
        ]
    )
