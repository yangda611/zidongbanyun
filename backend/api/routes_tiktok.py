"""TikTok secUid batch tool, creator binding, historical backlog fetching & selection routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.api.state import AppContext, get_ctx
from backend.db.models import (
    EnqueueVideosRequest,
    FetchHistoryRequest,
    SecUidBatchRequest,
    SecUidBindRequest,
    VideoBatchUpdateRequest,
)
from backend.services.tiktok_service import (
    TikTokServiceError,
    batch_fetch_sec_uids,
    fetch_creator_videos,
)

router = APIRouter(prefix="/api/tiktok", tags=["tiktok"])


@router.post("/secuid/batch")
async def resolve_sec_uids(
    payload: SecUidBatchRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    proxy_url = payload.proxy_url if payload.proxy_url is not None else settings.get("proxy_url", "")
    cookie = payload.cookie if payload.cookie is not None else settings.get("tiktok_cookie", "")
    ctx.log_bus.info(
        f"开始批量获取 TikTok secUid，共 {len(payload.inputs)} 条，并发 {payload.concurrency}",
        module="secuid",
    )
    results = await batch_fetch_sec_uids(
        payload.inputs,
        proxy_url=proxy_url or "",
        cookie=cookie or "",
        concurrency=payload.concurrency,
    )
    ok_cnt = sum(1 for r in results if r["status"] == "success")
    ctx.log_bus.success(
        f"secUid 批量获取完成：成功 {ok_cnt} / 总计 {len(results)}",
        module="secuid",
    )
    return {"items": results, "success_count": ok_cnt, "total": len(results)}


@router.post("/secuid/bind")
def bind_sec_uids_to_profile(
    payload: SecUidBindRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    profile = ctx.db.get_profile(payload.profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="目标指纹浏览器窗口不存在")
    res = ctx.db.bind_creators_to_profile(
        payload.profile_id, [c.model_dump() for c in payload.creators]
    )
    ctx.log_bus.success(
        f"已将 {res['added']} 个新博主（更新 {res['updated']} 个）一键绑定至窗口 [{profile['name'] or profile['browser_id']}]",
        browser_id=profile["browser_id"],
        profile_name=profile["name"],
        module="secuid",
    )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"result": res, "profile": ctx.db.get_profile(payload.profile_id)}


@router.get("/creators")
def list_all_creators(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return {"items": ctx.db.list_creators(enabled_only=False)}


@router.post("/history/fetch")
async def fetch_history_videos(
    payload: FetchHistoryRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    targets: list[dict[str, Any]] = []

    if payload.creator_id is not None:
        creator = ctx.db.get_creator(payload.creator_id)
        if not creator:
            raise HTTPException(status_code=404, detail="未找到对应 TikTok 博主")
        targets.append(creator)
    elif payload.profile_id is not None:
        profile = ctx.db.get_profile(payload.profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail="未找到对应窗口")
        for c in profile.get("creators") or []:
            targets.append({**c, "browser_id": profile["browser_id"], "profile_name": profile["name"]})
    elif payload.sec_uid or payload.username:
        targets.append(
            {
                "id": None,
                "sec_uid": payload.sec_uid or "",
                "username": payload.username or "",
                "browser_id": "",
                "profile_name": "",
            }
        )
    else:
        raise HTTPException(status_code=400, detail="请指定博主或浏览器窗口")

    total_inserted = 0
    total_updated = 0
    errors: list[str] = []

    for creator in targets:
        try:
            videos = await asyncio.to_thread(
                fetch_creator_videos,
                username=creator.get("username", ""),
                sec_uid=creator.get("sec_uid", ""),
                count=payload.count,
                proxy_url=settings.get("proxy_url", ""),
                cookie=settings.get("tiktok_cookie", ""),
                max_duration=float(settings.get("shorts_max_duration", 180)),
                vertical_only=bool(settings.get("shorts_vertical_only", False)),
            )
            stats = ctx.db.upsert_videos(
                videos,
                default_target_browser_id=creator.get("browser_id", ""),
                creator_id=creator.get("id"),
                source_mode="backlog",
                default_selection_status="unselected",
            )
            total_inserted += stats["inserted"]
            total_updated += stats["updated"]
            ctx.log_bus.success(
                f"拉取历史视频完成 @{creator.get('username') or creator.get('sec_uid', '')[:12]}：新增 {stats['inserted']} 条，更新 {stats['updated']} 条",
                browser_id=creator.get("browser_id", ""),
                profile_name=creator.get("profile_name", ""),
                module="backlog",
            )
        except TikTokServiceError as exc:
            errors.append(str(exc))
            ctx.log_bus.error(
                f"拉取历史视频失败: {exc}",
                browser_id=creator.get("browser_id", ""),
                profile_name=creator.get("profile_name", ""),
                module="backlog",
            )

    if errors and total_inserted == 0 and total_updated == 0:
        raise HTTPException(status_code=502, detail=" ; ".join(errors))

    return {
        "inserted": total_inserted,
        "updated": total_updated,
        "errors": errors,
    }


@router.get("/videos")
def list_backlog_videos(
    creator_id: int | None = None,
    target_browser_id: str | None = None,
    selection_status: str | None = None,
    keyword: str = "",
    min_duration: float | None = None,
    max_duration: float | None = None,
    min_plays: int | None = None,
    start_time: int | None = None,
    end_time: int | None = None,
    sort_by: str = "newest_first",
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    return ctx.db.list_videos(
        creator_id=creator_id,
        target_browser_id=target_browser_id,
        selection_status=selection_status,
        keyword=keyword,
        min_duration=min_duration,
        max_duration=max_duration,
        min_plays=min_plays,
        start_time=start_time,
        end_time=end_time,
        sort_by=sort_by,
        limit=limit,
        offset=offset,
    )


@router.post("/videos/batch-update")
def batch_update_backlog_videos(
    payload: VideoBatchUpdateRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    res = ctx.db.batch_update_videos(
        payload.video_ids,
        selection_status=payload.selection_status,
        target_browser_id=payload.target_browser_id,
    )
    ctx.log_bus.info(
        f"批量更新 {res['updated']} 条历史视频（状态={payload.selection_status or '保持'}, 目标窗口={payload.target_browser_id or '保持'}）",
        module="backlog",
    )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return res


@router.post("/videos/enqueue")
def enqueue_selected_videos_now(
    payload: EnqueueVideosRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    """Immediately enqueue chosen historical videos into publish_tasks (or mark queued for daily quota)."""
    settings = ctx.db.get_settings()
    created = 0
    skipped = 0
    with ctx.db.session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM videos WHERE id IN ({','.join('?' for _ in payload.video_ids)})",
                payload.video_ids,
            ).fetchall()
        ] if payload.video_ids else []

    for row in rows:
        if not row.get("target_browser_id"):
            skipped += 1
            continue
        ctx.db.batch_update_videos([row["id"]], selection_status="queued")
        if payload.immediate:
            t = ctx.db.create_publish_task(
                video_id=row["id"],
                target_browser_id=row["target_browser_id"],
                tiktok_video_id=row["tiktok_video_id"],
                source_mode="backlog",
                title=row["title"],
                video_url=row["video_url"],
                priority=80,
                max_retries=int(settings.get("max_retries", 3)),
            )
            if t:
                created += 1
            else:
                skipped += 1
        else:
            created += 1

    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return {"created": created, "skipped": skipped}
