from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.db.database import Database, ProfileDisabledError, ProfileNotFoundError, TaskRetryConflict


def _make_video(db, video_key, browser_id):
    db.upsert_videos([{"video_id": video_key, "title": video_key}], browser_id)
    return db.get_video_for_task(target_browser_id=browser_id, tiktok_video_id=video_key)


def _make_task(db, browser_id, video_key, state="pending", *, uncertain=False):
    task = db.create_publish_task(target_browser_id=browser_id, tiktok_video_id=video_key, source_mode="backlog")
    assert task is not None
    if state == "published":
        return db.mark_task_published(task["id"], "https://youtu.be/existing")
    return db.update_task(task["id"], status=state, submission_uncertain=uncertain)


@pytest.mark.parametrize("operation", ["post", "patch", "delete", "import"])
def test_profile_mutations_cancel_only_unsubmitted_pending_tasks(tmp_path, operation):
    app = create_app(data_dir=tmp_path)
    db = app.state.ctx.db
    with TestClient(app) as client:
        profile = db.upsert_profile({"browser_id": "change", "name": "Window"})
        db.upsert_profile({"browser_id": "other"})
        vid = _make_video(db, "history", "change")
        pending = _make_task(db, "change", "pending")
        unaffected = [
            _make_task(db, "other", "pending"),
            _make_task(db, "change", "running", "downloading"),
            _make_task(db, "change", "submitted", "uploading", uncertain=True),
            _make_task(db, "change", "verify", "failed", uncertain=True),
            _make_task(db, "change", "verify-pending", uncertain=True),
            _make_task(db, "change", "published", "published"),
        ]
        profile_url = f"/api/profiles/{profile['id']}"
        if operation == "post":
            response = client.post("/api/profiles", json={"browser_id": "change", "enabled": False})
        elif operation == "patch":
            response = client.patch(profile_url, json={"enabled": False})
        elif operation == "delete":
            response = client.delete(profile_url)
        else:
            db.upsert_profile({"browser_id": "another"})
            other_cancelled = _make_task(db, "another", "pending")
            response = client.post("/api/profiles/config/import", json={
                "profiles": [{"browser_id": "change", "enabled": False}, {"browser_id": "another", "enabled": False}],
            })

        assert response.status_code == 200, response.text
        data = response.json()
        if operation == "delete":
            assert data == {"deleted": True, "cancelled_pending": 1}
            assert db.get_profile(profile["id"]) is None
            assert client.delete(profile_url).status_code == 404
        elif operation == "import":
            assert data["summary"] == {"imported_profiles": 2, "ignored_security_fields": [], "cancelled_pending": 2}
            assert db.get_task(other_cancelled["id"])["status"] == "cancelled"
        else:
            assert data["cancelled_pending"] == 1
            assert data["profile"]["enabled"] is False
        updated = db.get_task(pending["id"])
        assert updated["status"] == "cancelled"
        assert updated["stage_message"] == ("目标窗口已删除" if operation == "delete" else "目标窗口已停用")
        assert updated["completed_at"] == updated["updated_at"]
        for original in unaffected:
            after = db.get_task(original["id"])
            for field in ("status", "stage_message", "submission_uncertain", "completed_at", "updated_at"):
                assert after[field] == original[field]
        assert db.get_video_for_task(video_id=vid["id"]) == vid
        assert db.is_published("change", "published")
        assert db.create_publish_task(target_browser_id="change", tiktok_video_id="new", source_mode="backlog") is None
        with pytest.raises(TaskRetryConflict, match="目标窗口"):
            db.retry_publish_task(pending["id"])


def test_failed_import_rolls_back_profile_disable_and_task_cancellation(tmp_path):
    db = Database(tmp_path / "app.db")
    profile = db.upsert_profile({"browser_id": "first"})
    pending = _make_task(db, "first", "pending")
    with db.session() as conn:
        conn.executescript("""
            CREATE TRIGGER reject_last_profile BEFORE INSERT ON browser_profiles
            WHEN NEW.browser_id = 'last' BEGIN SELECT RAISE(ABORT, 'test'); END;
        """)

    with pytest.raises(sqlite3.IntegrityError):
        db.import_config({"profiles": [{"browser_id": "first", "enabled": False}, {"browser_id": "last"}]})
    assert db.get_profile(profile["id"]) == profile
    assert db.get_task(pending["id"]) == pending


@pytest.mark.parametrize("browser_id, error", [
    ("deleted", ProfileNotFoundError),
    ("disabled", ProfileDisabledError),
    ("  ", ProfileNotFoundError),
])
def test_batch_update_validates_explicit_target_before_mutating(tmp_path, browser_id, error):
    db = Database(tmp_path / "app.db")
    db.upsert_profile({"browser_id": "enabled"})
    db.upsert_profile({"browser_id": "disabled", "enabled": False})
    first = _make_video(db, "first", "enabled")
    second = _make_video(db, "second", "enabled")
    pending = _make_task(db, "enabled", "second")

    with pytest.raises(error):
        db.batch_update_videos([first["id"], second["id"]], selection_status="skipped", target_browser_id=browser_id)
    assert db.get_video_for_task(video_id=first["id"]) == first
    assert db.get_video_for_task(video_id=second["id"]) == second
    assert db.get_task(pending["id"]) == pending


@pytest.mark.parametrize("browser_id, error", [("missing", ProfileNotFoundError), ("disabled", ProfileDisabledError)])
def test_batch_queue_validates_assigned_targets_and_allows_remediation(tmp_path, browser_id, error):
    app = create_app(data_dir=tmp_path)
    db = app.state.ctx.db
    db.upsert_profile({"browser_id": "enabled"})
    db.upsert_profile({"browser_id": "disabled", "enabled": False})
    first = _make_video(db, "first", "enabled")
    invalid = _make_video(db, "invalid", browser_id)
    unassigned = _make_video(db, "unassigned", "")
    ids = [first["id"], invalid["id"], unassigned["id"]]

    with pytest.raises(error):
        db.batch_update_videos(ids, selection_status="queued")
    with TestClient(app) as client:
        response = client.post("/api/tiktok/videos/batch-update", json={"video_ids": ids, "selection_status": "queued"})
        assert response.status_code == (404 if browser_id == "missing" else 409)
    for original in (first, invalid, unassigned):
        assert db.get_video_for_task(video_id=original["id"]) == original

    assert db.batch_update_videos([unassigned["id"]], selection_status="queued")["updated"] == 1
    queued_unassigned = db.get_video_for_task(video_id=unassigned["id"])
    assert (queued_unassigned["target_browser_id"], queued_unassigned["selection_status"]) == ("", "queued")
    assert db.batch_update_videos([invalid["id"]], selection_status="skipped")["updated"] == 1
    assert db.batch_update_videos([invalid["id"]], selection_status="queued", target_browser_id="enabled")["updated"] == 1
    remediated = db.get_video_for_task(video_id=invalid["id"])
    assert (remediated["target_browser_id"], remediated["selection_status"]) == ("enabled", "queued")


def test_reenabling_profile_leaves_cancelled_tasks_and_their_linked_selections_parked(tmp_path):
    db = Database(tmp_path / "app.db")
    profile = db.upsert_profile({"browser_id": "window"})
    videos = {
        name: _make_video(db, name, "window")
        for name in ("automatic", "manual", "running", "uncertain", "skipped", "published", "unlinked")
    }
    db.batch_update_videos([video["id"] for video in videos.values()], selection_status="queued")
    tasks = {
        name: db.create_publish_task(
            target_browser_id="window", tiktok_video_id=name, source_mode="backlog", video_id=video["id"],
            require_queued=name == "automatic", immediate=name == "manual",
        )
        for name, video in videos.items() if name != "unlinked"
    }
    db.update_task(tasks["running"]["id"], status="uploading")
    db.update_task(tasks["uncertain"]["id"], submission_uncertain=True)
    with db.session() as conn:
        # Represent older databases that can retain a pending row alongside a final selection.
        conn.executemany(
            "UPDATE videos SET selection_status = ? WHERE id = ?",
            [(state, videos[state]["id"]) for state in ("skipped", "published")],
        )

    disabled = db.patch_profile(profile["id"], {"enabled": False}, include_cancelled_pending=True)
    assert disabled["cancelled_pending"] == 4
    enabled = db.patch_profile(profile["id"], {"enabled": True}, include_cancelled_pending=True)
    assert enabled["cancelled_pending"] == 0
    for name in ("automatic", "manual", "skipped", "published"):
        assert db.get_task(tasks[name]["id"])["status"] == "cancelled"
    expected_selections = {
        "automatic": "unselected", "manual": "unselected", "running": "queued", "uncertain": "queued",
        "skipped": "skipped", "published": "published", "unlinked": "queued",
    }
    assert {
        name: db.get_video_for_task(video_id=video["id"])["selection_status"] for name, video in videos.items()
    } == expected_selections
    assert db.get_task(tasks["running"]["id"])["status"] == "uploading"
    assert db.get_task(tasks["uncertain"]["id"])["submission_uncertain"] is True
    assert db.get_next_queued_backlog_video("window")["id"] == videos["unlinked"]["id"]
    assert db.create_publish_task(
        target_browser_id="window", tiktok_video_id="automatic", source_mode="backlog",
        video_id=videos["automatic"]["id"], require_queued=True,
    ) is None


@pytest.mark.parametrize("unavailable", ["disabled", "deleted"])
@pytest.mark.parametrize("restrict_to_task_ids", [False, True])
def test_recovery_requeues_only_available_pre_submission_tasks(tmp_path, unavailable, restrict_to_task_ids):
    db = Database(tmp_path / "app.db")
    profile = db.upsert_profile({"browser_id": "window"})
    db.upsert_profile({"browser_id": "available"})
    running = _make_task(db, "window", "running", "deduping")
    uncertain = _make_task(db, "window", "uncertain", "uploading", uncertain=True)
    available = _make_task(db, "available", "available", "downloading")
    if unavailable == "disabled":
        db.patch_profile(profile["id"], {"enabled": False})
        expected_reason = "目标窗口已停用"
    else:
        db.delete_profile(profile["id"])
        expected_reason = "目标窗口已删除"

    if restrict_to_task_ids:
        assert db.recover_interrupted_tasks([running["id"], uncertain["id"]]) == 2
    else:
        assert db.recover_interrupted_tasks() == 3
    recovered = db.get_task(running["id"])
    assert (recovered["status"], recovered["failed_stage"], recovered["stage_message"]) == ("failed", "deduping", expected_reason)
    assert recovered["submission_uncertain"] is False and recovered["completed_at"]
    submitted = db.get_task(uncertain["id"])
    assert (submitted["status"], submitted["failed_stage"], submitted["stage_message"]) == ("failed", "uploading", "待人工核实发布结果")
    assert submitted["submission_uncertain"] is True
    assert db.get_task(available["id"])["status"] == ("downloading" if restrict_to_task_ids else "pending")


@pytest.mark.parametrize("target", ["available", "disabled", "deleted"])
def test_automatic_retry_respects_target_availability_and_persisted_submission(tmp_path, target):
    db = Database(tmp_path / "app.db")
    profile = db.upsert_profile({"browser_id": "window"})
    running = _make_task(db, "window", "running", "downloading")
    uncertain = _make_task(db, "window", "uncertain", "uploading", uncertain=True)
    if target == "disabled":
        db.patch_profile(profile["id"], {"enabled": False})
    elif target == "deleted":
        db.delete_profile(profile["id"])

    retried = db.mark_task_failed(running["id"], "download error", requeue=True, retry_count=1)
    assert retried["error_message"] == "download error"
    if target == "available":
        assert (retried["status"], retried["retry_count"]) == ("pending", 1)
    else:
        reason = "目标窗口已停用" if target == "disabled" else "目标窗口已删除"
        assert (retried["status"], retried["retry_count"], retried["stage_message"]) == ("failed", 0, reason)
        assert retried["failed_stage"] == "downloading" and retried["completed_at"]
    submitted = db.mark_task_failed(uncertain["id"], "unknown outcome", requeue=True, retry_count=1)
    assert (submitted["status"], submitted["submission_uncertain"], submitted["retry_count"]) == ("failed", True, 0)
    assert submitted["stage_message"] == "待人工核实发布结果"


@pytest.mark.parametrize("immediate", [False, True])
@pytest.mark.parametrize("invalid_target, error", [("missing", ProfileNotFoundError), ("disabled", ProfileDisabledError)])
def test_enqueue_validates_each_assigned_target_before_mutating(tmp_path, immediate, invalid_target, error):
    db = Database(tmp_path / "app.db")
    db.upsert_profile({"browser_id": "enabled"})
    db.upsert_profile({"browser_id": "disabled", "enabled": False})
    first = _make_video(db, "first", "enabled")
    invalid = _make_video(db, "invalid", invalid_target)

    with pytest.raises(error):
        db.enqueue_backlog_videos([first["id"], invalid["id"]], immediate=immediate)
    assert db.get_video_for_task(video_id=first["id"]) == first
    assert db.get_video_for_task(video_id=invalid["id"]) == invalid
    assert not db.has_active_task("enabled", "first")


@pytest.mark.parametrize("invalid_target, status_code", [("missing", 404), ("disabled", 409)])
def test_tiktok_routes_report_invalid_target_without_partial_changes(tmp_path, invalid_target, status_code):
    app = create_app(data_dir=tmp_path)
    db = app.state.ctx.db
    db.upsert_profile({"browser_id": "enabled"})
    db.upsert_profile({"browser_id": "disabled", "enabled": False})
    first = _make_video(db, "first", "enabled")
    invalid = _make_video(db, "invalid", invalid_target)
    payload = {"video_ids": [first["id"], invalid["id"]]}

    with TestClient(app) as client:
        update = client.post("/api/tiktok/videos/batch-update", json={
            **payload, "selection_status": "skipped", "target_browser_id": invalid_target,
        })
        queued = client.post("/api/tiktok/videos/enqueue", json=payload)
        immediate = client.post("/api/tiktok/videos/enqueue", json={**payload, "immediate": True})
    for response in (update, queued, immediate):
        assert response.status_code == status_code, response.text
        assert invalid_target in response.json()["detail"]
    assert db.get_video_for_task(video_id=first["id"]) == first
    assert db.get_video_for_task(video_id=invalid["id"]) == invalid
    assert not db.has_active_task("enabled", "first")


def test_disable_and_enqueue_serialize_across_connections(tmp_path):
    path = tmp_path / "app.db"
    db = Database(path)
    second_connection = Database(path)
    profile = db.upsert_profile({"browser_id": "window"})
    video = _make_video(db, "race", "window")
    gate = Barrier(2, timeout=5)

    def enqueue():
        gate.wait()
        try:
            return db.enqueue_backlog_videos([video["id"]], immediate=True)["tasks"]
        except ProfileDisabledError:
            return []

    def disable():
        gate.wait()
        return second_connection.patch_profile(profile["id"], {"enabled": False}, include_cancelled_pending=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = pool.submit(enqueue)
        disabled = pool.submit(disable)
        tasks = submitted.result(timeout=10)
        assert disabled.result(timeout=10)["cancelled_pending"] == len(tasks)
    assert not db.has_active_task("window", "race")
    if tasks:
        assert db.get_task(tasks[0]["id"])["status"] == "cancelled"


# Column definitions from the publish_tasks DDL in v1.0.0 and its parent, 30e0ed7.
LEGACY_TASKS_DDL = """
CREATE TABLE publish_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER,
    tiktok_video_id TEXT NOT NULL,
    target_browser_id TEXT NOT NULL,
    source_mode TEXT NOT NULL DEFAULT 'backlog',
    priority INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'pending',
    progress REAL NOT NULL DEFAULT 0,
    stage_message TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    title TEXT NOT NULL DEFAULT '',
    final_title TEXT NOT NULL DEFAULT '',
    final_description TEXT NOT NULL DEFAULT '',
    video_url TEXT NOT NULL DEFAULT '',
    local_source_path TEXT NOT NULL DEFAULT '',
    downloaded_path TEXT NOT NULL DEFAULT '',
    processed_path TEXT NOT NULL DEFAULT '',
    dedup_used INTEGER NOT NULL DEFAULT 0,
    dedup_applied_stages TEXT NOT NULL DEFAULT '',
    youtube_url TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    error_screenshot_path TEXT NOT NULL DEFAULT '',
    {uncertain_column}
    local_date TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE SET NULL
);
"""


@pytest.mark.parametrize("has_uncertain_column", [False, True], ids=["pre-v1.0.0", "v1.0.0"])
def test_legacy_sqlite_migration_marks_uploads_only_when_adding_uncertainty_column(tmp_path, has_uncertain_column):
    path = tmp_path / "legacy.db"
    states = {
        "upload": "uploading", "submitted": "uploading", "download": "downloading", "dedup": "deduping",
        "ready": "pending", "done": "published", "failed": "failed", "cancelled": "cancelled",
    }
    ids = {}
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(LEGACY_TASKS_DDL.format(
            uncertain_column="submission_uncertain INTEGER NOT NULL DEFAULT 0," if has_uncertain_column else "",
        ))
        for name, state in states.items():
            ids[name] = conn.execute(
                """INSERT INTO publish_tasks(tiktok_video_id, target_browser_id, status, progress, created_at, updated_at)
                   VALUES (?, 'window', ?, 42, 'created', 'updated')""",
                (name, state),
            ).lastrowid
        if has_uncertain_column:
            conn.execute("UPDATE publish_tasks SET submission_uncertain = 1 WHERE id = ?", (ids["submitted"],))

    db = Database(path)
    db.upsert_profile({"browser_id": "window"})
    for name, state in states.items():
        task = db.get_task(ids[name])
        assert task["status"] == state
        assert task["submission_uncertain"] is (name == "submitted" or (name == "upload" and not has_uncertain_column))
    assert db.recover_interrupted_tasks() == 4

    recovered = Database(path)
    assert recovered.recover_interrupted_tasks() == 0
    for name in ("submitted", "upload"):
        task = recovered.get_task(ids[name])
        if name == "upload" and has_uncertain_column:
            assert (task["status"], task["progress"], task["submission_uncertain"]) == ("pending", 0, False)
        else:
            assert (task["status"], task["failed_stage"], task["submission_uncertain"]) == ("failed", "uploading", True)
            with pytest.raises(TaskRetryConflict, match="待核实"):
                recovered.retry_publish_task(task["id"])
    assert recovered.get_task(ids["download"])["status"] == "pending"
    assert recovered.get_task(ids["dedup"])["status"] == "pending"
    for name in ("ready", "done", "failed", "cancelled"):
        task = recovered.get_task(ids[name])
        assert (task["status"], task["updated_at"], task["submission_uncertain"]) == (states[name], "updated", False)
