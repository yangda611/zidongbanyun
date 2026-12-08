"""Tests for SQLite dedup constraints, config import/export, realtime baseline monitor, backlog quota scheduler, and worker pipeline."""

from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from backend.adapters.browser_base import BrowserAdapter, BrowserProfileInfo, BrowserSessionInfo
from backend.api.routes_tasks import cancel_task, retry_task
from backend.api.state import AppContext
from backend.config import ensure_data_subdirs
from backend.db.database import DailyPublishLimitReached, Database, RUNNING_TASK_STATUSES, local_today_prefix
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler, is_within_publish_window
from backend.services.youtube_uploader import YouTubePublishConfirmationUnknown, YouTubeUploadError


class DummyBrowserAdapter(BrowserAdapter):
    async def test_connection(self) -> dict[str, Any]:
        return {"ok": True}

    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
        return [BrowserProfileInfo(browser_id="bit_001", name="Account 1")]

    async def open_profile(
        self, browser_id: str, args: list[str] | None = None, *, headless: bool | None = None
    ) -> BrowserSessionInfo:
        return BrowserSessionInfo(browser_id=browser_id, ws_endpoint="ws://127.0.0.1:9222/devtools/browser/1")

    async def close_profile(self, browser_id: str) -> bool:
        return True


def test_default_settings_strictly_follow_spec(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    s = db.get_settings()
    assert s["dedup_enabled"] is False
    assert s["publish_options"]["use_original_title"] is True
    assert s["publish_options"]["visibility"] == "public"
    assert s["publish_options"]["not_made_for_kids"] is True
    assert s["llm"]["enabled"] is False


def test_strict_unique_published_guard_and_failed_never_marks_published(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    db.upsert_profile({"browser_id": "win_1", "name": "Win 1"})
    db.upsert_videos(
        [{"video_id": "vid_100", "title": "Test", "video_url": "https://tiktok.com/@a/video/vid_100"}],
        default_target_browser_id="win_1",
        default_selection_status="queued",
    )
    t1 = db.create_publish_task(
        target_browser_id="win_1", tiktok_video_id="vid_100", source_mode="backlog", title="Test"
    )
    assert t1 is not None

    # Failed upload MUST NOT insert into published_guard
    db.mark_task_failed(t1["id"], error_message="Upload timeout", error_screenshot_path="/tmp/err.png", requeue=False)
    assert db.is_published("win_1", "vid_100") is False

    # Can create a new task after failure
    t2 = db.create_publish_task(
        target_browser_id="win_1", tiktok_video_id="vid_100", source_mode="backlog", title="Test"
    )
    assert t2 is not None

    # Publish succeeds -> inserts strict published_guard
    db.mark_task_published(t2["id"], youtube_url="https://youtube.com/shorts/abc123")
    assert db.is_published("win_1", "vid_100") is True

    # Cannot enqueue again for the same browser account
    assert (
        db.create_publish_task(
            target_browser_id="win_1", tiktok_video_id="vid_100", source_mode="backlog", title="Test"
        )
        is None
    )

    # Even direct DB insert into published_guard enforces PRIMARY KEY (target_browser_id, tiktok_video_id)
    with pytest.raises(sqlite3.IntegrityError):
        with db.session() as conn:
            conn.execute(
                "INSERT INTO published_guard (target_browser_id, tiktok_video_id, task_id, youtube_url, published_at) VALUES (?, ?, ?, ?, ?)",
                ("win_1", "vid_100", 999, "https://youtu.be/dup", "2026-01-01T00:00:00Z"),
            )

    # Same video CAN still be scheduled to a DIFFERENT YouTube account
    db.upsert_profile({"browser_id": "win_2", "name": "Win 2"})
    t_other = db.create_publish_task(
        target_browser_id="win_2", tiktok_video_id="vid_100", source_mode="backlog", title="Test"
    )
    assert t_other is not None


@pytest.mark.asyncio
async def test_realtime_monitor_baseline_prevents_history_flood(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    log_bus = LogBus(dirs["logs"])

    db.upsert_profile(
        {
            "browser_id": "win_rt",
            "name": "Realtime Win",
            "creators": [{"sec_uid": "SEC_1", "username": "creator1"}],
        }
    )

    poll_round = {"n": 0}

    def fake_fetch(**kwargs):
        poll_round["n"] += 1
        if poll_round["n"] == 1:
            return [
                {"video_id": "v2", "title": "Latest Old", "create_time": 2000, "video_url": "https://t/v2"},
                {"video_id": "v1", "title": "Older", "create_time": 1000, "video_url": "https://t/v1"},
            ]
        return [
            {"video_id": "v3", "title": "Brand New!", "create_time": 3000, "video_url": "https://t/v3"},
            {"video_id": "v2", "title": "Latest Old", "create_time": 2000, "video_url": "https://t/v2"},
        ]

    scheduler = AutomationScheduler(
        db=db,
        log_bus=log_bus,
        data_dirs=dirs,
        browser_adapter_factory=lambda _s: DummyBrowserAdapter(),
        fetch_videos_fn=fake_fetch,
    )

    # Round 1: sets baseline without enqueuing old videos
    res1 = await scheduler.poll_all_creators_once()
    assert res1["baselines_set"] == 1
    assert res1["new_enqueued"] == 0
    assert db.list_tasks()["total"] == 0

    # Round 2: detects v3 above baseline and enqueues with priority 100
    res2 = await scheduler.poll_all_creators_once()
    assert res2["new_enqueued"] == 1
    tasks = db.list_tasks()["items"]
    assert len(tasks) == 1
    assert tasks[0]["tiktok_video_id"] == "v3"
    assert tasks[0]["source_mode"] == "realtime"
    assert tasks[0]["priority"] == 100


def test_backlog_quota_window_interval_and_target_reassignment(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    log_bus = LogBus(dirs["logs"])

    db.upsert_profile(
        {
            "browser_id": "acc_A",
            "name": "Account A",
            "daily_backlog_quota": 2,
            "daily_total_limit": 5,
            "publish_window_start": "09:00",
            "publish_window_end": "21:00",
            "min_interval_minutes": 60,
            "interval_jitter_minutes": 0,
            "backlog_sort_order": "most_played",
        }
    )
    db.upsert_profile({"browser_id": "acc_B", "name": "Account B", "daily_backlog_quota": 1, "min_interval_minutes": 0})

    db.upsert_videos(
        [
            {"video_id": "h1", "title": "Low Play", "play_count": 100, "create_time": 100, "video_url": "https://t/h1"},
            {"video_id": "h2", "title": "Viral Hit", "play_count": 9000, "create_time": 200, "video_url": "https://t/h2"},
            {"video_id": "h3", "title": "Medium Hit", "play_count": 5000, "create_time": 300, "video_url": "https://t/h3"},
            {"video_id": "h4", "title": "For Account B", "play_count": 8000, "create_time": 400, "video_url": "https://t/h4"},
        ],
        default_target_browser_id="acc_A",
        default_selection_status="unselected",
    )

    all_vids = {v["tiktok_video_id"]: v["id"] for v in db.list_videos()["items"]}
    # Queue h1, h2, h3 for acc_A; reassign h4 to acc_B and queue it
    db.batch_update_videos([all_vids["h1"], all_vids["h2"], all_vids["h3"]], selection_status="queued")
    db.batch_update_videos([all_vids["h4"]], selection_status="queued", target_browser_id="acc_B")

    scheduler = AutomationScheduler(
        db=db, log_bus=log_bus, data_dirs=dirs, browser_adapter_factory=lambda _s: DummyBrowserAdapter()
    )

    # Outside publish window (07:30) -> acc_A gets nothing (acc_B window defaults 08:00-23:00 so also outside)
    assert not is_within_publish_window(datetime(2026, 6, 1, 7, 30), "09:00", "21:00")
    early = scheduler.dispatch_backlog_once(
        now_local=datetime(2026, 6, 1, 7, 30),
        now_utc=datetime(2026, 6, 1, 7, 30, tzinfo=timezone.utc),
        jitter_offset=0,
    )
    assert early == []

    # Inside window at 10:00 -> acc_A picks h2 (most_played), acc_B picks h4
    t_10 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    d1 = scheduler.dispatch_backlog_once(now_local=datetime(2026, 6, 1, 10, 0), now_utc=t_10, jitter_offset=0)
    by_bid = {t["target_browser_id"]: t["tiktok_video_id"] for t in d1}
    assert by_bid == {"acc_A": "h2", "acc_B": "h4"}

    # 30 minutes later -> interval (60m) blocks acc_A; acc_B already reached quota 1
    d2 = scheduler.dispatch_backlog_once(
        now_local=datetime(2026, 6, 1, 10, 30),
        now_utc=t_10 + timedelta(minutes=30),
        jitter_offset=0,
    )
    assert d2 == []

    # 65 minutes later -> acc_A picks h3 (2nd highest play), reaching daily_backlog_quota=2
    d3 = scheduler.dispatch_backlog_once(
        now_local=datetime(2026, 6, 1, 11, 5),
        now_utc=t_10 + timedelta(minutes=65),
        jitter_offset=0,
    )
    assert len(d3) == 1 and d3[0]["tiktok_video_id"] == "h3"

    # Another 90 minutes later -> acc_A reached daily_backlog_quota=2, so h1 must NOT be dispatched today!
    d4 = scheduler.dispatch_backlog_once(
        now_local=datetime(2026, 6, 1, 12, 35),
        now_utc=t_10 + timedelta(minutes=155),
        jitter_offset=0,
    )
    assert d4 == []


@pytest.mark.asyncio
async def test_worker_pipeline_original_upload_and_failure_screenshot(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    log_bus = LogBus(dirs["logs"])
    db.upsert_profile({"browser_id": "win_u1", "name": "Uploader 1"})

    sample_mp4 = dirs["downloads"] / "sample.mp4"
    sample_mp4.write_bytes(b"fake_mp4_bytes")

    dedup_called = {"count": 0}

    def fake_download(video_url, tiktok_video_id, downloads_dir, **kwargs):
        return {"file_path": str(sample_mp4), "format_id": "play_h264", "meta": {}}

    def fake_dedup(*args, **kwargs):
        dedup_called["count"] += 1
        return {"output_path": str(sample_mp4), "encoder": "libx264", "applied_stages": ["画中画(2%)"]}

    async def fake_upload_ok(adapter, browser_id, video_path, **kwargs):
        assert kwargs["publish_options"]["visibility"] == "public"
        assert kwargs["publish_options"]["not_made_for_kids"] is True
        return {"youtube_url": "https://youtube.com/shorts/xyz999"}

    scheduler = AutomationScheduler(
        db=db,
        log_bus=log_bus,
        data_dirs=dirs,
        browser_adapter_factory=lambda _s: DummyBrowserAdapter(),
        download_fn=fake_download,
        dedup_fn=fake_dedup,
        upload_fn=fake_upload_ok,
    )

    task = db.create_publish_task(
        target_browser_id="win_u1",
        tiktok_video_id="tt_ok",
        source_mode="realtime",
        title="Original TikTok Title",
        video_url="https://tiktok.com/@u/video/tt_ok",
        max_retries=0,
    )
    done = await scheduler.execute_task_now(task["id"])
    assert done["status"] == "published"
    assert done["youtube_url"] == "https://youtube.com/shorts/xyz999"
    assert done["final_title"] == "Original TikTok Title"
    assert done["dedup_used"] is False
    assert dedup_called["count"] == 0  # Default OFF -> original file uploaded directly

    # Failure case captures screenshot path and does NOT mark published
    shot_file = dirs["error_screenshots"] / "err_win_u1.png"
    shot_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    async def fake_upload_fail(adapter, browser_id, video_path, **kwargs):
        raise YouTubeUploadError("YouTube Studio button changed", screenshot_path=str(shot_file))

    scheduler_fail = AutomationScheduler(
        db=db,
        log_bus=log_bus,
        data_dirs=dirs,
        browser_adapter_factory=lambda _s: DummyBrowserAdapter(),
        download_fn=fake_download,
        upload_fn=fake_upload_fail,
    )
    t_fail = db.create_publish_task(
        target_browser_id="win_u1",
        tiktok_video_id="tt_fail",
        source_mode="realtime",
        title="Fail Case",
        video_url="https://tiktok.com/@u/video/tt_fail",
        max_retries=0,
    )
    failed = await scheduler_fail.execute_task_now(t_fail["id"])
    assert failed["status"] == "failed"
    assert failed["retry_count"] == 0
    assert failed["error_screenshot_path"] == str(shot_file)
    assert db.is_published("win_u1", "tt_fail") is False


@pytest.mark.asyncio
async def test_worker_stops_incrementing_retry_count_at_limit(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    db.upsert_profile({"browser_id": "win", "name": "Win", "enabled": True})
    log_bus = LogBus(dirs["logs"])
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")

    async def upload(*args, **kwargs):
        raise YouTubeUploadError("Upload failed before submission")

    scheduler = AutomationScheduler(db, log_bus, dirs, upload_fn=upload)
    task = db.create_publish_task(
        target_browser_id="win", tiktok_video_id="clip", source_mode="local",
        local_source_path=str(source), max_retries=1,
    )

    requeued = await scheduler.execute_task_now(task["id"])
    assert (requeued["status"], requeued["retry_count"]) == ("pending", 1)
    failed = await scheduler.execute_task_now(task["id"])
    assert (failed["status"], failed["retry_count"]) == ("failed", 1)


def test_config_export_import_roundtrip(tmp_path: Path):
    db1 = Database(tmp_path / "db1.db")
    db1.update_settings({"proxy_url": "http://127.0.0.1:7897", "dedup_enabled": True})
    db1.upsert_profile(
        {
            "browser_id": "b_exp_1",
            "name": "Matrix 01",
            "daily_backlog_quota": 4,
            "creators": [{"sec_uid": "SEC_EXP_1", "username": "hot1"}],
        }
    )
    exported = db1.export_config()

    db2 = Database(tmp_path / "db2.db")
    res = db2.import_config(exported)
    assert res["imported_profiles"] == 1
    assert db2.get_settings()["proxy_url"] == "http://127.0.0.1:7897"
    assert db2.get_settings()["dedup_enabled"] is True
    profiles = db2.list_profiles()
    assert len(profiles) == 1
    assert profiles[0]["daily_backlog_quota"] == 4
    assert profiles[0]["creators"][0]["sec_uid"] == "SEC_EXP_1"


def test_recover_interrupted_tasks_on_restart(tmp_path: Path):
    db = Database(tmp_path / "recover.db")
    db.upsert_profile({"browser_id": "win_rec", "name": "Recover Win"})
    t1 = db.create_publish_task(target_browser_id="win_rec", tiktok_video_id="v_dl", source_mode="backlog", title="T1")
    t2 = db.create_publish_task(target_browser_id="win_rec", tiktok_video_id="v_up", source_mode="backlog", title="T2")
    assert t1 and t2
    db.update_task(t1["id"], status="downloading", progress=40.0)
    db.update_task(t2["id"], status="uploading", progress=80.0)

    recovered = db.recover_interrupted_tasks()
    assert recovered == 2
    assert db.get_task(t1["id"])["status"] == "pending"
    assert db.get_task(t2["id"])["status"] == "pending"


@pytest.mark.asyncio
async def test_cancelled_local_file_stays_out_of_scan_until_manual_retry(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    log_bus = LogBus(dirs["logs"])
    source = tmp_path / "local" / "clip.mp4"
    source.parent.mkdir()
    source.write_bytes(b"video")
    db.upsert_profile({
        "browser_id": "local_window", "name": "Local", "local_upload_enabled": True,
        "local_upload_dir": str(source.parent), "min_interval_minutes": 0,
    })

    async def upload(adapter, browser_id, video_path, **kwargs):
        assert video_path != source
        assert video_path.read_bytes() == source.read_bytes()
        assert kwargs["begin_submission_cb"]()
        return {"youtube_url": "https://youtu.be/local"}

    scheduler = AutomationScheduler(db, log_bus, dirs, upload_fn=upload)
    ctx = AppContext(db, log_bus, dirs, scheduler)
    now = datetime(2026, 6, 1, 10, 0)
    [original] = scheduler.dispatch_backlog_once(now_local=now)
    cancelled = cancel_task(original["id"], ctx)["task"]
    assert cancelled["status"] == "cancelled"
    assert cancelled["completed_at"]

    assert scheduler.dispatch_backlog_once(now_local=now + timedelta(days=1)) == []
    assert db.list_tasks()["total"] == 1
    retried = retry_task(original["id"], ctx)["task"]
    assert retried["status"] == "pending"
    assert retried["completed_at"] is None
    assert scheduler.dispatch_backlog_once(now_local=now + timedelta(days=1)) == []
    published = await scheduler.execute_task_now(original["id"])
    assert published["status"] == "published"
    assert db.list_tasks()["total"] == 1


@pytest.mark.asyncio
async def test_cancelled_upload_rejects_late_updates_even_when_retried(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    db.upsert_profile({"browser_id": "win", "name": "Win", "enabled": True})
    log_bus = LogBus(dirs["logs"])
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    upload_started = asyncio.Event()
    release_old_upload = asyncio.Event()

    async def upload(adapter, browser_id, video_path, **kwargs):
        upload_started.set()
        await release_old_upload.wait()
        assert kwargs["cancel_event"].is_set()
        kwargs["progress_cb"](99.0, "stale progress")
        assert kwargs["begin_submission_cb"]() is False
        return {"youtube_url": "https://youtu.be/stale"}

    scheduler = AutomationScheduler(db, log_bus, dirs, upload_fn=upload)
    ctx = AppContext(db, log_bus, dirs, scheduler)
    task = db.create_publish_task(
        target_browser_id="win", tiktok_video_id="clip", source_mode="local", local_source_path=str(source),
    )
    tid = task["id"]
    worker = asyncio.create_task(scheduler.execute_task_now(tid))
    await asyncio.wait_for(upload_started.wait(), timeout=3)
    assert cancel_task(tid, ctx)["task"]["status"] == "cancelled"
    assert db.update_task(tid, expected_statuses=RUNNING_TASK_STATUSES, status="uploading") is None
    assert db.mark_task_failed(tid, "late error", requeue=True) is None
    assert db.mark_task_published(tid, "https://youtu.be/late") is None
    assert not db.is_published("win", task["tiktok_video_id"])

    assert retry_task(tid, ctx)["task"]["status"] == "pending"
    assert (await scheduler.execute_task_now(tid))["status"] == "pending"
    release_old_upload.set()
    assert (await asyncio.wait_for(worker, timeout=3))["status"] == "pending"
    assert db.get_task(tid)["stage_message"] == "人工重试排队中"
    assert not db.is_published("win", task["tiktok_video_id"])


@pytest.mark.asyncio
async def test_cancel_after_final_submission_cannot_hide_published_video(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    db.upsert_profile({"browser_id": "win", "name": "Win", "enabled": True})
    log_bus = LogBus(dirs["logs"])
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    submit_started = asyncio.Event()
    confirm_submission = asyncio.Event()

    async def upload(adapter, browser_id, video_path, **kwargs):
        assert kwargs["begin_submission_cb"]()
        submit_started.set()
        await confirm_submission.wait()
        return {"youtube_url": "https://youtu.be/confirmed"}

    scheduler = AutomationScheduler(db, log_bus, dirs, upload_fn=upload)
    ctx = AppContext(db, log_bus, dirs, scheduler)
    task = db.create_publish_task(
        target_browser_id="win", tiktok_video_id="clip", source_mode="local", local_source_path=str(source),
    )
    worker = asyncio.create_task(scheduler.execute_task_now(task["id"]))
    await asyncio.wait_for(submit_started.wait(), timeout=3)
    with pytest.raises(HTTPException) as rejection:
        cancel_task(task["id"], ctx)
    assert rejection.value.status_code == 409
    confirm_submission.set()
    assert (await asyncio.wait_for(worker, timeout=3))["status"] == "published"
    assert db.is_published("win", task["tiktok_video_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("source_mode", ["backlog", "local"])
async def test_uncertain_submission_stays_out_of_scan_until_manual_retry(tmp_path: Path, source_mode: str):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    log_bus = LogBus(dirs["logs"])
    source = tmp_path / "local" / "clip.mp4"
    source.parent.mkdir()
    source.write_bytes(b"video")
    shot_file = dirs["error_screenshots"] / "uncertain.png"
    shot_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    db.upsert_profile({
        "browser_id": "win", "name": "Publish", "daily_backlog_quota": 1,
        "local_upload_enabled": source_mode == "local", "local_upload_dir": str(source.parent),
        "min_interval_minutes": 0,
    })
    if source_mode == "backlog":
        db.upsert_videos(
            [{"video_id": "clip", "video_url": "https://t/clip"}],
            default_target_browser_id="win", default_selection_status="queued",
        )

    async def upload_without_confirmation(adapter, browser_id, video_path, **kwargs):
        assert kwargs["begin_submission_cb"]()
        error = YouTubePublishConfirmationUnknown("未收到发布确认")
        error.screenshot_path = str(shot_file)
        raise error

    scheduler = AutomationScheduler(
        db, log_bus, dirs,
        download_fn=lambda *args, **kwargs: {"file_path": str(source)},
        upload_fn=upload_without_confirmation,
    )
    ctx = AppContext(db, log_bus, dirs, scheduler)
    now = datetime(2026, 6, 1, 10, 0)
    [original] = scheduler.dispatch_backlog_once(now_local=now)
    finished = await scheduler.execute_task_now(original["id"])
    assert finished["status"] == "failed"
    assert finished["retry_count"] == 0
    assert finished["submission_uncertain"] is True
    assert finished["error_screenshot_path"] == str(shot_file)
    assert not db.is_published("win", original["tiktok_video_id"])
    assert scheduler.dispatch_backlog_once(now_local=now + timedelta(days=1)) == []
    assert db.list_tasks()["total"] == 1
    with pytest.raises(HTTPException, match="待核实") as uncertain_conflict:
        retry_task(original["id"], ctx)
    assert uncertain_conflict.value.status_code == 409
    assert db.get_task(original["id"])["submission_uncertain"] is True
    assert retry_task(original["id"], ctx, confirm_uncertain=True)["task"]["status"] == "pending"


def test_retry_rejects_another_active_or_published_task_for_same_video(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    db.upsert_profile({"browser_id": "win"})
    log_bus = LogBus(dirs["logs"])
    scheduler = AutomationScheduler(db, log_bus, dirs)
    ctx = AppContext(db, log_bus, dirs, scheduler)
    original = db.create_publish_task(target_browser_id="win", tiktok_video_id="clip", source_mode="backlog")
    cancel_task(original["id"], ctx)
    replacement = db.create_publish_task(target_browser_id="win", tiktok_video_id="clip", source_mode="backlog")

    with pytest.raises(HTTPException, match="已有此视频") as active_conflict:
        retry_task(original["id"], ctx)
    assert active_conflict.value.status_code == 409
    db.mark_task_published(replacement["id"], "https://youtu.be/replacement")
    with pytest.raises(HTTPException, match="已在此窗口发布") as published_conflict:
        retry_task(original["id"], ctx)
    assert published_conflict.value.status_code == 409
    assert db.get_task(original["id"])["status"] == "cancelled"


def test_daily_limit_claim_is_atomic_across_sources_and_resumes_next_day(tmp_path: Path):
    db_path = tmp_path / "quota.db"
    db = Database(db_path)
    second_db = Database(db_path)
    db.upsert_profile({"browser_id": "limited", "name": "Quota", "daily_total_limit": 1})
    db.upsert_profile({"browser_id": "open", "name": "Unlimited", "daily_total_limit": 0})
    for source in ("realtime", "backlog", "local"):
        db.create_publish_task(target_browser_id="limited", tiktok_video_id=source, source_mode=source, priority=100)
    today = local_today_prefix()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(db.pick_next_pending_task, set(), local_date=today)
        second = pool.submit(second_db.pick_next_pending_task, set(), local_date=today)
        [claimed] = [result for future in (first, second) if (result := future.result())]
    assert claimed["status"] == "downloading"
    assert db.pick_next_pending_task(set(), local_date=today) is None

    db.mark_task_published(claimed["id"], "https://youtu.be/quota")
    open_task = db.create_publish_task(target_browser_id="open", tiktok_video_id="other", source_mode="local")
    blocked = []
    assert db.pick_next_pending_task(set(), local_date=today, quota_blocked=blocked)["id"] == open_task["id"]
    assert blocked == [{"browser_id": "limited", "name": "Quota", "daily_total_limit": 1, "daily_used": 1}]
    assert db.pick_next_pending_task(set(), local_date=today) is None
    tomorrow = (datetime.fromisoformat(today) + timedelta(days=1)).date().isoformat()
    resumed = db.pick_next_pending_task(set(), local_date=tomorrow)
    assert resumed["source_mode"] == "backlog"
    assert resumed["local_date"] == tomorrow


def test_uncertain_submission_reserves_the_daily_publish_slot(tmp_path: Path):
    db = Database(tmp_path / "quota.db")
    db.upsert_profile({"browser_id": "win", "name": "Quota", "daily_total_limit": 1})
    today = local_today_prefix()
    tomorrow = (datetime.fromisoformat(today) + timedelta(days=1)).date().isoformat()

    db.create_publish_task(target_browser_id="win", tiktok_video_id="uncertain", source_mode="backlog")
    claimed = db.pick_next_pending_task(set(), local_date=today)
    db.mark_task_failed(claimed["id"], "Unknown submission result", submission_uncertain=True)
    assert db.count_profile_daily_usage("win", local_date=today) == {
        "published_total": 0, "committed_total": 1, "committed_backlog": 0, "published_backlog": 0,
    }

    with pytest.raises(DailyPublishLimitReached):
        db.create_publish_task(
            target_browser_id="win", tiktok_video_id="manual", source_mode="local", immediate=True, local_date=today,
        )
    queued = db.create_publish_task(
        target_browser_id="win", tiktok_video_id="queued", source_mode="realtime", local_date=today,
    )
    assert db.count_profile_daily_usage("win", local_date=today)["committed_total"] == 2
    assert db.pick_next_pending_task(set(), local_date=today) is None
    assert db.count_profile_daily_usage("win", local_date=tomorrow)["committed_total"] == 0
    assert db.pick_next_pending_task(set(), local_date=tomorrow)["id"] == queued["id"]


@pytest.mark.asyncio
async def test_worker_propagates_author_and_description_template(tmp_path: Path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(dirs["data"] / "app.db")
    log_bus = LogBus(dirs["logs"])
    db.upsert_profile(
        {
            "browser_id": "win_auth",
            "name": "Author Win",
            "publish_options": {"description_template": "Credit: @{author} | {origin_title} | {hashtags}"},
        }
    )
    db.upsert_videos(
        [
            {
                "video_id": "tt_auth_1",
                "author_username": "gossip.hot94",
                "title": "Amazing trick #shorts #viral",
                "description": "Full desc #trending",
                "video_url": "https://tiktok.com/@gossip.hot94/video/tt_auth_1",
            }
        ],
        default_target_browser_id="win_auth",
    )
    vrow = db.list_videos()["items"][0]
    sample_mp4 = dirs["downloads"] / "auth_sample.mp4"
    sample_mp4.write_bytes(b"fake_mp4")

    captured: dict[str, Any] = {}

    async def fake_upload(adapter, browser_id, video_path, **kwargs):
        captured["title"] = kwargs["title"]
        captured["description"] = kwargs["description"]
        return {"youtube_url": "https://youtube.com/shorts/auth1"}

    scheduler = AutomationScheduler(
        db=db,
        log_bus=log_bus,
        data_dirs=dirs,
        browser_adapter_factory=lambda _s: DummyBrowserAdapter(),
        download_fn=lambda *a, **kw: {"file_path": str(sample_mp4), "format_id": "play", "meta": {}},
        upload_fn=fake_upload,
    )
    t = db.create_publish_task(
        video_id=vrow["id"],
        target_browser_id="win_auth",
        tiktok_video_id="tt_auth_1",
        source_mode="backlog",
        title=vrow["title"],
        video_url=vrow["video_url"],
        max_retries=0,
    )
    done = await scheduler.execute_task_now(t["id"])
    assert done["status"] == "published"
    assert "Credit: @gossip.hot94" in captured["description"]
    assert "#trending" in captured["description"]
