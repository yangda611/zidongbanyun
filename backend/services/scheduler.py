"""Automation scheduler: realtime creator monitor, backlog daily quota dispatcher, and concurrent worker pool."""

from __future__ import annotations

import asyncio
import random
import tempfile
import threading
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.adapters.browser_base import BrowserAdapter
from backend.config import DEFAULT_PUBLISH_OPTIONS, deep_merge
from backend.db.database import Database, RUNNING_TASK_STATUSES, TaskRetryConflict, local_today_prefix, utc_now_iso
from backend.local_source import LocalSourceChanged, LocalSourceIdentity, delete_verified_source, read_local_source, verified_snapshot
from backend.services.cancellation import run_cancellable_thread, wait_with_cancel_event
from backend.services.dedup_engine import (
    Cancelled,
    MediaError,
    MissingFFprobe,
    kill_all_active_ffmpeg,
    media_process_scope,
    normalize_dedup_options,
    probe_video,
    require_ffprobe,
    run_dedup,
)
from backend.services.log_bus import LogBus
from backend.services.tiktok_service import (
    CreatorVideoResults,
    clear_collector_profile_cooldown,
    download_watermark_free_video,
    expected_download_path,
    fetch_creator_videos,
    has_verified_local_download,
    hold_media_lease,
    is_collector_failover_error,
    mark_collector_profile_cooldown,
    open_bitbrowser_cdp_session,
    shorts_eligibility_error,
    try_unlink_unleased_media,
)
from backend.services.youtube_uploader import (
    YouTubePublishConfirmationUnknown,
    YouTubeUploadError,
    prepare_publish_metadata,
    upload_youtube_short,
)


class ShortsEligibilityError(MediaError):
    """The file failed the final Shorts check before opening the upload workflow."""



def is_within_publish_window(now_local: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if now_local falls inside [start_hhmm, end_hhmm] (supports overnight windows)."""
    try:
        sh, sm = (int(x) for x in start_hhmm.strip().split(":", 1))
        eh, em = (int(x) for x in end_hhmm.strip().split(":", 1))
    except ValueError:
        return True
    cur = now_local.hour * 60 + now_local.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m <= end_m:
        return start_m <= cur <= end_m
    return cur >= start_m or cur <= end_m


def interval_satisfied(
    last_published_at: str | None,
    now_utc: datetime,
    min_interval_minutes: int,
    jitter_minutes: int = 0,
    jitter_offset: int | None = None,
) -> bool:
    """Check if enough time has elapsed since last_published_at (with optional jitter)."""
    if not last_published_at or min_interval_minutes <= 0:
        return True
    try:
        last_dt = datetime.fromisoformat(last_published_at)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    delta_j = jitter_offset if jitter_offset is not None else (
        random.randint(-jitter_minutes, jitter_minutes) if jitter_minutes > 0 else 0
    )
    required_min = max(0, min_interval_minutes + delta_j)
    return (now_utc - last_dt) >= timedelta(minutes=required_min)


def _creator_watermark(creator: dict[str, Any]) -> tuple[str, int, bool]:
    video_id = str(creator["baseline_video_id"] or "")
    timestamp = int(creator["baseline_create_time"] or 0)
    return video_id, timestamp, bool(video_id or timestamp or creator["last_polled_at"])


class AutomationScheduler:
    """Coordinates realtime TikTok polling, backlog daily quota dispatch, local folder watch, and uploads."""

    def __init__(
        self,
        db: Database,
        log_bus: LogBus,
        data_dirs: dict[str, Path],
        *,
        browser_adapter_factory: Callable[[dict[str, Any]], BrowserAdapter] | None = None,
        fetch_videos_fn: Callable[..., list[dict[str, Any]]] = fetch_creator_videos,
        download_fn: Callable[..., dict[str, Any]] = download_watermark_free_video,
        dedup_fn: Callable[..., dict[str, Any]] = run_dedup,
        upload_fn: Callable[..., Any] = upload_youtube_short,
    ):
        self.db = db
        self.log_bus = log_bus
        self.data_dirs = data_dirs
        self._browser_adapter_factory = browser_adapter_factory or self._default_browser_adapter
        self._fetch_videos_fn = fetch_videos_fn
        self._download_fn = download_fn
        self._dedup_fn = dedup_fn
        self._upload_fn = upload_fn

        self._lifecycle_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._poll_cancel_event = threading.Event()
        self._media_scope = f"scheduler:{id(self)}"
        self._loops: list[asyncio.Task[Any]] = []
        self._loop_errors: dict[str, str] = {}
        self._active_workers: dict[int, asyncio.Task[Any]] = {}
        self._cancel_events: dict[int, threading.Event] = {}
        self._task_state_lock = threading.Lock()
        self._submitting_tasks: set[int] = set()
        self._busy_browsers: set[str] = set()
        self._publish_limit_log_day = ""
        self._publish_limited_browsers: set[str] = set()
        self._last_backlog_dispatch: dict[str, datetime] = {}
        self._local_file_min_age_seconds = 3.0
        self._last_log_prune_monotonic = time.monotonic()
        self._log_prune_interval_seconds = 6 * 3600.0

    def maybe_prune_logs(self, *, force: bool = False) -> dict[str, Any] | None:
        """Periodically prune expired or oversized log files during long-running operation."""
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_log_prune_monotonic) < self._log_prune_interval_seconds:
            return None
        self._last_log_prune_monotonic = now_mono
        settings = self.db.get_settings()
        try:
            days = max(0, min(365, int(settings.get("log_retention_days", 7))))
        except (TypeError, ValueError):
            days = 7
        self.log_bus.configure_retention(retention_days=days)
        res = self.log_bus.prune_old_logs(retention_days=days)
        if res["removed_files"] > 0 or res["truncated_active"]:
            parts: list[str] = []
            if res["removed_files"] > 0:
                parts.append(f"删除 {res['removed_files']} 个过期/超限日志文件")
            if res["truncated_active"]:
                parts.append("裁剪今日超大日志文件")
            self.log_bus.info(
                f"定时自动日志清理：{'，'.join(parts)}，释放 {res['freed_mb']} MB",
                module="system",
            )
        return res

    def has_submitting_tasks(self) -> bool:
        with self._task_state_lock:
            return bool(self._submitting_tasks)

    @staticmethod
    def _default_browser_adapter(settings: dict[str, Any]) -> BrowserAdapter:
        return BitBrowserAdapter(
            host=str(settings.get("bitbrowser_host", "127.0.0.1")),
            port=int(settings.get("bitbrowser_port", 54345)),
            default_headless=bool(settings.get("bitbrowser_headless", True)),
        )

    def get_browser_adapter(self) -> BrowserAdapter:
        return self._browser_adapter_factory(self.db.get_settings())

    @property
    def running(self) -> bool:
        return bool(self._loops) and not self._stop_event.is_set() and all(not task.done() for task in self._loops)

    def status_dict(self) -> dict[str, Any]:
        active = {task.get_name(): not task.done() for task in self._loops}
        return {
            "running": self.running,
            "loops": {
                name: {"alive": active.get(name, False), "last_error": self._loop_errors.get(name)}
                for name in ("realtime_monitor", "backlog_scheduler", "worker_dispatcher")
            },
            "active_workers": len(self._active_workers),
            "busy_browsers": sorted(self._busy_browsers),
        }

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self.running:
                return
            for task in self._loops:
                task.cancel()
            await asyncio.gather(*self._loops, return_exceptions=True)
            self._stop_event.clear()
            self._poll_cancel_event = threading.Event()
            self._loop_errors.clear()
            self._loops = [
                asyncio.create_task(self._realtime_monitor_loop(), name="realtime_monitor"),
                asyncio.create_task(self._backlog_scheduler_loop(), name="backlog_scheduler"),
                asyncio.create_task(self._worker_dispatcher_loop(), name="worker_dispatcher"),
            ]
            for task in self._loops:
                task.add_done_callback(self._on_loop_done)
            self.log_bus.success("全自动监控与搬运引擎已启动", module="scheduler")
            self.log_bus.broadcast_event("scheduler_status", self.status_dict())

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            if not self._loops and not self._active_workers:
                return
            self._stop_event.set()
            self._poll_cancel_event.set()
            workers = self._active_workers.copy()
            with self._task_state_lock:
                interrupted = [task_id for task_id in workers if task_id not in self._submitting_tasks]
                for task_id in interrupted:
                    if event := self._cancel_events.get(task_id):
                        event.set()
            for task_id in interrupted:
                workers[task_id].cancel()
            for task in self._loops:
                task.cancel()
            await asyncio.to_thread(kill_all_active_ffmpeg, scope=self._media_scope)
            await asyncio.gather(*self._loops, *workers.values(), return_exceptions=True)
            self._loops.clear()
            self.db.recover_interrupted_tasks(interrupted)
            self._active_workers.clear()

            self.log_bus.warn("全自动监控与搬运引擎已停止", module="scheduler")
            self.log_bus.broadcast_event("scheduler_status", self.status_dict())

    def _on_loop_done(self, task: asyncio.Task[Any]) -> None:
        if task.cancelled() or self._stop_event.is_set():
            return
        name = task.get_name()
        error = task.exception()
        self._loop_errors[name] = f"{type(error).__name__}: {error}" if error else "循环意外退出"
        self.log_bus.error(f"{name}: {self._loop_errors[name]}", module="scheduler")
        self.log_bus.broadcast_event("scheduler_status", self.status_dict())

    def _record_loop_iteration(self, name: str, error: Exception | None = None) -> None:
        summary = f"{type(error).__name__}: {error}" if error else None
        if self._loop_errors.get(name) == summary:
            return
        if summary is None:
            self._loop_errors.pop(name, None)
        else:
            self._loop_errors[name] = summary
        self.log_bus.broadcast_event("scheduler_status", self.status_dict())

    def cancel_task_execution(self, task_id: int) -> dict[str, Any] | None:
        with self._task_state_lock:
            if task_id in self._submitting_tasks:
                return None
            updated = self.db.update_task(
                task_id,
                expected_statuses=("pending", *RUNNING_TASK_STATUSES, "failed", "cancelled"),
                status="cancelled",
                stage_message="已手动取消",
                completed_at=utc_now_iso(),
            )
            if updated:
                if event := self._cancel_events.get(task_id):
                    event.set()
                self.log_bus.broadcast_event("task_progress", updated)
            return updated

    def retry_task_execution(self, task_id: int, *, confirm_uncertain: bool = False) -> dict[str, Any] | None:
        identity = None
        task = self.db.get_task(task_id)
        if task and task["local_source_path"] and task["failed_stage"] == "local_source" and task["local_source_sha256"]:
            try:
                identity = read_local_source(Path(task["local_source_path"]))
            except (LocalSourceChanged, OSError) as exc:
                raise TaskRetryConflict(str(LocalSourceChanged())) from exc
        with self._task_state_lock:
            if task_id in self._submitting_tasks:
                return None
            updated = self.db.retry_publish_task(task_id, confirm_uncertain=confirm_uncertain, local_identity=identity)
            if updated:
                if event := self._cancel_events.get(task_id):
                    event.set()
                self.log_bus.broadcast_event("task_progress", updated)
            return updated

    # ------------------------------------------------------------------
    # Channel A: Realtime New Video Monitoring (with Baseline Protection)
    # ------------------------------------------------------------------
    async def poll_all_creators_once(self, *, cancel_event: threading.Event | None = None) -> dict[str, int]:
        """Poll all enabled TikTok creators once. First poll establishes baseline without mass-uploading backlog."""
        cancel_event = cancel_event or threading.Event()
        settings = self.db.get_settings()
        creators = self.db.list_creators(enabled_only=True)
        new_enqueued = 0
        baselines_set = 0
        errors = 0
        if not creators:
            self.log_bus.info("本轮监控跳过：当前暂无已启用的 TikTok 博主", module="monitor")
            self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())
            return {"new_enqueued": 0, "baselines_set": 0, "errors": 0}

        self.log_bus.info(
            f"开始新一轮博主监控轮询：共 {len(creators)} 位已启用博主",
            module="monitor",
        )

        def _emit_poll_summary() -> None:
            summary = (
                f"本轮博主监控完成：检查 {len(creators)} 位博主，"
                f"新作品入队 {new_enqueued} 条，新建基线 {baselines_set} 个，失败 {errors} 个"
            )
            if errors > 0:
                self.log_bus.warn(summary, module="monitor")
            elif new_enqueued > 0:
                self.log_bus.success(summary, module="monitor")
            else:
                self.log_bus.info(summary, module="monitor")

        cookie = settings.get("tiktok_cookie", "") or ""
        if self._fetch_videos_fn is fetch_creator_videos and creators:
            preferred_bid = str(settings.get("tiktok_collector_browser_id") or "").strip()
            all_profile_ids = [
                str(p["browser_id"]).strip() for p in self.db.list_profiles() if p.get("browser_id")
            ]
            candidate_ids = list(
                dict.fromkeys([c["browser_id"] for c in creators if c.get("browser_id")] + all_profile_ids)
            )
            pending_creators = list(creators)
            tried_bids: set[str] = set()
            max_windows = 1 if preferred_bid else 2
            deferred_error: tuple[dict[str, Any], Exception] | None = None
            preferred_warned = False

            for attempt in range(max_windows):
                if not pending_creators or cancel_event.is_set():
                    break
                selected_bid = ""

                def _on_sel_poll(bid: str) -> None:
                    nonlocal selected_bid
                    selected_bid = bid

                switch_requested = False
                async with open_bitbrowser_cdp_session(
                    self.get_browser_adapter(),
                    candidate_profile_ids=candidate_ids,
                    preferred_browser_id=preferred_bid,
                    exclude_browser_ids=tried_bids,
                    on_selected=_on_sel_poll,
                    on_error=lambda msg: self.log_bus.warn(f"定时监控无法接入比特浏览器通道: {msg}", module="monitor"),
                    cancel_event=cancel_event,
                ) as cdp_ws:
                    if attempt > 0 and not cdp_ws:
                        if deferred_error is not None:
                            failed_creator, failed_exc = deferred_error
                            deferred_error = None
                            errors += 1
                            self.log_bus.error(
                                f"轮询博主 @{failed_creator['username'] or failed_creator['sec_uid'][:12]} 失败: {failed_exc}",
                                browser_id=failed_creator["browser_id"],
                                profile_name=failed_creator["profile_name"],
                                module="monitor",
                            )
                            if pending_creators and pending_creators[0] is failed_creator:
                                pending_creators = pending_creators[1:]
                        if not pending_creators:
                            break
                    elif attempt > 0 and cdp_ws:
                        deferred_error = None
                        self.log_bus.info(
                            f"定时监控已自动切换至备用采集窗口 ({selected_bid[:8]}) 继续轮询",
                            module="monitor",
                        )

                    if selected_bid:
                        tried_bids.add(selected_bid)

                    idx = 0
                    while idx < len(pending_creators) and not cancel_event.is_set():
                        creator = pending_creators[idx]
                        try:
                            videos = await run_cancellable_thread(
                                cancel_event, self._fetch_realtime_observation, creator, settings, cdp_ws, cancel_event,
                            )
                        except Cancelled:
                            break
                        except Exception as exc:
                            is_cdp_fail, effective_cat = is_collector_failover_error(exc)
                            if is_cdp_fail and selected_bid:
                                cool_sec = mark_collector_profile_cooldown(
                                    selected_bid, str(exc), category=effective_cat
                                )
                                if preferred_bid:
                                    if not preferred_warned:
                                        preferred_warned = True
                                        self.log_bus.warn(
                                            f"专用采集窗口 ({selected_bid[:8]}) 触发{'风控/验证' if effective_cat == 'risk_control' else '超时'}，"
                                            "请检查该窗口代理节点、过一次滑块或登录 1 个 TikTok 小号（全局共用）。",
                                            module="monitor",
                                        )
                                elif attempt + 1 < max_windows:
                                    self.log_bus.warn(
                                        f"采集窗口 ({selected_bid[:8]}) 触发{'风控/验证' if effective_cat == 'risk_control' else '超时'}，"
                                        f"已冷却 {int(cool_sec)}s 并尝试切换下一个可用窗口",
                                        module="monitor",
                                    )
                                    deferred_error = (creator, exc)
                                    pending_creators = pending_creators[idx:]
                                    switch_requested = True
                                    break
                            errors += 1
                            self.log_bus.error(
                                f"轮询博主 @{creator['username'] or creator['sec_uid'][:12]} 失败: {exc}",
                                browser_id=creator["browser_id"],
                                profile_name=creator["profile_name"],
                                module="monitor",
                            )
                            idx += 1
                            continue
                        if cancel_event.is_set():
                            break
                        if selected_bid:
                            clear_collector_profile_cooldown(selected_bid)
                        enq, base, incomplete = self._process_polled_creator_videos(creator, videos, settings)
                        new_enqueued += enq
                        baselines_set += base
                        errors += incomplete
                        idx += 1
                    if not switch_requested:
                        pending_creators = []
            _emit_poll_summary()
            self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())
            return {"new_enqueued": new_enqueued, "baselines_set": baselines_set, "errors": errors}

        for creator in creators:
            if cancel_event.is_set():
                break
            try:
                videos = await run_cancellable_thread(
                    cancel_event, self._fetch_videos_fn,
                    username=creator["username"],
                    sec_uid=creator["sec_uid"],
                    count=20,
                    proxy_url=settings.get("proxy_url", ""),
                    cookie=cookie,
                    max_duration=float(settings.get("shorts_max_duration", 180)),
                    vertical_only=bool(settings.get("shorts_vertical_only", False)),
                    cancel_event=cancel_event,
                )
            except Cancelled:
                break
            except Exception as exc:
                errors += 1
                self.log_bus.error(
                    f"轮询博主 @{creator['username'] or creator['sec_uid'][:12]} 失败: {exc}",
                    browser_id=creator["browser_id"],
                    profile_name=creator["profile_name"],
                    module="monitor",
                )
                continue
            if cancel_event.is_set():
                break
            enq, base, incomplete = self._process_polled_creator_videos(creator, videos, settings)
            new_enqueued += enq
            baselines_set += base
            errors += incomplete

        _emit_poll_summary()
        self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())
        return {"new_enqueued": new_enqueued, "baselines_set": baselines_set, "errors": errors}

    def _fetch_realtime_observation(
        self, creator: dict[str, Any], settings: dict[str, Any], cdp_ws: str, cancel_event: threading.Event,
    ) -> list[dict[str, Any]]:
        _, timestamp, observed = _creator_watermark(creator)
        options = {
            "username": creator["username"],
            "sec_uid": creator["sec_uid"],
            "proxy_url": settings.get("proxy_url", ""),
            "cookie": settings.get("tiktok_cookie", "") or "",
            "max_duration": float(settings.get("shorts_max_duration", 180)),
            "vertical_only": bool(settings.get("shorts_vertical_only", False)),
            "cdp_ws_endpoint": cdp_ws,
            "cancel_event": cancel_event,
        }
        result = self._fetch_videos_fn(
            count=350 if observed else 20, stop_before_time=timestamp if observed else None, **options,
        )
        if (observed or not isinstance(result, CreatorVideoResults) or not result.complete
                or result.exhausted or not result.raw_videos):
            return result
        # A head sample can end in the middle of the newest second. Establish the
        # baseline only after a scan covering every ID in that second.
        head = max(int(video.get("create_time") or 0) for video in result.raw_videos)
        if head <= 0:
            return CreatorVideoResults([], reason="TikTok 作品缺少创建时间，无法建立水位")
        confirmed = self._fetch_videos_fn(count=350, stop_before_time=head, **options)
        if isinstance(confirmed, CreatorVideoResults) and (
            not confirmed.raw_videos or not (confirmed.exhausted or confirmed.reached_boundary)
        ):
            return CreatorVideoResults([], reason=confirmed.reason or "首次采集无法确认最新作品的时间边界")
        return confirmed

    def _process_polled_creator_videos(
        self, creator: dict[str, Any], videos: list[dict[str, Any]], settings: dict[str, Any]
    ) -> tuple[int, int, int]:
        handle = creator["username"] or creator["sec_uid"][:12]
        raw_videos = getattr(videos, "raw_videos", videos)
        watermark = _creator_watermark(creator)
        reason = ""
        if isinstance(videos, CreatorVideoResults):
            if not videos.complete or (watermark[2] and not (videos.exhausted or videos.reached_boundary)):
                reason = videos.reason or "未在本轮采集预算内追平水位"
            elif any(int(video.get("create_time") or 0) <= 0 for video in raw_videos):
                reason = "TikTok 作品缺少创建时间，无法确认采集水位"
        if reason:
            self.log_bus.warn(
                f"轮询 @{handle} 未完成，保留原水位：{reason}",
                browser_id=creator["browser_id"],
                profile_name=creator["profile_name"],
                module="monitor",
            )
            return 0, 0, 1

        initialized, created_list = self.db.commit_creator_poll(
            creator_id=creator["id"],
            browser_id=creator["browser_id"],
            videos=videos,
            observed_videos=raw_videos,
            max_retries=int(settings.get("max_retries", 3)),
            expected_watermark=watermark,
        )
        if initialized:
            latest = max(raw_videos, key=lambda v: int(v.get("create_time") or 0), default={})
            latest_vid = latest.get("video_id") or latest.get("tiktok_video_id") or "暂无作品"
            self.log_bus.info(
                f"已为博主 @{handle} 建立监控基线 (最新作品 {latest_vid})，跳过历史存量自动发布",
                browser_id=creator["browser_id"],
                profile_name=creator["profile_name"],
                module="monitor",
            )
            return 0, 1, 0

        if not created_list:
            self.log_bus.info(
                f"轮询 @{handle} 完成：检查 {len(videos)} 条作品，无新作品",
                browser_id=creator["browser_id"],
                profile_name=creator["profile_name"],
                module="monitor",
            )
            return 0, 0, 0

        for created in created_list:
            self.log_bus.broadcast_event("task_progress", created)
            self.log_bus.success(
                f"发现新作品 [{created['tiktok_video_id']}] {str(created.get('title', ''))[:40]} -> 已高优先级入队",
                browser_id=creator["browser_id"],
                profile_name=creator["profile_name"],
                task_id=created["id"],
                module="monitor",
            )
        return len(created_list), 0, 0

    # ------------------------------------------------------------------
    # Channel B: Backlog Daily N-Video Quota Dispatcher + Local Watcher
    # ------------------------------------------------------------------
    def dispatch_backlog_once(
        self,
        *,
        now_local: datetime | None = None,
        now_utc: datetime | None = None,
        jitter_offset: int | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate every enabled profile's daily backlog quota, time window, and interval; enqueue eligible videos."""
        local_now = now_local or datetime.now()
        utc_now = now_utc or datetime.now(timezone.utc)
        today_str = local_now.strftime("%Y-%m-%d")
        settings = self.db.get_settings()
        max_retries = int(settings.get("max_retries", 3))
        created_tasks: list[dict[str, Any]] = []

        for profile in self.db.list_profiles():
            if not profile["enabled"]:
                continue
            bid = profile["browser_id"]
            quota = int(profile.get("daily_backlog_quota", 0))
            total_limit = int(profile.get("daily_total_limit") or 0)

            if not is_within_publish_window(
                local_now,
                profile.get("publish_window_start", "08:00"),
                profile.get("publish_window_end", "23:00"),
            ):
                continue

            usage = self.db.count_profile_daily_usage(bid, local_date=today_str)
            if total_limit > 0 and usage["committed_total"] >= total_limit:
                continue

            # Check interval against both last published and last dispatched
            last_ref = profile.get("last_published_at")
            if bid in self._last_backlog_dispatch:
                disp_dt = self._last_backlog_dispatch[bid]
                if disp_dt.tzinfo is None:
                    disp_dt = disp_dt.replace(tzinfo=timezone.utc)
                use_disp = not last_ref
                if last_ref:
                    try:
                        ref_dt = datetime.fromisoformat(last_ref)
                        if ref_dt.tzinfo is None:
                            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                        use_disp = disp_dt > ref_dt
                    except ValueError:
                        use_disp = True
                if use_disp:
                    last_ref = disp_dt.isoformat()

            if not interval_satisfied(
                last_ref,
                utc_now,
                int(profile.get("min_interval_minutes", 90)),
                int(profile.get("interval_jitter_minutes", 15)),
                jitter_offset=jitter_offset,
            ):
                continue

            # 1) Historical backlog video dispatch
            if quota > 0 and usage["committed_backlog"] < quota:
                next_vid = self.db.get_next_queued_backlog_video(
                    bid, sort_order=profile.get("backlog_sort_order", "newest_first")
                )
                if next_vid:
                    task = self.db.create_publish_task(
                        video_id=next_vid["id"],
                        target_browser_id=bid,
                        tiktok_video_id=next_vid["tiktok_video_id"],
                        source_mode="backlog",
                        title=next_vid["title"],
                        video_url=next_vid["video_url"],
                        priority=50,
                        max_retries=max_retries,
                        local_date=today_str,
                        require_queued=True,
                    )
                    if task:
                        self._last_backlog_dispatch[bid] = utc_now
                        created_tasks.append(task)
                        self.log_bus.broadcast_event("task_progress", task)
                        self.log_bus.info(
                            f"存量配额调度入队 ({usage['committed_backlog'] + 1}/{quota}): {next_vid['title'][:40]}",
                            browser_id=bid,
                            profile_name=profile["name"],
                            task_id=task["id"],
                            module="backlog",
                        )
                        continue

            # 2) Optional local video folder watcher (skip dirs, empty files, and actively-copying files)
            if profile.get("local_upload_enabled") and profile.get("local_upload_dir"):
                local_dir = Path(profile["local_upload_dir"])
                enforce_age = now_local is None and self._local_file_min_age_seconds > 0
                wall_now = time.time()
                if local_dir.is_dir():
                    for fpath in sorted(local_dir.iterdir()):
                        if fpath.suffix.lower() not in (".mp4", ".mov", ".mkv"):
                            continue
                        with hold_media_lease(fpath):
                            if not fpath.is_file():
                                continue
                            try:
                                st = fpath.stat()
                                if st.st_size <= 0 or (enforce_age and wall_now - st.st_mtime < self._local_file_min_age_seconds):
                                    continue
                                identity = read_local_source(fpath)
                            except (OSError, LocalSourceChanged):
                                continue
                            task = self.db.create_publish_task(
                                target_browser_id=bid,
                                tiktok_video_id=identity.key,
                                source_mode="local",
                                title=fpath.stem,
                                local_source_path=str(fpath),
                                local_identity=identity,
                                priority=30,
                                max_retries=max_retries,
                                local_date=today_str,
                            )
                        if task:
                            self._last_backlog_dispatch[bid] = utc_now
                            created_tasks.append(task)
                            self.log_bus.broadcast_event("task_progress", task)
                            self.log_bus.info(
                                f"本地文件夹视频入队: {fpath.name}",
                                browser_id=bid,
                                profile_name=profile["name"],
                                task_id=task["id"],
                                module="local",
                            )
                            break

        if created_tasks:
            self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())
        return created_tasks

    # ------------------------------------------------------------------
    # Background Loops
    # ------------------------------------------------------------------
    async def _realtime_monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.poll_all_creators_once(cancel_event=self._poll_cancel_event)
                self._record_loop_iteration("realtime_monitor")
            except Exception as exc:
                self._record_loop_iteration("realtime_monitor", exc)
                self.log_bus.error(f"实时监控循环异常: {exc}", module="monitor")

            settings = self.db.get_settings()
            interval_min = max(1, int(settings.get("poll_interval_minutes", 12)))
            jitter_min = max(0, int(settings.get("poll_jitter_minutes", 3)))
            sleep_sec = max(30, (interval_min + random.randint(-jitter_min, jitter_min)) * 60)
            next_run = (datetime.now() + timedelta(seconds=sleep_sec)).strftime("%H:%M:%S")
            sleep_min = round(sleep_sec / 60, 1)
            self.log_bus.info(
                f"等待下一轮监控轮询：约 {sleep_min:g} 分钟后（预计 {next_run}）",
                module="monitor",
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_sec)
            except asyncio.TimeoutError:
                pass

    async def _backlog_scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            scan = asyncio.create_task(asyncio.to_thread(self.dispatch_backlog_once))
            try:
                await asyncio.shield(scan)
                self._record_loop_iteration("backlog_scheduler")
            except asyncio.CancelledError:
                # Finish the in-flight database write before a scheduler restart or takeover.
                await asyncio.gather(scan, return_exceptions=True)
                raise
            except Exception as exc:
                self._record_loop_iteration("backlog_scheduler", exc)
                self.log_bus.error(f"存量配额调度循环异常: {exc}", module="backlog")
            try:
                self.maybe_prune_logs()
            except Exception as exc:
                self.log_bus.warn(f"定时自动日志清理异常: {exc}", module="system")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass

    async def _worker_dispatcher_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                settings = self.db.get_settings()
                max_conc = max(1, min(10, int(settings.get("max_concurrent_browsers", 2))))
                today = local_today_prefix()
                if self._publish_limit_log_day != today:
                    self._publish_limit_log_day = today
                    self._publish_limited_browsers.clear()
                while len(self._active_workers) < max_conc:
                    quota_blocked: list[dict[str, Any]] = []
                    now_local = datetime.now()
                    now_utc = datetime.now(timezone.utc)

                    def _auto_backlog_allowed(
                        prof: dict[str, Any], backlog_used: int, _cand: dict[str, Any]
                    ) -> bool:
                        quota = int(prof.get("daily_backlog_quota", 0))
                        if quota <= 0 or backlog_used >= quota:
                            return False
                        if not is_within_publish_window(
                            now_local,
                            prof.get("publish_window_start", "08:00"),
                            prof.get("publish_window_end", "23:00"),
                        ):
                            return False
                        return interval_satisfied(
                            prof.get("last_published_at"),
                            now_utc,
                            int(prof.get("min_interval_minutes", 90)),
                            int(prof.get("interval_jitter_minutes", 15)),
                        )

                    next_task = self.db.pick_next_pending_task(
                        self._busy_browsers,
                        local_date=today,
                        quota_blocked=quota_blocked,
                        auto_backlog_allowed_fn=_auto_backlog_allowed,
                    )
                    for profile in quota_blocked:
                        bid = profile["browser_id"]
                        if bid not in self._publish_limited_browsers:
                            self._publish_limited_browsers.add(bid)
                            self.log_bus.info(
                                f"已达今日发布总上限（{profile['daily_used']}/{profile['daily_total_limit']}），等待名额释放或次日恢复",
                                browser_id=bid,
                                profile_name=profile["name"],
                                module="worker",
                            )
                    if not next_task:
                        break
                    tid = next_task["id"]
                    bid = next_task["target_browser_id"]
                    self._busy_browsers.add(bid)
                    worker = asyncio.create_task(self._execute_task(next_task), name=f"worker_{tid}")
                    self._active_workers[tid] = worker
                    worker.add_done_callback(lambda _fut, _tid=tid, _bid=bid: self._on_worker_done(_tid, _bid))
                self._record_loop_iteration("worker_dispatcher")
            except Exception as exc:
                self._record_loop_iteration("worker_dispatcher", exc)
                self.log_bus.error(f"任务分发器异常: {exc}", module="worker")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    def _on_worker_done(self, task_id: int, browser_id: str) -> None:
        self._active_workers.pop(task_id, None)
        self._busy_browsers.discard(browser_id)
        self.log_bus.broadcast_event("scheduler_status", self.status_dict())
        self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())

    # ------------------------------------------------------------------
    # Single Task Full Pipeline Execution
    # ------------------------------------------------------------------
    async def execute_task_now(self, task_id: int) -> dict[str, Any] | None:
        """Directly execute a task by ID (useful for tests or manual triggers)."""
        task = self.db.pick_next_pending_task(self._busy_browsers, task_id=task_id)
        if not task:
            return self.db.get_task(task_id)
        bid = task["target_browser_id"]
        self._busy_browsers.add(bid)
        try:
            await self._execute_task(task)
        finally:
            self._busy_browsers.discard(bid)
        return self.db.get_task(task_id)

    async def _execute_task(self, task: dict[str, Any]) -> None:
        task_id = int(task["id"])
        bid = task["target_browser_id"]
        profile = self.db.get_profile_by_browser_id(bid)
        profile_name = profile["name"] if profile else bid
        settings = self.db.get_settings()
        cancel_ev = threading.Event()
        with self._task_state_lock:
            current_task = self.db.get_task(task_id)
            if self._stop_event.is_set() and task_id in self._active_workers:
                return
            if not current_task or current_task["status"] not in RUNNING_TASK_STATUSES:
                return
            self._cancel_events[task_id] = cancel_ev

        try:
            with media_process_scope(self._media_scope, task_id, cancel_ev):
                await self._run_claimed_task(task, profile, profile_name, settings, cancel_ev)
        finally:
            with self._task_state_lock:
                self._cancel_events.pop(task_id, None)
                self._submitting_tasks.discard(task_id)

    async def _run_claimed_task(
        self, task: dict[str, Any], profile: dict[str, Any] | None, profile_name: str,
        settings: dict[str, Any], cancel_ev: threading.Event,
    ) -> None:
        task_id = int(task["id"])
        bid = task["target_browser_id"]

        def _check_cancelled() -> None:
            if cancel_ev.is_set():
                raise Cancelled("发布任务已取消")

        def _update_progress(status: str, pct: float, msg: str) -> None:
            with self._task_state_lock:
                if cancel_ev.is_set():
                    return
                updated = self.db.update_task(
                    task_id, expected_statuses=RUNNING_TASK_STATUSES,
                    status=status, progress=pct, stage_message=msg,
                )
                if updated:
                    self.log_bus.broadcast_event("task_progress", updated)
                else:
                    cancel_ev.set()

        submitted = False
        submission_denied = False
        local_path: Path | None = None
        local_identity: LocalSourceIdentity | None = None
        snapshot_dir: tempfile.TemporaryDirectory[str] | None = None

        def _begin_submission() -> bool:
            nonlocal submitted, submission_denied
            if local_path is not None and local_identity is not None and not cancel_ev.is_set():
                if read_local_source(local_path, cancel_event=cancel_ev) != local_identity:
                    raise LocalSourceChanged()
            with self._task_state_lock:
                if cancel_ev.is_set():
                    return False
                if not self.db.begin_task_submission(task_id, bid):
                    submission_denied = True
                    return False
                submitted = True
                self._submitting_tasks.add(task_id)
                return True

        downloaded_path: Path | None = None
        processed_path: Path | None = None

        try:
            # 1. Acquire source video (download TikTok watermark-free MP4 or use local file)
            if task.get("local_source_path"):
                local_path = Path(task["local_source_path"])
                local_identity = LocalSourceIdentity.from_task(task)
                snapshot_dir = tempfile.TemporaryDirectory(prefix=f"local_{task_id}_", dir=self.data_dirs["temp"])
                source_path = Path(snapshot_dir.name) / local_path.name
                await run_cancellable_thread(
                    cancel_ev, verified_snapshot, local_path, source_path, local_identity, cancel_ev,
                )
                _update_progress("downloading", 100.0, "已校验本地视频并建立上传副本")
            else:
                _update_progress("downloading", 2.0, "开始下载 TikTok 无水印视频...")
                self.log_bus.info(
                    f"开始下载无水印视频 [{task['tiktok_video_id']}]",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="download",
                )
                dl_kwargs: dict[str, Any] = {
                    "proxy_url": settings.get("proxy_url", ""),
                    "cookie": settings.get("tiktok_cookie", ""),
                    "custom_ffmpeg_path": settings.get("ffmpeg_path", ""),
                    "progress_cb": lambda pct, msg: _update_progress("downloading", pct, msg),
                    "cancel_event": cancel_ev,
                }
                expected_dl = expected_download_path(self.data_dirs["downloads"], task["tiktok_video_id"])
                with hold_media_lease(expected_dl):
                    if self._download_fn is download_watermark_free_video:
                        await run_cancellable_thread(
                            cancel_ev, require_ffprobe, str(settings.get("ffmpeg_path") or ""),
                        )
                        use_local_cache = await run_cancellable_thread(
                            cancel_ev, has_verified_local_download,
                            self.data_dirs["downloads"],
                            task["tiktok_video_id"],
                            custom_ffmpeg_path=settings.get("ffmpeg_path", ""),
                            cancel_event=cancel_ev,
                        )

                        if use_local_cache:
                            dl_res = await run_cancellable_thread(
                                cancel_ev, self._download_fn,
                                task["video_url"],
                                task["tiktok_video_id"],
                                self.data_dirs["downloads"],
                                **dl_kwargs,
                            )
                        else:
                            preferred_bid = str(settings.get("tiktok_collector_browser_id") or "").strip()
                            async with open_bitbrowser_cdp_session(
                                self.get_browser_adapter(),
                                candidate_profile_ids=[bid],
                                preferred_browser_id=preferred_bid,
                                on_error=lambda msg: self.log_bus.warn(
                                    f"下载阶段无法接入比特浏览器通道: {msg}",
                                    browser_id=bid,
                                    profile_name=profile_name,
                                    task_id=task_id,
                                    module="download",
                                ),
                                cancel_event=cancel_ev,
                            ) as cdp_ws:
                                if cdp_ws:
                                    dl_kwargs["cdp_ws_endpoint"] = cdp_ws
                                dl_res = await run_cancellable_thread(
                                    cancel_ev, self._download_fn,
                                    task["video_url"],
                                    task["tiktok_video_id"],
                                    self.data_dirs["downloads"],
                                    **dl_kwargs,
                                )
                    else:
                        dl_res = await run_cancellable_thread(
                            cancel_ev, self._download_fn,
                            task["video_url"],
                            task["tiktok_video_id"],
                            self.data_dirs["downloads"],
                            **dl_kwargs,
                        )
                    source_path = Path(dl_res["file_path"])
                    downloaded_path = source_path
                    with hold_media_lease(source_path):
                        self.db.update_task(
                            task_id, expected_statuses=RUNNING_TASK_STATUSES, downloaded_path=str(source_path)
                        )

            if cancel_ev.is_set():
                return

            # 2. Optional 6-stage FFmpeg deduplication (Default OFF unless enabled globally or per profile)
            dedup_enabled = bool(settings.get("dedup_enabled", False))
            if profile and profile.get("dedup_enabled") is not None:
                dedup_enabled = bool(profile["dedup_enabled"])

            upload_path = source_path
            applied_stages_str = ""
            if dedup_enabled:
                raw_dedup_opts = deep_merge(
                    settings.get("dedup_options") or {},
                    (profile.get("dedup_options") or {}) if profile else {},
                )
                dedup_opts = normalize_dedup_options(raw_dedup_opts)
                out_file = self.data_dirs["processed"] / f"dedup_t{task_id}_{source_path.stem}.mp4"
                _update_progress("deduping", 2.0, "开始执行 6 阶段 FFmpeg 去重...")
                self.log_bus.info(
                    f"已启用去重，开始处理 [{task['tiktok_video_id']}]",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="dedup",
                )
                with hold_media_lease(source_path), hold_media_lease(out_file):
                    dedup_res = await run_cancellable_thread(
                        cancel_ev, self._dedup_fn,
                        source_path,
                        out_file,
                        dedup_opts,
                        assets_dir=self.data_dirs["assets"],
                        custom_ffmpeg_path=settings.get("ffmpeg_path", ""),
                        progress_cb=lambda pct, msg: _update_progress("deduping", pct, msg),
                        cancel_event=cancel_ev,
                    )
                    upload_path = Path(dedup_res["output_path"])
                    processed_path = upload_path
                    applied_stages_str = " / ".join(dedup_res.get("applied_stages") or [])
                    with hold_media_lease(upload_path):
                        self.db.update_task(
                            task_id,
                            expected_statuses=RUNNING_TASK_STATUSES,
                            processed_path=str(upload_path),
                            dedup_used=True,
                            dedup_applied_stages=applied_stages_str,
                        )
                self.log_bus.success(
                    f"去重完成 ({dedup_res.get('encoder')} | {applied_stages_str})",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="dedup",
                )

            if cancel_ev.is_set():
                return

            if self._upload_fn is upload_youtube_short:
                with hold_media_lease(upload_path):
                    verified = await run_cancellable_thread(
                        cancel_ev, probe_video, upload_path, custom_ffmpeg_path=settings.get("ffmpeg_path", ""),
                        cancel_event=cancel_ev,
                    )
                eligibility_error = shorts_eligibility_error(
                    verified, max_duration=float(settings.get("shorts_max_duration", 180)),
                    vertical_only=bool(settings.get("shorts_vertical_only", False)), verify_upload=True,
                )
                if eligibility_error:
                    raise ShortsEligibilityError(eligibility_error)

            # 3. Prepare YouTube title & description (enrich with video author & description from DB)
            pub_opts = deep_merge(
                DEFAULT_PUBLISH_OPTIONS,
                deep_merge(
                    settings.get("publish_options") or {},
                    (profile.get("publish_options") or {}) if profile else {},
                ),
            )
            video_row = self.db.get_video_for_task(
                video_id=task.get("video_id"),
                target_browser_id=bid,
                tiktok_video_id=str(task.get("tiktok_video_id") or ""),
            )
            raw_title = task.get("title") or (video_row.get("title") if video_row else "") or ""
            raw_desc = (video_row.get("description") if video_row else "") or raw_title
            author_name = (video_row.get("author_username") if video_row else "") or ""
            final_title, final_desc = await wait_with_cancel_event(
                prepare_publish_metadata(
                    raw_title=raw_title,
                    raw_description=raw_desc,
                    author=author_name,
                    publish_options=pub_opts,
                    llm_config=settings.get("llm"),
                    proxy_url=settings.get("proxy_url", ""),
                ), cancel_ev, _check_cancelled,
            )
            self.db.update_task(
                task_id, expected_statuses=RUNNING_TASK_STATUSES, final_title=final_title, final_description=final_desc
            )

            if local_path is not None and local_identity is not None:
                current_identity = await run_cancellable_thread(
                    cancel_ev, read_local_source, local_path, cancel_event=cancel_ev,
                )
                if current_identity != local_identity:
                    raise LocalSourceChanged()

            # 4. Upload to YouTube Shorts via BitBrowser CDP
            _update_progress("uploading", 2.0, "开始上传 YouTube Shorts...")
            if cancel_ev.is_set():
                return
            self.log_bus.info(
                f"开始上传 YouTube Shorts: {final_title[:45]}",
                browser_id=bid,
                profile_name=profile_name,
                task_id=task_id,
                module="upload",
            )
            adapter = self.get_browser_adapter()
            with hold_media_lease(upload_path):
                up_res = await wait_with_cancel_event(
                    self._upload_fn(
                        adapter,
                        bid,
                        upload_path,
                        title=final_title,
                        description=final_desc,
                        publish_options=pub_opts,
                        screenshot_dir=self.data_dirs["error_screenshots"],
                        progress_cb=lambda pct, msg: _update_progress("uploading", pct, msg),
                        cancel_event=cancel_ev,
                        begin_submission_cb=_begin_submission,
                    ), cancel_ev, _check_cancelled,
                )
            yt_url = str(up_res.get("youtube_url") or "")
            if not yt_url:
                raise YouTubePublishConfirmationUnknown("YouTube 发布结果缺少可核实的视频链接")

            # 5. Atomically mark published & insert strict published_guard record
            with self._task_state_lock:
                if cancel_ev.is_set():
                    return
                done_task = self.db.mark_task_published(
                    task_id,
                    youtube_url=yt_url,
                    final_title=final_title,
                    final_description=final_desc,
                    dedup_used=dedup_enabled,
                    dedup_applied_stages=applied_stages_str,
                )
                if not done_task:
                    return
                self.log_bus.broadcast_event("task_progress", done_task)
            self.log_bus.success(
                f"发布成功！标题: {final_title[:40]} | 链接: {yt_url or '(Studio已发布)'}",
                browser_id=bid,
                profile_name=profile_name,
                task_id=task_id,
                module="upload",
            )

            # 6. Optional temp/local file cleanup (atomic lease + active-task reference check under lock)
            if settings.get("auto_cleanup_after_upload") or pub_opts.get("cleanup_temp_files"):
                for p in (downloaded_path, processed_path):
                    if p and p.is_file():
                        vid_ref = str(task.get("tiktok_video_id") or "") if p == downloaded_path else ""
                        try_unlink_unleased_media(
                            p,
                            is_referenced_fn=lambda _p=str(p), _v=vid_ref: self.db.is_media_file_referenced_by_active_tasks(
                                _p, tiktok_video_id=_v, exclude_task_id=task_id
                            ),
                        )
            if local_path and local_identity and profile and profile.get("local_delete_after_upload"):
                try:
                    await asyncio.to_thread(
                        try_unlink_unleased_media, local_path,
                        is_referenced_fn=lambda: self.db.is_media_file_referenced_by_active_tasks(
                            str(local_path), exclude_task_id=task_id,
                        ),
                        unlink_fn=lambda path: delete_verified_source(path, local_identity),
                    )
                except RuntimeError as exc:
                    self.log_bus.warn(str(exc), browser_id=bid, task_id=task_id, module="local")

        except Exception as exc:
            shot = getattr(exc, "screenshot_path", "")
            local_changed = isinstance(exc, LocalSourceChanged) or isinstance(exc.__cause__, LocalSourceChanged)
            err_msg = str(exc)
            if local_changed:
                err_msg = str(LocalSourceChanged())
            elif submission_denied:
                err_msg = "视频已跳过、目标窗口已停用或跟踪博主已停用/解绑，请检查配置后重新入队"
            raw_max = task.get("max_retries")
            max_retries = max(0, int(settings.get("max_retries", 3) if raw_max is None else raw_max))
            retry_count = max(0, min(int(task.get("retry_count") or 0), max_retries))
            # Once Publish/Done submission has begun, NEVER auto-clear submission_uncertain or auto-retry
            # on any post-submit error; require explicit human verification before retrying.
            submission_uncertain = isinstance(exc, YouTubePublishConfirmationUnknown) or submitted
            can_retry = (retry_count < max_retries and not submission_uncertain and not submission_denied
                         and not local_changed and not isinstance(exc, (MissingFFprobe, ShortsEligibilityError)))
            if can_retry:
                retry_count += 1

            with self._task_state_lock:
                if cancel_ev.is_set():
                    return
                updated = self.db.mark_task_failed(
                    task_id,
                    error_message=err_msg,
                    error_screenshot_path=shot,
                    retry_count=retry_count,
                    requeue=can_retry,
                    submission_uncertain=submission_uncertain,
                    failed_stage="local_source" if local_changed else None,
                )
                if not updated:
                    return
                self.log_bus.broadcast_event("task_progress", updated)

            shot_hint = f" | 错误截图: {shot}" if shot else ""
            if updated["status"] == "pending":
                self.log_bus.warn(
                    f"任务失败，将自动重试 ({updated['retry_count']}/{max_retries}): {err_msg}{shot_hint}",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="worker",
                )
            else:
                self.log_bus.error(
                    f"任务最终失败（{updated['stage_message']}）: {err_msg}{shot_hint}",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="worker",
                )
        finally:
            if snapshot_dir is not None:
                with suppress(OSError):
                    snapshot_dir.cleanup()
