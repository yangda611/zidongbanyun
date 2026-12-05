"""System settings, connectivity tests (BitBrowser, proxy), FFmpeg/NVENC check, and cache cleanup routes."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.api.state import AppContext, get_ctx
from backend.config import find_ffmpeg_binary
from backend.db.models import BitBrowserTestRequest, ProxyTestRequest
from backend.services.dedup_engine import (
    SCENIC_PRESETS,
    normalize_dedup_options,
    nvenc_available,
    reset_nvenc_cache,
)
from backend.services.tiktok_service import test_proxy_connectivity

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("")
def get_settings(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return {"settings": ctx.db.get_settings()}


@router.put("")
def update_settings(patch: dict[str, Any], ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    if "dedup_options" in patch and isinstance(patch["dedup_options"], dict):
        patch["dedup_options"] = normalize_dedup_options(patch["dedup_options"])
    if "ffmpeg_path" in patch:
        reset_nvenc_cache()
    updated = ctx.db.update_settings(patch)
    ctx.log_bus.success("系统设置已保存", module="settings")
    return {"settings": updated}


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
    res = await test_proxy_connectivity(payload.proxy_url)
    if res["ok"]:
        ctx.log_bus.success(f"代理连通性测试通过 ({payload.proxy_url or '直连'})", module="settings")
    else:
        ctx.log_bus.warn(f"代理连通性测试异常: {res['message']}", module="settings")
    return res


@router.get("/ffmpeg-status")
def get_ffmpeg_status(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    custom_path = str(settings.get("ffmpeg_path") or "")
    ffmpeg_exe = find_ffmpeg_binary("ffmpeg", custom_path)
    ffprobe_exe = find_ffmpeg_binary("ffprobe", custom_path)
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
            if days == 0 or f.stat().st_mtime < cutoff:
                try:
                    size = f.stat().st_size
                    f.unlink()
                    removed += 1
                    freed_bytes += size
                except OSError:
                    pass
    ctx.log_bus.info(
        f"缓存清理完成：删除 {removed} 个文件，释放 {round(freed_bytes / (1024 * 1024), 2)} MB",
        module="settings",
    )
    return {"removed_files": removed, "freed_mb": round(freed_bytes / (1024 * 1024), 2)}
