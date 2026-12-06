"""FastAPI application factory mounting all API routers, WebSockets, and bundled React frontend."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.adapters.browser_base import BrowserAdapter
from backend.api.routes_profiles import router as profiles_router
from backend.api.routes_settings import router as settings_router
from backend.api.routes_tasks import router as tasks_router
from backend.api.routes_tiktok import router as tiktok_router
from backend.api.state import AppContext
from backend.api.ws_logs import router as ws_router
from backend.config import ensure_data_subdirs, get_bundle_root, get_data_dir
from backend.db.database import Database
from backend.services.dedup_engine import kill_all_active_ffmpeg
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler
from backend.version import APP_VERSION


def create_app(
    *,
    data_dir: Path | None = None,
    browser_adapter_factory: Callable[[dict[str, Any]], BrowserAdapter] | None = None,
    scheduler_kwargs: dict[str, Any] | None = None,
) -> FastAPI:
    resolved_data = data_dir or get_data_dir()
    data_dirs = ensure_data_subdirs(resolved_data)
    db = Database(data_dirs["data"] / "zidongbanyun.db")
    log_bus = LogBus(data_dirs["logs"])
    sched_extra = dict(scheduler_kwargs or {})
    if browser_adapter_factory is not None:
        sched_extra["browser_adapter_factory"] = browser_adapter_factory

    scheduler = AutomationScheduler(db=db, log_bus=log_bus, data_dirs=data_dirs, **sched_extra)
    ctx = AppContext(db=db, log_bus=log_bus, data_dirs=data_dirs, scheduler=scheduler)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        recovered = db.recover_interrupted_tasks()
        if recovered:
            log_bus.warn(
                f"检测到 {recovered} 条上次未完成的中断任务，已自动重置回排队状态",
                module="system",
            )
        log_bus.info("zidongbanyun 后端服务启动完成，便携数据目录: " + str(data_dirs["data"]), module="system")
        try:
            yield
        finally:
            await scheduler.stop()
            kill_all_active_ffmpeg()
            try:
                await BitBrowserAdapter.close_all_managed_headless_sessions()
            except Exception:
                pass

    app = FastAPI(title="zidongbanyun", version=APP_VERSION, lifespan=lifespan)
    app.state.ctx = ctx
    app.state.request_shutdown = None

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(profiles_router)
    app.include_router(tiktok_router)
    app.include_router(tasks_router)
    app.include_router(settings_router)
    app.include_router(ws_router)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "app": "zidongbanyun",
            "version": APP_VERSION,
            "data_dir": str(data_dirs["data"]),
        }

    # Serve compiled React frontend if present
    frontend_dist = get_bundle_root() / "frontend" / "dist"
    assets_dir = frontend_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    index_html = frontend_dist / "index.html"
    resolved_dist = frontend_dist.resolve()

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/") or full_path.startswith("ws/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        if full_path:
            candidate = (frontend_dist / full_path).resolve()
            if candidate.is_relative_to(resolved_dist) and candidate.is_file():
                return FileResponse(str(candidate))
        if index_html.is_file():
            return FileResponse(str(index_html))
        return JSONResponse(
            {"message": "zidongbanyun API running. Build frontend/dist to serve the desktop UI."}
        )

    return app
