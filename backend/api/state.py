"""Application runtime state holder (DB, LogBus, Scheduler, SecUidJobManager, Directories)."""

from __future__ import annotations

import asyncio
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Request

from backend.adapters.browser_base import BrowserAdapter
from backend.db.database import Database, utc_now_iso
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler
from backend.services.tiktok_service import normalize_tiktok_username

_SECUID_TERMINAL_STATUSES = ("completed", "cancelled")


def _cancel_task_safely(task: asyncio.Task[Any] | None) -> None:
    if task is None or task.done():
        return
    try:
        task_loop = task.get_loop()
    except Exception:
        return
    if task_loop.is_closed():
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is task_loop:
        task.cancel()
    else:
        try:
            task_loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass


@dataclass
class _SecUidJob:
    job_id: str
    seq: int = 1
    status: str = "running"
    proxy_mode: str = "direct"
    proxy_display: str = "直连"
    concurrency: int = 5
    created_at: str = ""
    updated_at: str = ""
    finished_at: str | None = None
    stage_message: str = ""
    channel_label: str = ""
    collector_browser_id: str = ""
    collector_profile_id: int | None = None
    cdp_warning: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task[Any] | None = None


class SecUidJobManager:
    """Thread-safe in-memory job manager for progressive TikTok secUid batch resolution."""

    def __init__(self, max_jobs: int = 20) -> None:
        self._lock = threading.Lock()
        self._max_jobs = max(1, int(max_jobs))
        self._jobs: dict[str, _SecUidJob] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _snapshot_locked(job: _SecUidJob) -> dict[str, Any]:
        items = [dict(it) for it in job.items]
        total = len(items)
        success_count = sum(1 for it in items if it["status"] == "success")
        failed_count = sum(1 for it in items if it["status"] == "failed")
        cancelled_count = sum(1 for it in items if it["status"] == "cancelled")
        pending_count = sum(1 for it in items if it["status"] in ("pending", "running"))
        completed = success_count + failed_count + cancelled_count
        return {
            "job_id": job.job_id,
            "seq": job.seq,
            "status": job.status,
            "proxy_mode": job.proxy_mode,
            "proxy_display": job.proxy_display,
            "concurrency": job.concurrency,
            "total": total,
            "completed": completed,
            "success_count": success_count,
            "failed_count": failed_count,
            "cancelled_count": cancelled_count,
            "pending_count": pending_count,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
            "finished_at": job.finished_at,
            "stage_message": job.stage_message,
            "channel_label": job.channel_label,
            "collector_browser_id": job.collector_browser_id,
            "collector_profile_id": job.collector_profile_id,
            "cdp_warning": job.cdp_warning,
            "items": items,
        }

    def _evict_if_needed_locked(self) -> None:
        while len(self._jobs) >= self._max_jobs:
            evict_id = next(
                (jid for jid, job in self._jobs.items() if job.status in _SECUID_TERMINAL_STATUSES),
                None,
            )
            if evict_id is None:
                evict_id = next(iter(self._jobs))
            self._jobs.pop(evict_id, None)

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._tasks.discard(task)

    def create_job(
        self,
        *,
        cleaned_inputs: list[str],
        proxy_mode: str,
        proxy_display: str,
        concurrency: int,
    ) -> tuple[str, dict[str, Any], threading.Event]:
        items: list[dict[str, Any]] = []
        for raw in cleaned_inputs:
            uname = normalize_tiktok_username(raw)
            if not uname:
                items.append(
                    {
                        "raw_input": raw,
                        "username": "",
                        "status": "failed",
                        "error": "输入内容无效，无法解析用户名",
                        "video_count": 0,
                        "sec_uid": "",
                        "display_name": "",
                        "avatar_url": "",
                    }
                )
            else:
                items.append(
                    {
                        "raw_input": raw,
                        "username": uname,
                        "status": "pending",
                        "error": "",
                        "video_count": 0,
                        "sec_uid": "",
                        "display_name": "",
                        "avatar_url": "",
                    }
                )

        now = utc_now_iso()
        job_id = uuid.uuid4().hex[:16]
        job = _SecUidJob(
            job_id=job_id,
            seq=1,
            status="running",
            proxy_mode=proxy_mode,
            proxy_display=proxy_display,
            concurrency=concurrency,
            created_at=now,
            updated_at=now,
            finished_at=None,
            items=items,
        )
        with self._lock:
            self._evict_if_needed_locked()
            self._jobs[job_id] = job
            snap = self._snapshot_locked(job)
            cancel_event = job.cancel_event
        return job_id, snap, cancel_event

    def attach_task(self, job_id: str, task: asyncio.Task[Any]) -> None:
        should_cancel = False
        with self._lock:
            self._tasks.add(task)
            job = self._jobs.get(job_id)
            if job is not None:
                job.task = task
                should_cancel = job.status == "cancelled" or job.cancel_event.is_set()
        task.add_done_callback(self._on_task_done)
        if should_cancel:
            _cancel_task_safely(task)

    def mark_items_running(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running" or job.cancel_event.is_set():
                return None
            changed = False
            for item in job.items:
                if item["status"] == "pending":
                    item["status"] = "running"
                    changed = True
            if not changed:
                return None
            job.seq += 1
            job.updated_at = utc_now_iso()
            return self._snapshot_locked(job)

    def set_stage(
        self,
        job_id: str,
        stage_message: str | None = None,
        *,
        channel_label: str | None = None,
        collector_browser_id: str | None = None,
        collector_profile_id: int | None = None,
        cdp_warning: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running" or job.cancel_event.is_set():
                return None
            changed = False
            if stage_message is not None and job.stage_message != stage_message:
                job.stage_message = stage_message
                changed = True
            if channel_label is not None and job.channel_label != channel_label:
                job.channel_label = channel_label
                changed = True
            if collector_browser_id is not None and job.collector_browser_id != collector_browser_id:
                job.collector_browser_id = collector_browser_id
                changed = True
            if collector_profile_id is not None and job.collector_profile_id != collector_profile_id:
                job.collector_profile_id = collector_profile_id
                changed = True
            if cdp_warning is not None and job.cdp_warning != cdp_warning:
                job.cdp_warning = cdp_warning
                changed = True
            if not changed:
                return None
            job.seq += 1
            job.updated_at = utc_now_iso()
            return self._snapshot_locked(job)

    def update_item(self, job_id: str, idx: int, item_result: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running" or job.cancel_event.is_set():
                return None
            if idx < 0 or idx >= len(job.items):
                return None
            cur = job.items[idx]
            if cur["status"] not in ("pending", "running"):
                return None
            new_status = str(item_result.get("status") or "failed")
            if new_status not in ("success", "failed"):
                new_status = "failed"
            cur["status"] = new_status
            cur["username"] = str(item_result.get("username") or cur["username"] or "")
            cur["error"] = str(item_result.get("error") or "")
            cur["video_count"] = int(item_result.get("video_count") or 0)
            cur["sec_uid"] = str(item_result.get("sec_uid") or "")
            cur["display_name"] = str(item_result.get("display_name") or "")
            cur["avatar_url"] = str(item_result.get("avatar_url") or "")
            job.seq += 1
            job.updated_at = utc_now_iso()
            return self._snapshot_locked(job)

    def complete_job(
        self,
        job_id: str,
        results: list[dict[str, Any]] | None = None,
        *,
        fallback_error: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running" or job.cancel_event.is_set():
                return None
            if results is not None:
                for idx, res in enumerate(results):
                    if idx >= len(job.items):
                        break
                    cur = job.items[idx]
                    if cur["status"] not in ("pending", "running"):
                        continue
                    new_status = str(res.get("status") or "failed")
                    if new_status not in ("success", "failed"):
                        new_status = "failed"
                    cur["status"] = new_status
                    cur["username"] = str(res.get("username") or cur["username"] or "")
                    cur["error"] = str(res.get("error") or "")
                    cur["video_count"] = int(res.get("video_count") or 0)
                    cur["sec_uid"] = str(res.get("sec_uid") or "")
                    cur["display_name"] = str(res.get("display_name") or "")
                    cur["avatar_url"] = str(res.get("avatar_url") or "")
            for item in job.items:
                if item["status"] in ("pending", "running"):
                    item["status"] = "failed"
                    item["error"] = fallback_error or "解析未返回结果"
            now = utc_now_iso()
            job.status = "completed"
            job.stage_message = ""
            job.finished_at = now
            job.updated_at = now
            job.seq += 1
            return self._snapshot_locked(job)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return self._snapshot_locked(job)

    def cancel_job(self, job_id: str, *, error_msg: str = "已手动取消") -> tuple[dict[str, Any] | None, bool]:
        task_to_cancel: asyncio.Task[Any] | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None, False
            if job.status != "running":
                return self._snapshot_locked(job), False
            job.cancel_event.set()
            for item in job.items:
                if item["status"] in ("pending", "running"):
                    item["status"] = "cancelled"
                    item["error"] = error_msg
            now = utc_now_iso()
            job.status = "cancelled"
            job.finished_at = now
            job.updated_at = now
            job.seq += 1
            task_to_cancel = job.task
            snap = self._snapshot_locked(job)
        _cancel_task_safely(task_to_cancel)
        return snap, True

    async def shutdown(self) -> None:
        tasks_to_await: list[asyncio.Task[Any]] = []
        with self._lock:
            now = utc_now_iso()
            for job in self._jobs.values():
                if job.status == "running":
                    job.cancel_event.set()
                    for item in job.items:
                        if item["status"] in ("pending", "running"):
                            item["status"] = "cancelled"
                            item["error"] = "服务正在关闭，任务已取消"
                    job.status = "cancelled"
                    job.finished_at = now
                    job.updated_at = now
                    job.seq += 1
                if job.task is not None and not job.task.done():
                    tasks_to_await.append(job.task)
            for t in list(self._tasks):
                if not t.done() and t not in tasks_to_await:
                    tasks_to_await.append(t)
        for task in tasks_to_await:
            _cancel_task_safely(task)
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)


@dataclass
class AppContext:
    db: Database
    log_bus: LogBus
    data_dirs: dict[str, Path]
    scheduler: AutomationScheduler
    secuid_jobs: SecUidJobManager = field(default_factory=SecUidJobManager)

    def get_browser_adapter(self) -> BrowserAdapter:
        return self.scheduler.get_browser_adapter()


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx
