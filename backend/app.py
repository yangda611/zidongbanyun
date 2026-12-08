"""FastAPI application factory mounting all API routers, WebSockets, and bundled React frontend."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.adapters.browser_base import BrowserAdapter
from backend.api.routes_profiles import router as profiles_router
from backend.api.routes_settings import router as settings_router
from backend.api.routes_tasks import router as tasks_router
from backend.api.routes_tiktok import router as tiktok_router
from backend.api.state import AppContext, SecUidJobManager
from backend.api.ws_logs import router as ws_router
from backend.config import ensure_data_subdirs, get_bundle_root, get_data_dir
from backend.db.database import Database
from backend.services.dedup_engine import kill_all_active_ffmpeg
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler
from backend.services.updater import UpdateBootSession, UpdaterError
from backend.version import APP_VERSION

_BOOT_CODE_TTL_SECONDS = 60.0
_WS_TICKET_TTL_SECONDS = 30.0
_PAIR_PATH = "/api/auth/pair"
_UPDATE_UI_SCRIPT_PATH = "/__t2y_update_ready.js"
_UPDATE_UI_SCRIPT = r"""
(() => {
  // The existing bundled React app renders this navigation only after authentication.
  // Wait for that real workstation, then verify the session and release from the browser.
  const expected = document.currentScript.dataset.version;
  let busy = false;
  const timer = setInterval(async () => {
    const nav = document.querySelector('#root nav [data-tour="nav-dashboard"]');
    if (busy || document.visibilityState !== 'visible' || !nav?.getClientRects().length) return;
    busy = true;
    try {
      const token = sessionStorage.getItem('t2y_instance_token');
      if (!token) return;
      const headers = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };
      const health = await fetch('/api/health', { headers, cache: 'no-store' });
      if (!health.ok) return;
      const instance = await health.json();
      if (instance.ok !== true || !instance.data_dir || instance.version !== expected) return;
      const dashboard = await fetch('/api/tasks/dashboard', { headers, cache: 'no-store' });
      if (!dashboard.ok) return;
      const data = await dashboard.json();
      if (!data.stats || !data.scheduler || !nav.isConnected) return;
      const response = await fetch('/api/health/ui-ready', {
        method: 'POST', headers, cache: 'no-store', body: JSON.stringify({ version: expected }),
      });
      if (!response.ok) return;
      const confirmation = await response.json();
      if (confirmation.ok === true && confirmation.version === expected) clearInterval(timer);
    } catch {
      // A slow or unauthenticated UI must leave the update unconfirmed.
    } finally { busy = false; }
  }, 250);
})();
"""


def _ascii_credential(value: object) -> str:
    # compare_digest accepts only ASCII strings, including before whitespace is stripped.
    return value.strip() if isinstance(value, str) and value.isascii() else ""


def _prune_expired_credentials(credentials: dict[str, float], now: float) -> None:
    expired = [credential for credential, expires_at in credentials.items() if expires_at <= now]
    for credential in expired:
        del credentials[credential]


class InstanceAuthState:
    """Per-instance local authentication and strict Host/Origin enforcement."""

    def __init__(
        self,
        *,
        require_auth: bool = False,
        allowed_hosts: tuple[str, ...] | None = None,
        allowed_origins: tuple[str, ...] | None = None,
    ):
        self.require_auth = bool(require_auth)
        self.session_token = secrets.token_urlsafe(32)
        self.pair_code = secrets.token_urlsafe(12)
        self._lock = threading.Lock()
        self._boot_codes: dict[str, float] = {}
        self._ws_tickets: dict[str, float] = {}
        self.allowed_hosts = frozenset(h.strip().lower() for h in (allowed_hosts or ()) if h.strip())
        origins = {o.strip().rstrip("/").lower() for o in (allowed_origins or ()) if o.strip()}
        dev_origin = os.environ.get("ZIDONGBANYUN_DEV_ORIGIN", "").strip().rstrip("/").lower()
        if dev_origin:
            origins.add(dev_origin)
        self.allowed_origins = frozenset(origins)

    def issue_boot_code(self) -> str:
        code = secrets.token_urlsafe(18)
        with self._lock:
            now = time.monotonic()
            _prune_expired_credentials(self._boot_codes, now)
            self._boot_codes[code] = now + _BOOT_CODE_TTL_SECONDS
        return code

    def consume_boot_code(self, code: str) -> bool:
        candidate = _ascii_credential(code)
        if not candidate:
            return False
        with self._lock:
            _prune_expired_credentials(self._boot_codes, time.monotonic())
            for existing in list(self._boot_codes):
                if hmac.compare_digest(existing, candidate):
                    del self._boot_codes[existing]
                    return True
        return False

    def verify_pair_code(self, code: str) -> bool:
        candidate = _ascii_credential(code)
        if not candidate:
            return False
        return hmac.compare_digest(self.pair_code, candidate) or self.consume_boot_code(candidate)

    def is_host_allowed(self, host_header: str) -> bool:
        host = (host_header or "").strip().lower()
        if not host:
            return not self.allowed_hosts
        if self.allowed_hosts:
            return host in self.allowed_hosts
        parsed = urlsplit(f"http://{host}")
        return (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1", "testserver"}

    def is_origin_allowed(self, origin_header: str, request_host: str, scheme: str = "http") -> bool:
        origin = (origin_header or "").strip().rstrip("/").lower()
        if not origin:
            return True
        if self.allowed_origins:
            if origin in self.allowed_origins:
                return True
        req_host = (request_host or "").strip().lower()
        if req_host:
            expected_http = f"http://{req_host}"
            expected_https = f"https://{req_host}"
            if origin in {expected_http, expected_https, f"{scheme.lower()}://{req_host}"}:
                return True
        return False

    def is_token_valid(self, token: str | None) -> bool:
        candidate = _ascii_credential(token)
        return bool(candidate) and hmac.compare_digest(self.session_token, candidate)

    def is_request_authenticated(self, auth_header: str) -> bool:
        """Strictly require origin-scoped Authorization: Bearer header (no cross-port loopback cookies)."""
        return not self.require_auth or self.is_bearer_valid(auth_header)

    def is_bearer_valid(self, auth_header: str) -> bool:
        hdr = _ascii_credential(auth_header)
        if hdr.lower().startswith("bearer "):
            return self.is_token_valid(hdr[7:])
        return False

    def issue_ws_ticket(self) -> str:
        now = time.monotonic()
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            _prune_expired_credentials(self._ws_tickets, now)
            self._ws_tickets[ticket] = now + _WS_TICKET_TTL_SECONDS
        return ticket

    def consume_ws_ticket(self, ticket: str | None) -> bool:
        candidate = _ascii_credential(ticket)
        if not candidate:
            return False
        now = time.monotonic()
        with self._lock:
            _prune_expired_credentials(self._ws_tickets, now)
            for existing in list(self._ws_tickets):
                if hmac.compare_digest(existing, candidate):
                    self._ws_tickets.pop(existing, None)
                    return True
        return False


class _PairRequest(BaseModel):
    code: StrictStr


class _UiReadyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: StrictStr = Field(pattern=r"^[0-9]+\.[0-9]+(?:\.[0-9]+)*(?:[-+][A-Za-z0-9][A-Za-z0-9.-]*)?$")


def create_app(
    *,
    data_dir: Path | None = None,
    browser_adapter_factory: Callable[[dict[str, Any]], BrowserAdapter] | None = None,
    scheduler_kwargs: dict[str, Any] | None = None,
    require_auth: bool = False,
    allowed_hosts: tuple[str, ...] | None = None,
    allowed_origins: tuple[str, ...] | None = None,
    update_boot: UpdateBootSession | None = None,
) -> FastAPI:
    resolved_data = data_dir or get_data_dir()
    data_dirs = ensure_data_subdirs(resolved_data)
    db = Database(data_dirs["data"] / "zidongbanyun.db")
    log_bus = LogBus(data_dirs["logs"])
    sched_extra = dict(scheduler_kwargs or {})
    if browser_adapter_factory is not None:
        sched_extra["browser_adapter_factory"] = browser_adapter_factory

    scheduler = AutomationScheduler(db=db, log_bus=log_bus, data_dirs=data_dirs, **sched_extra)
    secuid_jobs = SecUidJobManager()
    ctx = AppContext(
        db=db,
        log_bus=log_bus,
        data_dirs=data_dirs,
        scheduler=scheduler,
        secuid_jobs=secuid_jobs,
    )
    auth_state = InstanceAuthState(
        require_auth=require_auth,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        startup_settings = db.get_settings()
        try:
            log_days = max(0, min(365, int(startup_settings.get("log_retention_days", 7))))
        except (TypeError, ValueError):
            log_days = 7
        log_bus.configure_retention(retention_days=log_days)
        prune_res = log_bus.prune_old_logs(retention_days=log_days)

        recovered = db.recover_interrupted_tasks()
        app.state.db_recovered = True
        if recovered:
            log_bus.warn(
                f"检测到 {recovered} 条上次未完成的中断任务，已自动恢复处理（待核实任务需人工确认后重试）",
                module="system",
            )
        log_bus.info(
            f"zidongbanyun v{APP_VERSION} 后端服务启动完成，便携数据目录: {data_dirs['data']}（日志保留 {log_days} 天）",
            module="system",
        )
        if prune_res["removed_files"] > 0 or prune_res["truncated_active"]:
            parts: list[str] = []
            if prune_res["removed_files"] > 0:
                parts.append(f"删除 {prune_res['removed_files']} 个过期/超限日志文件")
            if prune_res["truncated_active"]:
                parts.append("裁剪今日超大日志文件")
            log_bus.info(
                f"启动自动日志清理：{'，'.join(parts)}，释放 {prune_res['freed_mb']} MB",
                module="system",
            )
        restore_task = None
        if update_boot is not None:
            restore_task = asyncio.create_task(restore_update_scheduler(), name="update-scheduler-restore")
        try:
            yield
        finally:
            if restore_task is not None:
                restore_task.cancel()
                with suppress(asyncio.CancelledError):
                    await restore_task
            await ctx.secuid_jobs.shutdown()
            await scheduler.stop()
            kill_all_active_ffmpeg()
            try:
                await BitBrowserAdapter.close_all_managed_headless_sessions()
            except Exception:
                pass

    app = FastAPI(title="zidongbanyun", version=APP_VERSION, lifespan=lifespan)
    app.state.ctx = ctx
    app.state.auth = auth_state
    app.state.request_shutdown = None
    app.state.update_launch_args = ()
    app.state.update_handoff_in_progress = False
    app.state.db_recovered = False
    app.state.awaiting_update_ui = update_boot is not None
    ui_confirmed = asyncio.Event()

    async def restore_update_scheduler() -> None:
        assert update_boot is not None
        await ui_confirmed.wait()
        while update_boot.phase not in {"committed", "rolled_back"}:
            await asyncio.sleep(0.2)
        while True:
            try:
                if update_boot.scheduler_was_running:
                    await scheduler.start()
                update_boot.mark_scheduler_restored()
                app.state.awaiting_update_ui = False
                return
            except Exception as exc:
                log_bus.warn(f"恢复更新前的监控与队列失败，将重试: {exc}", module="updater")
                await asyncio.sleep(3.0)

    async def abort_update_handoff(was_running: bool) -> None:
        try:
            if was_running:
                await scheduler.start()
        finally:
            app.state.update_handoff_in_progress = False

    async def prepare_update_handoff() -> bool:
        app.state.update_handoff_in_progress = True
        was_running = bool(scheduler.status_dict()["running"])
        try:
            await scheduler.stop()
        except BaseException:
            await abort_update_handoff(was_running)
            raise
        return was_running

    app.state.prepare_update_handoff = prepare_update_handoff
    app.state.abort_update_handoff = abort_update_handoff

    @app.middleware("http")
    async def local_security_middleware(request: Request, call_next):
        req_host = request.headers.get("host", "")
        if not auth_state.is_host_allowed(req_host):
            return JSONResponse({"detail": "Forbidden host"}, status_code=403)

        origin = request.headers.get("origin", "")
        scheme = request.url.scheme or "http"
        if origin and not auth_state.is_origin_allowed(origin, req_host, scheme=scheme):
            return JSONResponse({"detail": "Forbidden origin"}, status_code=403)

        # Handle CORS preflight strictly for allowed exact origins
        if request.method == "OPTIONS":
            resp = JSONResponse({"ok": True})
            if origin:
                resp.headers["Access-Control-Allow-Origin"] = origin
                resp.headers["Access-Control-Allow-Credentials"] = "true"
                resp.headers["Access-Control-Allow-Methods"] = "GET,POST,PUT,PATCH,DELETE,OPTIONS"
                resp.headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization"
                resp.headers["Vary"] = "Origin"
            return resp

        path = request.url.path
        if path == "/api/health/ui-ready" and request.method == "POST":
            if not auth_state.is_bearer_valid(request.headers.get("authorization", "")):
                return JSONResponse({"detail": "未授权访问，请先通过本地配对码验证"}, status_code=401)
        elif auth_state.require_auth and path.startswith("/api/"):
            is_exempt = (path == "/api/health" and request.method == "GET") or (
                path == _PAIR_PATH and request.method == "POST"
            )
            if not is_exempt and not auth_state.is_request_authenticated(
                request.headers.get("authorization", "")
            ):
                return JSONResponse({"detail": "未授权访问，请先通过本地配对码验证"}, status_code=401)

        if (
            path.startswith("/api/") and request.method not in {"GET", "HEAD"}
            and not path.startswith("/api/auth/") and path != "/api/health/ui-ready"
            and (app.state.update_handoff_in_progress or (
                app.state.awaiting_update_ui and path != "/api/settings/ui-prefs"
            ))
        ):
            return JSONResponse({"detail": "更新正在交接，请在控制台完成新版本确认后重试"}, status_code=409)

        response = await call_next(request)
        if origin and auth_state.is_origin_allowed(origin, req_host, scheme=scheme):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
        return response

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        if request.method == "POST" and request.url.path == _PAIR_PATH:
            return JSONResponse({"detail": "配对请求格式无效"}, status_code=400)
        return await request_validation_exception_handler(request, exc)

    @app.post(
        _PAIR_PATH,
        responses={
            400: {"description": "Malformed pairing request"},
            401: {"description": "Invalid or expired pairing code"},
            "4XX": {"description": "Request rejected by local access controls"},
        },
    )
    def pair_session(payload: _PairRequest):
        if auth_state.require_auth and not auth_state.verify_pair_code(payload.code):
            return JSONResponse({"detail": "配对码无效或已过期"}, status_code=401)
        resp = JSONResponse({"ok": True, "token": auth_state.session_token})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/auth/ws-ticket")
    def issue_ws_ticket() -> dict[str, Any]:
        return {"ticket": auth_state.issue_ws_ticket(), "expires_in": int(_WS_TICKET_TTL_SECONDS)}

    app.include_router(profiles_router)
    app.include_router(tiktok_router)
    app.include_router(tasks_router)
    app.include_router(settings_router)
    app.include_router(ws_router)

    @app.get("/api/health")
    def health(request: Request) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "app": "zidongbanyun",
            "version": APP_VERSION,
            "auth_required": auth_state.require_auth,
        }
        if auth_state.is_request_authenticated(request.headers.get("authorization", "")):
            payload["data_dir"] = str(data_dirs["data"])
        return payload

    @app.post("/api/health/ui-ready")
    async def confirm_ui_ready(payload: _UiReadyRequest) -> dict[str, Any]:
        if payload.version != APP_VERSION:
            raise HTTPException(status_code=409, detail=f"前端版本不匹配，预期版本 {APP_VERSION}")
        if not app.state.db_recovered:
            raise HTTPException(status_code=503, detail="数据库正在恢复，请重试")
        if update_boot is not None and not ui_confirmed.is_set():
            try:
                update_boot.confirm_ui(payload.version)
            except UpdaterError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except OSError as exc:
                raise HTTPException(status_code=503, detail="未能持久化控制台确认，请重试") from exc
            ui_confirmed.set()
        return {"ok": True, "version": APP_VERSION}

    @app.get(_UPDATE_UI_SCRIPT_PATH, include_in_schema=False)
    def update_ui_script():
        if update_boot is None:
            raise HTTPException(status_code=404)
        return Response(_UPDATE_UI_SCRIPT, media_type="application/javascript", headers={"Cache-Control": "no-store"})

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
            if candidate.is_relative_to(resolved_dist) and candidate.is_file() and candidate != index_html.resolve():
                return FileResponse(str(candidate))
        if index_html.is_file():
            if update_boot is not None:
                html = index_html.read_text(encoding="utf-8-sig")
                script = f'<script src="{_UPDATE_UI_SCRIPT_PATH}" data-version="{APP_VERSION}" defer></script>'
                entry = html.replace("</body>", script + "</body>", 1) if "</body>" in html else html + script
                return HTMLResponse(entry, headers={"Cache-Control": "no-store"})
            return FileResponse(str(index_html))
        return JSONResponse(
            {"message": "zidongbanyun API running. Build frontend/dist to serve the desktop UI."}
        )

    return app
