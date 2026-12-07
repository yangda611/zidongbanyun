"""TikTok secUid batch tool, creator binding, historical backlog fetching & selection routes."""

from __future__ import annotations

import asyncio
import inspect
import re
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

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
    clear_collector_profile_cooldown,
    download_watermark_free_video,
    expected_download_path,
    extend_media_grace,
    fetch_creator_video_candidates,
    filter_shorts_videos,
    has_verified_local_download,
    hold_media_lease,
    is_collector_failover_error,
    mark_collector_profile_cooldown,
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

# Bounded in-memory lookup mapping (resolved_downloads_dir, video_id) -> filename
# when an injected download_fn stores a file under a custom name inside data/downloads/.
_PREPARED_MEDIA_NAMES: dict[tuple[str, int], str] = {}
_PREPARED_MEDIA_LOCK = threading.Lock()
_PREPARED_MEDIA_MAX = 512


def _build_safe_download_filename(video: dict[str, Any]) -> tuple[str, str]:
    """Return (ascii_fallback, utf8_filename) safe for HTTP Content-Disposition headers."""
    raw_author = str(video.get("author_username") or "").strip().lstrip("@")
    safe_author = re.sub(r"[^a-zA-Z0-9._-]", "_", raw_author).strip("._")[:24]
    raw_vid = str(video.get("tiktok_video_id") or video.get("id") or "video").strip()
    safe_vid = re.sub(r"[^a-zA-Z0-9_-]", "", raw_vid)[:32] or "video"
    raw_title = str(video.get("title") or "").strip()
    safe_title = re.sub(r'[\x00-\x1f<>:"/\\|?*#]+', " ", raw_title)
    safe_title = re.sub(r"\s+", "_", safe_title).strip("._")[:48]

    ascii_parts = [p for p in (safe_author, f"tt_{safe_vid}") if p]
    ascii_name = "_".join(ascii_parts) + ".mp4"
    utf8_parts = [p for p in (safe_author, safe_title, safe_vid) if p]
    utf8_name = "_".join(utf8_parts) + ".mp4"
    return ascii_name, utf8_name


def _remember_prepared_media(downloads_dir: Path, video_id: int, filename: str) -> None:
    key = (str(downloads_dir.resolve()), int(video_id))
    safe_name = Path(filename).name
    with _PREPARED_MEDIA_LOCK:
        _PREPARED_MEDIA_NAMES[key] = safe_name
        while len(_PREPARED_MEDIA_NAMES) > _PREPARED_MEDIA_MAX:
            oldest = next(iter(_PREPARED_MEDIA_NAMES))
            _PREPARED_MEDIA_NAMES.pop(oldest, None)


def _resolve_local_downloaded_video(ctx: AppContext, video: dict[str, Any]) -> Path | None:
    downloads_dir = ctx.data_dirs["downloads"].resolve()
    expected = expected_download_path(downloads_dir, str(video.get("tiktok_video_id") or "")).resolve()
    if expected.is_relative_to(downloads_dir) and expected.is_file():
        try:
            if expected.stat().st_size > 0:
                return expected
        except OSError:
            pass
    with _PREPARED_MEDIA_LOCK:
        remembered = _PREPARED_MEDIA_NAMES.get((str(downloads_dir), int(video["id"])))
    if remembered:
        cand = (downloads_dir / Path(remembered).name).resolve()
        if cand.is_relative_to(downloads_dir) and cand.is_file():
            try:
                if cand.stat().st_size > 0:
                    return cand
            except OSError:
                pass
    return None


async def _ensure_video_downloaded_local(
    ctx: AppContext,
    video: dict[str, Any],
    settings: dict[str, Any],
    *,
    module: str = "media",
) -> tuple[Path, bool, dict[str, Any]]:
    """Ensure a watermark-free MP4 exists in data/downloads/ and return (path, cached, meta)."""
    downloads_dir = ctx.data_dirs["downloads"].resolve()
    proxy_url = str(settings.get("proxy_url") or "")
    cookie = str(settings.get("tiktok_cookie") or "")
    custom_ffmpeg = str(settings.get("ffmpeg_path") or "")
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
    expected_dl = expected_download_path(downloads_dir, video["tiktok_video_id"])
    cached = False
    with hold_media_lease(expected_dl):
        if ctx.scheduler._download_fn is download_watermark_free_video:
            use_local_cache = await asyncio.to_thread(
                has_verified_local_download,
                downloads_dir,
                video["tiktok_video_id"],
                custom_ffmpeg_path=custom_ffmpeg,
            )
            if use_local_cache:
                cached = True
                dl_res = await asyncio.to_thread(
                    ctx.scheduler._download_fn,
                    video["video_url"],
                    video["tiktok_video_id"],
                    downloads_dir,
                    **dl_kwargs,
                )
            else:
                preferred_bid = str(settings.get("tiktok_collector_browser_id") or "").strip()
                async with open_bitbrowser_cdp_session(
                    ctx.get_browser_adapter(),
                    candidate_profile_ids=candidate_ids,
                    preferred_browser_id=preferred_bid,
                    on_error=lambda msg: ctx.log_bus.warn(
                        f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module=module
                    ),
                ) as cdp_ws:
                    if cdp_ws:
                        dl_kwargs["cdp_ws_endpoint"] = cdp_ws
                    dl_res = await asyncio.to_thread(
                        ctx.scheduler._download_fn,
                        video["video_url"],
                        video["tiktok_video_id"],
                        downloads_dir,
                        **dl_kwargs,
                    )
        else:
            existing = _resolve_local_downloaded_video(ctx, video)
            if existing is not None:
                cached = True
                extend_media_grace(existing, seconds=600.0)
                return existing, True, {}
            dl_res = await asyncio.to_thread(
                ctx.scheduler._download_fn,
                video["video_url"],
                video["tiktok_video_id"],
                downloads_dir,
                **dl_kwargs,
            )
        source_path = Path(dl_res["file_path"]).resolve()
        if not source_path.is_relative_to(downloads_dir) or not source_path.is_file():
            raise TikTokServiceError("下载的视频文件不存在或不在下载目录中")
        _remember_prepared_media(downloads_dir, int(video["id"]), source_path.name)
        extend_media_grace(source_path, seconds=600.0)
        return source_path, cached, dict(dl_res.get("meta") or {})


class DryRunRequest(BaseModel):
    force_dedup: bool | None = None


async def _call_batch_fetch_sec_uids(
    cleaned: list[str],
    *,
    proxy_url: str,
    cookie: str,
    cdp_ws_endpoint: str,
    concurrency: int,
    cancel_event: Any = None,
    on_progress: Any = None,
    cdp_diagnostics: dict[str, Any] | None = None,
    defer_fallback_on_cdp_failure: bool = False,
    collector_label: str = "",
    on_fallback_start: Any = None,
) -> list[dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "proxy_url": proxy_url,
        "cookie": cookie,
        "cdp_ws_endpoint": cdp_ws_endpoint,
        "concurrency": concurrency,
    }
    if cancel_event is not None:
        kwargs["cancel_event"] = cancel_event
    if on_progress is not None:
        kwargs["on_progress"] = on_progress
    try:
        sig = inspect.signature(batch_fetch_sec_uids)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_varkw or "cdp_diagnostics" in sig.parameters:
            kwargs["cdp_diagnostics"] = cdp_diagnostics
        if has_varkw or "defer_fallback_on_cdp_failure" in sig.parameters:
            kwargs["defer_fallback_on_cdp_failure"] = defer_fallback_on_cdp_failure
        if collector_label and (has_varkw or "collector_label" in sig.parameters):
            kwargs["collector_label"] = collector_label
        if on_fallback_start is not None and (has_varkw or "on_fallback_start" in sig.parameters):
            kwargs["on_fallback_start"] = on_fallback_start
    except (TypeError, ValueError):
        pass
    return await batch_fetch_sec_uids(cleaned, **kwargs)


async def _run_secuid_batch_with_cdp(
    ctx: AppContext,
    settings: dict[str, Any],
    cleaned: list[str],
    *,
    effective_proxy: str,
    effective_cookie: str,
    concurrency: int,
    cancel_event: Any = None,
    on_progress: Any = None,
    on_stage: Any = None,
) -> list[dict[str, Any]]:
    """Run batch secUid resolution through BitBrowser CDP with bounded auto failover (max 2 windows)."""
    preferred_bid = str(settings.get("tiktok_collector_browser_id") or "").strip()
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
    max_windows = 1 if preferred_bid else 2
    tried_bids: set[str] = set()
    deferred_from_attempt0 = False
    preserved_results: dict[int, dict[str, Any]] = {}
    last_results: list[dict[str, Any]] = []
    fb_label = f"全局代理 {mask_proxy_url(effective_proxy)}" if effective_proxy else "直连 HTTP"

    def _win_label(bid: str) -> str:
        name = profile_names.get(bid, "")
        return name or (bid[:8] if bid else "自动")

    def _stage(msg: str | None = None, **extra: Any) -> None:
        if on_stage is not None:
            try:
                on_stage(msg, **extra)
            except Exception:
                pass

    def _merge_results(subset_indices: list[int], subset_res: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: list[dict[str, Any] | None] = [None] * len(cleaned)
        for orig_idx, item in preserved_results.items():
            if 0 <= orig_idx < len(merged):
                merged[orig_idx] = item
        for pos, orig_idx in enumerate(subset_indices):
            if pos < len(subset_res):
                merged[orig_idx] = subset_res[pos]
        return [m for m in merged if m is not None]

    for attempt in range(max_windows):
        if cancel_event is not None and cancel_event.is_set():
            break
        active_indices = [i for i in range(len(cleaned)) if i not in preserved_results]
        if not active_indices:
            return _merge_results([], [])
        active_inputs = [cleaned[i] for i in active_indices]
        mapped_progress = (
            (lambda sub_idx, item, idxs=active_indices: on_progress(idxs[sub_idx], item))
            if on_progress is not None
            else None
        )
        selected_bid = ""
        cdp_connect_err = ""

        def _on_sel(bid: str) -> None:
            nonlocal selected_bid
            selected_bid = bid

        def _on_cdp_err(msg: str) -> None:
            nonlocal cdp_connect_err
            cdp_connect_err = msg
            ctx.log_bus.warn(f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module="secuid")

        diag: dict[str, Any] = {}
        can_failover = (not preferred_bid) and (attempt + 1 < max_windows)

        if attempt == 0:
            target_hint = f" [{_win_label(preferred_bid)}]" if preferred_bid else ""
            _stage(
                f"正在连接比特浏览器{target_hint}…",
                channel_label=f"比特浏览器 · {_win_label(preferred_bid)}" if preferred_bid else "比特浏览器 · 自动",
                collector_browser_id=preferred_bid,
                collector_profile_id=profile_ids.get(preferred_bid),
            )
        else:
            _stage("正在切换至备用比特浏览器采集窗口…")

        async with open_bitbrowser_cdp_session(
            ctx.get_browser_adapter(),
            candidate_profile_ids=candidate_ids,
            preferred_browser_id=preferred_bid,
            exclude_browser_ids=tried_bids,
            cancel_event=cancel_event,
            on_selected=_on_sel,
            on_error=_on_cdp_err,
        ) as cdp_ws:
            if not cdp_ws:
                if attempt == 0 or deferred_from_attempt0:
                    warn_text = (
                        f"比特浏览器暂不可用（{cdp_connect_err}），已回退 {fb_label}"
                        if cdp_connect_err
                        else f"未获取到可用比特浏览器窗口，已回退 {fb_label}"
                    )
                    _stage(f"正在通过 {fb_label} 解析…", channel_label=fb_label, cdp_warning=warn_text)
                    sub_res = await _call_batch_fetch_sec_uids(
                        active_inputs,
                        proxy_url=effective_proxy,
                        cookie=effective_cookie,
                        cdp_ws_endpoint="",
                        concurrency=concurrency,
                        cancel_event=cancel_event,
                        on_progress=mapped_progress,
                    )
                    return _merge_results(active_indices, sub_res)
                return last_results

            if selected_bid:
                tried_bids.add(selected_bid)
            win_name = _win_label(selected_bid)
            win_pid = profile_ids.get(selected_bid)
            if attempt == 0:
                label = f"（专用窗口 {win_name} / {selected_bid[:8]}）" if preferred_bid and selected_bid else ""
                ctx.log_bus.info(f"已接入比特浏览器通道加速解析 TikTok 主页{label}", module="secuid")
                _stage(
                    f"已接入比特浏览器 [{win_name}]，正在打开采集页并解析…",
                    channel_label=f"比特浏览器 · {win_name}",
                    collector_browser_id=selected_bid,
                    collector_profile_id=win_pid,
                )
            else:
                ctx.log_bus.info(
                    f"已自动切换至备用比特浏览器采集窗口 ({win_name} / {selected_bid[:8]}) 重试解析",
                    module="secuid",
                )
                _stage(
                    f"已切换至备用窗口 [{win_name}]，正在重试解析…",
                    channel_label=f"比特浏览器 · {win_name}",
                    collector_browser_id=selected_bid,
                    collector_profile_id=win_pid,
                )

            def _on_fb_start(reason_short: str, *, _wn: str = win_name, _bid: str = selected_bid, _pid: int | None = win_pid) -> None:
                warn_msg = f"比特浏览器 [{_wn}] 未成功（{reason_short}），已回退 {fb_label}"
                _stage(
                    f"比特浏览器 [{_wn}] {reason_short}，正在回退 {fb_label}…",
                    collector_browser_id=_bid,
                    collector_profile_id=_pid,
                    cdp_warning=warn_msg,
                )

            defer_now = bool(can_failover and selected_bid)
            sub_res = await _call_batch_fetch_sec_uids(
                active_inputs,
                proxy_url=effective_proxy,
                cookie=effective_cookie,
                cdp_ws_endpoint=cdp_ws,
                concurrency=concurrency,
                cancel_event=cancel_event,
                on_progress=mapped_progress,
                cdp_diagnostics=diag,
                defer_fallback_on_cdp_failure=defer_now,
                collector_label=win_name,
                on_fallback_start=_on_fb_start,
            )
            last_results = _merge_results(active_indices, sub_res)

        if cancel_event is not None and cancel_event.is_set():
            return last_results

        any_ok = any(r.get("status") == "success" for r in last_results)
        outcome = str(diag.get("outcome") or "")
        if any_ok:
            if selected_bid:
                clear_collector_profile_cooldown(selected_bid)
            return last_results

        if outcome in ("risk_control", "network_error") and selected_bid:
            err_hint = str(diag.get("error") or diag.get("warm_error") or outcome)
            cool_sec = mark_collector_profile_cooldown(selected_bid, err_hint, category=outcome)
            win_name = _win_label(selected_bid)
            if preferred_bid:
                warn_line = (
                    f"专用采集窗口 [{win_name}] ({selected_bid[:8]}) 触发"
                    f"{'风控/拒绝' if outcome == 'risk_control' else '超时/连接异常'}：{err_hint}。"
                    "请点击「打开采集窗口」检查该窗口代理节点、过滑块或登录 1 个 TikTok 小号（全局共用）。"
                )
                ctx.log_bus.warn(warn_line, module="secuid")
                _stage(
                    cdp_warning=warn_line,
                    collector_browser_id=selected_bid,
                    collector_profile_id=profile_ids.get(selected_bid),
                )
                return last_results
            if can_failover:
                for sub_i in diag.get("terminal_indices") or ():
                    if 0 <= sub_i < len(active_indices) and sub_i < len(sub_res):
                        preserved_results[active_indices[sub_i]] = sub_res[sub_i]
                deferred_from_attempt0 = defer_now
                ctx.log_bus.warn(
                    f"采集窗口 [{win_name}] ({selected_bid[:8]}) 触发"
                    f"{'风控/拒绝' if outcome == 'risk_control' else '超时'}，"
                    f"已冷却 {int(cool_sec)}s 并尝试切换下一个可用窗口",
                    module="secuid",
                )
                continue
        return last_results

    return last_results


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
        results = await _call_batch_fetch_sec_uids(
            cleaned,
            proxy_url=effective_proxy,
            cookie=effective_cookie,
            cdp_ws_endpoint="",
            concurrency=payload.concurrency,
        )
    else:
        results = await _run_secuid_batch_with_cdp(
            ctx,
            settings,
            cleaned,
            effective_proxy=effective_proxy,
            effective_cookie=effective_cookie,
            concurrency=payload.concurrency,
        )

    ok_cnt = sum(1 for r in results if r["status"] == "success")
    summary_line = f"secUid 批量获取完成：成功 {ok_cnt} / 总计 {len(results)}"
    if ok_cnt == len(results) and len(results) > 0:
        ctx.log_bus.success(summary_line, module="secuid")
    else:
        ctx.log_bus.warn(summary_line, module="secuid")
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

    def _on_stage(msg: str | None = None, **extra: Any) -> None:
        snap = ctx.secuid_jobs.set_stage(job_id, msg, **extra)
        _emit_progress(snap)

    async def _run_job() -> None:
        try:
            running_snap = ctx.secuid_jobs.mark_items_running(job_id)
            _emit_progress(running_snap)
            if cancel_event.is_set():
                return

            if proxy_mode == "override":
                _on_stage(
                    f"正在通过临时代理 {proxy_display} 解析（已跳过比特浏览器）…",
                    channel_label=f"临时代理 · {proxy_display}",
                )
                results = await _call_batch_fetch_sec_uids(
                    cleaned,
                    proxy_url=effective_proxy,
                    cookie=effective_cookie,
                    cdp_ws_endpoint="",
                    concurrency=payload.concurrency,
                    cancel_event=cancel_event,
                    on_progress=_on_item_progress,
                )
            else:
                results = await _run_secuid_batch_with_cdp(
                    ctx,
                    settings,
                    cleaned,
                    effective_proxy=effective_proxy,
                    effective_cookie=effective_cookie,
                    concurrency=payload.concurrency,
                    cancel_event=cancel_event,
                    on_progress=_on_item_progress,
                    on_stage=_on_stage,
                )

            final_snap = ctx.secuid_jobs.complete_job(job_id, results)
            if final_snap is not None:
                _emit_progress(final_snap)
                done_line = (
                    f"secUid 批量获取完成 [{job_id}]：成功 {final_snap['success_count']} / 总计 {final_snap['total']}"
                )
                if final_snap["success_count"] == final_snap["total"] and final_snap["total"] > 0:
                    ctx.log_bus.success(done_line, module="secuid")
                else:
                    ctx.log_bus.warn(done_line, module="secuid")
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

    ctx.log_bus.info(
        f"开始拉取历史视频：共 {len(targets)} 位目标博主，每位最多拉取 {payload.count} 条",
        module="backlog",
    )

    cookie = settings.get("tiktok_cookie", "") or ""
    preferred_bid = str(settings.get("tiktok_collector_browser_id") or "").strip()
    all_profile_ids = [str(p["browser_id"]).strip() for p in ctx.db.list_profiles() if p.get("browser_id")]
    candidate_ids = list(
        dict.fromkeys([t["browser_id"] for t in targets if t.get("browser_id")] + all_profile_ids)
    )

    pending_targets = list(targets)
    tried_bids: set[str] = set()
    max_windows = 1 if preferred_bid else 2
    deferred_error: tuple[dict[str, Any], str] | None = None
    preferred_warned = False

    for attempt in range(max_windows):
        if not pending_targets:
            break
        selected_bid = ""

        def _on_sel_backlog(bid: str) -> None:
            nonlocal selected_bid
            selected_bid = bid

        switch_requested = False
        async with open_bitbrowser_cdp_session(
            ctx.get_browser_adapter(),
            candidate_profile_ids=candidate_ids,
            preferred_browser_id=preferred_bid,
            exclude_browser_ids=tried_bids,
            on_selected=_on_sel_backlog,
            on_error=lambda msg: ctx.log_bus.warn(f"比特浏览器通道暂不可用（将尝试备用通道）: {msg}", module="backlog"),
        ) as cdp_ws:
            if attempt > 0 and not cdp_ws:
                if deferred_error is not None:
                    failed_creator, err_text = deferred_error
                    deferred_error = None
                    errors.append(err_text)
                    ctx.log_bus.error(
                        f"拉取历史视频失败: {err_text}",
                        browser_id=failed_creator.get("browser_id", ""),
                        profile_name=failed_creator.get("profile_name", ""),
                        module="backlog",
                    )
                    if pending_targets and pending_targets[0] is failed_creator:
                        pending_targets = pending_targets[1:]
                if not pending_targets:
                    break
            elif attempt > 0 and cdp_ws:
                deferred_error = None
                ctx.log_bus.info(
                    f"已自动切换至备用比特浏览器采集窗口 ({selected_bid[:8]}) 继续拉取历史视频",
                    module="backlog",
                )

            if selected_bid:
                tried_bids.add(selected_bid)

            idx = 0
            while idx < len(pending_targets):
                creator = pending_targets[idx]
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
                    if selected_bid:
                        clear_collector_profile_cooldown(selected_bid)
                    ctx.log_bus.success(
                        f"拉取历史视频完成 @{creator.get('username') or creator.get('sec_uid', '')[:12]}：新增 {stats['inserted']} 条，更新 {stats['updated']} 条",
                        browser_id=creator.get("browser_id", ""),
                        profile_name=creator.get("profile_name", ""),
                        module="backlog",
                    )
                    idx += 1
                except TikTokServiceError as exc:
                    should_failover, cat = is_collector_failover_error(exc)
                    if should_failover and selected_bid:
                        cool_sec = mark_collector_profile_cooldown(selected_bid, str(exc), category=cat)
                        if preferred_bid:
                            if not preferred_warned:
                                preferred_warned = True
                                ctx.log_bus.warn(
                                    f"专用采集窗口 ({selected_bid[:8]}) 触发{'风控/验证' if cat == 'risk_control' else '超时'}，"
                                    "请检查该窗口代理节点、过一次滑块或登录 1 个 TikTok 小号（全局共用）。",
                                    module="backlog",
                                )
                        elif attempt + 1 < max_windows:
                            ctx.log_bus.warn(
                                f"采集窗口 ({selected_bid[:8]}) 触发{'风控/验证' if cat == 'risk_control' else '超时'}，"
                                f"已冷却 {int(cool_sec)}s 并尝试切换下一个可用窗口",
                                module="backlog",
                            )
                            deferred_error = (creator, str(exc))
                            pending_targets = pending_targets[idx:]
                            switch_requested = True
                            break
                    errors.append(str(exc))
                    ctx.log_bus.error(
                        f"拉取历史视频失败: {exc}",
                        browser_id=creator.get("browser_id", ""),
                        profile_name=creator.get("profile_name", ""),
                        module="backlog",
                    )
                    idx += 1
            if not switch_requested:
                pending_targets = []

    summary_msg = (
        f"拉取历史视频汇总：抓取 {total_fetched_raw} 条，新增 {total_inserted} 条，"
        f"更新 {total_updated} 条，过滤 {total_filtered_out} 条，失败 {len(errors)} 位"
    )
    if errors:
        ctx.log_bus.warn(summary_msg, module="backlog")
    else:
        ctx.log_bus.info(summary_msg, module="backlog")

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
            ctx.log_bus.warn(f"立即发布入队受限（跳过 {skipped} 条）：{warning}", module="backlog")
            raise HTTPException(status_code=400, detail=warning)
        response["warning"] = warning
    skip_suffix = f"（跳过 {skipped} 条）" if skipped else ""
    if payload.immediate:
        msg = f"已将 {created} 条历史视频加入立即发布队列{skip_suffix}"
        if response.get("warning"):
            ctx.log_bus.warn(f"{msg}；{response['warning']}", module="backlog")
        elif created > 0:
            ctx.log_bus.success(msg, module="backlog")
        else:
            ctx.log_bus.info(f"未创建新的立即发布任务{skip_suffix}", module="backlog")
    else:
        ctx.log_bus.info(
            f"已标记 {created} 条历史视频为存量待发{skip_suffix}",
            module="backlog",
        )
    ctx.log_bus.broadcast_event("stats_update", ctx.db.get_dashboard_stats())
    return response


@router.post("/videos/{video_id}/prepare-media")
async def prepare_video_media(
    video_id: int,
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Download (or reuse cached) watermark-free MP4 for local inline preview and download."""
    video = ctx.db.get_video_for_task(video_id=video_id)
    if not video:
        raise HTTPException(status_code=404, detail="视频记录不存在")

    settings = ctx.db.get_settings()
    profile = (
        ctx.db.get_profile_by_browser_id(video["target_browser_id"])
        if video.get("target_browser_id")
        else None
    )
    bid = video.get("target_browser_id") or ""
    pname = profile["name"] if profile else ""
    vid_key = str(video.get("tiktok_video_id") or video_id)
    title_preview = str(video.get("title") or vid_key)[:36]

    ctx.log_bus.info(
        f"[视频预览] 开始准备视频 [{vid_key}] {title_preview}",
        browser_id=bid,
        profile_name=pname,
        module="media",
    )
    try:
        source_path, cached, meta = await _ensure_video_downloaded_local(
            ctx, video, settings, module="media"
        )
    except Exception as exc:
        safe_err = _sanitize_exc_text(str(exc), str(settings.get("proxy_url") or ""))
        ctx.log_bus.error(
            f"[视频预览] 获取视频失败 [{vid_key}]: {safe_err}",
            browser_id=bid,
            profile_name=pname,
            module="media",
        )
        raise HTTPException(status_code=502, detail=f"获取视频失败: {safe_err}") from exc

    file_size_mb = round(source_path.stat().st_size / (1024 * 1024), 2) if source_path.is_file() else 0.0
    _ascii_name, utf8_name = _build_safe_download_filename(video)
    if cached:
        ctx.log_bus.info(
            f"[视频预览] 命中本地缓存 [{vid_key}]（{file_size_mb} MB）",
            browser_id=bid,
            profile_name=pname,
            module="media",
        )
    else:
        ctx.log_bus.success(
            f"[视频预览] 无水印视频下载完成 [{vid_key}]（{file_size_mb} MB）",
            browser_id=bid,
            profile_name=pname,
            module="media",
        )
    return {
        "ok": True,
        "video_id": video_id,
        "tiktok_video_id": vid_key,
        "cached": cached,
        "filename": source_path.name,
        "download_filename": utf8_name,
        "file_path": str(source_path),
        "file_size_mb": file_size_mb,
        "duration": round(float(meta.get("duration") or video.get("duration") or 0), 2),
        "width": int(meta.get("width") or video.get("width") or 0),
        "height": int(meta.get("height") or video.get("height") or 0),
        "stream_url": f"/api/tiktok/videos/{video_id}/media",
        "download_url": f"/api/tiktok/videos/{video_id}/media?download=1",
    }


@router.get("/videos/{video_id}/media")
def serve_video_media(
    video_id: int,
    download: bool = Query(default=False),
    ctx: AppContext = Depends(get_ctx),
) -> FileResponse:
    """Stream or download a verified local watermark-free MP4 for a backlog video."""
    video = ctx.db.get_video_for_task(video_id=video_id)
    if not video:
        raise HTTPException(status_code=404, detail="视频记录不存在")
    downloads_dir = ctx.data_dirs["downloads"].resolve()
    target = _resolve_local_downloaded_video(ctx, video)
    if target is None or not target.is_relative_to(downloads_dir):
        raise HTTPException(status_code=404, detail="本地尚未缓存该视频，请先点击预览或下载")
    acquire_media_lease(target)
    try:
        if not target.is_file():
            raise HTTPException(status_code=404, detail="本地视频文件不存在")
        headers: dict[str, str] | None = None
        if download:
            ascii_name, utf8_name = _build_safe_download_filename(video)
            headers = {
                "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(utf8_name)}"
            }
            ctx.log_bus.info(
                f"[视频下载] 导出无水印 MP4 [{video.get('tiktok_video_id') or video_id}]: {utf8_name}",
                browser_id=video.get("target_browser_id") or "",
                module="media",
            )
        return _LeasedFileResponse(target, media_type="video/mp4", headers=headers)
    except Exception:
        release_media_lease(target)
        raise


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
                    preferred_bid = str(settings.get("tiktok_collector_browser_id") or "").strip()
                    async with open_bitbrowser_cdp_session(
                        ctx.get_browser_adapter(),
                        candidate_profile_ids=candidate_ids,
                        preferred_browser_id=preferred_bid,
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
