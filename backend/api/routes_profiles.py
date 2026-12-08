"""Browser profiles management, BitBrowser sync, account status check, and JSON config import/export."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from backend.adapters.browser_base import BrowserAdapterError, BrowserProfileBusyError
from backend.api.state import AppContext, get_ctx
from backend.db.database import ProfileAlreadyExists
from backend.db.models import ProfileCreateUpdate, ProfilePatch, ProfilesImportPayload
from backend.db.settings_schema import validate_profile_options
from backend.services.youtube_uploader import check_youtube_account_status

router = APIRouter(prefix="/api/profiles", tags=["profiles"])


@router.get("")
def list_profiles(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    profiles = ctx.db.list_profiles()
    for p in profiles:
        p["daily_usage"] = ctx.db.count_profile_daily_usage(p["browser_id"])
    return {"items": profiles}


@router.post("")
def create_or_update_profile(
    payload: ProfileCreateUpdate,
    create_only: bool = False,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    data = payload.model_dump()
    if data.get("creators") is not None:
        data["creators"] = [c.model_dump() for c in payload.creators or []]
    try:
        validate_profile_options(data)
        profile = ctx.db.upsert_profile(data, create_only=create_only, include_cancelled_pending=True)
    except ProfileAlreadyExists as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    ctx.log_bus.info(
        f"保存窗口配置: {profile['name'] or profile['browser_id']}",
        browser_id=profile["browser_id"],
        profile_name=profile["name"],
        module="profiles",
    )
    cancelled_pending = profile.pop("cancelled_pending")
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"profile": profile, "cancelled_pending": cancelled_pending}


@router.patch("/{profile_id}")
def patch_profile(
    profile_id: int, payload: ProfilePatch, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    patch_data = payload.model_dump(exclude_unset=True)
    if "creators" in patch_data and payload.creators is not None:
        patch_data["creators"] = [c.model_dump() for c in payload.creators]
    try:
        validate_profile_options({key: value for key, value in patch_data.items() if value is not None})
        profile = ctx.db.patch_profile(profile_id, patch_data, include_cancelled_pending=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not profile:
        raise HTTPException(status_code=404, detail="窗口配置不存在")
    ctx.log_bus.info(
        f"更新窗口配置: {profile['name'] or profile['browser_id']}",
        browser_id=profile["browser_id"],
        profile_name=profile["name"],
        module="profiles",
    )
    cancelled_pending = profile.pop("cancelled_pending")
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"profile": profile, "cancelled_pending": cancelled_pending}


@router.delete("/{profile_id}")
def delete_profile(profile_id: int, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    summary = ctx.db.delete_profile_with_summary(profile_id)
    if not summary:
        raise HTTPException(status_code=404, detail="窗口配置不存在")
    ctx.log_bus.warn(
        f"删除窗口配置: {summary['name'] or summary['browser_id']}",
        browser_id=summary["browser_id"],
        profile_name=summary["name"],
        module="profiles",
    )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"deleted": True, "cancelled_pending": summary["cancelled_pending"]}


@router.post("/sync-bitbrowser")
async def sync_bitbrowser(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    adapter = ctx.get_browser_adapter()
    try:
        remote = await adapter.list_profiles()
    except BrowserAdapterError as exc:
        ctx.log_bus.error(f"同步比特浏览器窗口失败: {exc}", module="bitbrowser")
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    summary = ctx.db.sync_bitbrowser_profiles([r.to_dict() for r in remote])
    ctx.log_bus.success(
        f"比特浏览器窗口同步完成：新增 {summary['added']} 个，更新 {summary['updated']} 个",
        module="bitbrowser",
    )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"summary": summary, "items": ctx.db.list_profiles()}


@router.post("/{profile_id}/open")
async def open_in_bitbrowser(profile_id: int, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    profile = ctx.db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="窗口配置不存在")
    adapter = ctx.get_browser_adapter()
    try:
        # Manual "Open Browser" button should always launch a visible window for login/debugging
        session = await adapter.open_profile(profile["browser_id"], headless=False)
    except BrowserProfileBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BrowserAdapterError as exc:
        ctx.log_bus.error(
            f"打开比特浏览器窗口失败: {exc}",
            browser_id=profile["browser_id"],
            profile_name=profile["name"],
            module="bitbrowser",
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    ctx.log_bus.info(
        f"已在比特浏览器中打开窗口: {profile['name'] or profile['browser_id']}",
        browser_id=profile["browser_id"],
        profile_name=profile["name"],
        module="bitbrowser",
    )
    return {"ok": True, "ws_endpoint": session.ws_endpoint, "http_endpoint": session.http_endpoint}


@router.post("/{profile_id}/check-status")
async def check_single_account_status(
    profile_id: int, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    profile = ctx.db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="窗口配置不存在")

    adapter = ctx.get_browser_adapter()
    ctx.log_bus.info(
        f"开始检测 YouTube 账号状态: {profile['name'] or profile['browser_id']}",
        browser_id=profile["browser_id"],
        profile_name=profile["name"],
        module="health_check",
    )
    res = await check_youtube_account_status(
        adapter,
        profile["browser_id"],
        close_after=True,
        screenshot_dir=ctx.data_dirs["error_screenshots"],
    )
    updated = ctx.db.update_profile_account_status(
        profile_id,
        status=res.status,
        detail=res.detail,
        channel_name=res.channel_name,
    )
    lvl = "SUCCESS" if res.status == "normal" else ("WARN" if res.status == "not_logged_in" else "ERROR")
    ctx.log_bus.emit(
        lvl,
        f"账号状态检测结果 [{res.status}]: {res.detail}",
        browser_id=profile["browser_id"],
        profile_name=profile["name"],
        module="health_check",
    )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"profile": updated, "check_result": res.__dict__}


@router.post("/check-status/batch")
async def check_batch_account_status(
    profile_ids: list[int] | None = None, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    all_profiles = ctx.db.list_profiles()
    targets = [p for p in all_profiles if (not profile_ids or p["id"] in profile_ids)]
    settings = ctx.db.get_settings()
    sem = asyncio.Semaphore(max(1, min(5, int(settings.get("max_concurrent_browsers", 2)))))
    adapter = ctx.get_browser_adapter()
    results: list[dict[str, Any]] = []

    async def _check_one(prof: dict[str, Any]) -> None:
        async with sem:
            res = await check_youtube_account_status(
                adapter,
                prof["browser_id"],
                close_after=True,
                screenshot_dir=ctx.data_dirs["error_screenshots"],
            )
            updated = ctx.db.update_profile_account_status(
                prof["id"],
                status=res.status,
                detail=res.detail,
                channel_name=res.channel_name,
            )
            lvl = "SUCCESS" if res.status == "normal" else ("WARN" if res.status == "not_logged_in" else "ERROR")
            ctx.log_bus.emit(
                lvl,
                f"批量检测 [{res.status}]: {res.detail}",
                browser_id=prof["browser_id"],
                profile_name=prof["name"],
                module="health_check",
            )
            results.append({"profile_id": prof["id"], "status": res.status, "detail": res.detail, "profile": updated})

    ctx.log_bus.info(f"开始批量检测 {len(targets)} 个窗口的 YouTube 账号状态...", module="health_check")
    await asyncio.gather(*(_check_one(p) for p in targets))
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"checked": len(results), "results": results}


@router.get("/config/export")
def export_profiles_config(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    data = ctx.db.export_config()
    profile_count = len(data.get("profiles") or [])
    ctx.log_bus.info(f"已导出窗口与博主配置 JSON（共 {profile_count} 个窗口）", module="profiles")
    return data


@router.post("/config/import")
def import_profiles_config(
    payload: ProfilesImportPayload, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    try:
        summary = ctx.db.import_config(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=422, detail="备份数据与现有配置冲突，未导入任何项目") from exc
    ctx.log_bus.success(
        f"配置 JSON 导入成功：共导入 {summary['imported_profiles']} 个窗口配置",
        module="profiles",
    )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {
        "summary": summary,
        "ignored_security_fields": summary.get("ignored_security_fields", []),
        "items": ctx.db.list_profiles(),
    }
