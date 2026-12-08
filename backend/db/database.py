"""SQLite database initialization, schema, and thread-safe repository operations."""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from pydantic import ValidationError

from backend.config import DEFAULT_SETTINGS, deep_merge
from backend.db.models import CreatorBindingInput, ProfileCreateUpdate, UiPrefsPatch
from backend.db.settings_schema import (
    EXECUTABLE_FIELDS,
    is_redacted,
    proxy_is_portable,
    proxy_is_redacted,
    validate_profile_options,
    validate_settings_patch,
)
from backend.local_source import LOCAL_SOURCE_CHANGED, LocalSourceIdentity, read_local_source


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_today_prefix() -> str:
    return datetime.now().strftime("%Y-%m-%d")


RUNNING_TASK_STATUSES = ("downloading", "deduping", "uploading")
VIDEO_SKIPPED = "视频已跳过"
PROFILE_DISABLED = "目标窗口已停用"
PROFILE_DELETED = "目标窗口已删除"
COMPLETED_LOCAL_DATE_SQL = "COALESCE(date(completed_at, 'localtime'), local_date)"
PUBLISH_SLOTS_SQL = f"""
    (status IN ('downloading', 'deduping', 'uploading') OR (
        (status = 'published' OR submission_uncertain = 1) AND {COMPLETED_LOCAL_DATE_SQL} = :day
    ))
"""


class DailyPublishLimitReached(RuntimeError):
    def __init__(self, profile_name: str, used: int, limit: int):
        super().__init__(f"窗口「{profile_name}」已达今日发布总上限（{used}/{limit}），请明日再试")


class TaskRetryConflict(RuntimeError):
    pass


class ProfileAlreadyExists(RuntimeError):
    pass


class ProfileNotFoundError(RuntimeError):
    def __init__(self, browser_id: str):
        message = f"目标窗口「{browser_id}」不存在" if browser_id else "目标窗口 ID 不能为空"
        super().__init__(message)


class ProfileDisabledError(RuntimeError):
    def __init__(self, browser_id: str):
        super().__init__(f"目标窗口「{browser_id}」已停用")


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS browser_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    browser_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    group_name TEXT NOT NULL DEFAULT '',
    remark TEXT NOT NULL DEFAULT '',
    proxy_info TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    account_status TEXT NOT NULL DEFAULT 'unknown',
    account_status_detail TEXT NOT NULL DEFAULT '',
    account_channel_name TEXT NOT NULL DEFAULT '',
    account_checked_at TEXT,
    daily_backlog_quota INTEGER NOT NULL DEFAULT 3,
    daily_total_limit INTEGER NOT NULL DEFAULT 0,
    publish_window_start TEXT NOT NULL DEFAULT '08:00',
    publish_window_end TEXT NOT NULL DEFAULT '23:00',
    min_interval_minutes INTEGER NOT NULL DEFAULT 90,
    interval_jitter_minutes INTEGER NOT NULL DEFAULT 15,
    backlog_sort_order TEXT NOT NULL DEFAULT 'newest_first',
    dedup_enabled INTEGER,
    dedup_options_json TEXT,
    publish_options_json TEXT,
    local_upload_enabled INTEGER NOT NULL DEFAULT 0,
    local_upload_dir TEXT NOT NULL DEFAULT '',
    local_delete_after_upload INTEGER NOT NULL DEFAULT 0,
    last_published_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tiktok_creators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id INTEGER NOT NULL,
    sec_uid TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    video_count INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    baseline_video_id TEXT NOT NULL DEFAULT '',
    baseline_create_time INTEGER NOT NULL DEFAULT 0,
    last_polled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(profile_id, sec_uid),
    FOREIGN KEY(profile_id) REFERENCES browser_profiles(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_id INTEGER,
    tiktok_video_id TEXT NOT NULL,
    sec_uid TEXT NOT NULL DEFAULT '',
    author_username TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    create_time INTEGER NOT NULL DEFAULT 0,
    play_count INTEGER NOT NULL DEFAULT 0,
    digg_count INTEGER NOT NULL DEFAULT 0,
    cover_url TEXT NOT NULL DEFAULT '',
    video_url TEXT NOT NULL DEFAULT '',
    source_mode TEXT NOT NULL DEFAULT 'backlog',
    selection_status TEXT NOT NULL DEFAULT 'unselected',
    target_browser_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(target_browser_id, tiktok_video_id),
    FOREIGN KEY(creator_id) REFERENCES tiktok_creators(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_creator ON videos(creator_id);
CREATE INDEX IF NOT EXISTS idx_videos_target_status ON videos(target_browser_id, selection_status);

CREATE TABLE IF NOT EXISTS creator_watermark_videos (
    creator_id INTEGER NOT NULL REFERENCES tiktok_creators(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL,
    PRIMARY KEY (creator_id, video_id)
);

CREATE TABLE IF NOT EXISTS publish_tasks (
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
    submission_uncertain INTEGER NOT NULL DEFAULT 0,
    manual_immediate INTEGER NOT NULL DEFAULT 0,
    failed_stage TEXT NOT NULL DEFAULT '',
    local_date TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(video_id) REFERENCES videos(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_priority ON publish_tasks(status, priority DESC, id ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_browser_date ON publish_tasks(target_browser_id, local_date, status);
CREATE INDEX IF NOT EXISTS idx_tasks_browser_video ON publish_tasks(target_browser_id, tiktok_video_id, id DESC);

CREATE TABLE IF NOT EXISTS published_guard (
    target_browser_id TEXT NOT NULL,
    tiktok_video_id TEXT NOT NULL,
    task_id INTEGER,
    youtube_url TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    PRIMARY KEY (target_browser_id, tiktok_video_id)
);
"""


class Database:
    """Thread-safe SQLite database wrapper for zidongbanyun."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.session() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(publish_tasks)")}
            if "submission_uncertain" not in columns:
                conn.execute(
                    "ALTER TABLE publish_tasks ADD COLUMN submission_uncertain INTEGER NOT NULL DEFAULT 0"
                )
                # A legacy uploading task could have reached YouTube's final submission.
                conn.execute("UPDATE publish_tasks SET submission_uncertain = 1 WHERE status = 'uploading'")
            if "manual_immediate" not in columns:
                conn.execute(
                    "ALTER TABLE publish_tasks ADD COLUMN manual_immediate INTEGER NOT NULL DEFAULT 0"
                )
            if "failed_stage" not in columns:
                conn.execute(
                    "ALTER TABLE publish_tasks ADD COLUMN failed_stage TEXT NOT NULL DEFAULT ''"
                )
            for column, sql_type in {
                "local_source_sha256": "TEXT NOT NULL DEFAULT ''",
                "local_source_size": "INTEGER",
                "local_source_mtime_ns": "INTEGER",
                "local_source_device": "TEXT",
                "local_source_inode": "TEXT",
                "local_source_ctime_ns": "INTEGER",
                "queue_managed": "INTEGER NOT NULL DEFAULT 0",
                "tracked_creator_id": "INTEGER",
            }.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE publish_tasks ADD COLUMN {column} {sql_type}")
            video_columns = {row["name"] for row in conn.execute("PRAGMA table_info(videos)")}
            if "requires_creator_binding" not in video_columns:
                conn.execute("ALTER TABLE videos ADD COLUMN requires_creator_binding INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE videos SET requires_creator_binding = 1 WHERE creator_id IS NOT NULL")
            if "queue_managed" not in columns:
                conn.execute(
                    """
                    UPDATE publish_tasks AS t SET queue_managed = 1, tracked_creator_id = (
                        SELECT CASE WHEN t.source_mode = 'realtime' OR v.requires_creator_binding = 1
                                    THEN COALESCE(v.creator_id, 0) END
                        FROM videos v WHERE v.id = t.video_id
                    )
                    WHERE status IN ('pending', 'downloading', 'deduping', 'uploading')
                      AND ((source_mode = 'backlog' AND manual_immediate = 0 AND video_id IS NOT NULL)
                           OR (source_mode = 'realtime' AND video_id IS NOT NULL))
                    """
                )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE publish_tasks SET status = 'failed', failed_stage = 'local_source',
                    stage_message = CASE WHEN submission_uncertain = 1 THEN '待人工核实发布结果' ELSE '本地源文件需重新入队' END,
                    error_message = ?, completed_at = ?, updated_at = ?
                WHERE local_source_path != '' AND local_source_sha256 = ''
                  AND status IN ('pending', 'downloading', 'deduping', 'uploading')
                """,
                (LOCAL_SOURCE_CHANGED, now, now),
            )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    @staticmethod
    def _get_settings_tx(conn: sqlite3.Connection, key: str, defaults: dict[str, Any]) -> dict[str, Any]:
        row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        try:
            saved = json.loads(row["value_json"]) if row else {}
        except json.JSONDecodeError:
            saved = {}
        return deep_merge(defaults, saved) if isinstance(saved, dict) else copy.deepcopy(defaults)

    @classmethod
    def _update_settings_tx(
        cls, conn: sqlite3.Connection, key: str, defaults: dict[str, Any], patch: dict[str, Any]
    ) -> dict[str, Any]:
        merged = deep_merge(cls._get_settings_tx(conn, key, defaults), patch)
        conn.execute(
            """
            INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
            """,
            (key, json.dumps(merged, ensure_ascii=False), utc_now_iso()),
        )
        return merged

    def get_settings(self) -> dict[str, Any]:
        with self.session() as conn:
            return self._get_settings_tx(conn, "global", DEFAULT_SETTINGS)

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        validate_settings_patch(patch)
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._update_settings_tx(conn, "global", DEFAULT_SETTINGS, patch)

    def get_ui_prefs(self) -> dict[str, Any]:
        with self.session() as conn:
            return self._get_settings_tx(conn, "ui_prefs", UiPrefsPatch().model_dump())

    def update_ui_prefs(self, patch: UiPrefsPatch) -> dict[str, Any]:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._update_settings_tx(
                conn, "ui_prefs", UiPrefsPatch().model_dump(), patch.model_dump(exclude_unset=True)
            )

    # ------------------------------------------------------------------
    # Browser Profiles & TikTok Creators
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_profile(row: sqlite3.Row, creators: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["local_upload_enabled"] = bool(d["local_upload_enabled"])
        d["local_delete_after_upload"] = bool(d["local_delete_after_upload"])
        d["dedup_enabled"] = None if d["dedup_enabled"] is None else bool(d["dedup_enabled"])
        d["dedup_options"] = json.loads(d["dedup_options_json"]) if d.get("dedup_options_json") else None
        d["publish_options"] = json.loads(d["publish_options_json"]) if d.get("publish_options_json") else None
        d.pop("dedup_options_json", None)
        d.pop("publish_options_json", None)
        if creators is not None:
            d["creators"] = creators
            d["creator_count"] = len(creators)
        return d

    @staticmethod
    def _row_to_creator(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d

    def list_profiles(self) -> list[dict[str, Any]]:
        with self.session() as conn:
            return self._list_profiles_tx(conn)

    def _list_profiles_tx(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        profiles = conn.execute("SELECT * FROM browser_profiles ORDER BY id ASC").fetchall()
        creators = conn.execute("SELECT * FROM tiktok_creators ORDER BY id ASC").fetchall()
        creators_by_pid: dict[int, list[dict[str, Any]]] = {}
        for c in creators:
            cd = self._row_to_creator(c)
            creators_by_pid.setdefault(cd["profile_id"], []).append(cd)
        return [self._row_to_profile(p, creators_by_pid.get(p["id"], [])) for p in profiles]

    def get_profile(self, profile_id: int) -> dict[str, Any] | None:
        with self.session() as conn:
            row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (profile_id,)).fetchone()
            return self._profile_with_creators_tx(conn, row) if row else None

    def get_profile_by_browser_id(self, browser_id: str) -> dict[str, Any] | None:
        with self.session() as conn:
            row = conn.execute("SELECT * FROM browser_profiles WHERE browser_id = ?", (browser_id,)).fetchone()
            return self._profile_with_creators_tx(conn, row) if row else None

    def _profile_with_creators_tx(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        creators = [
            self._row_to_creator(c)
            for c in conn.execute(
                "SELECT * FROM tiktok_creators WHERE profile_id = ? ORDER BY id ASC", (row["id"],)
            )
        ]
        return self._row_to_profile(row, creators)

    @staticmethod
    def _cancel_pending_profile_tasks_tx(
        conn: sqlite3.Connection, browser_id: str, reason: str, now: str
    ) -> int:
        """Cancel unsubmitted pending tasks and clear their eligible queued video selections.

        A selection must match the task's video ID, target, and source video ID. A running task,
        an uncertain submission, or a published guard for that source and target protects it.
        """
        conn.execute(
            """
            UPDATE videos AS v SET selection_status = 'unselected', updated_at = ?
            WHERE v.target_browser_id = ? AND v.selection_status = 'queued'
              AND EXISTS (
                  SELECT 1 FROM publish_tasks t
                  WHERE t.video_id = v.id AND t.target_browser_id = v.target_browser_id
                    AND t.tiktok_video_id = v.tiktok_video_id
                    AND t.status = 'pending' AND t.submission_uncertain = 0
              )
              AND NOT EXISTS (
                  SELECT 1 FROM publish_tasks t
                  WHERE t.target_browser_id = v.target_browser_id AND t.tiktok_video_id = v.tiktok_video_id
                    AND (t.status IN ('downloading', 'deduping', 'uploading') OR t.submission_uncertain = 1)
              )
              AND NOT EXISTS (
                  SELECT 1 FROM published_guard g
                  WHERE g.target_browser_id = v.target_browser_id AND g.tiktok_video_id = v.tiktok_video_id
              )
            """,
            (now, browser_id),
        )
        cursor = conn.execute(
            """
            UPDATE publish_tasks SET status = 'cancelled', stage_message = ?, completed_at = ?, updated_at = ?
            WHERE target_browser_id = ? AND status = 'pending' AND submission_uncertain = 0
            """,
            (reason, now, now, browser_id),
        )
        return cursor.rowcount

    @staticmethod
    def _require_enabled_profile_tx(conn: sqlite3.Connection, browser_id: str) -> None:
        row = conn.execute("SELECT enabled FROM browser_profiles WHERE browser_id = ?", (browser_id,)).fetchone()
        if not browser_id or row is None:
            raise ProfileNotFoundError(browser_id)
        if row["enabled"] != 1:
            raise ProfileDisabledError(browser_id)

    def upsert_profile(
        self, data: dict[str, Any], *, create_only: bool = False, include_cancelled_pending: bool = False
    ) -> dict[str, Any]:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            pid, cancelled_pending = self._upsert_profile_tx(conn, data, create_only=create_only)
            row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
            profile = self._profile_with_creators_tx(conn, row)
            if include_cancelled_pending:
                profile["cancelled_pending"] = cancelled_pending
            return profile

    def _upsert_profile_tx(
        self, conn: sqlite3.Connection, data: dict[str, Any], *, create_only: bool = False
    ) -> tuple[int, int]:
        now = utc_now_iso()
        browser_id = str(data["browser_id"]).strip()
        enabled = 1 if data.get("enabled", True) else 0
        dedup_val = None if data.get("dedup_enabled") is None else (1 if data["dedup_enabled"] else 0)
        dedup_json = json.dumps(data["dedup_options"], ensure_ascii=False) if data.get("dedup_options") is not None else None
        pub_json = json.dumps(data["publish_options"], ensure_ascii=False) if data.get("publish_options") is not None else None

        existing = conn.execute(
            "SELECT id FROM browser_profiles WHERE browser_id = ?", (browser_id,)
        ).fetchone()
        if existing and create_only:
            raise ProfileAlreadyExists(f"窗口 ID「{browser_id}」已存在，请勿重复新建")
        if existing:
            pid = existing["id"]
            conn.execute(
                """
                UPDATE browser_profiles SET
                    name = ?, group_name = ?, remark = ?, proxy_info = ?, enabled = ?,
                    daily_backlog_quota = ?, daily_total_limit = ?,
                    publish_window_start = ?, publish_window_end = ?,
                    min_interval_minutes = ?, interval_jitter_minutes = ?,
                    backlog_sort_order = ?, dedup_enabled = ?,
                    dedup_options_json = ?, publish_options_json = ?,
                    local_upload_enabled = ?, local_upload_dir = ?,
                    local_delete_after_upload = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    data.get("name", ""),
                    data.get("group_name", ""),
                    data.get("remark", ""),
                    data.get("proxy_info", ""),
                    enabled,
                    int(data.get("daily_backlog_quota", 3)),
                    int(data.get("daily_total_limit") or 0),
                    data.get("publish_window_start", "08:00"),
                    data.get("publish_window_end", "23:00"),
                    int(data.get("min_interval_minutes", 90)),
                    int(data.get("interval_jitter_minutes", 15)),
                    data.get("backlog_sort_order", "newest_first"),
                    dedup_val,
                    dedup_json,
                    pub_json,
                    1 if data.get("local_upload_enabled", False) else 0,
                    data.get("local_upload_dir", ""),
                    1 if data.get("local_delete_after_upload", False) else 0,
                    now,
                    pid,
                ),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO browser_profiles (
                    browser_id, name, group_name, remark, proxy_info, enabled,
                    daily_backlog_quota, daily_total_limit,
                    publish_window_start, publish_window_end,
                    min_interval_minutes, interval_jitter_minutes,
                    backlog_sort_order, dedup_enabled,
                    dedup_options_json, publish_options_json,
                    local_upload_enabled, local_upload_dir,
                    local_delete_after_upload, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    browser_id,
                    data.get("name", ""),
                    data.get("group_name", ""),
                    data.get("remark", ""),
                    data.get("proxy_info", ""),
                    enabled,
                    int(data.get("daily_backlog_quota", 3)),
                    int(data.get("daily_total_limit") or 0),
                    data.get("publish_window_start", "08:00"),
                    data.get("publish_window_end", "23:00"),
                    int(data.get("min_interval_minutes", 90)),
                    int(data.get("interval_jitter_minutes", 15)),
                    data.get("backlog_sort_order", "newest_first"),
                    dedup_val,
                    dedup_json,
                    pub_json,
                    1 if data.get("local_upload_enabled", False) else 0,
                    data.get("local_upload_dir", ""),
                    1 if data.get("local_delete_after_upload", False) else 0,
                    now,
                    now,
                ),
            )
            pid = int(cur.lastrowid)

        cancelled_pending = 0
        if not enabled:
            cancelled_pending = self._cancel_pending_profile_tasks_tx(conn, browser_id, PROFILE_DISABLED, now)
        if data.get("creators") is not None:
            cancelled_pending += self._sync_profile_creators_tx(conn, pid, data["creators"])
        return pid, cancelled_pending

    def patch_profile(
        self, profile_id: int, patch: dict[str, Any], *, include_cancelled_pending: bool = False
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        fields: list[str] = []
        values: list[Any] = []

        scalar_map = {
            "name": lambda v: str(v),
            "group_name": lambda v: str(v),
            "remark": lambda v: str(v),
            "proxy_info": lambda v: str(v),
            "enabled": lambda v: 1 if v else 0,
            "daily_backlog_quota": lambda v: int(v),
            "daily_total_limit": lambda v: int(v or 0),
            "publish_window_start": lambda v: str(v),
            "publish_window_end": lambda v: str(v),
            "min_interval_minutes": lambda v: int(v),
            "interval_jitter_minutes": lambda v: int(v),
            "backlog_sort_order": lambda v: str(v),
            "local_upload_enabled": lambda v: 1 if v else 0,
            "local_upload_dir": lambda v: str(v),
            "local_delete_after_upload": lambda v: 1 if v else 0,
        }
        for key, conv in scalar_map.items():
            if key in patch and patch[key] is not None:
                fields.append(f"{key} = ?")
                values.append(conv(patch[key]))

        if patch.get("clear_dedup_override"):
            fields.append("dedup_enabled = ?")
            values.append(None)
        elif "dedup_enabled" in patch and patch["dedup_enabled"] is not None:
            fields.append("dedup_enabled = ?")
            values.append(1 if patch["dedup_enabled"] else 0)

        if "dedup_options" in patch:
            fields.append("dedup_options_json = ?")
            values.append(
                json.dumps(patch["dedup_options"], ensure_ascii=False)
                if patch["dedup_options"] is not None
                else None
            )

        if "publish_options" in patch:
            fields.append("publish_options_json = ?")
            values.append(
                json.dumps(patch["publish_options"], ensure_ascii=False)
                if patch["publish_options"] is not None
                else None
            )

        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (profile_id,)).fetchone()
            if not row:
                return None
            if fields:
                fields.append("updated_at = ?")
                values.append(now)
                values.append(profile_id)
                conn.execute(f"UPDATE browser_profiles SET {', '.join(fields)} WHERE id = ?", values)

            cancelled_pending = 0
            if patch.get("enabled") is not None and not patch["enabled"]:
                cancelled_pending = self._cancel_pending_profile_tasks_tx(
                    conn, row["browser_id"], PROFILE_DISABLED, now
                )
            if patch.get("creators") is not None:
                cancelled_pending += self._sync_profile_creators_tx(conn, profile_id, patch["creators"])
            if fields:
                row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (profile_id,)).fetchone()
            profile = self._profile_with_creators_tx(conn, row)
            if include_cancelled_pending:
                profile["cancelled_pending"] = cancelled_pending
            return profile

    def delete_profile(self, profile_id: int) -> bool:
        return self.delete_profile_with_summary(profile_id) is not None

    def delete_profile_with_summary(self, profile_id: int) -> dict[str, Any] | None:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT browser_id, name FROM browser_profiles WHERE id = ?", (profile_id,)).fetchone()
            if not row:
                return None
            cancelled_pending = self._cancel_pending_profile_tasks_tx(
                conn, row["browser_id"], PROFILE_DELETED, utc_now_iso()
            )
            conn.execute("DELETE FROM browser_profiles WHERE id = ?", (profile_id,))
            return {**dict(row), "cancelled_pending": cancelled_pending}

    def update_profile_account_status(
        self,
        profile_id: int,
        status: str,
        detail: str = "",
        channel_name: str = "",
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.session() as conn:
            conn.execute(
                """
                UPDATE browser_profiles
                SET account_status = ?, account_status_detail = ?, account_channel_name = ?,
                    account_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, detail, channel_name, now, now, profile_id),
            )
        return self.get_profile(profile_id)

    def sync_bitbrowser_profiles(self, remote_profiles: list[dict[str, Any]]) -> dict[str, int]:
        now = utc_now_iso()
        added = 0
        updated = 0
        with self.session() as conn:
            for rp in remote_profiles:
                bid = str(rp["browser_id"]).strip()
                if not bid:
                    continue
                existing = conn.execute(
                    "SELECT id FROM browser_profiles WHERE browser_id = ?", (bid,)
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE browser_profiles
                        SET name = ?, group_name = ?, remark = ?, proxy_info = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            rp.get("name", ""),
                            rp.get("group_name", ""),
                            rp.get("remark", ""),
                            rp.get("proxy_info", ""),
                            now,
                            existing["id"],
                        ),
                    )
                    updated += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO browser_profiles (
                            browser_id, name, group_name, remark, proxy_info, enabled,
                            daily_total_limit, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)
                        """,
                        (
                            bid,
                            rp.get("name", ""),
                            rp.get("group_name", ""),
                            rp.get("remark", ""),
                            rp.get("proxy_info", ""),
                            now,
                            now,
                        ),
                    )
                    added += 1
        return {"added": added, "updated": updated, "total": added + updated}

    def _sync_profile_creators_tx(
        self, conn: sqlite3.Connection, profile_id: int, creators: list[dict[str, Any]]
    ) -> int:
        now = utc_now_iso()
        keep_sec_uids: set[str] = set()
        for item in creators:
            sec_uid = str(item.get("sec_uid", "")).strip()
            if not sec_uid:
                continue
            keep_sec_uids.add(sec_uid)
            existing = conn.execute(
                "SELECT id FROM tiktok_creators WHERE profile_id = ? AND sec_uid = ?",
                (profile_id, sec_uid),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE tiktok_creators
                    SET username = COALESCE(NULLIF(?, ''), username),
                        display_name = COALESCE(NULLIF(?, ''), display_name),
                        avatar_url = COALESCE(NULLIF(?, ''), avatar_url),
                        video_count = CASE WHEN ? > 0 THEN ? ELSE video_count END,
                        enabled = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        item.get("username", ""),
                        item.get("display_name", ""),
                        item.get("avatar_url", ""),
                        int(item.get("video_count", 0)),
                        int(item.get("video_count", 0)),
                        1 if item.get("enabled", True) else 0,
                        now,
                        existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO tiktok_creators (
                        profile_id, sec_uid, username, display_name, avatar_url, video_count,
                        enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        profile_id,
                        sec_uid,
                        item.get("username", ""),
                        item.get("display_name", ""),
                        item.get("avatar_url", ""),
                        int(item.get("video_count", 0)),
                        1 if item.get("enabled", True) else 0,
                        now,
                        now,
                    ),
                )
        existing_rows = conn.execute(
            "SELECT id, sec_uid FROM tiktok_creators WHERE profile_id = ?", (profile_id,)
        ).fetchall()
        cancelled_pending = 0
        for row in existing_rows:
            if row["sec_uid"] not in keep_sec_uids:
                cancelled = conn.execute(
                    """
                    UPDATE publish_tasks SET status = 'cancelled', stage_message = '跟踪博主已解绑',
                        completed_at = ?, updated_at = ?
                    WHERE tracked_creator_id = ? AND status = 'pending' AND submission_uncertain = 0
                    """,
                    (now, now, row["id"]),
                )
                cancelled_pending += cancelled.rowcount
                conn.execute("DELETE FROM tiktok_creators WHERE id = ?", (row["id"],))
        return cancelled_pending

    def bind_creators_to_profile(
        self, profile_id: int, creators: list[dict[str, Any]]
    ) -> dict[str, Any]:
        now = utc_now_iso()
        added = 0
        updated = 0
        with self.session() as conn:
            for item in creators:
                sec_uid = str(item.get("sec_uid", "")).strip()
                if not sec_uid:
                    continue
                existing = conn.execute(
                    "SELECT id FROM tiktok_creators WHERE profile_id = ? AND sec_uid = ?",
                    (profile_id, sec_uid),
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE tiktok_creators
                        SET username = COALESCE(NULLIF(?, ''), username),
                            display_name = COALESCE(NULLIF(?, ''), display_name),
                            avatar_url = COALESCE(NULLIF(?, ''), avatar_url),
                            video_count = CASE WHEN ? > 0 THEN ? ELSE video_count END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            item.get("username", ""),
                            item.get("display_name", ""),
                            item.get("avatar_url", ""),
                            int(item.get("video_count", 0)),
                            int(item.get("video_count", 0)),
                            now,
                            existing["id"],
                        ),
                    )
                    updated += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO tiktok_creators (
                            profile_id, sec_uid, username, display_name, avatar_url, video_count,
                            enabled, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                        """,
                        (
                            profile_id,
                            sec_uid,
                            item.get("username", ""),
                            item.get("display_name", ""),
                            item.get("avatar_url", ""),
                            int(item.get("video_count", 0)),
                            now,
                            now,
                        ),
                    )
                    added += 1
        return {"added": added, "updated": updated}

    def list_creators(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        query = """
            SELECT c.*, p.browser_id, p.name AS profile_name, p.enabled AS profile_enabled
            FROM tiktok_creators c
            JOIN browser_profiles p ON p.id = c.profile_id
        """
        if enabled_only:
            query += " WHERE c.enabled = 1 AND p.enabled = 1"
        query += " ORDER BY c.id ASC"
        with self.session() as conn:
            rows = conn.execute(query).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d["enabled"])
                d["profile_enabled"] = bool(d["profile_enabled"])
                out.append(d)
            return out

    def get_creator(self, creator_id: int) -> dict[str, Any] | None:
        with self.session() as conn:
            row = conn.execute(
                """
                SELECT c.*, p.browser_id, p.name AS profile_name
                FROM tiktok_creators c
                JOIN browser_profiles p ON p.id = c.profile_id
                WHERE c.id = ?
                """,
                (creator_id,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["enabled"] = bool(d["enabled"])
            return d

    @staticmethod
    def _enabled_creator_tx(conn: sqlite3.Connection, creator_id: int, browser_id: str) -> sqlite3.Row | None:
        return conn.execute(
            '''
            SELECT c.* FROM tiktok_creators c JOIN browser_profiles p ON p.id = c.profile_id
            WHERE c.id = ? AND c.enabled = 1 AND p.enabled = 1 AND p.browser_id = ?
            ''',
            (creator_id, browser_id),
        ).fetchone()

    def update_creator_baseline(
        self, creator_id: int, baseline_video_id: str, baseline_create_time: int
    ) -> None:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._write_creator_watermark_tx(
                conn, creator_id, baseline_create_time, baseline_video_id,
                {baseline_video_id} if baseline_video_id else set(), replace=True,
            )

    @staticmethod
    def _write_creator_watermark_tx(
        conn: sqlite3.Connection, creator_id: int, timestamp: int, representative: str,
        video_ids: set[str], *, replace: bool,
    ) -> None:
        now = utc_now_iso()
        updated = conn.execute(
            '''
            UPDATE tiktok_creators SET baseline_video_id = ?, baseline_create_time = ?,
                last_polled_at = ?, updated_at = ? WHERE id = ?
            ''',
            (representative, timestamp, now, now, creator_id),
        )
        if not updated.rowcount:
            return
        if replace:
            conn.execute("DELETE FROM creator_watermark_videos WHERE creator_id = ?", (creator_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO creator_watermark_videos (creator_id, video_id) VALUES (?, ?)",
            ((creator_id, vid) for vid in video_ids),
        )

    def commit_creator_poll(
        self,
        *,
        creator_id: int,
        browser_id: str,
        videos: list[dict[str, Any]],
        max_retries: int = 3,
        observed_videos: list[dict[str, Any]] | None = None,
        initialize_history: bool = True,
        expected_watermark: tuple[str, int, bool] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        '''Commit only a completed poll. Preserve every observed ID at the watermark second.'''
        def _video_id(v: dict[str, Any]) -> str:
            return str(v.get("video_id") or v.get("tiktok_video_id") or "").strip()

        observed = {
            _video_id(v): int(v.get("create_time") or 0)
            for v in (videos if observed_videos is None else observed_videos)
            if _video_id(v)
        }
        now = utc_now_iso()
        day = local_today_prefix()
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            creator = self._enabled_creator_tx(conn, creator_id, browser_id)
            if creator is None:
                return False, []
            previous_ts = int(creator["baseline_create_time"] or 0)
            previous_vid = str(creator["baseline_video_id"] or "")
            initialized = not (creator["last_polled_at"] or previous_vid or previous_ts)
            if expected_watermark is not None and (previous_vid, previous_ts, not initialized) != expected_watermark:
                return False, []
            seen_ids = {
                row["video_id"] for row in conn.execute(
                    "SELECT video_id FROM creator_watermark_videos WHERE creator_id = ?", (creator_id,)
                )
            }
            if previous_vid and not seen_ids:
                # Existing v1 databases stored only one ID. Known rows at that exact second
                # are conservatively treated as observed during the first migration poll.
                seen_ids.update(row["tiktok_video_id"] for row in conn.execute(
                    "SELECT tiktok_video_id FROM videos WHERE creator_id = ? AND create_time = ?",
                    (creator_id, previous_ts),
                ))
            if previous_vid:
                seen_ids.add(previous_vid)

            eligible = sorted(
                (
                    v for v in videos if _video_id(v) in observed
                    and (observed[_video_id(v)] > previous_ts
                         or (observed[_video_id(v)] == previous_ts and _video_id(v) not in seen_ids))
                ),
                key=lambda v: (observed[_video_id(v)], _video_id(v)),
            )
            created: list[dict[str, Any]] = []
            if initialized and initialize_history:
                self._upsert_videos_tx(conn, videos, browser_id, creator_id, "backlog", "unselected")
            else:
                self._upsert_videos_tx(conn, eligible, browser_id, creator_id, "realtime", "queued")
                for video in eligible:
                    vid = _video_id(video)
                    cur = conn.execute(
                        '''
                        INSERT INTO publish_tasks (
                            video_id, tiktok_video_id, target_browser_id, source_mode, priority,
                            stage_message, max_retries, title, video_url, local_date, scheduled_at,
                            created_at, updated_at, queue_managed, tracked_creator_id
                        )
                        SELECT v.id, v.tiktok_video_id, v.target_browser_id, 'realtime', 100,
                            '排队中', ?, v.title, v.video_url, ?, ?, ?, ?, 1, ?
                        FROM videos v
                        WHERE v.target_browser_id = ? AND v.tiktok_video_id = ?
                          AND v.selection_status = 'queued' AND v.creator_id = ?
                          AND NOT EXISTS (
                              SELECT 1 FROM published_guard g WHERE g.target_browser_id = v.target_browser_id
                                AND g.tiktok_video_id = v.tiktok_video_id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM publish_tasks t WHERE t.target_browser_id = v.target_browser_id
                                AND t.tiktok_video_id = v.tiktok_video_id
                                AND (t.status IN ('pending', 'downloading', 'deduping', 'uploading')
                                     OR t.submission_uncertain = 1)
                          )
                        ''',
                        (max_retries, day, now, now, now, creator_id, browser_id, vid, creator_id),
                    )
                    if cur.rowcount and (task := self._get_task(conn, int(cur.lastrowid))):
                        created.append(task)

            next_ts = max(previous_ts, max(observed.values(), default=0))
            next_ids = {vid for vid, ts in observed.items() if ts == next_ts}
            if next_ts == previous_ts:
                next_ids.update(seen_ids)
            representative = previous_vid if previous_vid in next_ids else max(next_ids, default="")
            self._write_creator_watermark_tx(
                conn, creator_id, next_ts, representative, next_ids, replace=next_ts > previous_ts,
            )
            return initialized, created

    def commit_realtime_poll_results(
        self,
        *,
        creator_id: int,
        browser_id: str,
        baseline_video_id: str,
        baseline_create_time: int,
        fresh_videos: list[dict[str, Any]],
        max_retries: int = 3,
    ) -> list[dict[str, Any]]:
        observed = list(fresh_videos)
        if baseline_video_id and not any(
            str(video.get("video_id") or video.get("tiktok_video_id") or "") == baseline_video_id
            for video in observed
        ):
            observed.append({"video_id": baseline_video_id, "create_time": baseline_create_time})
        return self.commit_creator_poll(
            creator_id=creator_id, browser_id=browser_id, videos=fresh_videos,
            max_retries=max_retries, observed_videos=observed, initialize_history=False,
        )[1]

    # ------------------------------------------------------------------
    # Config JSON Export / Import
    # ------------------------------------------------------------------
    def export_config(self) -> dict[str, Any]:
        with self.session() as conn:
            conn.execute("BEGIN")
            settings = self._get_settings_tx(conn, "global", DEFAULT_SETTINGS)
            profiles = self._list_profiles_tx(conn)
        for field in EXECUTABLE_FIELDS | {"tiktok_cookie"}:
            settings.pop(field, None)
        if isinstance(settings.get("llm"), dict):
            settings["llm"].pop("api_key", None)
        if not proxy_is_portable(settings.get("proxy_url")):
            settings.pop("proxy_url", None)
        for profile in profiles:
            if not proxy_is_portable(profile.get("proxy_info")):
                profile.pop("proxy_info", None)
        return {
            "version": 1,
            "exported_at": utc_now_iso(),
            "settings": settings,
            "profiles": profiles,
        }

    def import_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        version = payload.get("version", 1)
        if type(version) is not int or version != 1:
            raise ValueError("不支持的备份版本")
        raw_settings = payload.get("settings")
        raw_profiles = payload.get("profiles")
        if (raw_settings is not None and not isinstance(raw_settings, dict)) or not isinstance(raw_profiles, list):
            raise ValueError("备份必须包含 profiles 数组，可选 settings 对象")

        settings = copy.deepcopy(raw_settings or {})
        ignored: set[str] = set()
        for field in EXECUTABLE_FIELDS & settings.keys():
            settings.pop(field)
            ignored.add(field)
        if is_redacted(settings.get("tiktok_cookie")):
            settings.pop("tiktok_cookie")
            ignored.add("tiktok_cookie")
        if proxy_is_redacted(settings.get("proxy_url")):
            settings.pop("proxy_url")
            ignored.add("proxy_url")
        if isinstance(settings.get("llm"), dict) and is_redacted(settings["llm"].get("api_key")):
            settings["llm"].pop("api_key")
            ignored.add("llm.api_key")
        validate_settings_patch(settings)

        profiles: list[dict[str, Any]] = []
        browser_ids: set[str] = set()
        profile_metadata = {
            "id", "created_at", "updated_at", "creator_count", "last_published_at",
            "account_status", "account_status_detail", "account_channel_name", "account_checked_at",
        }
        creator_metadata = {
            "id", "profile_id", "created_at", "updated_at", "baseline_video_id", "baseline_create_time",
            "last_polled_at",
        }
        for index, raw_profile in enumerate(raw_profiles):
            if not isinstance(raw_profile, dict):
                raise ValueError(f"profiles[{index}] 必须为对象")
            profile = raw_profile.copy()
            for field in EXECUTABLE_FIELDS & profile.keys():
                profile.pop(field)
                ignored.add(f"profiles[{index}].{field}")
            unknown_fields = profile.keys() - ProfileCreateUpdate.model_fields.keys() - profile_metadata
            if unknown_fields:
                raise ValueError(f"profiles[{index}] 包含不支持的字段 {', '.join(sorted(unknown_fields))}")
            if proxy_is_redacted(profile.get("proxy_info")):
                profile.pop("proxy_info")
                ignored.add(f"profiles[{index}].proxy_info")
            creators = profile.get("creators")
            for creator in creators if isinstance(creators, list) else ():
                if isinstance(creator, dict) and creator.keys() - CreatorBindingInput.model_fields.keys() - creator_metadata:
                    raise ValueError(f"profiles[{index}].creators 包含不支持的字段")
            try:
                data = ProfileCreateUpdate.model_validate(profile, strict=True).model_dump(exclude_unset=True)
            except ValidationError as exc:
                field = ".".join(str(part) for part in exc.errors(include_input=False)[0]["loc"])
                raise ValueError(f"profiles[{index}].{field} 的类型或值无效") from exc
            data["browser_id"] = data["browser_id"].strip()
            if not data["browser_id"] or data["browser_id"] in browser_ids:
                raise ValueError(f"profiles[{index}].browser_id 为空或重复")
            browser_ids.add(data["browser_id"])
            for creator in data.get("creators") or ():
                if not creator["sec_uid"].strip() or creator.get("video_count", 0) < 0:
                    raise ValueError(f"profiles[{index}].creators 包含无效的 sec_uid 或作品数量")
            validate_profile_options(data)
            profiles.append(data)

        cancelled_pending = 0
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if settings:
                self._update_settings_tx(conn, "global", DEFAULT_SETTINGS, settings)
            for profile in profiles:
                if "proxy_info" not in profile:
                    existing = conn.execute(
                        "SELECT proxy_info FROM browser_profiles WHERE browser_id = ?", (profile["browser_id"],)
                    ).fetchone()
                    if existing:
                        profile["proxy_info"] = existing["proxy_info"]
                _, cancelled = self._upsert_profile_tx(conn, profile)
                cancelled_pending += cancelled
        return {
            "imported_profiles": len(profiles),
            "ignored_security_fields": sorted(ignored),
            "cancelled_pending": cancelled_pending,
        }

    # ------------------------------------------------------------------
    # Videos (Backlog & Realtime discovery)
    # ------------------------------------------------------------------
    def upsert_videos(
        self,
        videos: list[dict[str, Any]],
        default_target_browser_id: str,
        creator_id: int | None = None,
        source_mode: str = "backlog",
        default_selection_status: str = "unselected",
    ) -> dict[str, int]:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if creator_id is not None and not conn.execute(
                """SELECT 1 FROM tiktok_creators c JOIN browser_profiles p ON p.id = c.profile_id
                   WHERE c.id = ? AND p.browser_id = ?""",
                (creator_id, default_target_browser_id),
            ).fetchone():
                raise ValueError("采集期间博主绑定已变更，请刷新后重新拉取")
            return self._upsert_videos_tx(
                conn, videos, default_target_browser_id, creator_id, source_mode, default_selection_status
            )

    @staticmethod
    def _upsert_videos_tx(
        conn: sqlite3.Connection,
        videos: list[dict[str, Any]],
        default_target_browser_id: str,
        creator_id: int | None,
        source_mode: str,
        default_selection_status: str,
    ) -> dict[str, int]:
        now = utc_now_iso()
        inserted = 0
        updated = 0
        for v in videos:
            vid = str(v.get("video_id") or v.get("tiktok_video_id") or "").strip()
            if not vid:
                continue
            target_bid = str(default_target_browser_id if creator_id is not None else (
                v.get("target_browser_id") or default_target_browser_id
            )).strip()
            # Check if already published to this target account
            is_pub = conn.execute(
                "SELECT 1 FROM published_guard WHERE target_browser_id = ? AND tiktok_video_id = ?",
                (target_bid, vid),
            ).fetchone()
            sel_status = "published" if is_pub else default_selection_status

            existing = conn.execute(
                "SELECT id, selection_status FROM videos WHERE target_browser_id = ? AND tiktok_video_id = ?",
                (target_bid, vid),
            ).fetchone()
            if existing:
                # Preserve user selection / published state
                final_status = "published" if is_pub else existing["selection_status"]
                conn.execute(
                    """
                    UPDATE videos SET
                        creator_id = COALESCE(?, creator_id),
                        requires_creator_binding = CASE WHEN ? IS NOT NULL THEN 1 ELSE requires_creator_binding END,
                        title = COALESCE(NULLIF(?, ''), title),
                        description = COALESCE(NULLIF(?, ''), description),
                        duration = CASE WHEN ? > 0 THEN ? ELSE duration END,
                        width = CASE WHEN ? > 0 THEN ? ELSE width END,
                        height = CASE WHEN ? > 0 THEN ? ELSE height END,
                        create_time = CASE WHEN ? > 0 THEN ? ELSE create_time END,
                        play_count = MAX(play_count, ?),
                        digg_count = MAX(digg_count, ?),
                        cover_url = COALESCE(NULLIF(?, ''), cover_url),
                        video_url = COALESCE(NULLIF(?, ''), video_url),
                        selection_status = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        creator_id,
                        creator_id,
                        v.get("title", ""),
                        v.get("description", ""),
                        float(v.get("duration") or 0),
                        float(v.get("duration") or 0),
                        int(v.get("width") or 0),
                        int(v.get("width") or 0),
                        int(v.get("height") or 0),
                        int(v.get("height") or 0),
                        int(v.get("create_time") or 0),
                        int(v.get("create_time") or 0),
                        int(v.get("play_count") or 0),
                        int(v.get("digg_count") or 0),
                        v.get("cover_url", ""),
                        v.get("video_url", ""),
                        final_status,
                        now,
                        existing["id"],
                    ),
                )
                updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO videos (
                        creator_id, tiktok_video_id, sec_uid, author_username,
                        title, description, duration, width, height, create_time,
                        play_count, digg_count, cover_url, video_url,
                        source_mode, selection_status, target_browser_id,
                        created_at, updated_at, requires_creator_binding
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        creator_id,
                        vid,
                        v.get("sec_uid", ""),
                        v.get("author_username", ""),
                        v.get("title", ""),
                        v.get("description", ""),
                        float(v.get("duration") or 0),
                        int(v.get("width") or 0),
                        int(v.get("height") or 0),
                        int(v.get("create_time") or 0),
                        int(v.get("play_count") or 0),
                        int(v.get("digg_count") or 0),
                        v.get("cover_url", ""),
                        v.get("video_url", ""),
                        source_mode,
                        sel_status,
                        target_bid,
                        now,
                        now,
                        int(creator_id is not None),
                    ),
                )
                inserted += 1
        return {"inserted": inserted, "updated": updated}

    def list_videos(
        self,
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
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        where: list[str] = []
        params: list[Any] = []
        if creator_id is not None:
            where.append("v.creator_id = ?")
            params.append(creator_id)
        if target_browser_id:
            where.append("v.target_browser_id = ?")
            params.append(target_browser_id)
        if selection_status and selection_status != "all":
            where.append("v.selection_status = ?")
            params.append(selection_status)
        if keyword:
            where.append("(v.title LIKE ? OR v.author_username LIKE ? OR v.tiktok_video_id LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like, like, like])
        if min_duration is not None:
            where.append("v.duration >= ?")
            params.append(min_duration)
        if max_duration is not None:
            where.append("v.duration <= ?")
            params.append(max_duration)
        if min_plays is not None:
            where.append("v.play_count >= ?")
            params.append(min_plays)
        if start_time is not None:
            where.append("v.create_time >= ?")
            params.append(start_time)
        if end_time is not None:
            where.append("v.create_time <= ?")
            params.append(end_time)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        order_map = {
            "newest_first": "v.create_time DESC, v.id DESC",
            "oldest_first": "v.create_time ASC, v.id ASC",
            "most_played": "v.play_count DESC, v.create_time DESC",
            "most_liked": "v.digg_count DESC, v.create_time DESC",
            "shortest_first": "v.duration ASC, v.create_time DESC",
        }
        order_sql = order_map.get(sort_by, order_map["newest_first"])

        with self.session() as conn:
            total = conn.execute(f"SELECT COUNT(*) AS cnt FROM videos v {where_sql}", params).fetchone()["cnt"]
            rows = conn.execute(
                f"""
                SELECT v.*, p.name AS target_profile_name
                FROM videos v
                LEFT JOIN browser_profiles p ON p.browser_id = v.target_browser_id
                {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return {"total": total, "items": [dict(r) for r in rows]}

    def batch_update_videos(
        self,
        video_ids: list[int],
        selection_status: str | None = None,
        target_browser_id: str | None = None,
    ) -> dict[str, int]:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if target_browser_id is not None:
                target_browser_id = target_browser_id.strip()
                self._require_enabled_profile_tx(conn, target_browser_id)
            rows = [
                row for video_id in dict.fromkeys(video_ids)
                if (row := conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()) is not None
            ]
            return self._batch_update_videos_tx(conn, rows, selection_status, target_browser_id)

    def _batch_update_videos_tx(
        self,
        conn: sqlite3.Connection,
        rows: list[sqlite3.Row],
        selection_status: str | None = None,
        target_browser_id: str | None = None,
    ) -> dict[str, int]:
        if selection_status == "queued" and target_browser_id is None:
            for browser_id in dict.fromkeys(row["target_browser_id"] for row in rows if row["target_browser_id"]):
                self._require_enabled_profile_tx(conn, browser_id)
        now = utc_now_iso()
        result = dict(updated=0, skipped_duplicates=0, skipped_active=0,
                      skipped_submitted=0, skipped_published=0, cancelled_pending=0)
        for row in rows:
            vid_pk = row["id"]
            new_target = target_browser_id if target_browser_id is not None else row["target_browser_id"]
            new_status = selection_status if selection_status else row["selection_status"]

            reassigned = new_target != row["target_browser_id"]
            task_key = (vid_pk, row["target_browser_id"], row["tiktok_video_id"])
            change_selection = bool(selection_status and selection_status != row["selection_status"])
            if reassigned or change_selection or selection_status == "skipped":
                tasks = conn.execute(
                    """
                    SELECT status, submission_uncertain FROM publish_tasks
                    WHERE (video_id = ? OR (target_browser_id = ? AND tiktok_video_id = ?))
                      AND (status IN ('pending', 'downloading', 'deduping', 'uploading')
                           OR submission_uncertain = 1)
                    """,
                    task_key,
                ).fetchall()
                if any(t["submission_uncertain"] for t in tasks):
                    result["skipped_active"] += 1
                    result["skipped_submitted"] += 1
                    continue
                if any(t["status"] in RUNNING_TASK_STATUSES for t in tasks) or (reassigned and tasks):
                    result["skipped_active"] += 1
                    continue

            if row["selection_status"] == "published":
                if not reassigned:
                    result["skipped_published"] += 1
                    continue
                if selection_status is None:
                    new_status = "unselected"

            # Check if target already published this tiktok_video_id
            already_pub = conn.execute(
                "SELECT 1 FROM published_guard WHERE target_browser_id = ? AND tiktok_video_id = ?",
                (new_target, row["tiktok_video_id"]),
            ).fetchone()
            if already_pub:
                if not reassigned and new_status == "skipped":
                    result["skipped_published"] += 1
                    continue
                new_status = "published"

            if reassigned and conn.execute(
                "SELECT 1 FROM videos WHERE target_browser_id = ? AND tiktok_video_id = ?",
                (new_target, row["tiktok_video_id"]),
            ).fetchone():
                result["skipped_duplicates"] += 1
                continue
            if new_status == "skipped":
                cancelled = conn.execute(
                    """
                    UPDATE publish_tasks SET status = 'cancelled', stage_message = ?, completed_at = ?, updated_at = ?
                    WHERE (video_id = ? OR (target_browser_id = ? AND tiktok_video_id = ?))
                      AND status = 'pending' AND submission_uncertain = 0
                    """,
                    (VIDEO_SKIPPED, now, now, *task_key),
                )
                result["cancelled_pending"] += cancelled.rowcount
            conn.execute(
                """
                UPDATE videos SET target_browser_id = ?, selection_status = ?, updated_at = ?,
                    creator_id = ?, requires_creator_binding = ? WHERE id = ?
                """,
                (new_target, new_status, now, None if reassigned else row["creator_id"],
                 0 if reassigned else row["requires_creator_binding"], vid_pk),
            )
            result["updated"] += 1
        return result

    def get_next_queued_backlog_video(
        self, target_browser_id: str, sort_order: str = "newest_first"
    ) -> dict[str, Any] | None:
        order_map = {
            "newest_first": "v.create_time DESC, v.id DESC",
            "oldest_first": "v.create_time ASC, v.id ASC",
            "most_played": "v.play_count DESC, v.create_time DESC",
        }
        order_sql = order_map.get(sort_order, order_map["newest_first"])
        with self.session() as conn:
            row = conn.execute(
                f"""
                SELECT v.*
                FROM videos v
                WHERE v.target_browser_id = ?
                  AND v.selection_status = 'queued'
                  AND (v.requires_creator_binding = 0 OR EXISTS (
                      SELECT 1 FROM tiktok_creators c JOIN browser_profiles p ON p.id = c.profile_id
                      WHERE c.id = v.creator_id AND c.enabled = 1 AND p.enabled = 1
                        AND p.browser_id = v.target_browser_id
                  ))
                  AND NOT EXISTS (
                      SELECT 1 FROM published_guard g
                      WHERE g.target_browser_id = v.target_browser_id
                        AND g.tiktok_video_id = v.tiktok_video_id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM publish_tasks t
                      WHERE t.target_browser_id = v.target_browser_id
                        AND t.tiktok_video_id = v.tiktok_video_id
                        AND (t.status IN ('pending', 'downloading', 'deduping', 'uploading')
                             OR t.submission_uncertain = 1)
                  )
                  AND COALESCE((
                      SELECT CASE WHEN t.stage_message = '视频已跳过' THEN '' ELSE t.status END FROM publish_tasks t
                      WHERE t.target_browser_id = v.target_browser_id
                        AND t.tiktok_video_id = v.tiktok_video_id
                      ORDER BY t.id DESC
                      LIMIT 1
                  ), '') NOT IN ('failed', 'cancelled')
                ORDER BY {order_sql}
                LIMIT 1
                """,
                (target_browser_id,),
            ).fetchone()
            return dict(row) if row else None

    def enqueue_backlog_videos(
        self, video_ids: list[int], *, immediate: bool = False, max_retries: int = 3
    ) -> dict[str, Any]:
        """Validate all assigned targets before changing the selected videos or creating tasks."""
        result: dict[str, Any] = {"created": 0, "skipped": 0, "tasks": [], "limited_profiles": {}}
        if not video_ids:
            return result
        ids = list(dict.fromkeys(video_ids))
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT * FROM videos WHERE id IN ({','.join('?' for _ in ids)}) ORDER BY id",
                ids,
            ).fetchall()
            assigned = [row for row in rows if row["target_browser_id"]]
            if immediate:
                for browser_id in dict.fromkeys(row["target_browser_id"] for row in assigned):
                    self._require_enabled_profile_tx(conn, browser_id)
                day = local_today_prefix()
                for row in assigned:
                    browser_id = row["target_browser_id"]
                    try:
                        task = self._create_publish_task_tx(
                            conn, video_id=row["id"], target_browser_id=browser_id,
                            tiktok_video_id=row["tiktok_video_id"], source_mode="backlog",
                            title=row["title"], video_url=row["video_url"], priority=80,
                            max_retries=max_retries, immediate=True, local_date=day,
                        )
                    except DailyPublishLimitReached as exc:
                        result["limited_profiles"][browser_id] = str(exc)
                    else:
                        if task:
                            result["tasks"].append(task)
                result["created"] = len(result["tasks"])
            else:
                updated = self._batch_update_videos_tx(conn, assigned, selection_status="queued")
                result["created"] = updated["updated"]
            result["skipped"] = len(rows) - result["created"]
        return result

    # ------------------------------------------------------------------
    # Publish Tasks & Strict Deduplication Guard
    # ------------------------------------------------------------------
    def is_published(self, target_browser_id: str, tiktok_video_id: str) -> bool:
        with self.session() as conn:
            row = conn.execute(
                "SELECT 1 FROM published_guard WHERE target_browser_id = ? AND tiktok_video_id = ?",
                (target_browser_id, tiktok_video_id),
            ).fetchone()
            return row is not None

    def has_active_task(self, target_browser_id: str, tiktok_video_id: str) -> bool:
        with self.session() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM publish_tasks
                WHERE target_browser_id = ? AND tiktok_video_id = ?
                  AND status IN ('pending', 'downloading', 'deduping', 'uploading')
                """,
                (target_browser_id, tiktok_video_id),
            ).fetchone()
            return row is not None

    def create_publish_task(
        self,
        *,
        target_browser_id: str,
        tiktok_video_id: str,
        source_mode: str,
        title: str = "",
        video_url: str = "",
        local_source_path: str = "",
        video_id: int | None = None,
        priority: int = 50,
        max_retries: int = 3,
        local_date: str | None = None,
        immediate: bool = False,
        require_queued: bool = False,
        local_identity: LocalSourceIdentity | None = None,
    ) -> dict[str, Any] | None:
        """Create a task if the video is eligible for a new upload."""
        if local_source_path:
            local_path = Path(local_source_path).absolute()
            local_identity = local_identity or read_local_source(local_path)
            local_source_path = str(local_path)
            tiktok_video_id = local_identity.key
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._require_enabled_profile_tx(conn, target_browser_id)
            except (ProfileNotFoundError, ProfileDisabledError):
                return None
            return self._create_publish_task_tx(
                conn, target_browser_id=target_browser_id, tiktok_video_id=tiktok_video_id, source_mode=source_mode,
                title=title, video_url=video_url, local_source_path=local_source_path, video_id=video_id,
                priority=priority, max_retries=max_retries, local_date=local_date, immediate=immediate,
                require_queued=require_queued, local_identity=local_identity,
            )

    def _create_publish_task_tx(
        self,
        conn: sqlite3.Connection,
        *,
        target_browser_id: str,
        tiktok_video_id: str,
        source_mode: str,
        title: str = "",
        video_url: str = "",
        local_source_path: str = "",
        video_id: int | None = None,
        priority: int = 50,
        max_retries: int = 3,
        local_date: str | None = None,
        immediate: bool = False,
        require_queued: bool = False,
        local_identity: LocalSourceIdentity | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        day = local_date or local_today_prefix()
        tracked_creator_id = None
        if video_id is not None:
            vrow = conn.execute(
                "SELECT * FROM videos WHERE id = ?", (video_id,)
            ).fetchone()
            if (not vrow or vrow["target_browser_id"] != target_browser_id
                    or vrow["tiktok_video_id"] != tiktok_video_id or vrow["selection_status"] in ("skipped", "published")):
                return None
            if require_queued:
                if vrow["selection_status"] != "queued":
                    return None
                if vrow["requires_creator_binding"]:
                    tracked_creator_id = vrow["creator_id"]
                    if tracked_creator_id is None or not self._enabled_creator_tx(
                        conn, tracked_creator_id, target_browser_id
                    ):
                        return None
        elif require_queued:
            return None
        if immediate:
            profiles = self._profile_publish_limits(conn, day, browser_id=target_browser_id)
            if profiles and profiles[0]["daily_used"] >= profiles[0]["daily_total_limit"]:
                profile = profiles[0]
                raise DailyPublishLimitReached(
                    profile["name"] or target_browser_id, profile["daily_used"], profile["daily_total_limit"]
                )
        if conn.execute(
            "SELECT 1 FROM published_guard WHERE target_browser_id = ? AND tiktok_video_id = ?",
            (target_browser_id, tiktok_video_id),
        ).fetchone():
            return None
        if conn.execute(
            """
            SELECT 1 FROM publish_tasks
            WHERE target_browser_id = ? AND tiktok_video_id = ?
              AND (status IN ('pending', 'downloading', 'deduping', 'uploading')
                   OR submission_uncertain = 1)
            """,
            (target_browser_id, tiktok_video_id),
        ).fetchone():
            return None
        if source_mode == "local":
            latest = conn.execute(
                """
                SELECT status FROM publish_tasks
                WHERE target_browser_id = ? AND tiktok_video_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (target_browser_id, tiktok_video_id),
            ).fetchone()
            if latest and latest["status"] in ("cancelled", "failed"):
                return None

        cur = conn.execute(
            """
            INSERT INTO publish_tasks (
                video_id, tiktok_video_id, target_browser_id, source_mode,
                priority, status, progress, stage_message, max_retries,
                title, video_url, local_source_path, manual_immediate, local_date,
                scheduled_at, created_at, updated_at, queue_managed, tracked_creator_id,
                local_source_sha256, local_source_size, local_source_mtime_ns,
                local_source_device, local_source_inode, local_source_ctime_ns
            ) VALUES (?, ?, ?, ?, ?, 'pending', 0, '排队中', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                video_id,
                tiktok_video_id,
                target_browser_id,
                source_mode,
                priority,
                max_retries,
                title,
                video_url,
                local_source_path,
                1 if immediate else 0,
                day,
                now,
                now,
                now,
                int(require_queued),
                tracked_creator_id,
                local_identity.sha256 if local_identity else "",
                local_identity.size if local_identity else None,
                local_identity.mtime_ns if local_identity else None,
                local_identity.device if local_identity else None,
                local_identity.inode if local_identity else None,
                local_identity.ctime_ns if local_identity else None,
            ),
        )
        if immediate and video_id is not None:
            conn.execute(
                "UPDATE videos SET selection_status = 'queued', updated_at = ? WHERE id = ?",
                (now, video_id),
            )
        tid = int(cur.lastrowid)
        return self._get_task(conn, tid)

    def get_video_for_task(
        self,
        *,
        video_id: int | None = None,
        target_browser_id: str = "",
        tiktok_video_id: str = "",
    ) -> dict[str, Any] | None:
        with self.session() as conn:
            row = None
            if video_id is not None:
                row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            if row is None and target_browser_id and tiktok_video_id:
                row = conn.execute(
                    "SELECT * FROM videos WHERE target_browser_id = ? AND tiktok_video_id = ?",
                    (target_browser_id, tiktok_video_id),
                ).fetchone()
            if row is None and tiktok_video_id:
                row = conn.execute(
                    "SELECT * FROM videos WHERE tiktok_video_id = ? ORDER BY id DESC LIMIT 1",
                    (tiktok_video_id,),
                ).fetchone()
            return dict(row) if row else None

    def recover_interrupted_tasks(self, task_ids: list[int] | None = None) -> int:
        """Recover running work and require an enabled target before requeueing it."""
        now = utc_now_iso()
        base_where = "status IN ('downloading', 'deduping', 'uploading')"
        extra_params: list[Any] = []
        if task_ids is not None:
            if not task_ids:
                return 0
            base_where += f" AND id IN ({','.join('?' for _ in task_ids)})"
            extra_params.extend(task_ids)
        stage_message = "上次运行异常中断，已自动恢复排队" if task_ids is None else "调度已停止，任务已恢复排队"
        uncertain_msg = "上次运行在等待 YouTube 发布确认期间中断，请先在 YouTube Studio 核实视频状态，再决定是否手动重试"
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur_uncertain = conn.execute(
                f"""
                UPDATE publish_tasks
                SET status = 'failed',
                    failed_stage = status,
                    stage_message = '待人工核实发布结果',
                    error_message = COALESCE(NULLIF(error_message, ''), ?),
                    submission_uncertain = 1,
                    completed_at = ?,
                    updated_at = ?
                WHERE {base_where} AND submission_uncertain = 1
                """,
                [uncertain_msg, now, now, *extra_params],
            )
            cur_unavailable = conn.execute(
                f"""
                UPDATE publish_tasks AS t
                SET status = 'failed', failed_stage = status,
                    stage_message = CASE WHEN EXISTS (
                        SELECT 1 FROM browser_profiles p WHERE p.browser_id = t.target_browser_id
                    ) THEN ? ELSE ? END,
                    error_message = COALESCE(NULLIF(error_message, ''), '目标窗口已停用或删除，任务未恢复排队'),
                    completed_at = ?, updated_at = ?
                WHERE {base_where} AND submission_uncertain = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM browser_profiles p WHERE p.browser_id = t.target_browser_id AND p.enabled = 1
                  )
                """,
                [PROFILE_DISABLED, PROFILE_DELETED, now, now, *extra_params],
            )
            cur_requeue = conn.execute(
                f"""
                UPDATE publish_tasks
                SET status = 'pending',
                    progress = 0,
                    failed_stage = '',
                    stage_message = ?,
                    started_at = NULL,
                    updated_at = ?
                WHERE {base_where} AND submission_uncertain = 0
                """,
                [stage_message, now, *extra_params],
            )
            return cur_uncertain.rowcount + cur_unavailable.rowcount + cur_requeue.rowcount

    def is_media_file_referenced_by_active_tasks(
        self,
        file_path: str,
        *,
        tiktok_video_id: str = "",
        exclude_task_id: int | None = None,
    ) -> bool:
        """Return True if any active (pending/running) task still needs file_path or its cached download."""
        norm_path = str(Path(file_path).resolve()) if file_path else ""
        fname = Path(file_path).name if file_path else ""
        inferred_vid = ""
        if not tiktok_video_id and fname.startswith("tt_") and fname.endswith(".mp4"):
            stem = fname[3:-4]
            if stem and "." not in stem:
                inferred_vid = stem
        vid_key = tiktok_video_id or inferred_vid
        where = "status IN ('pending', 'downloading', 'deduping', 'uploading')"
        params: list[Any] = []
        if exclude_task_id is not None:
            where += " AND id != ?"
            params.append(exclude_task_id)
        with self.session() as conn:
            rows = conn.execute(
                f"SELECT tiktok_video_id, downloaded_path, processed_path, local_source_path FROM publish_tasks WHERE {where}",
                params,
            ).fetchall()
            for r in rows:
                for col in ("downloaded_path", "processed_path", "local_source_path"):
                    val = r[col]
                    if val and norm_path:
                        try:
                            if str(Path(val).resolve()).lower() == norm_path.lower():
                                return True
                        except OSError:
                            if val == file_path:
                                return True
                if vid_key and str(r["tiktok_video_id"] or "") == vid_key:
                    return True
        return False

    @staticmethod
    def _get_task(conn: sqlite3.Connection, task_id: int) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT t.*, p.name AS profile_name, p.account_channel_name
            FROM publish_tasks t
            LEFT JOIN browser_profiles p ON p.browser_id = t.target_browser_id
            WHERE t.id = ?
            """,
            (task_id,),
        ).fetchone()
        if not row:
            return None
        task = dict(row)
        task["dedup_used"] = bool(task["dedup_used"])
        task["submission_uncertain"] = bool(task["submission_uncertain"])
        task["manual_immediate"] = bool(task.get("manual_immediate", 0))
        task["failed_stage"] = str(task.get("failed_stage") or "")
        return task

    def begin_task_submission(self, task_id: int, browser_id: str) -> bool:
        """Recheck assignment and source at the same write boundary as final submission."""
        now = utc_now_iso()
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prof = conn.execute(
                "SELECT enabled FROM browser_profiles WHERE browser_id = ?", (browser_id,)
            ).fetchone()
            if not prof or not prof["enabled"]:
                return False
            task = self._get_task(conn, task_id)
            if not task or not self._task_source_allowed_tx(conn, task):
                return False
            cur = conn.execute(
                """
                UPDATE publish_tasks AS task
                SET submission_uncertain = 1, updated_at = ?
                WHERE id = ? AND target_browser_id = ? AND status = 'uploading' AND submission_uncertain = 0
                  AND NOT EXISTS (
                      SELECT 1 FROM published_guard g WHERE g.target_browser_id = task.target_browser_id
                        AND g.tiktok_video_id = task.tiktok_video_id
                  )
                """,
                (now, task_id, browser_id),
            )
            return bool(cur.rowcount)

    def _task_source_allowed_tx(self, conn: sqlite3.Connection, task: dict[str, Any]) -> bool:
        if task["video_id"] is None:
            return not task["queue_managed"]
        video = conn.execute("SELECT * FROM videos WHERE id = ?", (task["video_id"],)).fetchone()
        if (not video or video["target_browser_id"] != task["target_browser_id"]
                or video["tiktok_video_id"] != task["tiktok_video_id"]
                or video["selection_status"] in ("skipped", "published")):
            return False
        if not task["queue_managed"]:
            return True
        if video["selection_status"] != "queued":
            return False
        if task["tracked_creator_id"] is None:
            return not video["requires_creator_binding"]
        return video["creator_id"] == task["tracked_creator_id"] and bool(self._enabled_creator_tx(
            conn, task["tracked_creator_id"], task["target_browser_id"]
        ))

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self.session() as conn:
            return self._get_task(conn, task_id)

    def update_task(
        self, task_id: int, *, expected_statuses: tuple[str, ...] | None = None, **fields: Any
    ) -> dict[str, Any] | None:
        if not fields:
            return self.get_task(task_id)
        allowed = {
            "status",
            "priority",
            "progress",
            "stage_message",
            "retry_count",
            "final_title",
            "final_description",
            "downloaded_path",
            "processed_path",
            "dedup_used",
            "dedup_applied_stages",
            "youtube_url",
            "error_message",
            "error_screenshot_path",
            "submission_uncertain",
            "manual_immediate",
            "failed_stage",
            "started_at",
            "completed_at",
        }
        sets: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in {"dedup_used", "submission_uncertain", "manual_immediate"}:
                v = 1 if v else 0
            sets.append(f"{k} = ?")
            vals.append(v)
        if not sets:
            return self.get_task(task_id)
        sets.append("updated_at = ?")
        vals.append(utc_now_iso())
        vals.append(task_id)
        where = "id = ?"
        if expected_statuses is not None:
            where += f" AND status IN ({','.join('?' for _ in expected_statuses)})"
            vals.extend(expected_statuses)
        with self.session() as conn:
            cur = conn.execute(f"UPDATE publish_tasks SET {', '.join(sets)} WHERE {where}", vals)
            return self._get_task(conn, task_id) if cur.rowcount else None

    def retry_publish_task(
        self, task_id: int, *, confirm_uncertain: bool = False, local_identity: LocalSourceIdentity | None = None,
    ) -> dict[str, Any] | None:
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._get_task(conn, task_id)
            if not task or task["status"] == "published":
                return None
            if task.get("submission_uncertain") and not confirm_uncertain:
                raise TaskRetryConflict(
                    "该任务已提交至 YouTube 但结果待核实，请先在 YouTube Studio 核实未重复发布并明确确认后再重试"
                )
            try:
                self._require_enabled_profile_tx(conn, task["target_browser_id"])
            except (ProfileNotFoundError, ProfileDisabledError) as exc:
                raise TaskRetryConflict(str(exc)) from exc
            if task["local_source_path"] and not task["local_source_sha256"]:
                raise TaskRetryConflict(LOCAL_SOURCE_CHANGED)
            if not self._task_source_allowed_tx(conn, task):
                raise TaskRetryConflict("视频已跳过、目标已变更或跟踪博主已停用/解绑，请检查配置后重新入队")
            video_key = (task["target_browser_id"], task["tiktok_video_id"])
            if conn.execute(
                "SELECT 1 FROM published_guard WHERE target_browser_id = ? AND tiktok_video_id = ?", video_key
            ).fetchone():
                raise TaskRetryConflict("该视频已在此窗口发布，无需重试")
            conflict = conn.execute(
                """
                SELECT submission_uncertain FROM publish_tasks
                WHERE target_browser_id = ? AND tiktok_video_id = ? AND id != ?
                  AND (status IN ('pending', 'downloading', 'deduping', 'uploading')
                       OR submission_uncertain = 1)
                ORDER BY submission_uncertain DESC
                LIMIT 1
                """,
                (*video_key, task_id),
            ).fetchone()
            if conflict and conflict["submission_uncertain"]:
                raise TaskRetryConflict("此视频有待核实的发布结果，请先在发布历史处理对应任务")
            if conflict:
                raise TaskRetryConflict("同一窗口已有此视频的待执行或进行中任务，请在发布队列查看")
            if local_identity is not None:
                if task["tiktok_video_id"] != local_identity.key:
                    raise TaskRetryConflict(LOCAL_SOURCE_CHANGED)
                conn.execute(
                    """
                    UPDATE publish_tasks SET local_source_size = ?, local_source_mtime_ns = ?,
                        local_source_device = ?, local_source_inode = ?, local_source_ctime_ns = ? WHERE id = ?
                    """,
                    (local_identity.size, local_identity.mtime_ns, local_identity.device,
                     local_identity.inode, local_identity.ctime_ns, task_id),
                )
            conn.execute(
                """
                UPDATE publish_tasks
                SET status = 'pending', progress = 0, stage_message = '人工重试排队中',
                    retry_count = 0, error_message = '', submission_uncertain = 0,
                    failed_stage = '', started_at = NULL, completed_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), task_id),
            )
            return self._get_task(conn, task_id)

    def mark_task_published(
        self,
        task_id: int,
        youtube_url: str,
        final_title: str = "",
        final_description: str = "",
        dedup_used: bool = False,
        dedup_applied_stages: str = "",
    ) -> dict[str, Any] | None:
        """Atomically mark task published, insert into published_guard, update video & profile timestamp."""
        now = utc_now_iso()
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = conn.execute("SELECT * FROM publish_tasks WHERE id = ?", (task_id,)).fetchone()
            if not task:
                raise KeyError(f"Task {task_id} not found")
            if task["status"] == "cancelled":
                return None

            # Strict SQLite unique constraint enforcement
            conn.execute(
                """
                INSERT INTO published_guard (target_browser_id, tiktok_video_id, task_id, youtube_url, published_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task["target_browser_id"], task["tiktok_video_id"], task_id, youtube_url, now),
            )
            conn.execute(
                """
                UPDATE publish_tasks
                SET status = 'published', progress = 100, stage_message = '发布成功',
                    youtube_url = ?, final_title = COALESCE(NULLIF(?, ''), final_title),
                    final_description = COALESCE(NULLIF(?, ''), final_description),
                    dedup_used = ?, dedup_applied_stages = ?,
                    error_message = '', submission_uncertain = 0,
                    local_date = ?, completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    youtube_url,
                    final_title,
                    final_description,
                    1 if dedup_used else 0,
                    dedup_applied_stages,
                    local_today_prefix(),
                    now,
                    now,
                    task_id,
                ),
            )
            if task["video_id"]:
                conn.execute(
                    """
                    UPDATE videos SET selection_status = 'published', updated_at = ?
                    WHERE id = ? AND target_browser_id = ?
                    """,
                    (now, task["video_id"], task["target_browser_id"]),
                )
            conn.execute(
                """
                UPDATE videos SET selection_status = 'published', updated_at = ?
                WHERE target_browser_id = ? AND tiktok_video_id = ?
                """,
                (now, task["target_browser_id"], task["tiktok_video_id"]),
            )
            conn.execute(
                "UPDATE browser_profiles SET last_published_at = ?, updated_at = ? WHERE browser_id = ?",
                (now, now, task["target_browser_id"]),
            )
            return self._get_task(conn, task_id)

    def mark_task_failed(
        self,
        task_id: int,
        error_message: str,
        error_screenshot_path: str = "",
        retry_count: int | None = None,
        requeue: bool = False,
        submission_uncertain: bool = False,
        failed_stage: str | None = None,
    ) -> dict[str, Any] | None:
        """Record a failure and requeue only when the target is still enabled and submission is safe."""
        now = utc_now_iso()
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur_row = conn.execute(
                """
                SELECT t.status, t.submission_uncertain, p.enabled AS profile_enabled
                FROM publish_tasks t LEFT JOIN browser_profiles p ON p.browser_id = t.target_browser_id
                WHERE t.id = ?
                """,
                (task_id,),
            ).fetchone()
            if not cur_row or cur_row["status"] not in ("pending", *RUNNING_TASK_STATUSES):
                return None
            submission_uncertain = submission_uncertain or bool(cur_row["submission_uncertain"])
            retry_requested = requeue
            profile_enabled = cur_row["profile_enabled"]
            requeue = retry_requested and not submission_uncertain and profile_enabled == 1
            if submission_uncertain:
                stage_msg = "待人工核实发布结果"
            elif requeue:
                stage_msg = f"等待重试 ({error_message[:80]})"
            elif retry_requested:
                stage_msg = PROFILE_DELETED if profile_enabled is None else PROFILE_DISABLED
            else:
                stage_msg = "发布失败"
            prev_stage = cur_row["status"] if cur_row["status"] in RUNNING_TASK_STATUSES else ""
            resolved_stage = "" if requeue else (failed_stage if failed_stage is not None else prev_stage)
            sets = [
                "status = ?",
                "stage_message = ?",
                "error_message = ?",
                "submission_uncertain = ?",
                "failed_stage = ?",
                "completed_at = ?",
                "updated_at = ?",
            ]
            vals: list[Any] = [
                "pending" if requeue else "failed",
                stage_msg,
                error_message,
                1 if submission_uncertain else 0,
                resolved_stage,
                None if requeue else now,
                now,
            ]
            if retry_count is not None and (requeue or not retry_requested):
                sets.append("retry_count = ?")
                vals.append(retry_count)
            if error_screenshot_path:
                sets.append("error_screenshot_path = ?")
                vals.append(error_screenshot_path)
            vals.append(task_id)
            cur = conn.execute(
                f"UPDATE publish_tasks SET {', '.join(sets)} WHERE id = ?",
                vals,
            )
            return self._get_task(conn, task_id) if cur.rowcount else None

    @staticmethod
    def _profile_publish_limits(
        conn: sqlite3.Connection, day: str, *, browser_id: str | None = None
    ) -> list[sqlite3.Row]:
        params = {"day": day}
        if browser_id is None:
            profile_scope = """
                EXISTS (SELECT 1 FROM publish_tasks pending
                        WHERE pending.target_browser_id = p.browser_id AND pending.status = 'pending')
            """
        else:
            profile_scope = "p.browser_id = :browser_id"
            params["browser_id"] = browser_id
        return conn.execute(
            f"""
            SELECT p.browser_id, p.name, p.daily_total_limit,
                (SELECT COUNT(*) FROM publish_tasks
                 WHERE target_browser_id = p.browser_id AND {PUBLISH_SLOTS_SQL}) AS daily_used
            FROM browser_profiles p
            WHERE p.daily_total_limit > 0 AND {profile_scope}
            """,
            params,
        ).fetchall()

    def pick_next_pending_task(
        self,
        busy_browser_ids: set[str],
        *,
        local_date: str | None = None,
        task_id: int | None = None,
        quota_blocked: list[dict[str, Any]] | None = None,
        auto_backlog_allowed_fn: Any = None,
    ) -> dict[str, Any] | None:
        """Atomically reserve a publish slot and claim one eligible pending task."""
        day = local_date or local_today_prefix()
        now = utc_now_iso()
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE publish_tasks SET status = 'cancelled', stage_message = '跟踪博主已解绑',
                    completed_at = ?, updated_at = ?
                WHERE status = 'pending' AND submission_uncertain = 0 AND tracked_creator_id IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM tiktok_creators c WHERE c.id = publish_tasks.tracked_creator_id)
                """,
                (now, now),
            )
            excluded = set(busy_browser_ids)
            for profile in self._profile_publish_limits(conn, day):
                if profile["daily_used"] >= profile["daily_total_limit"]:
                    excluded.add(profile["browser_id"])
                    if quota_blocked is not None:
                        quota_blocked.append(dict(profile))

            where = [
                "pending.status = 'pending'",
                """
                EXISTS (
                    SELECT 1 FROM browser_profiles prof
                    WHERE prof.browser_id = pending.target_browser_id
                      AND prof.enabled = 1
                )
                """,
                """
                NOT EXISTS (
                    SELECT 1 FROM publish_tasks uncertain
                    WHERE uncertain.target_browser_id = pending.target_browser_id
                      AND uncertain.tiktok_video_id = pending.tiktok_video_id
                      AND uncertain.submission_uncertain = 1
                )
                """,
                """
                NOT EXISTS (
                    SELECT 1 FROM published_guard g
                    WHERE g.target_browser_id = pending.target_browser_id AND g.tiktok_video_id = pending.tiktok_video_id
                )
                """,
            ]
            params: list[Any] = []
            if excluded:
                where.append(f"pending.target_browser_id NOT IN ({','.join('?' for _ in excluded)})")
                params.extend(excluded)
            if task_id is not None:
                where.append("pending.id = ?")
                params.append(task_id)
            candidates = conn.execute(
                f"""
                SELECT pending.id, pending.target_browser_id, pending.source_mode,
                       pending.manual_immediate, pending.local_date, pending.video_id,
                       pending.tiktok_video_id, pending.tracked_creator_id, pending.queue_managed
                FROM publish_tasks pending
                WHERE {' AND '.join(where)}
                ORDER BY pending.priority DESC, pending.id ASC
                """,
                params,
            ).fetchall()
            chosen_id: int | None = None
            profile_cache: dict[str, dict[str, Any]] = {}
            backlog_used_cache: dict[str, int] = {}
            for cand in candidates:
                if not self._task_source_allowed_tx(conn, dict(cand)):
                    continue
                if (
                    auto_backlog_allowed_fn is not None
                    and task_id is None
                    and cand["source_mode"] == "backlog"
                    and not cand["manual_immediate"]
                ):
                    bid = cand["target_browser_id"]
                    if bid not in profile_cache:
                        prow = conn.execute(
                            "SELECT * FROM browser_profiles WHERE browser_id = ?", (bid,)
                        ).fetchone()
                        if not prow or not prow["enabled"]:
                            continue
                        profile_cache[bid] = self._row_to_profile(prow)
                        u_row = conn.execute(
                            f"""
                            SELECT COUNT(*) AS cnt FROM publish_tasks
                            WHERE target_browser_id = :browser_id
                              AND source_mode = 'backlog'
                              AND (
                                  status IN ('downloading', 'deduping', 'uploading')
                                  OR ((status = 'published' OR submission_uncertain = 1) AND {COMPLETED_LOCAL_DATE_SQL} = :day)
                              )
                            """,
                            {"browser_id": bid, "day": day},
                        ).fetchone()
                        backlog_used_cache[bid] = int(u_row["cnt"] or 0)
                    if not auto_backlog_allowed_fn(profile_cache[bid], backlog_used_cache[bid], dict(cand)):
                        continue
                chosen_id = int(cand["id"])
                break
            if chosen_id is None:
                return None
            conn.execute(
                """
                UPDATE publish_tasks
                SET status = 'downloading', progress = 0, failed_stage = '',
                    stage_message = '开始执行', local_date = ?, started_at = ?,
                    completed_at = NULL, updated_at = ?, error_message = ''
                WHERE id = ?
                """,
                (day, now, now, chosen_id),
            )
            return self._get_task(conn, chosen_id)

    def count_profile_daily_usage(
        self, target_browser_id: str, local_date: str | None = None
    ) -> dict[str, int]:
        day = local_date or local_today_prefix()
        with self.session() as conn:
            row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN status = 'published' THEN 1 ELSE 0 END) AS published_total,
                    COUNT(*) AS committed_total,
                    SUM(CASE WHEN source_mode = 'backlog' AND status IN ('pending', 'downloading', 'deduping', 'uploading', 'published') THEN 1 ELSE 0 END) AS committed_backlog,
                    SUM(CASE WHEN source_mode = 'backlog' AND status = 'published' THEN 1 ELSE 0 END) AS published_backlog
                FROM publish_tasks
                WHERE target_browser_id = :browser_id
                    AND ({PUBLISH_SLOTS_SQL} OR (status = 'pending' AND local_date = :day))
                """,
                {"browser_id": target_browser_id, "day": day},
            ).fetchone()
            return {
                "published_total": int(row["published_total"] or 0),
                "committed_total": int(row["committed_total"] or 0),
                "committed_backlog": int(row["committed_backlog"] or 0),
                "published_backlog": int(row["published_backlog"] or 0),
            }

    def list_tasks(
        self,
        *,
        statuses: list[str] | None = None,
        target_browser_id: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        where: list[str] = []
        params: list[Any] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            where.append(f"t.status IN ({placeholders})")
            params.extend(statuses)
        if target_browser_id:
            where.append("t.target_browser_id = ?")
            params.append(target_browser_id)
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        with self.session() as conn:
            total = conn.execute(f"SELECT COUNT(*) AS cnt FROM publish_tasks t {where_sql}", params).fetchone()["cnt"]
            rows = conn.execute(
                f"""
                SELECT t.*, p.name AS profile_name, p.account_channel_name
                FROM publish_tasks t
                LEFT JOIN browser_profiles p ON p.browser_id = t.target_browser_id
                {where_sql}
                ORDER BY
                    CASE WHEN t.status IN ('downloading', 'deduping', 'uploading') THEN 0
                         WHEN t.status = 'pending' THEN 1
                         ELSE 2 END,
                    t.priority DESC,
                    t.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                d["dedup_used"] = bool(d["dedup_used"])
                d["submission_uncertain"] = bool(d["submission_uncertain"])
                d["manual_immediate"] = bool(d.get("manual_immediate", 0))
                d["failed_stage"] = str(d.get("failed_stage") or "")
                items.append(d)
            return {"total": total, "items": items}

    def get_dashboard_stats(self) -> dict[str, Any]:
        day = local_today_prefix()
        with self.session() as conn:
            p_stats = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_profiles,
                    SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_profiles,
                    SUM(CASE WHEN account_status = 'normal' THEN 1 ELSE 0 END) AS normal_accounts,
                    SUM(CASE WHEN account_status = 'not_logged_in' THEN 1 ELSE 0 END) AS not_logged_in_accounts,
                    SUM(CASE WHEN account_status = 'abnormal' THEN 1 ELSE 0 END) AS abnormal_accounts
                FROM browser_profiles
                """
            ).fetchone()
            c_cnt = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM tiktok_creators c
                JOIN browser_profiles p ON p.id = c.profile_id
                WHERE c.enabled = 1 AND p.enabled = 1
                """
            ).fetchone()["cnt"]
            t_stats = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN status = 'published' AND {COMPLETED_LOCAL_DATE_SQL} = ? THEN 1 ELSE 0 END) AS today_published,
                    SUM(CASE WHEN status IN ('pending', 'downloading', 'deduping', 'uploading') THEN 1 ELSE 0 END) AS active_queue,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_tasks
                FROM publish_tasks
                """,
                (day,),
            ).fetchone()
            v_queued = conn.execute(
                "SELECT COUNT(*) AS cnt FROM videos WHERE selection_status = 'queued'"
            ).fetchone()["cnt"]
            return {
                "total_profiles": int(p_stats["total_profiles"] or 0),
                "enabled_profiles": int(p_stats["enabled_profiles"] or 0),
                "normal_accounts": int(p_stats["normal_accounts"] or 0),
                "not_logged_in_accounts": int(p_stats["not_logged_in_accounts"] or 0),
                "abnormal_accounts": int(p_stats["abnormal_accounts"] or 0),
                "monitored_creators": int(c_cnt or 0),
                "today_published": int(t_stats["today_published"] or 0),
                "active_queue": int(t_stats["active_queue"] or 0),
                "failed_tasks": int(t_stats["failed_tasks"] or 0),
                "backlog_queued_videos": int(v_queued or 0),
            }
