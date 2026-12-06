"""Automation scheduler: realtime creator monitor, backlog daily quota dispatcher, and concurrent worker pool."""

from __future__ import annotations

import asyncio
import hashlib
import random
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.adapters.browser_base import BrowserAdapter
from backend.config import DEFAULT_PUBLISH_OPTIONS, deep_merge
from backend.db.database import Database, RUNNING_TASK_STATUSES, local_today_prefix, utc_now_iso
from backend.services.dedup_engine import (
    kill_all_active_ffmpeg,
    normalize_dedup_options,
    run_dedup,
    verify_video_integrity,
)
from backend.services.log_bus import LogBus
from backend.services.tiktok_service import (
    download_watermark_free_video,
    fetch_creator_videos,
    open_bitbrowser_cdp_session,
)
from backend.services.youtube_uploader import (
    YouTubePublishConfirmationUnknown,
    prepare_publish_metadata,
    upload_youtube_short,
)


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

        self.running = False
        self._lifecycle_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._loops: list[asyncio.Task[Any]] = []
        self._active_workers: dict[int, asyncio.Task[Any]] = {}
        self._cancel_events: dict[int, threading.Event] = {}
        self._task_state_lock = threading.Lock()
        self._submitting_tasks: set[int] = set()
        self._busy_browsers: set[str] = set()
        self._publish_limit_log_day = ""
        self._publish_limited_browsers: set[str] = set()
        self._last_backlog_dispatch: dict[str, datetime] = {}

    @staticmethod
    def _default_browser_adapter(settings: dict[str, Any]) -> BrowserAdapter:
        return BitBrowserAdapter(
            host=str(settings.get("bitbrowser_host", "127.0.0.1")),
            port=int(settings.get("bitbrowser_port", 54345)),
            default_headless=bool(settings.get("bitbrowser_headless", True)),
        )

    def get_browser_adapter(self) -> BrowserAdapter:
        return self._browser_adapter_factory(self.db.get_settings())

    def status_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "active_workers": len(self._active_workers),
            "busy_browsers": sorted(self._busy_browsers),
        }

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self.running:
                return
            self.running = True
            self._stop_event.clear()
            self._loops = [
                asyncio.create_task(self._realtime_monitor_loop(), name="realtime_monitor"),
                asyncio.create_task(self._backlog_scheduler_loop(), name="backlog_scheduler"),
                asyncio.create_task(self._worker_dispatcher_loop(), name="worker_dispatcher"),
            ]
            self.log_bus.success("全自动监控与搬运引擎已启动", module="scheduler")
            self.log_bus.broadcast_event("scheduler_status", self.status_dict())

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            if not self.running:
                return
            self.running = False
            self._stop_event.set()
            workers = self._active_workers.copy()
            with self._task_state_lock:
                interrupted = [task_id for task_id in workers if task_id not in self._submitting_tasks]
                for task_id in interrupted:
                    if event := self._cancel_events.get(task_id):
                        event.set()
            kill_all_active_ffmpeg()
            for task in self._loops:
                task.cancel()
            await asyncio.gather(*self._loops, *workers.values(), return_exceptions=True)
            self._loops.clear()
            self.db.recover_interrupted_tasks(interrupted)
            self._active_workers.clear()

            self.log_bus.warn("全自动监控与搬运引擎已停止", module="scheduler")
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

    def retry_task_execution(self, task_id: int) -> dict[str, Any] | None:
        with self._task_state_lock:
            if task_id in self._submitting_tasks:
                return None
            updated = self.db.retry_publish_task(task_id)
            if updated:
                if event := self._cancel_events.get(task_id):
                    event.set()
                self.log_bus.broadcast_event("task_progress", updated)
            return updated

    # ------------------------------------------------------------------
    # Channel A: Realtime New Video Monitoring (with Baseline Protection)
    # ------------------------------------------------------------------
    async def poll_all_creators_once(self) -> dict[str, int]:
        """Poll all enabled TikTok creators once. First poll establishes baseline without mass-uploading backlog."""
        settings = self.db.get_settings()
        creators = self.db.list_creators(enabled_only=True)
        new_enqueued = 0
        baselines_set = 0
        errors = 0

        cookie = settings.get("tiktok_cookie", "") or ""
        if self._fetch_videos_fn is fetch_creator_videos and creators:
            candidate_ids = [c["browser_id"] for c in creators if c.get("browser_id")]
            async with open_bitbrowser_cdp_session(
                self.get_browser_adapter(),
                candidate_profile_ids=candidate_ids,
                on_error=lambda msg: self.log_bus.warn(f"定时监控无法接入比特浏览器通道: {msg}", module="monitor"),
            ) as cdp_ws:
                for creator in creators:
                    try:
                        videos = await asyncio.to_thread(
                            self._fetch_videos_fn,
                            username=creator["username"],
                            sec_uid=creator["sec_uid"],
                            count=20,
                            proxy_url=settings.get("proxy_url", ""),
                            cookie=cookie,
                            max_duration=float(settings.get("shorts_max_duration", 180)),
                            vertical_only=bool(settings.get("shorts_vertical_only", False)),
                            cdp_ws_endpoint=cdp_ws,
                        )
                    except Exception as exc:
                        errors += 1
                        self.log_bus.error(
                            f"轮询博主 @{creator['username'] or creator['sec_uid'][:12]} 失败: {exc}",
                            browser_id=creator["browser_id"],
                            profile_name=creator["profile_name"],
                            module="monitor",
                        )
                        continue
                    enq, base = self._process_polled_creator_videos(creator, videos, settings)
                    new_enqueued += enq
                    baselines_set += base
            self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())
            return {"new_enqueued": new_enqueued, "baselines_set": baselines_set, "errors": errors}

        for creator in creators:
            try:
                videos = await asyncio.to_thread(
                    self._fetch_videos_fn,
                    username=creator["username"],
                    sec_uid=creator["sec_uid"],
                    count=20,
                    proxy_url=settings.get("proxy_url", ""),
                    cookie=cookie,
                    max_duration=float(settings.get("shorts_max_duration", 180)),
                    vertical_only=bool(settings.get("shorts_vertical_only", False)),
                )
            except Exception as exc:
                errors += 1
                self.log_bus.error(
                    f"轮询博主 @{creator['username'] or creator['sec_uid'][:12]} 失败: {exc}",
                    browser_id=creator["browser_id"],
                    profile_name=creator["profile_name"],
                    module="monitor",
                )
                continue
            enq, base = self._process_polled_creator_videos(creator, videos, settings)
            new_enqueued += enq
            baselines_set += base

        self.log_bus.broadcast_event("stats_update", self.db.get_dashboard_stats())
        return {"new_enqueued": new_enqueued, "baselines_set": baselines_set, "errors": errors}

    def _process_polled_creator_videos(
        self, creator: dict[str, Any], videos: list[dict[str, Any]], settings: dict[str, Any]
    ) -> tuple[int, int]:
        new_enqueued = 0
        baselines_set = 0
        if not videos:
            return 0, 0

        # Sort newest first
        videos.sort(key=lambda v: int(v.get("create_time") or 0), reverse=True)
        latest = videos[0]
        latest_vid = str(latest["video_id"])
        latest_ts = int(latest.get("create_time") or 0)

        # Baseline check: first time monitoring this creator -> record baseline only!
        if not creator.get("baseline_video_id") and int(creator.get("baseline_create_time") or 0) == 0:
            self.db.update_creator_baseline(creator["id"], latest_vid, latest_ts)
            self.db.upsert_videos(
                videos,
                default_target_browser_id=creator["browser_id"],
                creator_id=creator["id"],
                source_mode="backlog",
                default_selection_status="unselected",
            )
            baselines_set += 1
            self.log_bus.info(
                f"已为博主 @{creator['username'] or creator['sec_uid'][:12]} 建立监控基线 (最新作品 {latest_vid})，跳过历史存量自动发布",
                browser_id=creator["browser_id"],
                profile_name=creator["profile_name"],
                module="monitor",
            )
            return new_enqueued, baselines_set

        baseline_vid = str(creator.get("baseline_video_id") or "")
        baseline_ts = int(creator.get("baseline_create_time") or 0)

        fresh_videos: list[dict[str, Any]] = []
        for v in videos:
            vid = str(v["video_id"])
            ts = int(v.get("create_time") or 0)
            if vid == baseline_vid:
                break
            if baseline_ts > 0 and ts > 0 and ts <= baseline_ts:
                continue
            fresh_videos.append(v)

        if fresh_videos:
            self.db.update_creator_baseline(creator["id"], latest_vid, max(latest_ts, baseline_ts))
            self.db.upsert_videos(
                fresh_videos,
                default_target_browser_id=creator["browser_id"],
                creator_id=creator["id"],
                source_mode="realtime",
                default_selection_status="queued",
            )
            for fv in reversed(fresh_videos):
                created = self.db.create_publish_task(
                    target_browser_id=creator["browser_id"],
                    tiktok_video_id=str(fv["video_id"]),
                    source_mode="realtime",
                    title=str(fv.get("title") or ""),
                    video_url=str(fv.get("video_url") or ""),
                    priority=100,
                    max_retries=int(settings.get("max_retries", 3)),
                )
                if created:
                    new_enqueued += 1
                    self.log_bus.broadcast_event("task_progress", created)
                    self.log_bus.success(
                        f"发现新作品 [{fv['video_id']}] {str(fv.get('title', ''))[:40]} -> 已高优先级入队",
                        browser_id=creator["browser_id"],
                        profile_name=creator["profile_name"],
                        task_id=created["id"],
                        module="monitor",
                    )
        return new_enqueued, baselines_set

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
                disp_iso = self._last_backlog_dispatch[bid].isoformat()
                if not last_ref or disp_iso > last_ref:
                    last_ref = disp_iso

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

            # 2) Optional local video folder watcher
            if profile.get("local_upload_enabled") and profile.get("local_upload_dir"):
                local_dir = Path(profile["local_upload_dir"])
                if local_dir.is_dir():
                    for fpath in sorted(local_dir.iterdir()):
                        if fpath.suffix.lower() not in (".mp4", ".mov", ".mkv"):
                            continue
                        file_key = "local:" + hashlib.sha1(
                            f"{fpath.name}:{fpath.stat().st_size}".encode("utf-8")
                        ).hexdigest()[:16]
                        task = self.db.create_publish_task(
                            target_browser_id=bid,
                            tiktok_video_id=file_key,
                            source_mode="local",
                            title=fpath.stem,
                            local_source_path=str(fpath),
                            priority=30,
                            max_retries=max_retries,
                            local_date=today_str,
                        )
                        if task:
                            self._last_backlog_dispatch[bid] = utc_now
                            created_tasks.append(task)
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
                await self.poll_all_creators_once()
            except Exception as exc:
                self.log_bus.error(f"实时监控循环异常: {exc}", module="monitor")

            settings = self.db.get_settings()
            interval_min = max(1, int(settings.get("poll_interval_minutes", 30)))
            jitter_min = max(0, int(settings.get("poll_jitter_minutes", 5)))
            sleep_sec = max(30, (interval_min + random.randint(-jitter_min, jitter_min)) * 60)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_sec)
            except asyncio.TimeoutError:
                pass

    async def _backlog_scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.dispatch_backlog_once()
            except Exception as exc:
                self.log_bus.error(f"存量配额调度循环异常: {exc}", module="backlog")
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
                    next_task = self.db.pick_next_pending_task(
                        self._busy_browsers, local_date=today, quota_blocked=quota_blocked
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
            except Exception as exc:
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

        def _begin_submission() -> bool:
            with self._task_state_lock:
                current = self.db.get_task(task_id)
                if cancel_ev.is_set() or not current or current["status"] != "uploading":
                    return False
                self._submitting_tasks.add(task_id)
                return True

        downloaded_path: Path | None = None
        processed_path: Path | None = None

        try:
            # 1. Acquire source video (download TikTok watermark-free MP4 or use local file)
            if task.get("local_source_path"):
                source_path = Path(task["local_source_path"])
                if not source_path.is_file():
                    raise FileNotFoundError(f"本地视频文件不存在: {source_path}")
                _update_progress("downloading", 100.0, "使用本地视频文件")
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
                if self._download_fn is download_watermark_free_video:
                    import re as _re
                    safe_vid_id = _re.sub(r"[^a-zA-Z0-9_-]", "_", task["tiktok_video_id"] or "video")
                    cached_mp4 = self.data_dirs["downloads"] / f"tt_{safe_vid_id}.mp4"
                    use_local_cache = False
                    if cached_mp4.is_file() and cached_mp4.stat().st_size >= 16 * 1024:
                        try:
                            verify_video_integrity(cached_mp4, custom_ffmpeg_path=settings.get("ffmpeg_path", ""))
                            use_local_cache = True
                        except Exception:
                            use_local_cache = False

                    if use_local_cache:
                        dl_res = await asyncio.to_thread(
                            self._download_fn,
                            task["video_url"],
                            task["tiktok_video_id"],
                            self.data_dirs["downloads"],
                            **dl_kwargs,
                        )
                    else:
                        async with open_bitbrowser_cdp_session(
                            self.get_browser_adapter(),
                            candidate_profile_ids=[bid],
                            on_error=lambda msg: self.log_bus.warn(
                                f"下载阶段无法接入比特浏览器通道: {msg}",
                                browser_id=bid,
                                profile_name=profile_name,
                                task_id=task_id,
                                module="download",
                            ),
                        ) as cdp_ws:
                            if cdp_ws:
                                dl_kwargs["cdp_ws_endpoint"] = cdp_ws
                            dl_res = await asyncio.to_thread(
                                self._download_fn,
                                task["video_url"],
                                task["tiktok_video_id"],
                                self.data_dirs["downloads"],
                                **dl_kwargs,
                            )
                else:
                    dl_res = await asyncio.to_thread(
                        self._download_fn,
                        task["video_url"],
                        task["tiktok_video_id"],
                        self.data_dirs["downloads"],
                        **dl_kwargs,
                    )
                source_path = Path(dl_res["file_path"])
                downloaded_path = source_path
                self.db.update_task(task_id, expected_statuses=RUNNING_TASK_STATUSES, downloaded_path=str(source_path))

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
                dedup_res = await asyncio.to_thread(
                    self._dedup_fn,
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
            final_title, final_desc = await prepare_publish_metadata(
                raw_title=raw_title,
                raw_description=raw_desc,
                author=author_name,
                publish_options=pub_opts,
                llm_config=settings.get("llm"),
                proxy_url=settings.get("proxy_url", ""),
            )
            self.db.update_task(
                task_id, expected_statuses=RUNNING_TASK_STATUSES, final_title=final_title, final_description=final_desc
            )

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
            up_res = await self._upload_fn(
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
            )
            yt_url = str(up_res.get("youtube_url") or "")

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

            # 6. Optional temp/local file cleanup
            if settings.get("auto_cleanup_after_upload") or pub_opts.get("cleanup_temp_files"):
                for p in (downloaded_path, processed_path):
                    if p and p.is_file():
                        p.unlink(missing_ok=True)
            if task.get("local_source_path") and profile and profile.get("local_delete_after_upload"):
                Path(task["local_source_path"]).unlink(missing_ok=True)

        except Exception as exc:
            shot = getattr(exc, "screenshot_path", "")
            err_msg = str(exc)
            raw_max = task.get("max_retries")
            max_retries = max(0, int(settings.get("max_retries", 3) if raw_max is None else raw_max))
            retry_count = max(0, min(int(task.get("retry_count") or 0), max_retries))
            submission_uncertain = isinstance(exc, YouTubePublishConfirmationUnknown)
            can_retry = retry_count < max_retries and not submission_uncertain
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
                )
                if not updated:
                    return
                self.log_bus.broadcast_event("task_progress", updated)

            shot_hint = f" | 错误截图: {shot}" if shot else ""
            if can_retry:
                self.log_bus.warn(
                    f"任务失败，将自动重试 ({retry_count}/{max_retries}): {err_msg}{shot_hint}",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="worker",
                )
            else:
                self.log_bus.error(
                    f"任务最终失败（不会误标为已发布）: {err_msg}{shot_hint}",
                    browser_id=bid,
                    profile_name=profile_name,
                    task_id=task_id,
                    module="worker",
                )
        finally:
            with self._task_state_lock:
                self._cancel_events.pop(task_id, None)
                self._submitting_tasks.discard(task_id)
