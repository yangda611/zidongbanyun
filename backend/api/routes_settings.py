"""System settings, connectivity tests (BitBrowser, proxy, LLM), preflight check, PIP upload, and cache cleanup."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.api.state import AppContext, get_ctx
from backend.config import find_ffmpeg_binary, get_app_root
from backend.db.models import BitBrowserTestRequest, ProxyTestRequest, TikTokAccessTestRequest, UiPrefsPatch
from backend.db.settings_schema import validate_settings_patch
from backend.services.cancellation import run_cancellable_thread
from backend.services.dedup_engine import (
    SCENIC_PRESETS,
    media_process_scope,
    nvenc_available,
    reset_nvenc_cache,
)
from backend.services.ffmpeg_installer import FFmpegInstallError, install_portable_ffmpeg
from backend.services.llm_rewriter import LLMRewriteError, rewrite_title_description
from backend.services.tiktok_service import (
    TikTokProxyError,
    mask_proxy_url,
    normalize_proxy_url,
    sanitize_proxy_text,
    test_proxy_connectivity,
    test_tiktok_collector_access,
    try_unlink_unleased_media,
)
from backend.services.updater import UpdaterError, check_for_update, download_and_apply_update
from backend.version import APP_VERSION, DEFAULT_UPDATE_REPO

router = APIRouter(prefix="/api/settings", tags=["settings"])

_SETTING_LABELS: dict[str, str] = {
    "bitbrowser_host": "比特浏览器地址",
    "bitbrowser_port": "比特浏览器端口",
    "bitbrowser_headless": "无头静默模式",
    "tiktok_collector_browser_id": "TikTok 采集专用窗口",
    "proxy_url": "全局代理",
    "tiktok_cookie": "TikTok Cookie",
    "shorts_max_duration": "Shorts 最大时长",
    "shorts_vertical_only": "仅采集竖屏",
    "poll_interval_minutes": "轮询间隔",
    "poll_jitter_minutes": "轮询随机抖动",
    "max_concurrent_browsers": "最大并发窗口数",
    "max_retries": "最大重试次数",
    "ffmpeg_path": "FFmpeg 路径",
    "cache_retention_days": "缓存保留天数",
    "log_retention_days": "日志保留天数",
    "auto_cleanup_after_upload": "上传后自动清理缓存",
    "dedup_enabled": "去重开关",
    "dedup_options": "去重参数",
    "publish_options": "发布默认规则",
    "llm": "AI 改写配置",
    "minimize_to_tray": "最小化到托盘",
    "auto_start": "开机自启动",
    "auto_check_update": "自动检查更新",
    "update_repo": "更新仓库",
}


def _safe_url_for_log(url: str) -> str:
    """Keep only the origin before writing URLs to logs."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        base = f"{parts.scheme}://{host}"
        return base[:140]
    except Exception:
        return "external-url"


def _apply_windows_autostart(enabled: bool) -> dict[str, Any]:
    """Register or remove HKCU Run entry on Windows."""
    if os.name != "nt":
        return {"ok": False, "supported": False, "message": "仅 Windows 系统支持开机自启"}
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        app_name = "zidongbanyun"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                if getattr(sys, "frozen", False):
                    cmd = f'"{Path(sys.executable).resolve()}"'
                else:
                    repo_root = Path(__file__).resolve().parent.parent.parent
                    cmd = f'cmd /c "cd /d "{repo_root}" && "{Path(sys.executable).resolve()}" -m backend.main"'
                winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, app_name)
                except FileNotFoundError:
                    pass
        return {"ok": True, "supported": True, "enabled": enabled}
    except Exception as exc:
        return {"ok": False, "supported": True, "message": f"设置开机自启失败: {exc}"}


class OpenDirRequest(BaseModel):
    target: str = "data"  # data | logs | error_screenshots | pip_custom | downloads


class OpenUrlRequest(BaseModel):
    url: str


class LLMTestRequest(BaseModel):
    sample_title: str = "Cute golden retriever puppy learning to swim #dogs #cute"
    llm: dict[str, Any] | None = None


@router.get("")
def get_settings(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return {"settings": ctx.db.get_settings()}


@router.put("")
def update_settings(patch: dict[str, Any], ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        validate_settings_patch(patch)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    prev_settings = ctx.db.get_settings()
    if "proxy_url" in patch:
        raw_proxy = str(patch.get("proxy_url") or "").strip()
        if raw_proxy:
            try:
                patch["proxy_url"] = normalize_proxy_url(raw_proxy)
            except TikTokProxyError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        else:
            patch["proxy_url"] = ""
    if "bitbrowser_host" in patch:
        patch["bitbrowser_host"] = str(patch.get("bitbrowser_host") or "").strip() or "127.0.0.1"
    if "tiktok_collector_browser_id" in patch:
        patch["tiktok_collector_browser_id"] = str(patch.get("tiktok_collector_browser_id") or "").strip()
    if "update_repo" in patch:
        patch["update_repo"] = str(patch.get("update_repo") or "").strip() or DEFAULT_UPDATE_REPO
    if "ffmpeg_path" in patch:
        reset_nvenc_cache()
    # Keep global publish_options.llm_rewrite_enabled aligned when toggling global llm.enabled
    if isinstance(patch.get("llm"), dict) and "enabled" in patch["llm"]:
        pub_patch = patch.get("publish_options")
        if not isinstance(pub_patch, dict):
            pub_patch = {}
            patch["publish_options"] = pub_patch
        if "llm_rewrite_enabled" not in pub_patch:
            pub_patch["llm_rewrite_enabled"] = bool(patch["llm"]["enabled"])
    autostart_result: dict[str, Any] | None = None
    autostart_warning = ""
    if "auto_start" in patch:
        requested = bool(patch["auto_start"])
        autostart_result = _apply_windows_autostart(requested)
        if not autostart_result.get("ok"):
            autostart_warning = str(autostart_result.get("message") or "开机自启设置未能写入系统")
            ctx.log_bus.warn(autostart_warning, module="settings")
            # Keep persisted flag faithful to actual OS state when registry write failed
            patch.pop("auto_start")
    updated = ctx.db.update_settings(patch)
    if "log_retention_days" in updated:
        try:
            ctx.log_bus.configure_retention(retention_days=int(updated.get("log_retention_days", 7)))
        except (TypeError, ValueError):
            pass
    changed_labels = [
        _SETTING_LABELS.get(k, k)
        for k in patch.keys()
        if prev_settings.get(k) != updated.get(k)
    ]
    if changed_labels:
        preview = "、".join(changed_labels[:6])
        if len(changed_labels) > 6:
            preview += f" 等 {len(changed_labels)} 项"
        ctx.log_bus.success(f"系统设置已保存（变更：{preview}）", module="settings")
    else:
        ctx.log_bus.success("系统设置已保存（无配置项变化）", module="settings")
    resp: dict[str, Any] = {"settings": updated}
    if autostart_result is not None:
        resp["autostart_result"] = autostart_result
    if autostart_warning:
        resp["autostart_warning"] = autostart_warning
    return resp


@router.get("/ui-prefs")
def get_ui_prefs(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return {"ui_prefs": ctx.db.get_ui_prefs()}


@router.put("/ui-prefs")
def update_ui_prefs(patch: UiPrefsPatch, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return {"ui_prefs": ctx.db.update_ui_prefs(patch)}


@router.get("/preflight")
async def get_preflight_status(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    """One-stop environment & onboarding readiness check for beginners."""
    def local_status() -> tuple[dict[str, Any], dict[str, Any], str | None, str | None, bool]:
        settings = ctx.db.get_settings()
        custom_path = str(settings.get("ffmpeg_path") or "")
        ffmpeg_exe = find_ffmpeg_binary("ffmpeg", custom_path)
        ffprobe_exe = find_ffmpeg_binary("ffprobe", custom_path)
        has_nvenc = nvenc_available(ffmpeg_exe) if ffmpeg_exe else False
        return settings, ctx.db.get_dashboard_stats(), ffmpeg_exe, ffprobe_exe, has_nvenc

    cancelled = threading.Event()
    with media_process_scope("request", uuid.uuid4().hex, cancelled):
        settings, stats, ffmpeg_exe, ffprobe_exe, has_nvenc = await run_cancellable_thread(cancelled, local_status)
    ffmpeg_ok, ffprobe_ok = bool(ffmpeg_exe), bool(ffprobe_exe)
    adapter = await asyncio.to_thread(ctx.get_browser_adapter)
    bit_res = await adapter.test_connection()

    return {
        "bitbrowser": {
            "ok": bool(bit_res.get("ok")),
            "base_url": bit_res.get("base_url", ""),
            "total_profiles": int(bit_res.get("total_profiles", 0)),
            "message": bit_res.get("message", ""),
        },
        "ffmpeg": {
            "ok": ffmpeg_ok and ffprobe_ok,
            "ffmpeg_found": ffmpeg_ok,
            "ffprobe_found": ffprobe_ok,
            "ffmpeg_path": ffmpeg_exe or "",
            "nvenc_available": has_nvenc,
        },
        "ffmpeg_ok": ffmpeg_ok,
        "ffprobe_ok": ffprobe_ok,
        "original_upload_ok": ffprobe_ok,
        "dedup_ok": ffmpeg_ok and ffprobe_ok,
        "impact": {
            "original_upload": "原片上传需要 ffprobe 校验源视频，直接上传无需 FFmpeg 转码。",
            "dedup": "启用去重需要 FFmpeg 处理及 ffprobe 校验。",
            "dry_run": "原片试跑需要 ffprobe，去重试跑需要 FFmpeg 和 ffprobe。",
            "install_ffmpeg_url": "/api/settings/install-ffmpeg",
            "message": "缺少媒体工具。请在系统设置中一键安装 FFmpeg，或配置包含两个工具的目录。"
            if not (ffmpeg_ok and ffprobe_ok) else "已找到 FFmpeg 和 ffprobe。",
        },
        "proxy": {
            "configured": bool(str(settings.get("proxy_url") or "").strip()),
            "proxy_url": str(settings.get("proxy_url") or ""),
        },
        "onboarding": {
            "total_profiles": stats["total_profiles"],
            "normal_accounts": stats["normal_accounts"],
            "not_logged_in_accounts": stats["not_logged_in_accounts"],
            "abnormal_accounts": stats["abnormal_accounts"],
            "monitored_creators": stats["monitored_creators"],
            "backlog_queued_videos": stats["backlog_queued_videos"],
            "scheduler_running": ctx.scheduler.running,
        },
        "data_dir": str(ctx.data_dirs["data"]),
    }


@router.post("/test-bitbrowser")
async def test_bitbrowser(
    payload: BitBrowserTestRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    adapter = BitBrowserAdapter(host=payload.host, port=payload.port, timeout=10.0)
    res = await adapter.test_connection()
    if res["ok"]:
        ctx.log_bus.success(f"比特浏览器 API 连通正常 ({res['base_url']})", module="settings")
    else:
        ctx.log_bus.warn(f"比特浏览器 API 测试失败: {res['message']}", module="settings")
    return res


@router.post("/test-proxy")
async def test_proxy(payload: ProxyTestRequest, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        res = await test_proxy_connectivity(payload.proxy_url)
    except TikTokProxyError as exc:
        res = {
            "ok": False,
            "proxy_url": "",
            "checks": {},
            "message": sanitize_proxy_text(str(exc), payload.proxy_url),
            "category": "configuration_error",
            "status_code": None,
        }
    if res["ok"]:
        ctx.log_bus.success(
            f"代理连通性测试通过 ({res.get('proxy_url') or mask_proxy_url(payload.proxy_url) or '直连'})",
            module="settings",
        )
    else:
        ctx.log_bus.warn(f"代理连通性测试异常: {res['message']}", module="settings")
    return res


@router.post("/test-tiktok-access")
async def test_tiktok_access(
    payload: TikTokAccessTestRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    """One-click check for BitBrowser warm-collector session and/or proxy guest access to TikTok."""
    settings = ctx.db.get_settings()
    profiles = ctx.db.list_profiles()
    profile_names = {
        str(p.get("browser_id") or "").strip(): str(p.get("name") or "").strip()
        for p in profiles
        if p.get("browser_id")
    }
    profile_ids = {
        str(p.get("browser_id") or "").strip(): int(p["id"])
        for p in profiles
        if p.get("browser_id") and p.get("id") is not None
    }
    candidate_ids = [str(p["browser_id"]).strip() for p in profiles if p.get("browser_id")]

    effective_bid = (
        str(payload.browser_id or "").strip()
        if payload.browser_id is not None
        else str(settings.get("tiktok_collector_browser_id") or "").strip()
    )
    effective_proxy = (
        str(payload.proxy_url or "").strip()
        if payload.proxy_url is not None
        else str(settings.get("proxy_url") or "").strip()
    )
    effective_cookie = str(settings.get("tiktok_cookie") or "").strip()

    saved_host = str(settings.get("bitbrowser_host") or "127.0.0.1").strip() or "127.0.0.1"
    saved_port = int(settings.get("bitbrowser_port", 54345))
    req_host = str(payload.host or "").strip() if payload.host is not None else saved_host
    req_port = int(payload.port) if payload.port is not None else saved_port
    if (req_host and req_host != saved_host) or req_port != saved_port:
        adapter = BitBrowserAdapter(
            host=req_host or saved_host,
            port=req_port,
            timeout=10.0,
            default_headless=bool(settings.get("bitbrowser_headless", True)),
        )
    else:
        adapter = ctx.get_browser_adapter()

    res = await test_tiktok_collector_access(
        mode=payload.mode,
        browser_adapter=adapter,
        browser_id=effective_bid,
        candidate_profile_ids=candidate_ids,
        proxy_url=effective_proxy,
        cookie=effective_cookie,
        sample_username=payload.sample_username or "tiktok",
    )
    used_bid = str(res.get("browser_id") or "").strip()
    res["profile_name"] = profile_names.get(used_bid, "")
    res["profile_id"] = profile_ids.get(used_bid)

    if res.get("ok"):
        ctx.log_bus.success(f"TikTok 采集通道检测通过: {res.get('message', '')}", module="settings")
    else:
        ctx.log_bus.warn(f"TikTok 采集通道检测异常: {res.get('message', '')}", module="settings")
    return res


@router.post("/test-llm")
async def test_llm_rewrite(
    payload: LLMTestRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    llm_cfg = dict(settings.get("llm") or {})
    if isinstance(payload.llm, dict):
        llm_cfg.update(payload.llm)
    llm_cfg["enabled"] = True
    try:
        title, desc = await rewrite_title_description(
            origin_title=payload.sample_title,
            origin_description=payload.sample_title,
            author="demo_creator",
            llm_config=llm_cfg,
            proxy_url=str(settings.get("proxy_url") or ""),
            strict=True,
        )
        ctx.log_bus.success(f"AI 改写测试成功: {title[:50]}", module="settings")
        return {"ok": True, "title": title, "description": desc}
    except LLMRewriteError as exc:
        ctx.log_bus.warn(f"AI 改写测试失败: {exc}", module="settings")
        return {"ok": False, "message": str(exc)}


@router.post("/upload-pip")
async def upload_custom_pip(
    file: UploadFile = File(...), ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    raw_name = Path(file.filename or "").name
    if not raw_name.lower().endswith(".mp4"):
        raise HTTPException(status_code=400, detail="仅支持上传 .mp4 格式的画中画素材")
    safe_stem = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]", "_", Path(raw_name).stem).strip("_") or "custom_pip"
    dest = ctx.data_dirs["assets_custom_pip"] / f"{safe_stem[:48]}.mp4"
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="自定义画中画素材不能超过 50 MB")
    await asyncio.to_thread(dest.write_bytes, content)
    ctx.log_bus.success(f"已上传自定义画中画素材: {dest.name}", module="settings")
    custom_pips = await asyncio.to_thread(
        lambda: sorted(p.stem for p in ctx.data_dirs["assets_custom_pip"].glob("*.mp4"))
    )
    return {
        "ok": True,
        "preset": dest.stem,
        "filename": dest.name,
        "pip_presets": ["auto", *SCENIC_PRESETS, *custom_pips],
    }


@router.post("/open-data-dir")
def open_data_dir(payload: OpenDirRequest, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    target_map = {
        "data": ctx.data_dirs["data"],
        "logs": ctx.data_dirs["logs"],
        "error_screenshots": ctx.data_dirs["error_screenshots"],
        "pip_custom": ctx.data_dirs["assets_custom_pip"],
        "downloads": ctx.data_dirs["downloads"],
    }
    folder = target_map.get(payload.target, ctx.data_dirs["data"])
    folder.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(str(folder))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        ctx.log_bus.info(f"已打开本地目录 [{payload.target}]: {folder}", module="settings")
        return {"ok": True, "path": str(folder)}
    except Exception as exc:
        ctx.log_bus.warn(f"打开本地目录失败 [{payload.target}]: {exc}", module="settings")
        return {"ok": False, "path": str(folder), "message": f"无法自动打开目录，请手动访问: {folder} ({exc})"}


@router.post("/install-ffmpeg")
async def install_ffmpeg_one_click(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    """Download and install portable Windows ffmpeg.exe & ffprobe.exe into tools/ffmpeg/bin/."""
    settings = await asyncio.to_thread(ctx.db.get_settings)
    proxy_url = str(settings.get("proxy_url") or "")
    target_bin = get_app_root() / "tools" / "ffmpeg" / "bin"

    ctx.log_bus.info("开始一键下载并安装便携版 FFmpeg & FFprobe...", module="settings")

    def _on_progress(pct: float, msg: str) -> None:
        ctx.log_bus.broadcast_event("ffmpeg_install_progress", {"progress": pct, "message": msg})

    try:
        res = await asyncio.to_thread(
            install_portable_ffmpeg,
            target_bin,
            proxy_url=proxy_url,
            progress_cb=_on_progress,
        )
    except FFmpegInstallError as exc:
        ctx.log_bus.error(f"FFmpeg 一键安装失败: {exc}", module="settings")
        ctx.log_bus.broadcast_event("ffmpeg_install_progress", {"progress": 0, "message": str(exc), "error": True})
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    def check_encoder() -> bool:
        reset_nvenc_cache()
        return nvenc_available(res["ffmpeg_path"])

    cancelled = threading.Event()
    with media_process_scope("request", uuid.uuid4().hex, cancelled):
        has_nvenc = await run_cancellable_thread(cancelled, check_encoder)
    ctx.log_bus.success(
        f"FFmpeg 一键安装完成！位置: {res['bin_dir']} ({'NVENC 硬件加速可用' if has_nvenc else 'CPU 软编模式'})",
        module="settings",
    )
    return {
        **res,
        "nvenc_available": has_nvenc,
        "encoder": "h264_nvenc" if has_nvenc else "libx264",
    }


@router.get("/ffmpeg-status")
def get_ffmpeg_status(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    custom_path = str(settings.get("ffmpeg_path") or "")
    ffmpeg_exe = find_ffmpeg_binary("ffmpeg", custom_path)
    ffprobe_exe = find_ffmpeg_binary("ffprobe", custom_path)
    with media_process_scope("request", uuid.uuid4().hex):
        has_nvenc = nvenc_available(ffmpeg_exe) if ffmpeg_exe else False
    custom_pips = sorted(p.stem for p in ctx.data_dirs["assets_custom_pip"].glob("*.mp4"))
    return {
        "ffmpeg_found": bool(ffmpeg_exe),
        "ffmpeg_path": ffmpeg_exe or "",
        "ffprobe_found": bool(ffprobe_exe),
        "ffprobe_path": ffprobe_exe or "",
        "nvenc_available": has_nvenc,
        "encoder": "h264_nvenc" if has_nvenc else "libx264",
        "pip_presets": ["auto", *SCENIC_PRESETS, *custom_pips],
    }


@router.post("/cleanup-cache")
def cleanup_cache(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    days = max(0, int(settings.get("cache_retention_days", 7)))
    cutoff = time.time() - days * 86400
    removed = 0
    freed_bytes = 0
    for key in ("downloads", "processed", "temp"):
        directory = ctx.data_dirs[key]
        if not directory.is_dir():
            continue
        for f in directory.iterdir():
            if not f.is_file():
                continue
            low_name = f.name.lower()
            if low_name.endswith((".downloading.mp4", ".dedup_tmp.mp4")) or (
                low_name.startswith("apply_update")
                and low_name.endswith((".ps1", ".json", ".ready", ".app_ready"))
            ):
                continue
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if days == 0 or mtime < cutoff:
                deleted, size = try_unlink_unleased_media(
                    f,
                    is_referenced_fn=lambda _p=str(f): ctx.db.is_media_file_referenced_by_active_tasks(_p),
                )
                if deleted:
                    removed += 1
                    freed_bytes += size
    try:
        log_days = max(0, min(365, int(settings.get("log_retention_days", 7))))
    except (TypeError, ValueError):
        log_days = 7
    ctx.log_bus.configure_retention(retention_days=log_days)
    log_prune = ctx.log_bus.prune_old_logs(retention_days=log_days)
    cache_freed_mb = round(freed_bytes / (1024 * 1024), 2)
    total_freed_mb = round((freed_bytes + int(log_prune.get("freed_bytes", 0))) / (1024 * 1024), 2)
    removed_logs = int(log_prune.get("removed_files", 0))
    log_freed_mb = float(log_prune.get("freed_mb", 0.0))
    ctx.log_bus.info(
        f"手动清理完成：删除 {removed} 个缓存文件（{cache_freed_mb} MB），"
        f"清理 {removed_logs} 个过期日志（{log_freed_mb} MB），共释放 {total_freed_mb} MB",
        module="settings",
    )
    return {
        "removed_files": removed,
        "freed_mb": cache_freed_mb,
        "removed_logs": removed_logs,
        "log_freed_mb": log_freed_mb,
        "total_freed_mb": total_freed_mb,
    }


@router.post("/open-url")
def open_external_url(payload: OpenUrlRequest, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    url = (payload.url or "").strip()
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
        _ = parts.port
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(status_code=400, detail="仅支持打开 http/https 链接")
    safe_target = _safe_url_for_log(url)
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if opened:
        ctx.log_bus.info(f"已调用系统浏览器打开链接: {safe_target}", module="system")
        return {"ok": True, "url": url}
    ctx.log_bus.warn(f"系统浏览器未能打开链接 ({safe_target})", module="system")
    return {"ok": False, "url": url, "message": "系统浏览器未能打开链接，请手动打开。"}


class ApplyUpdateRequest(BaseModel):
    # Kept optional for backward compatibility; server ignores untrusted external URLs and resolves from official repo.
    repo: str = ""


@router.get("/update/check")
async def check_app_update(
    repo: str | None = None,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    target_repo = (repo or settings.get("update_repo") or DEFAULT_UPDATE_REPO).strip()
    proxy_url = str(settings.get("proxy_url") or "").strip()
    try:
        info = await check_for_update(target_repo, proxy_url=proxy_url, current_version=APP_VERSION)
        if info.get("has_update"):
            ctx.log_bus.info(
                f"检测到新版本 v{info['latest_version']}（当前 v{info['current_version']}），建议尽快更新",
                module="updater",
            )
        else:
            ctx.log_bus.info(
                f"检查更新完成：当前已是最新版本 v{info.get('current_version', APP_VERSION)}",
                module="updater",
            )
        return info
    except UpdaterError as exc:
        safe_err = sanitize_proxy_text(str(exc), proxy_url)
        ctx.log_bus.warn(f"检查更新失败: {safe_err}", module="updater")
        raise HTTPException(status_code=502, detail=safe_err) from exc


@router.post("/update/apply")
async def apply_app_update(
    payload: ApplyUpdateRequest,
    request: Request,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    proxy_url = str(settings.get("proxy_url") or "").strip()
    target_repo = (payload.repo or settings.get("update_repo") or DEFAULT_UPDATE_REPO).strip()

    def _progress(stage: str, pct: float, msg: str) -> None:
        ctx.log_bus.broadcast_event(
            "update_progress",
            {"stage": stage, "progress": pct, "message": msg},
        )

    shutdown_cb = getattr(request.app.state, "request_shutdown", None)
    ctx.log_bus.info(f"开始从受信任仓库 ({target_repo}) 核验并应用更新...", module="updater")
    try:
        result = await download_and_apply_update(
            repo=target_repo,
            temp_dir=ctx.data_dirs["temp"],
            proxy_url=proxy_url,
            progress_cb=_progress,
            shutdown_cb=shutdown_cb,
            log_dir=ctx.data_dirs["logs"],
            current_version=APP_VERSION,
            launch_args=getattr(request.app.state, "update_launch_args", ()),
            scheduler_running_cb=lambda: bool(ctx.scheduler.status_dict()["running"]),
            data_dir=ctx.data_dirs["data"],
            prepare_handoff_cb=getattr(request.app.state, "prepare_update_handoff", None),
            abort_handoff_cb=getattr(request.app.state, "abort_update_handoff", None),
        )
        ctx.log_bus.success("更新包已校验并交接给更新助手，应用即将重启完成升级", module="updater")
        return result
    except UpdaterError as exc:
        safe_err = sanitize_proxy_text(str(exc), proxy_url)
        ctx.log_bus.error(f"自动更新失败: {safe_err}", module="updater")
        _progress("error", 0.0, safe_err)
        raise HTTPException(status_code=400, detail=safe_err) from exc
