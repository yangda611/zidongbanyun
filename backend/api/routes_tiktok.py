"""TikTok secUid batch tool, creator binding, historical backlog fetching & selection routes."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.api.state import AppContext, SecUidJobManager, get_ctx
from backend.config import DEFAULT_PUBLISH_OPTIONS, deep_merge
from backend.db.database import DailyPublishLimitReached
from backend.db.models import (
    EnqueueVideosRequest,
    FetchHistoryRequest,
    SecUidBatchRequest,
    SecUidBindRequest,
    VideoBatchUpdateRequest,
)
from backend.services.dedup_engine import normalize_dedup_options
from backend.services.tiktok_service import (
    TikTokProxyError,
    TikTokServiceError,
    _sanitize_exc_text,
    acquire_media_lease,
    batch_fetch_sec_uids,
    download_watermark_free_video,
    expected_download_path,
    extend_media_grace,
    fetch_creator_video_candidates,
    filter_shorts_videos,
    has_verified_local_download,
    hold_media_lease,
    mask_proxy_url,
    normalize_tiktok_username,
    open_bitbrowser_cdp_session,
    proxy_for_ytdlp,
    release_media_lease,
    resolve_effective_proxy,
    validate_proxy_runtime,
)
from backend.services.youtube_uploader import prepare_publish_metadata

router = APIRouter(prefix="/api/tiktok", tags=["tiktok"])


class DryRunRequest(BaseModel):
    force_dedup: bool | None = None


@router.post("/secuid/batch")
async def resolve_sec_uids(
    payload: SecUidBatchRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    settings = ctx.db.get_settings()
    cleaned = [line.strip() for line in payload.inputs if line and line.strip()]
    effective_cookie = (payload.cookie or "").strip() or str(settings.get("tiktok_cookie") or "").strip()

    try:
        effective_proxy, proxy_mode = resolve_effective_proxy(
            payload.proxy_url, settings.get("proxy_url", "")
        )
        if effective_proxy:
            validate_proxy_runtime(effective_proxy)
    except TikTokProxyError as exc:
        err_msg = str(exc)
        ctx.log_bus.warn(f"secUid 批量获取代理配置异常: {err_msg}", module="secuid")
        items = []
        for raw in cleaned:
            uname = normalize_tiktok_username(raw)
            items.append(
                {
                    "raw_input": raw,
                    "username": uname,
                    "status": "failed",
                    "error": err_msg if uname else "输入内容无效，无法解析用户名",
                    "video_count": 0,
                    "sec_uid": "",
                    "display_name": "",
                    "avatar_url": "",
                }
            )
        return {"items": items, "success_count": 0, "total": len(cleaned)}

    proxy_display = "直连" if proxy_mode == "direct" else mask_proxy_url(effective_proxy)
    ctx.log_bus.info(
        f"开始批量获取 TikTok secUid，共 {len(cleaned)} 条，并发 {payload.concurrency}（{proxy_mode}: {proxy_display}）",
        module="secuid",
    )

    if proxy_mode == "override":
        results = await batch_fetch_sec_uids(
            cleaned,
            proxy_url=effective_proxy,
            cookie=effective_cookie,
            cdp_ws_endpoint="",
            concurrency=payload.concurrency,
        )
    else:
        candidate_ids = [p["browser_id"] for p in ctx.db.list_profiles() if p.get("browser_id")]
        async with open_bitbrowser_cdp_session(
            ctx.get_browser_adapter(),
            candidate_profile_ids=candidate_ids,
            on_error=lambda msg: ctx.log_bus.warn(f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module="secuid"),
        ) as cdp_ws:
            if cdp_ws:
                ctx.log_bus.info("已接入比特浏览器通道加速解析 TikTok 主页", module="secuid")
            results = await batch_fetch_sec_uids(
                cleaned,
                proxy_url=effective_proxy,
                cookie=effective_cookie,
                cdp_ws_endpoint=cdp_ws,
                concurrency=payload.concurrency,
            )

    ok_cnt = sum(1 for r in results if r["status"] == "success")
    ctx.log_bus.success(
        f"secUid 批量获取完成：成功 {ok_cnt} / 总计 {len(results)}",
        module="secuid",
    )
    return {"items": results, "success_count": ok_cnt, "total": len(results)}


@router.post("/secuid/jobs")
async def create_secuid_job(
    payload: SecUidBatchRequest, ctx: AppContext = Depends(get_ctx)
) -> dict[str, Any]:
    cleaned = [line.strip() for line in payload.inputs if line and line.strip()]
    if not cleaned:
        raise HTTPException(status_code=400, detail="请输入至少一个 TikTok 用户名或主页链接")

    settings = ctx.db.get_settings()
    try:
        effective_proxy, proxy_mode = resolve_effective_proxy(
            payload.proxy_url, settings.get("proxy_url", "")
        )
        if effective_proxy:
            validate_proxy_runtime(effective_proxy)
    except TikTokProxyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    effective_cookie = (payload.cookie or "").strip() or str(settings.get("tiktok_cookie") or "").strip()
    proxy_display = "直连" if proxy_mode == "direct" else mask_proxy_url(effective_proxy)

    job_id, initial_snapshot, cancel_event = ctx.secuid_jobs.create_job(
        cleaned_inputs=cleaned,
        proxy_mode=proxy_mode,
        proxy_display=proxy_display,
        concurrency=payload.concurrency,
    )

    ctx.log_bus.info(
        f"创建 secUid 批量解析任务 [{job_id}]，共 {len(cleaned)} 条，并发 {payload.concurrency}（{proxy_mode}: {proxy_display}）",
        module="secuid",
    )
    ctx.log_bus.broadcast_event("secuid_job_progress", initial_snapshot)

    loop = asyncio.get_running_loop()

    def _emit_progress(snap: dict[str, Any] | None) -> None:
        if snap is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(ctx.log_bus.broadcast_event, "secuid_job_progress", snap)
        except RuntimeError:
            pass

    def _on_item_progress(idx: int, item_result: dict[str, Any]) -> None:
        snap = ctx.secuid_jobs.update_item(job_id, idx, item_result)
        _emit_progress(snap)

    async def _run_job() -> None:
        try:
            running_snap = ctx.secuid_jobs.mark_items_running(job_id)
            _emit_progress(running_snap)
            if cancel_event.is_set():
                return

            if proxy_mode == "override":
                results = await batch_fetch_sec_uids(
                    cleaned,
                    proxy_url=effective_proxy,
                    cookie=effective_cookie,
                    cdp_ws_endpoint="",
                    concurrency=payload.concurrency,
                    cancel_event=cancel_event,
                    on_progress=_on_item_progress,
                )
            else:
                candidate_ids = [p["browser_id"] for p in ctx.db.list_profiles() if p.get("browser_id")]
                async with open_bitbrowser_cdp_session(
                    ctx.get_browser_adapter(),
                    candidate_profile_ids=candidate_ids,
                    cancel_event=cancel_event,
                    on_error=lambda msg: ctx.log_bus.warn(
                        f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module="secuid"
                    ),
                ) as cdp_ws:
                    if cdp_ws:
                        ctx.log_bus.info("已接入比特浏览器通道加速解析 TikTok 主页", module="secuid")
                    results = await batch_fetch_sec_uids(
                        cleaned,
                        proxy_url=effective_proxy,
                        cookie=effective_cookie,
                        cdp_ws_endpoint=cdp_ws,
                        concurrency=payload.concurrency,
                        cancel_event=cancel_event,
                        on_progress=_on_item_progress,
                    )

            final_snap = ctx.secuid_jobs.complete_job(job_id, results)
            if final_snap is not None:
                _emit_progress(final_snap)
                ctx.log_bus.success(
                    f"secUid 批量获取完成 [{job_id}]：成功 {final_snap['success_count']} / 总计 {final_snap['total']}",
                    module="secuid",
                )
        except asyncio.CancelledError:
            snap, transitioned = ctx.secuid_jobs.cancel_job(job_id, error_msg="已手动取消")
            if transitioned and snap is not None:
                _emit_progress(snap)
            raise
        except Exception as exc:
            err_text = _sanitize_exc_text(str(exc), effective_proxy)
            if effective_proxy:
                yt_proxy = proxy_for_ytdlp(effective_proxy)
                masked_yt = mask_proxy_url(yt_proxy)
                if yt_proxy and masked_yt and masked_yt != yt_proxy:
                    err_text = err_text.replace(yt_proxy, masked_yt)
            err_text = re.sub(r"://[^/@\s]+@", "://***@", err_text)
            ctx.log_bus.error(f"secUid 解析任务异常 [{job_id}]: {err_text}", module="secuid")
            final_snap = ctx.secuid_jobs.complete_job(job_id, fallback_error=err_text or "解析任务异常")
            _emit_progress(final_snap)

    task = asyncio.create_task(_run_job())
    ctx.secuid_jobs.attach_task(job_id, task)
    return initial_snapshot


@router.get("/secuid/jobs/{job_id}")
def get_secuid_job(job_id: str, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    snap = ctx.secuid_jobs.get_job(job_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="解析任务不存在")
    return snap


@router.post("/secuid/jobs/{job_id}/cancel")
async def cancel_secuid_job(job_id: str, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    snap, transitioned = ctx.secuid_jobs.cancel_job(job_id, error_msg="已手动取消")
    if snap is None:
        raise HTTPException(status_code=404, detail="解析任务不存在")
    if transitioned:
        ctx.log_bus.warn(f"已手动取消 secUid 解析任务 [{job_id}]", module="secuid")
        ctx.log_bus.broadcast_event("secuid_job_progress", snap)
    return snap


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
        if not targets:
            raise HTTPException(status_code=400, detail="该窗口尚未绑定任何 TikTok 博主，请先在「TikTok获取助手」解析并绑定")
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
        targets = ctx.db.list_creators(enabled_only=True)
        if not targets:
            raise HTTPException(status_code=400, detail="暂无已绑定的 TikTok 博主，请先在「TikTok获取助手」解析并绑定博主")

    total_inserted = 0
    total_updated = 0
    total_fetched_raw = 0
    total_filtered_out = 0
    errors: list[str] = []

    cookie = settings.get("tiktok_cookie", "") or ""
    candidate_ids = [
        t["browser_id"] for t in targets if t.get("browser_id")
    ] or [p["browser_id"] for p in ctx.db.list_profiles() if p.get("browser_id")]

    async with open_bitbrowser_cdp_session(
        ctx.get_browser_adapter(),
        candidate_profile_ids=candidate_ids,
        on_error=lambda msg: ctx.log_bus.warn(f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module="backlog"),
    ) as cdp_ws:
        for creator in targets:
            try:
                candidates = await asyncio.to_thread(
                    fetch_creator_video_candidates,
                    username=creator.get("username", ""),
                    sec_uid=creator.get("sec_uid", ""),
                    count=payload.count,
                    proxy_url=settings.get("proxy_url", ""),
                    cookie=cookie,
                    cdp_ws_endpoint=cdp_ws,
                )
                videos = filter_shorts_videos(
                    candidates,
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
                total_fetched_raw += len(candidates)
                total_filtered_out += len(candidates) - len(videos)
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

    if len(errors) == len(targets):
        raise HTTPException(status_code=502, detail=" ; ".join(errors))

    return {
        "inserted": total_inserted,
        "updated": total_updated,
        "fetched_raw": total_fetched_raw,
        "filtered_out": total_filtered_out,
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
    limited_profiles: dict[str, str] = {}
    with ctx.db.session() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM videos WHERE id IN ({','.join('?' for _ in payload.video_ids)})",
                payload.video_ids,
            ).fetchall()
        ] if payload.video_ids else []

    for row in rows:
        browser_id = row.get("target_browser_id")
        if not browser_id:
            skipped += 1
            continue
        if not payload.immediate:
            upd = ctx.db.batch_update_videos([row["id"]], selection_status="queued")
            if upd.get("updated", 0) > 0:
                created += 1
            else:
                skipped += 1
            continue
        try:
            t = ctx.db.create_publish_task(
                video_id=row["id"],
                target_browser_id=browser_id,
                tiktok_video_id=row["tiktok_video_id"],
                source_mode="backlog",
                title=row["title"],
                video_url=row["video_url"],
                priority=80,
                max_retries=int(settings.get("max_retries", 3)),
                immediate=True,
            )
        except DailyPublishLimitReached as exc:
            limited_profiles[browser_id] = str(exc)
            skipped += 1
            continue
        if t:
            created += 1
            ctx.log_bus.broadcast_event("task_progress", t)
        else:
            skipped += 1

    response: dict[str, Any] = {"created": created, "skipped": skipped}
    if limited_profiles:
        warning = "。".join(limited_profiles.values())
        if not created:
            raise HTTPException(status_code=400, detail=warning)
        response["warning"] = warning
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return response


@router.post("/videos/{video_id}/dry-run")
async def dry_run_video_preview(
    video_id: int,
    payload: DryRunRequest | None = None,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Download + optional dedup + title/description metadata preview WITHOUT uploading to YouTube."""
    video = ctx.db.get_video_for_task(video_id=video_id)
    if not video:
        raise HTTPException(status_code=404, detail="视频记录不存在")

    settings = ctx.db.get_settings()
    profile = (
        ctx.db.get_profile_by_browser_id(video["target_browser_id"])
        if video.get("target_browser_id")
        else None
    )
    proxy_url = str(settings.get("proxy_url") or "")
    cookie = str(settings.get("tiktok_cookie") or "")
    custom_ffmpeg = str(settings.get("ffmpeg_path") or "")

    ctx.log_bus.info(
        f"[试跑演练] 开始下载并预览视频 [{video['tiktok_video_id']}]（绝不上传到 YouTube）",
        browser_id=video.get("target_browser_id") or "",
        profile_name=profile["name"] if profile else "",
        module="dry_run",
    )

    try:
        candidate_ids = (
            [video["target_browser_id"]]
            if video.get("target_browser_id")
            else [p["browser_id"] for p in ctx.db.list_profiles() if p.get("browser_id")]
        )
        dl_kwargs: dict[str, Any] = {
            "proxy_url": proxy_url,
            "cookie": cookie,
            "custom_ffmpeg_path": custom_ffmpeg,
        }
        expected_dl = expected_download_path(ctx.data_dirs["downloads"], video["tiktok_video_id"])
        with hold_media_lease(expected_dl):
            if ctx.scheduler._download_fn is download_watermark_free_video:
                use_local_cache = await asyncio.to_thread(
                    has_verified_local_download,
                    ctx.data_dirs["downloads"],
                    video["tiktok_video_id"],
                    custom_ffmpeg_path=custom_ffmpeg,
                )
                if use_local_cache:
                    dl_res = await asyncio.to_thread(
                        ctx.scheduler._download_fn,
                        video["video_url"],
                        video["tiktok_video_id"],
                        ctx.data_dirs["downloads"],
                        **dl_kwargs,
                    )
                else:
                    async with open_bitbrowser_cdp_session(
                        ctx.get_browser_adapter(),
                        candidate_profile_ids=candidate_ids,
                        on_error=lambda msg: ctx.log_bus.warn(f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module="dry_run"),
                    ) as cdp_ws:
                        if cdp_ws:
                            dl_kwargs["cdp_ws_endpoint"] = cdp_ws
                        dl_res = await asyncio.to_thread(
                            ctx.scheduler._download_fn,
                            video["video_url"],
                            video["tiktok_video_id"],
                            ctx.data_dirs["downloads"],
                            **dl_kwargs,
                        )
            else:
                dl_res = await asyncio.to_thread(
                    ctx.scheduler._download_fn,
                    video["video_url"],
                    video["tiktok_video_id"],
                    ctx.data_dirs["downloads"],
                    **dl_kwargs,
                )
            source_path = Path(dl_res["file_path"])

            dedup_enabled = bool(settings.get("dedup_enabled", False))
            if profile and profile.get("dedup_enabled") is not None:
                dedup_enabled = bool(profile["dedup_enabled"])
            if payload and payload.force_dedup is not None:
                dedup_enabled = bool(payload.force_dedup)

            final_path = source_path
            applied_stages: list[str] = []
            encoder = "original"
            out_meta: dict[str, Any] = dl_res.get("meta") or {}

            with hold_media_lease(source_path):
                if dedup_enabled:
                    raw_dedup_opts = deep_merge(
                        settings.get("dedup_options") or {},
                        (profile.get("dedup_options") or {}) if profile else {},
                    )
                    dedup_opts = normalize_dedup_options(raw_dedup_opts)
                    out_file = ctx.data_dirs["processed"] / f"dryrun_v{video_id}_{uuid.uuid4().hex[:8]}_{source_path.stem}.mp4"
                    with hold_media_lease(out_file):
                        dedup_res = await asyncio.to_thread(
                            ctx.scheduler._dedup_fn,
                            source_path,
                            out_file,
                            dedup_opts,
                            assets_dir=ctx.data_dirs["assets"],
                            custom_ffmpeg_path=custom_ffmpeg,
                        )
                        final_path = Path(dedup_res["output_path"])
                        applied_stages = list(dedup_res.get("applied_stages") or [])
                        encoder = str(dedup_res.get("encoder") or "libx264")
                        out_meta = dedup_res.get("output_meta") or out_meta
                        # Keep preview file protected across the HTTP response -> browser video GET gap
                        extend_media_grace(final_path, seconds=600.0)
                else:
                    extend_media_grace(final_path, seconds=600.0)

        pub_opts = deep_merge(
            DEFAULT_PUBLISH_OPTIONS,
            deep_merge(
                settings.get("publish_options") or {},
                (profile.get("publish_options") or {}) if profile else {},
            ),
        )
        final_title, final_desc = await prepare_publish_metadata(
            raw_title=video.get("title") or "",
            raw_description=video.get("description") or video.get("title") or "",
            author=video.get("author_username") or "",
            publish_options=pub_opts,
            llm_config=settings.get("llm"),
            proxy_url=proxy_url,
        )
    except Exception as exc:
        ctx.log_bus.error(f"[试跑演练] 失败: {exc}", module="dry_run")
        raise HTTPException(status_code=502, detail=f"试跑演练失败: {exc}") from exc

    file_size_mb = round(final_path.stat().st_size / (1024 * 1024), 2) if final_path.is_file() else 0.0
    bucket = "processed" if final_path.parent.resolve() == ctx.data_dirs["processed"].resolve() else "downloads"
    preview_url = f"/api/tiktok/dry-run/file/{bucket}/{final_path.name}"

    ctx.log_bus.success(
        f"[试跑演练完成] 标题: {final_title[:40]} | 去重: {'是' if dedup_enabled else '原片'} ({encoder})",
        module="dry_run",
    )
    return {
        "ok": True,
        "video_id": video_id,
        "final_title": final_title,
        "final_description": final_desc,
        "visibility": pub_opts.get("visibility", "public"),
        "not_made_for_kids": bool(pub_opts.get("not_made_for_kids", True)),
        "dedup_used": dedup_enabled,
        "applied_stages": applied_stages,
        "encoder": encoder,
        "file_path": str(final_path),
        "file_size_mb": file_size_mb,
        "duration": round(float(out_meta.get("duration") or video.get("duration") or 0), 2),
        "width": int(out_meta.get("width") or video.get("width") or 0),
        "height": int(out_meta.get("height") or video.get("height") or 0),
        "preview_url": preview_url,
    }


class _LeasedFileResponse(FileResponse):
    """FileResponse holding a media lease until response streaming terminates (including aborts)."""

    def __init__(self, path: Path, *args: Any, **kwargs: Any) -> None:
        self._lease_path = path
        self._lease_released = False
        super().__init__(str(path), *args, **kwargs)

    def _release(self) -> None:
        if not self._lease_released:
            self._lease_released = True
            release_media_lease(self._lease_path)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release()


@router.get("/dry-run/file/{bucket}/{filename}")
def serve_dry_run_video(
    bucket: str, filename: str, ctx: AppContext = Depends(get_ctx)
) -> FileResponse:
    if bucket not in ("downloads", "processed"):
        raise HTTPException(status_code=400, detail="非法目录")
    base_dir = ctx.data_dirs[bucket].resolve()
    target = (base_dir / Path(filename).name).resolve()
    if not target.is_relative_to(base_dir):
        raise HTTPException(status_code=404, detail="预览视频文件不存在")
    acquire_media_lease(target)
    try:
        if not target.is_file():
            raise HTTPException(status_code=404, detail="预览视频文件不存在")
        return _LeasedFileResponse(target, media_type="video/mp4")
    except Exception:
        release_media_lease(target)
        raise
