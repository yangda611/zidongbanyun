from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from backend.api import routes_settings
from backend.app import create_app
from backend.config import ensure_data_subdirs
from backend.db.database import SCHEMA_SQL, Database
from backend.services import scheduler as scheduler_module
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler
from backend.services.tiktok_service import CreatorVideoResults
from backend.services.youtube_uploader import YouTubeUploadError


_NOW = datetime(2026, 10, 12, 12, 0)


class _Adapter:
    async def test_connection(self):
        return {"ok": True}


def _local_scheduler(tmp_path: Path, upload):
    dirs = ensure_data_subdirs(tmp_path / "storage")
    db = Database(dirs["data"] / "app.db")
    source = tmp_path / "watched" / "original.mp4"
    source.parent.mkdir()
    source.write_bytes(b"original bytes")
    db.upsert_profile({
        "browser_id": "window", "local_upload_enabled": True, "local_upload_dir": str(source.parent),
        "local_delete_after_upload": True, "min_interval_minutes": 0, "interval_jitter_minutes": 0,
    })
    return db, source, AutomationScheduler(db, LogBus(dirs["logs"]), dirs, upload_fn=upload)


def _replace_same_size_and_mtime(source: Path):
    stat = source.stat()
    replacement = source.with_suffix(".moving")
    replacement.write_bytes(b"replaced bytes")
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(source)
    assert source.stat().st_size == stat.st_size and source.stat().st_mtime_ns == stat.st_mtime_ns


@pytest.mark.asyncio
async def test_local_sha_identity_rejects_same_size_timestamp_replacement_and_deduplicates_renames(tmp_path):
    async def unexpected_upload(*args, **kwargs):
        pytest.fail("Changed original reached upload")

    db, source, scheduler = _local_scheduler(tmp_path, unexpected_upload)
    [task] = scheduler.dispatch_backlog_once(now_local=_NOW)
    expected_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    assert task["tiktok_video_id"] == f"local:sha256:{expected_hash}"
    assert task["local_source_sha256"] == expected_hash
    assert task["local_source_size"] == source.stat().st_size
    assert task["local_source_mtime_ns"] == source.stat().st_mtime_ns
    (source.parent / "renamed.mp4").write_bytes(source.read_bytes())
    assert not scheduler.dispatch_backlog_once(now_local=_NOW + timedelta(days=1))

    _replace_same_size_and_mtime(source)
    failed = await scheduler.execute_task_now(task["id"])
    assert failed["status"] == "failed" and failed["failed_stage"] == "local_source"
    assert failed["retry_count"] == 0 and "重新入队" in failed["error_message"]
    assert not db.is_published("window", task["tiktok_video_id"])
    assert source.read_bytes() == b"replaced bytes"
    [replacement] = scheduler.dispatch_backlog_once(now_local=_NOW + timedelta(days=1))
    assert replacement["tiktok_video_id"] != task["tiktok_video_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_when", ["before_submit", "after_submit", "never"])
async def test_local_transfer_uses_verified_snapshot_and_only_deletes_original(tmp_path, replace_when):
    async def upload(adapter, browser_id, video_path, **kwargs):
        assert video_path != source and video_path.read_bytes() == b"original bytes"
        if replace_when == "before_submit":
            _replace_same_size_and_mtime(source)
        try:
            assert kwargs["begin_submission_cb"]()
        except Exception as exc:
            raise YouTubeUploadError("Studio upload wrapper") from exc
        if replace_when == "after_submit":
            _replace_same_size_and_mtime(source)
        assert video_path.read_bytes() == b"original bytes"
        return {"youtube_url": "https://youtu.be/A12Zs9xyJK0"}

    db, source, scheduler = _local_scheduler(tmp_path, upload)
    [task] = scheduler.dispatch_backlog_once(now_local=_NOW)
    result = await scheduler.execute_task_now(task["id"])
    assert list(scheduler.data_dirs["temp"].iterdir()) == []
    if replace_when == "before_submit":
        assert result["status"] == "failed" and result["failed_stage"] == "local_source"
        assert "重新入队" in result["error_message"] and result["retry_count"] == 0
    else:
        assert result["status"] == "published"
        assert db.is_published("window", task["tiktok_video_id"])
    if replace_when == "never":
        assert not source.exists()
    else:
        assert source.read_bytes() == b"replaced bytes"


def test_legacy_local_migration_does_not_bind_live_file_or_replace_existing_guard(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"new!!")
    legacy_key = "local:" + hashlib.sha1(b"clip.mp4:5").hexdigest()[:16]
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute("INSERT INTO browser_profiles(browser_id, created_at, updated_at) VALUES ('win', '', '')")
        for state, uncertain in (("published", 0), ("pending", 0), ("uploading", 1)):
            conn.execute(
                """INSERT INTO publish_tasks (target_browser_id, tiktok_video_id, source_mode, local_source_path,
                   status, submission_uncertain, created_at, updated_at) VALUES ('win', ?, 'local', ?, ?, ?, '', '')""",
                (legacy_key, str(source), state, uncertain),
            )
        conn.execute("INSERT INTO published_guard VALUES ('win', ?, 1, 'https://youtu.be/legacy', '')", (legacy_key,))

    db = Database(path)
    assert db.get_task(1)["status"] == "published" and db.is_published("win", legacy_key)
    assert db.get_task(2)["status"] == "failed" and db.get_task(2)["failed_stage"] == "local_source"
    assert db.get_task(3)["status"] == "failed" and db.get_task(3)["submission_uncertain"]
    assert db.pick_next_pending_task(set()) is None
    current = db.create_publish_task(
        target_browser_id="win", tiktok_video_id=legacy_key, source_mode="local", local_source_path=str(source),
    )
    assert current and current["tiktok_video_id"] != legacy_key
    assert Database(path).get_task(current["id"])["status"] == "pending"
    assert source.read_bytes() == b"new!!"


def _tracked(db):
    profile = db.upsert_profile({"browser_id": "window", "creators": [{"sec_uid": "creator"}]})
    return profile, profile["creators"][0]


def _queue_video(db, creator, name):
    db.upsert_videos([{"video_id": name}], "window", creator["id"], default_selection_status="queued")
    video = db.get_video_for_task(target_browser_id="window", tiktok_video_id=name)
    task = db.create_publish_task(
        target_browser_id="window", tiktok_video_id=name, source_mode="backlog", video_id=video["id"],
        require_queued=True,
    )
    return video, task


def test_skip_api_cancels_pending_and_reports_active_and_submitted_conflicts(tmp_path):
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda _: _Adapter())
    db = app.state.ctx.db
    with TestClient(app) as client:
        _, creator = _tracked(db)
        active, active_task = _queue_video(db, creator, "active")
        submitted, submitted_task = _queue_video(db, creator, "submitted")
        pending, pending_task = _queue_video(db, creator, "pending")
        db.update_task(active_task["id"], status="downloading")
        db.update_task(submitted_task["id"], status="uploading")
        assert db.begin_task_submission(submitted_task["id"], "window")
        response = client.post("/api/tiktok/videos/batch-update", json={
            "video_ids": [pending["id"], submitted["id"], active["id"]], "selection_status": "skipped",
        })
        assert response.status_code == 200
        assert {k: response.json()[k] for k in ("updated", "cancelled_pending", "skipped_active", "skipped_submitted")} == {
            "updated": 1, "cancelled_pending": 1, "skipped_active": 2, "skipped_submitted": 1,
        }
        assert db.get_task(pending_task["id"])["status"] == "cancelled"
        assert db.get_video_for_task(video_id=pending["id"])["selection_status"] == "skipped"
        assert db.get_video_for_task(video_id=active["id"])["selection_status"] == "queued"
        assert db.get_video_for_task(video_id=submitted["id"])["selection_status"] == "queued"
        assert db.create_publish_task(
            video_id=pending["id"], target_browser_id="window", tiktok_video_id="pending", source_mode="backlog",
            require_queued=True,
        ) is None
        db.batch_update_videos([pending["id"]], selection_status="queued")
        assert db.get_next_queued_backlog_video("window")["id"] == pending["id"]


def test_tracking_binding_and_queued_state_are_rechecked_at_commit_claim_and_submission(tmp_path):
    db = Database(tmp_path / "app.db")
    profile, creator = _tracked(db)
    video, task = _queue_video(db, creator, "tracked")
    db.batch_update_videos([video["id"]], selection_status="unselected")
    assert db.pick_next_pending_task(set(), task_id=task["id"]) is None
    db.batch_update_videos([video["id"]], selection_status="queued")
    db.patch_profile(profile["id"], {"creators": [{"sec_uid": "creator", "enabled": False}]})
    assert db.pick_next_pending_task(set()) is None
    assert db.commit_creator_poll(creator_id=creator["id"], browser_id="window", videos=[]) == (False, [])
    assert db.get_creator(creator["id"])["last_polled_at"] is None
    db.patch_profile(profile["id"], {"creators": [{"sec_uid": "creator", "enabled": True}]})
    assert db.pick_next_pending_task(set())["id"] == task["id"]
    db.update_task(task["id"], status="uploading")
    db.patch_profile(profile["id"], {"creators": []})
    assert not db.begin_task_submission(task["id"], "window")
    assert db.commit_creator_poll(creator_id=creator["id"], browser_id="window", videos=[
        {"video_id": "stale", "create_time": 200},
    ]) == (False, [])
    assert db.get_video_for_task(target_browser_id="window", tiktok_video_id="stale") is None
    assert not db.get_task(task["id"])["submission_uncertain"]


@pytest.mark.asyncio
async def test_watermark_empty_complete_partial_and_same_second(monkeypatch, tmp_path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(tmp_path / "watermark.db")
    _, creator = _tracked(db)
    calls = []
    one = {"video_id": "first", "create_time": 200}
    two = {"video_id": "second", "create_time": 200}
    older = {"video_id": "lower", "create_time": 150}
    filtered = {"video_id": "raw-only", "create_time": 300}
    results = iter([
        CreatorVideoResults([], complete=True, exhausted=True),
        CreatorVideoResults([one], complete=False, reason="page budget"),
        CreatorVideoResults([one], complete=True, exhausted=True),
        CreatorVideoResults([one, two, older], complete=True, reached_boundary=True),
        CreatorVideoResults([one, two], raw_videos=[one, two, filtered], complete=True, exhausted=True),
    ])

    def fetch(**kwargs):
        calls.append((kwargs["count"], kwargs["stop_before_time"]))
        return next(results)

    monkeypatch.setattr(scheduler_module, "fetch_creator_videos", fetch)
    scheduler = AutomationScheduler(db, LogBus(dirs["logs"]), dirs, fetch_videos_fn=fetch,
                                    browser_adapter_factory=lambda _: _Adapter())
    first = await scheduler.poll_all_creators_once()
    assert first["baselines_set"] == 1 and db.get_creator(creator["id"])["last_polled_at"]
    partial = await scheduler.poll_all_creators_once()
    assert partial["errors"] == 1 and db.get_creator(creator["id"])["baseline_create_time"] == 0
    assert db.list_tasks()["total"] == 0
    assert (await scheduler.poll_all_creators_once())["new_enqueued"] == 1
    assert (await scheduler.poll_all_creators_once())["new_enqueued"] == 1
    assert (await scheduler.poll_all_creators_once())["new_enqueued"] == 0
    assert db.get_creator(creator["id"])["baseline_create_time"] == 300
    assert {task["tiktok_video_id"] for task in db.list_tasks()["items"]} == {"first", "second"}
    assert calls == [(20, None), (350, 0), (350, 0), (350, 200), (350, 200)]


@pytest.mark.asyncio
async def test_first_observation_includes_ids_beyond_truncated_head_at_same_second(monkeypatch, tmp_path):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(tmp_path / "watermark.db")
    _, creator = _tracked(db)
    sample = {"video_id": "head", "create_time": 200}
    beyond_cutoff = {"video_id": "same-second-id", "create_time": 200}
    late = {"video_id": "later-at-same-second", "create_time": 200}
    calls = []

    def fetch(**kwargs):
        calls.append(kwargs["stop_before_time"])
        if len(calls) == 1:
            return CreatorVideoResults([sample], complete=True)
        if len(calls) == 2:
            return CreatorVideoResults([sample, beyond_cutoff], complete=True, reached_boundary=True)
        return CreatorVideoResults([sample, beyond_cutoff, late], complete=True, exhausted=True)

    monkeypatch.setattr(scheduler_module, "fetch_creator_videos", fetch)
    scheduler = AutomationScheduler(db, LogBus(dirs["logs"]), dirs, fetch_videos_fn=fetch,
                                    browser_adapter_factory=lambda _: _Adapter())
    assert (await scheduler.poll_all_creators_once())["baselines_set"] == 1
    assert db.list_tasks()["total"] == 0
    assert db.get_creator(creator["id"])["baseline_create_time"] == 200
    assert (await scheduler.poll_all_creators_once())["new_enqueued"] == 1
    assert db.list_tasks()["items"][0]["tiktok_video_id"] == late["video_id"]
    assert calls == [None, 200, 200]


def test_settings_backup_validation_and_transaction_rollback(tmp_path):
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda _: _Adapter())
    db = app.state.ctx.db
    with TestClient(app) as client:
        db.update_settings({
            "tiktok_cookie": "sessionid=private-cookie", "proxy_url": "http://private-user:private-pass@host:8888",
            "llm": {"api_key": "private-key"}, "ffmpeg_path": r"C:\local-tools\ffmpeg.exe",
        })
        db.upsert_profile({"browser_id": "window", "proxy_info": "my.proxy:1234:profile-user:profile-pass"})
        exported = client.get("/api/profiles/config/export")
        assert exported.status_code == 200 and exported.json()["version"] == 1
        assert all(secret not in exported.text for secret in (
            "private-cookie", "private-key", "private-user", "private-pass", "profile-user", "profile-pass",
        ))
        with db.session() as conn:
            conn.executescript("""
                CREATE TRIGGER reject_bad_import BEFORE INSERT ON browser_profiles
                WHEN NEW.browser_id = 'sqlite-failure' BEGIN SELECT RAISE(ABORT, 'test insertion failure'); END;
            """)
        data = {
            "version": 1, "profiles": [{"browser_id": "earlier"}, {"browser_id": "sqlite-failure"}],
            "settings": {"poll_interval_minutes": 45},
        }
        with pytest.raises(sqlite3.IntegrityError):
            db.import_config(data)
        assert client.post("/api/profiles/config/import", json=data).status_code == 422
        assert db.get_profile_by_browser_id("earlier") is None
        assert db.get_settings()["poll_interval_minutes"] == 12

        invalid = client.post("/api/profiles/config/import", json={
            "profiles": [{"browser_id": "valid"}, {"browser_id": "invalid", "min_interval_minutes": "20"}],
            "settings": {"poll_jitter_minutes": 4},
        })
        assert invalid.status_code == 422 and db.get_profile_by_browser_id("valid") is None
        assert db.get_settings()["poll_jitter_minutes"] == 3

        imported = client.post("/api/profiles/config/import", json={
            "profiles": [{"browser_id": "window", "name": "edited", "proxy_info": "***"}],
            "settings": {"ffmpeg_path": "bad.exe", "ffprobe_path": "also-bad.exe", "tiktok_cookie": "sessionid=***",
                         "llm": {"api_key": "sk-********4abc"}, "proxy_url": "http://%2A%2A%2A:***@host:8888"},
        })
        assert imported.status_code == 200
        assert imported.json()["ignored_security_fields"] == [
            "ffmpeg_path", "ffprobe_path", "llm.api_key", "profiles[0].proxy_info", "proxy_url", "tiktok_cookie",
        ]
        assert db.get_settings()["ffmpeg_path"] == r"C:\local-tools\ffmpeg.exe"
        assert db.get_settings()["llm"]["api_key"] == "private-key"
        assert db.get_settings()["tiktok_cookie"] == "sessionid=private-cookie"
        assert db.get_profile_by_browser_id("window")["proxy_info"].endswith("profile-user:profile-pass")


def test_atomic_settings_merge_across_sqlite_connections(tmp_path):
    path = tmp_path / "app.db"
    stores = [Database(path), Database(path)]
    gate = Barrier(2)

    def save(index, patch):
        gate.wait(timeout=3)
        stores[index].update_settings(patch)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(save, i, patch) for i, patch in enumerate([
            {"dedup_options": {"pip": {"opacity": 4}}},
            {"dedup_options": {"frame_drop": {"interval": 77}}},
        ])]
        for future in futures:
            future.result(timeout=5)
    assert stores[0].get_settings()["dedup_options"]["pip"]["opacity"] == 4
    assert stores[0].get_settings()["dedup_options"]["frame_drop"]["interval"] == 77


def test_settings_ui_prefs_preflight_and_missing_ffprobe_contracts(monkeypatch, tmp_path):
    monkeypatch.setattr(routes_settings, "find_ffmpeg_binary", lambda name, _: None if name == "ffprobe" else "ffmpeg")
    monkeypatch.setattr(routes_settings, "nvenc_available", lambda _: False)
    from backend.services import dedup_engine
    monkeypatch.setattr(dedup_engine, "find_ffmpeg_binary", lambda *_: None)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda _: _Adapter())
    app.state.ctx.db.upsert_videos([{"video_id": "1234", "video_url": "https://www.tiktok.com/@test/video/1234"}], "")
    video = app.state.ctx.db.get_video_for_task(video_id=1)
    with TestClient(app) as client:
        defaults = {"ui_prefs": {"theme": "dark", "tutorial_completed": False, "last_update_check_date": None}}
        assert client.get("/api/settings/ui-prefs").json() == defaults
        for patch in (
            {"theme": "blue"}, {"last_update_check_date": "2026-04-31"}, {"last_update_check_date": "20260419"},
            {"tutorial_completed": 1}, {"cookie": "x"},
        ):
            assert client.put("/api/settings/ui-prefs", json=patch).status_code == 422
        for patch in (
            {"poll_interval_minutes": -1}, {"poll_jitter_minutes": True}, {"max_concurrent_browsers": 11},
            {"dedup_options": {"pip": {"opacity": "2"}}}, {"publish_options": {"tags": "cat"}},
        ):
            assert client.put("/api/settings", json=patch).status_code == 422
        current = {"theme": "light", "tutorial_completed": True, "last_update_check_date": "2026-04-19"}
        assert client.put("/api/settings/ui-prefs", json=current).json() == {"ui_prefs": current}
        assert client.get("/api/settings").json()["settings"]["theme"] == "dark"
        preflight = client.get("/api/settings/preflight").json()
        assert preflight["ffmpeg_ok"] and not preflight["ffprobe_ok"]
        assert not preflight["dedup_ok"] and not preflight["original_upload_ok"]
        assert preflight["ffmpeg"]["ffmpeg_found"] and not preflight["ffmpeg"]["ffprobe_found"]
        for endpoint in ("prepare-media", "dry-run"):
            response = client.post(f"/api/tiktok/videos/{video['id']}/{endpoint}")
            assert response.status_code == 503 and "一键安装" in response.json()["detail"]

    second = create_app(data_dir=tmp_path, browser_adapter_factory=lambda _: _Adapter())
    with TestClient(second) as client:
        assert client.get("/api/settings/ui-prefs").json() == {"ui_prefs": current}


@pytest.mark.asyncio
async def test_scheduler_status_reports_failed_loop_and_start_repairs_it(tmp_path, monkeypatch):
    dirs = ensure_data_subdirs(tmp_path)
    db = Database(tmp_path / "app.db")
    scheduler = AutomationScheduler(db, LogBus(dirs["logs"]), dirs)

    async def crash():
        raise RuntimeError("loop test failure")

    async def wait():
        await asyncio.Future()

    monkeypatch.setattr(scheduler, "_realtime_monitor_loop", crash)
    monkeypatch.setattr(scheduler, "_backlog_scheduler_loop", wait)
    monkeypatch.setattr(scheduler, "_worker_dispatcher_loop", wait)
    try:
        await scheduler.start()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        status = scheduler.status_dict()
        assert not status["running"]
        assert status["loops"]["realtime_monitor"] == {"alive": False, "last_error": "RuntimeError: loop test failure"}
        assert status["loops"]["worker_dispatcher"]["alive"]
        monkeypatch.setattr(scheduler, "_realtime_monitor_loop", wait)
        await scheduler.start()
        assert scheduler.status_dict()["running"]
        assert all(value == {"alive": True, "last_error": None} for value in scheduler.status_dict()["loops"].values())
    finally:
        await scheduler.stop()
    assert not any(value["alive"] for value in scheduler.status_dict()["loops"].values())
