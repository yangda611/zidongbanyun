"""Tests for SQLite dedup constraints, config import/export, realtime baseline monitor, backlog quota scheduler, and worker pipeline."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from backend.adapters.browser_base import BrowserAdapter, BrowserProfileInfo, BrowserSessionInfo
from backend.config import ensure_data_subdirs
from backend.db.database import Database
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler, is_within_publish_window
from backend.services.youtube_uploader import YouTubeUploadError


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
    assert failed["error_screenshot_path"] == str(shot_file)
    assert db.is_published("win_u1", "tt_fail") is False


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
