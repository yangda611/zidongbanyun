"""Tests for log auto-pruning, expanded operation logs, and backlog video preview/download."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.adapters.browser_base import BrowserAdapter, BrowserSessionInfo
from backend.app import create_app
from backend.services.log_bus import LogBus
from backend.services.tiktok_service import expected_download_path
from backend.services.updater import UpdaterError


class _StubBrowserAdapter(BrowserAdapter):
    async def test_connection(self) -> dict:
        return {"ok": True, "base_url": "http://127.0.0.1:54345", "total_profiles": 1, "message": "ok"}

    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[dict]:
        return []

    async def open_profile(self, browser_id: str, *, headless: bool | None = None) -> BrowserSessionInfo:
        return BrowserSessionInfo(browser_id=browser_id, ws_endpoint="ws://127.0.0.1:9222/devtools/browser/1")

    async def close_profile(self, browser_id: str) -> bool:
        return True


def test_log_bus_prune_old_logs_by_age_and_protects_today(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    bus = LogBus(logs_dir)
    ref_now = datetime(2026, 12, 7, 15, 30, 0)

    today_log = logs_dir / "zidongbanyun_2026-12-07.log"
    recent_log = logs_dir / "zidongbanyun_2026-12-03.log"  # 4 days old -> keep (retention=7)
    boundary_log = logs_dir / "zidongbanyun_2026-11-30.log"  # 7 days old -> remove
    old_log = logs_dir / "zidongbanyun_2026-11-10.log"  # 27 days old -> remove
    old_updater_log = logs_dir / "apply_update_old.log"
    fresh_updater_log = logs_dir / "apply_update_new.log"
    non_log_file = logs_dir / "readme.txt"

    for p in (today_log, recent_log, boundary_log, old_log, old_updater_log, fresh_updater_log, non_log_file):
        p.write_text("sample log line\n", encoding="utf-8")

    # Set mtimes explicitly for consistent age checks
    recent_ts = (ref_now - timedelta(days=2)).timestamp()
    old_ts = (ref_now - timedelta(days=10)).timestamp()
    os.utime(recent_log, (recent_ts, recent_ts))
    os.utime(fresh_updater_log, (recent_ts, recent_ts))
    os.utime(old_updater_log, (old_ts, old_ts))
    os.utime(non_log_file, (old_ts, old_ts))

    res = bus.prune_old_logs(retention_days=7, now=ref_now)
    assert res["removed_files"] == 3
    assert res["freed_bytes"] > 0
    assert res["truncated_active"] is False

    assert today_log.exists()
    assert recent_log.exists()
    assert fresh_updater_log.exists()
    assert non_log_file.exists()
    assert not boundary_log.exists()
    assert not old_log.exists()
    assert not old_updater_log.exists()

    # retention_days=0 keeps only today's active log file
    res_zero = bus.prune_old_logs(retention_days=0, now=ref_now)
    assert res_zero["removed_files"] == 2
    assert today_log.exists()
    assert not recent_log.exists()
    assert not fresh_updater_log.exists()
    assert non_log_file.exists()


def test_log_bus_prune_enforces_total_cap_and_trims_oversized_active_log(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    bus = LogBus(logs_dir)
    ref_now = datetime(2026, 12, 7, 18, 0, 0)

    f_oldest = logs_dir / "zidongbanyun_2026-12-04.log"
    f_middle = logs_dir / "zidongbanyun_2026-12-05.log"
    f_newest = logs_dir / "zidongbanyun_2026-12-06.log"
    active = logs_dir / "zidongbanyun_2026-12-07.log"

    for idx, p in enumerate((f_oldest, f_middle, f_newest), start=1):
        p.write_bytes(b"x" * 2048)
        ts = (ref_now - timedelta(days=4 - idx)).timestamp()
        os.utime(p, (ts, ts))

    # Write Chinese UTF-8 lines exceeding active cap (4096 bytes)
    line = "[2026-12-07 18:00:00] [INFO] 中文日志内容测试 1234567890\n".encode("utf-8")
    active.write_bytes(line * 160)
    orig_active_size = active.stat().st_size
    assert orig_active_size > 4096

    res = bus.prune_old_logs(
        retention_days=30,
        max_active_file_bytes=4096,
        max_total_bytes=4500,
        now=ref_now,
    )
    assert res["truncated_active"] is True
    assert active.exists()
    trimmed_text = active.read_text(encoding="utf-8")
    assert "已自动裁剪早期记录" in trimmed_text
    assert active.stat().st_size < orig_active_size
    # Oldest non-active logs evicted first until total <= 4500
    assert not f_oldest.exists()
    assert not f_middle.exists()
    assert res["removed_files"] >= 2
    assert not active.with_suffix(".log.trim_tmp").exists()


def test_app_startup_and_cleanup_cache_prune_old_logs(tmp_path: Path):
    data_dir = tmp_path / "data"
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    expired_startup_log = logs_dir / "zidongbanyun_2020-01-01.log"
    expired_startup_log.write_text("very old log\n" * 20, encoding="utf-8")

    app = create_app(
        data_dir=data_dir,
        browser_adapter_factory=lambda _s: _StubBrowserAdapter(),
    )
    with TestClient(app) as client:
        assert not expired_startup_log.exists()
        startup_logs = [e["message"] for e in app.state.ctx.log_bus.list_logs(limit=50)]
        assert any("启动自动日志清理" in m for m in startup_logs)
        defaults = app.state.ctx.db.get_settings()
        assert defaults["log_retention_days"] == 7
        assert defaults["poll_interval_minutes"] == 12
        assert defaults["poll_jitter_minutes"] == 3

        # Add another expired log + expired download cache and call cleanup-cache
        expired_later = logs_dir / "zidongbanyun_2021-05-05.log"
        expired_later.write_text("old again\n" * 10, encoding="utf-8")
        old_dl = data_dir / "downloads" / "old_video.mp4"
        old_dl.write_bytes(b"\x00" * 1024)
        old_ts = (datetime.now() - timedelta(days=30)).timestamp()
        os.utime(old_dl, (old_ts, old_ts))

        resp = client.post("/api/settings/cleanup-cache")
        assert resp.status_code == 200
        body = resp.json()
        assert body["removed_files"] == 1
        assert body["removed_logs"] == 1
        assert "freed_mb" in body
        assert "log_freed_mb" in body
        assert "total_freed_mb" in body
        assert not expired_later.exists()
        assert not old_dl.exists()


def test_expanded_operation_logs_without_leaking_secrets(tmp_path: Path):
    sample_videos = [
        {
            "video_id": "v_1001",
            "author_username": "creator_a",
            "title": "First Clip",
            "video_url": "https://www.tiktok.com/@creator_a/video/v_1001",
            "create_time": 1700000100,
        }
    ]

    app = create_app(
        data_dir=tmp_path / "data",
        browser_adapter_factory=lambda _s: _StubBrowserAdapter(),
        scheduler_kwargs={"fetch_videos_fn": lambda **_kw: list(sample_videos)},
    )
    ctx = app.state.ctx
    prof = ctx.db.upsert_profile({"browser_id": "bit_1", "name": "WinOne", "enabled": True})
    ctx.db.bind_creators_to_profile(
        prof["id"],
        [{"username": "creator_a", "sec_uid": "MS4wLjABAAAA_test_creator_a", "display_name": "Creator A"}],
    )
    ctx.db.upsert_videos(sample_videos, default_target_browser_id="bit_1")
    vid_pk = ctx.db.list_videos()["items"][0]["id"]

    with TestClient(app) as client:
        # 1) update_settings logs changed field labels without leaking secret values
        r = client.put(
            "/api/settings",
            json={
                "poll_interval_minutes": 15,
                "log_retention_days": 14,
                "proxy_url": "socks5://alice:super_secret_pw@127.0.0.1:10808",
                "tiktok_cookie": "sessionid=top_secret_cookie_val",
            },
        )
        assert r.status_code == 200
        assert r.json()["settings"]["log_retention_days"] == 14

        # 2) config/export
        assert client.get("/api/profiles/config/export").status_code == 200

        # 3) poll-now twice: first builds baseline, second logs "无新作品" + summary
        assert client.post("/api/tasks/scheduler/poll-now").status_code == 200
        assert client.post("/api/tasks/scheduler/poll-now").status_code == 200

        # 4) dispatch-backlog
        assert client.post("/api/tasks/scheduler/dispatch-backlog").status_code == 200

        # 5) videos/enqueue (mark queued)
        assert client.post("/api/tiktok/videos/enqueue", json={"video_ids": [vid_pk], "immediate": False}).status_code == 200

        # 6) open-url strips query tokens
        with patch("backend.api.routes_settings.webbrowser.open", return_value=True):
            assert (
                client.post(
                    "/api/settings/open-url",
                    json={"url": "https://example.com/invite?token=should_not_appear_in_log"},
                ).status_code
                == 200
            )

        # 7) update/check logs both up-to-date and failure
        with patch(
            "backend.api.routes_settings.check_for_update",
            new=AsyncMock(return_value={"has_update": False, "current_version": "1.0.7", "latest_version": "1.0.7"}),
        ):
            assert client.get("/api/settings/update/check").status_code == 200
        with patch(
            "backend.api.routes_settings.check_for_update",
            new=AsyncMock(
                side_effect=UpdaterError(
                    "network unreachable via socks5://alice:super_secret_pw@127.0.0.1:10808"
                )
            ),
        ):
            upd_err_resp = client.get("/api/settings/update/check")
            assert upd_err_resp.status_code == 502
            assert "super_secret_pw" not in upd_err_resp.text

        # 8) logs/export
        assert client.get("/api/tasks/logs/export").status_code == 200

        all_msgs = "\n".join(e["message"] for e in ctx.log_bus.list_logs(limit=200))
        assert "系统设置已保存（变更：" in all_msgs
        assert "日志保留天数" in all_msgs
        assert "已导出窗口与博主配置 JSON" in all_msgs
        assert "手动触发立即检测博主新作品" in all_msgs
        assert "开始新一轮博主监控轮询：共 1 位已启用博主" in all_msgs
        assert "无新作品" in all_msgs
        assert "本轮博主监控完成" in all_msgs
        assert "手动触发存量配额调度检查" in all_msgs
        assert "已标记 1 条历史视频为存量待发" in all_msgs
        assert "https://example.com" in all_msgs
        assert "https://example.com/invite" not in all_msgs
        assert "检查更新完成：当前已是最新版本" in all_msgs
        assert "检查更新失败: network unreachable" in all_msgs
        assert "已导出当前实时运行日志" in all_msgs

        # Secrets MUST NEVER appear in logs
        assert "super_secret_pw" not in all_msgs
        assert "top_secret_cookie_val" not in all_msgs
        assert "should_not_appear_in_log" not in all_msgs


def test_prepare_media_and_stream_or_download_never_marks_published(tmp_path: Path):
    download_calls = {"count": 0}
    payload_bytes = b"\x00\x00\x00\x18ftypmp42_preview_payload"

    def fake_download(video_url, tiktok_video_id, downloads_dir, **kwargs):
        download_calls["count"] += 1
        downloads_dir.mkdir(parents=True, exist_ok=True)
        out = expected_download_path(downloads_dir, tiktok_video_id)
        out.write_bytes(payload_bytes)
        return {
            "file_path": str(out),
            "format_id": "play_h264",
            "meta": {"width": 1080, "height": 1920, "duration": 18.5},
        }

    app = create_app(
        data_dir=tmp_path / "data",
        browser_adapter_factory=lambda _s: _StubBrowserAdapter(),
        scheduler_kwargs={"download_fn": fake_download},
    )
    ctx = app.state.ctx
    ctx.db.upsert_profile({"browser_id": "bit_m", "name": "MediaWin"})
    ctx.db.upsert_videos(
        [
            {
                "video_id": "771234567890",
                "author_username": "soul.creator",
                "title": "测试标题: 精彩瞬间/合集",
                "description": "full desc",
                "video_url": "https://www.tiktok.com/@soul.creator/video/771234567890",
            }
        ],
        default_target_browser_id="bit_m",
    )
    vid_pk = ctx.db.list_videos()["items"][0]["id"]

    with TestClient(app) as client:
        # Missing video returns 404
        assert client.post("/api/tiktok/videos/999999/prepare-media").status_code == 404
        assert client.get("/api/tiktok/videos/999999/media").status_code == 404
        # Uncached media returns 404 before prepare-media
        assert client.get(f"/api/tiktok/videos/{vid_pk}/media").status_code == 404

        # First call downloads cold
        r1 = client.post(f"/api/tiktok/videos/{vid_pk}/prepare-media")
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["cached"] is False
        assert b1["tiktok_video_id"] == "771234567890"
        assert b1["width"] == 1080
        assert b1["height"] == 1920
        assert b1["duration"] == 18.5
        assert b1["stream_url"] == f"/api/tiktok/videos/{vid_pk}/media"
        assert b1["download_url"] == f"/api/tiktok/videos/{vid_pk}/media?download=1"
        assert b1["download_filename"].endswith(".mp4")
        assert "/" not in b1["download_filename"] and ":" not in b1["download_filename"]
        assert download_calls["count"] == 1

        # Second call hits local cache without calling download_fn again
        r2 = client.post(f"/api/tiktok/videos/{vid_pk}/prepare-media")
        assert r2.status_code == 200
        assert r2.json()["cached"] is True
        assert download_calls["count"] == 1

        # Inline preview stream
        stream_resp = client.get(b1["stream_url"])
        assert stream_resp.status_code == 200
        assert stream_resp.headers["content-type"] == "video/mp4"
        assert stream_resp.content == payload_bytes
        assert "attachment" not in stream_resp.headers.get("content-disposition", "").lower()

        # Attachment download stream with RFC 5987 UTF-8 filename
        dl_resp = client.get(b1["download_url"])
        assert dl_resp.status_code == 200
        assert dl_resp.headers["content-type"] == "video/mp4"
        assert dl_resp.content == payload_bytes
        cd = dl_resp.headers.get("content-disposition", "")
        assert cd.startswith('attachment; filename="soul.creator_tt_771234567890.mp4"')
        assert "filename*=UTF-8''" in cd

        # Never marks published
        assert ctx.db.is_published("bit_m", "771234567890") is False

        msgs = "\n".join(e["message"] for e in ctx.log_bus.list_logs(limit=100))
        assert "[视频预览] 无水印视频下载完成" in msgs
        assert "[视频预览] 命中本地缓存" in msgs
        assert "[视频下载] 导出无水印 MP4" in msgs


def test_prepare_media_sanitizes_proxy_credentials_and_blocks_outside_path(tmp_path: Path):
    outside = tmp_path / "escape.mp4"
    outside.write_bytes(b"nope")

    def bad_path_download(*_a, **_kw):
        return {"file_path": str(outside), "meta": {}}

    app1 = create_app(
        data_dir=tmp_path / "d1",
        browser_adapter_factory=lambda _s: _StubBrowserAdapter(),
        scheduler_kwargs={"download_fn": bad_path_download},
    )
    app1.state.ctx.db.upsert_videos(
        [{"video_id": "v_esc", "title": "Esc", "video_url": "https://www.tiktok.com/@a/video/v_esc"}],
        default_target_browser_id="",
    )
    vid1 = app1.state.ctx.db.list_videos()["items"][0]["id"]
    with TestClient(app1) as client:
        resp = client.post(f"/api/tiktok/videos/{vid1}/prepare-media")
        assert resp.status_code == 502

    def leaky_error_download(*_a, **_kw):
        raise RuntimeError("proxy failed via socks5://bob:my_secret_pass@10.0.0.1:1080")

    app2 = create_app(
        data_dir=tmp_path / "d2",
        browser_adapter_factory=lambda _s: _StubBrowserAdapter(),
        scheduler_kwargs={"download_fn": leaky_error_download},
    )
    app2.state.ctx.db.upsert_videos(
        [{"video_id": "v_err", "title": "Err", "video_url": "https://www.tiktok.com/@a/video/v_err"}],
        default_target_browser_id="",
    )
    vid2 = app2.state.ctx.db.list_videos()["items"][0]["id"]
    with TestClient(app2) as client:
        resp = client.post(f"/api/tiktok/videos/{vid2}/prepare-media")
        assert resp.status_code == 502
        assert "my_secret_pass" not in resp.text
        msgs = "\n".join(e["message"] for e in app2.state.ctx.log_bus.list_logs(limit=50))
        assert "my_secret_pass" not in msgs


def test_scheduler_maybe_prune_logs_interval_gating(tmp_path: Path):
    app = create_app(
        data_dir=tmp_path / "data",
        browser_adapter_factory=lambda _s: _StubBrowserAdapter(),
    )
    ctx = app.state.ctx
    stale = ctx.data_dirs["logs"] / "zidongbanyun_2022-01-01.log"
    stale.write_text("stale\n", encoding="utf-8")

    # Within interval -> skipped
    assert ctx.scheduler.maybe_prune_logs() is None
    assert stale.exists()

    # Forced run -> prunes stale file and emits log
    res = ctx.scheduler.maybe_prune_logs(force=True)
    assert res is not None
    assert res["removed_files"] == 1
    assert not stale.exists()
    msgs = "\n".join(e["message"] for e in ctx.log_bus.list_logs(limit=50))
    assert "定时自动日志清理" in msgs
