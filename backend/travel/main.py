"""FastAPI 应用工厂与入口。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from . import dem
from .api import router
from .config import resolve_data_root
from .routing import RoutingGraph
from .store import Archive
from .tileserver import clear_temp_tiles

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


class _NoCacheStatic(BaseHTTPMiddleware):
    """前端静态强制 `no-cache`（配合 ETag 协商：内容变了必拿新版，没变走 304）。

    后端静态原先无 Cache-Control，Chrome 会按 URL 缓存 `<script type="module" src="/app.js">`
    这类模块脚本——改代码后普通刷新（F5）不生效，必须硬刷新才看到新效果。这里对
    /api、/tiles 之外的所有前端资源补上 no-cache，根治"改了看不到"。
    """

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        path = request.url.path
        if not (path.startswith("/api") or path.startswith("/tiles")):
            response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(
    data_root: str | Path | None = None,
    routing_graph: RoutingGraph | None = None,
) -> FastAPI:
    archive = Archive(data_root, routing_graph=routing_graph)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 高档底图是会话临时产物：启动清一次（兜崩溃遗留），退出即清（全程有界）。
        clear_temp_tiles(archive.root)
        # DEM 缓存是持久产物（离线覆盖靠它），**不清**；仅启动修剪一次崩溃遗留的超限。
        dem.enforce_dem_cap(archive.root)
        try:
            yield
        finally:
            clear_temp_tiles(archive.root)
            archive.close()

    app = FastAPI(title="Travel Footprints", version="0.1.0", lifespan=lifespan)
    app.state.archive = archive
    app.include_router(router, prefix="/api")
    app.add_middleware(_NoCacheStatic)

    @app.exception_handler(ValueError)
    async def _value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    tiles_dir = archive.root / "tiles"
    if tiles_dir.exists():
        app.mount("/tiles", StaticFiles(directory=str(tiles_dir)), name="tiles")

    if FRONTEND_DIR.exists():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
    return app


app = create_app()


def run(host: str = "127.0.0.1", port: int = 8000, data_root: str | None = None) -> None:
    import uvicorn

    global app
    app = create_app(data_root)
    uvicorn.run(app, host=host, port=port)
