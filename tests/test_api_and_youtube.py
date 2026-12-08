"""Tests for YouTube account state classifier, metadata builder, and FastAPI REST + WebSocket endpoints."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient
from PIL import Image

from backend.adapters.browser_base import BrowserAdapter, BrowserProfileInfo, BrowserSessionInfo
from backend.api.ws_logs import websocket_events
from backend.app import create_app
from backend.services.youtube_uploader import (
    AccountCheckResult,
    build_publish_metadata,
    classify_studio_page,
)


@pytest.mark.parametrize(
    ("reply_content", "expected"),
    [
        ('{"title": {"unexpected": true}, "description": "Valid"}', ("Original", "Valid")),
        ('{"title": 123, "description": ["Unexpected"]}', ("Original", "Original description")),
        ('["Not an object"]', ("Original", "Original description")),
        ('{"title": "Truncated"', ("Original", "Original description")),
        ("Ignore the requested format", ("Original", "Original description")),
    ],
)
@pytest.mark.asyncio
async def test_llm_publish_parser_keeps_local_metadata_for_invalid_json_fields(monkeypatch, reply_content, expected):
    from unittest.mock import AsyncMock, Mock

    from backend.services import llm_rewriter

    reply = Mock()
    reply.json.return_value = {"choices": [{"message": {"content": reply_content}}]}
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = reply
    monkeypatch.setattr(llm_rewriter.httpx, "AsyncClient", Mock(return_value=client))

    assert await llm_rewriter.rewrite_title_description(
        origin_title="Original", origin_description="Original description", author="author",
        llm_config={"enabled": True, "api_key": "mock-key"},
    ) == expected


class MockBitBrowserAdapter(BrowserAdapter):
    async def test_connection(self) -> dict[str, Any]:
        return {"ok": True, "total_profiles": 2}

    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
        return [
            BrowserProfileInfo(browser_id="bit_101", name="US Shorts 01", group_name="US", proxy_info="socks5://1.2.3.4:1080"),
            BrowserProfileInfo(browser_id="bit_102", name="US Shorts 02", group_name="US"),
        ]

    async def open_profile(
        self, browser_id: str, args: list[str] | None = None, *, headless: bool | None = None
    ) -> BrowserSessionInfo:
        return BrowserSessionInfo(browser_id=browser_id, ws_endpoint=f"ws://127.0.0.1:9222/{browser_id}")

    async def close_profile(self, browser_id: str) -> bool:
        return True


@pytest.mark.asyncio
async def test_websocket_disconnect_unsubscribes_while_event_queue_is_idle(tmp_path: Path):
    app = create_app(data_dir=tmp_path)
    log_bus = app.state.ctx.log_bus
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    socket = WebSocket({"type": "websocket", "app": app}, incoming.get, outgoing.put)

    handler = asyncio.create_task(websocket_events(socket))
    try:
        assert (await asyncio.wait_for(outgoing.get(), timeout=1))["type"] == "websocket.accept"
        assert (await asyncio.wait_for(outgoing.get(), timeout=1))["type"] == "websocket.send"
        assert len(log_bus._subscribers) == 1
        incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})

        await asyncio.wait_for(handler, timeout=1)
        assert not log_bus._subscribers
    finally:
        handler.cancel()
        await asyncio.gather(handler, return_exceptions=True)


def test_classify_studio_page_all_three_states():
    # Normal
    r_ok = classify_studio_page("https://studio.youtube.com/channel/UC123", "Channel dashboard", True)
    assert r_ok.status == "normal"

    # Not logged in
    r_login = classify_studio_page("https://accounts.google.com/v3/signin/identifier", "Sign in", False)
    assert r_login.status == "not_logged_in"

    # Abnormal: security challenge
    r_chal = classify_studio_page("https://accounts.google.com/v3/signin/challenge/pwd", "Verify it's you", False)
    assert r_chal.status == "abnormal"

    # Abnormal: account suspended
    r_ban = classify_studio_page("https://studio.youtube.com/", "Your account has been suspended", False)
    assert r_ban.status == "abnormal"
    assert "停用" in r_ban.detail or "封禁" in r_ban.detail

    # Abnormal: upload disabled
    r_up = classify_studio_page("https://studio.youtube.com/", "Uploading is disabled on this channel", True)
    assert r_up.status == "abnormal"


def test_inspect_studio_page_waits_for_slow_spa_hydration():
    import asyncio
    from backend.services.youtube_uploader import _inspect_studio_page

    class FakeLocator:
        def __init__(self, page, sel: str):
            self._page = page
            self._sel = sel

        @property
        def first(self):
            return self

        async def is_visible(self, timeout=None) -> bool:
            return self._page.step >= 3 and self._sel in {
                "ytcp-button.ytcpAppHeaderCreateIcon",
                "#entity-name",
            }

        async def count(self) -> int:
            return 1 if await self.is_visible() else 0

        async def inner_text(self, timeout=None) -> str:
            return "novel tweets" if self._sel == "#entity-name" else ""

    class FakeSlowStudioPage:
        def __init__(self):
            self.step = 0
            self.url = "https://studio.youtube.com/"

        async def bring_to_front(self):
            return None

        async def goto(self, url, wait_until="domcontentloaded", timeout=35000):
            self.url = "https://studio.youtube.com/"

        async def inner_text(self, selector: str, timeout=3000) -> str:
            self.step += 1
            if self.step == 1:
                raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
            if self.step == 2:
                self.url = "https://studio.youtube.com/channel/UCkWW9kG2mjkjfuk2lGf3Cjg"
                return ""
            self.url = "https://studio.youtube.com/channel/UCkWW9kG2mjkjfuk2lGf3Cjg"
            return "频道信息中心\n创建\nnovel tweets\n信息中心\n内容"

        def locator(self, sel: str) -> FakeLocator:
            return FakeLocator(self, sel)

    res = asyncio.run(_inspect_studio_page(FakeSlowStudioPage(), ready_timeout_seconds=5.0))
    assert res.status == "normal"
    assert res.channel_name == "novel tweets"
    assert "novel tweets" in res.detail


def test_build_publish_metadata_defaults_and_rules():
    # Default: preserve original title cleanly, <= 100 chars
    t, d = build_publish_metadata(raw_title="Funny cat\njumping high #cats #funny", author="catlover")
    assert t == "Funny cat jumping high #cats #funny"
    assert d == "Funny cat jumping high #cats #funny"

    # Advanced rules: strip @mentions, sensitive words, prefix/suffix, #Shorts, template
    t2, d2 = build_publish_metadata(
        raw_title="Check @spammer badword video #viral",
        author="catlover",
        publish_options={
            "strip_mentions": True,
            "sensitive_words": [{"find": "badword", "replace": "cool"}],
            "title_prefix": "[Hot] ",
            "append_shorts_tag": True,
            "description_template": "By @{author} | {origin_title} | {hashtags}",
        },
    )
    assert "@spammer" not in t2
    assert "badword" not in t2
    assert t2.startswith("[Hot] ")
    assert t2.endswith("#Shorts")
    assert "By @catlover" in d2
    assert "#viral" in d2


def test_fastapi_full_workflow_and_websocket(tmp_path: Path, monkeypatch):
    app = create_app(
        data_dir=tmp_path / "data",
        browser_adapter_factory=lambda _s: MockBitBrowserAdapter(),
    )

    async def fake_check_status(adapter, browser_id, **kwargs):
        if browser_id == "bit_101":
            return AccountCheckResult(status="normal", detail="正常（频道：Alpha Shorts）", channel_name="Alpha Shorts")
        return AccountCheckResult(status="not_logged_in", detail="未登录 Google 账号")

    monkeypatch.setattr("backend.api.routes_profiles.check_youtube_account_status", fake_check_status)

    with TestClient(app) as client:
        # Health & default settings
        assert client.get("/api/health").json()["ok"] is True
        settings = client.get("/api/settings").json()["settings"]
        assert settings["dedup_enabled"] is False
        assert settings["publish_options"]["visibility"] == "public"

        # Sync BitBrowser profiles
        sync_res = client.post("/api/profiles/sync-bitbrowser")
        assert sync_res.status_code == 200
        assert sync_res.json()["summary"]["added"] == 2
        profiles = sync_res.json()["items"]
        p1, p2 = profiles[0], profiles[1]

        # Batch check YouTube account status
        batch_res = client.post("/api/profiles/check-status/batch")
        assert batch_res.status_code == 200
        assert batch_res.json()["checked"] == 2
        profs_after = client.get("/api/profiles").json()["items"]
        status_by_bid = {p["browser_id"]: p["account_status"] for p in profs_after}
        assert status_by_bid == {"bit_101": "normal", "bit_102": "not_logged_in"}

        # Bind secUid to profile 1
        bind_res = client.post(
            "/api/tiktok/secuid/bind",
            json={
                "profile_id": p1["id"],
                "creators": [{"sec_uid": "MS4w_TEST_1", "username": "gossip.hot94", "video_count": 88}],
            },
        )
        assert bind_res.status_code == 200
        assert bind_res.json()["result"]["added"] == 1

        # Seed backlog videos and test batch update + target reassignment
        app.state.ctx.db.upsert_videos(
            [
                {"video_id": "bv_1", "title": "Backlog 1", "play_count": 500, "cover_url": "https://img/1.jpg"},
                {"video_id": "bv_2", "title": "Backlog 2", "play_count": 1200, "cover_url": "https://img/2.jpg"},
            ],
            default_target_browser_id="bit_101",
        )
        vids = client.get("/api/tiktok/videos").json()["items"]
        assert len(vids) == 2

        upd = client.post(
            "/api/tiktok/videos/batch-update",
            json={"video_ids": [vids[0]["id"]], "selection_status": "queued", "target_browser_id": "bit_102"},
        )
        assert upd.status_code == 200
        assert upd.json()["updated"] == 1

        # Export & import config JSON
        exp = client.get("/api/profiles/config/export").json()
        assert len(exp["profiles"]) == 2
        imp = client.post("/api/profiles/config/import", json=exp)
        assert imp.status_code == 200

        # Error screenshot serving
        shot = app.state.ctx.data_dirs["error_screenshots"] / "err_截图 sample.png"
        Image.new("RGB", (2, 2)).save(shot)
        shot_resp = client.get(f"/api/tasks/screenshots/{quote(shot.name)}")
        assert shot_resp.status_code == 200
        assert shot_resp.headers["content-type"] == "image/png"
        assert shot_resp.content == shot.read_bytes()
        assert client.get("/api/tasks/screenshots/missing.png").status_code == 404

        local = app.state.ctx.db.create_publish_task(
            target_browser_id="bit_101", tiktok_video_id="local:retry", source_mode="local",
        )
        task_url = f"/api/tasks/{local['id']}"
        assert client.post(f"{task_url}/cancel").json()["task"]["status"] == "cancelled"
        assert client.get("/api/tasks/history").json()["items"][0]["id"] == local["id"]
        assert client.post(f"{task_url}/retry").json()["task"]["status"] == "pending"

        # Logs & export
        logs_resp = client.get("/api/tasks/logs")
        assert logs_resp.status_code == 200
        assert len(logs_resp.json()["items"]) > 0
        assert client.get("/api/tasks/logs/export").status_code == 200

        # WebSocket initial snapshot
        with client.websocket_connect("/ws/events") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init"
            assert "stats" in init_msg["data"]
            assert "logs" in init_msg["data"]

        # Preflight readiness check
        pf = client.get("/api/settings/preflight")
        assert pf.status_code == 200
        pf_data = pf.json()
        assert pf_data["bitbrowser"]["ok"] is True
        assert pf_data["onboarding"]["total_profiles"] == 2
        assert pf_data["onboarding"]["monitored_creators"] == 1

        # Global LLM toggle syncs publish_options.llm_rewrite_enabled
        llm_upd = client.put("/api/settings", json={"llm": {"enabled": True}})
        assert llm_upd.status_code == 200
        assert llm_upd.json()["settings"]["llm"]["enabled"] is True
        assert llm_upd.json()["settings"]["publish_options"]["llm_rewrite_enabled"] is True

        # Custom PIP MP4 upload
        pip_up = client.post(
            "/api/settings/upload-pip",
            files={"file": ("my_scene.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        )
        assert pip_up.status_code == 200
        assert "my_scene" in pip_up.json()["pip_presets"]

        # Invalid non-MP4 upload rejected
        bad_up = client.post(
            "/api/settings/upload-pip",
            files={"file": ("bad.txt", b"hello", "text/plain")},
        )
        assert bad_up.status_code == 400


def test_fetch_history_reports_raw_and_filtered_counts(tmp_path: Path, monkeypatch):
    from backend.services import tiktok_service

    candidates = {
        "first": [
            {"video_id": "short", "duration": 30, "width": 1080, "height": 1920},
            {"video_id": "long", "duration": 181, "width": 1080, "height": 1920},
            {"video_id": "wide_and_long", "duration": 190, "width": 1920, "height": 1080},
        ],
        "second": [
            {"video_id": "wide", "duration": 30, "width": 1920, "height": 1080},
        ],
    }
    monkeypatch.setattr(
        tiktok_service, "_extract_via_playwright_cdp",
        lambda username, sec_uid, count, endpoint, *, cancel_event: candidates[username],
    )
    app = create_app(
        data_dir=tmp_path / "data",
        browser_adapter_factory=lambda _s: MockBitBrowserAdapter(),
    )
    app.state.ctx.db.update_settings({"shorts_vertical_only": True, "shorts_max_duration": 180})

    with TestClient(app) as client:
        profile_id = client.post("/api/profiles/sync-bitbrowser").json()["items"][0]["id"]
        response = client.post(
            "/api/tiktok/secuid/bind",
            json={
                "profile_id": profile_id,
                "creators": [
                    {"sec_uid": "MS4w_TEST_1", "username": "first"},
                    {"sec_uid": "MS4w_TEST_2", "username": "second"},
                ],
            },
        )
        assert response.status_code == 200

        payload = {"profile_id": profile_id, "count": 20}
        first = client.post("/api/tiktok/history/fetch", json=payload)
        assert first.status_code == 200
        assert first.json() == {
            "inserted": 1, "updated": 0, "fetched_raw": 4, "filtered_out": 3, "errors": [],
        }
        second = client.post("/api/tiktok/history/fetch", json=payload)
        assert second.status_code == 200
        assert second.json() == {
            "inserted": 0, "updated": 1, "fetched_raw": 4, "filtered_out": 3, "errors": [],
        }
        videos = client.get("/api/tiktok/videos").json()["items"]
        assert [video["tiktok_video_id"] for video in videos] == ["short"]

        def partial_fetch(username, sec_uid, count, endpoint, *, cancel_event):
            if username == "first":
                raise RuntimeError("creator unavailable")
            return candidates[username]

        monkeypatch.setattr(tiktok_service, "_extract_via_playwright_cdp", partial_fetch)
        monkeypatch.setattr(tiktok_service, "_extract_via_ytdlp", lambda *args, **kwargs: [])
        monkeypatch.setattr(tiktok_service, "_extract_via_web_api", lambda *args, **kwargs: [])
        partial = client.post("/api/tiktok/history/fetch", json=payload)
        assert partial.status_code == 200
        assert partial.json()["fetched_raw"] == partial.json()["filtered_out"] == 1
        assert len(partial.json()["errors"]) == 1


def test_immediate_enqueue_reports_daily_limit_and_handles_mixed_targets(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "data")
    db = app.state.ctx.db
    db.upsert_profile({"browser_id": "limited", "name": "满额窗口", "daily_total_limit": 2})
    db.upsert_profile({"browser_id": "available", "name": "可用窗口", "daily_total_limit": 1})
    db.upsert_videos(
        [
            {"video_id": "blocked-video", "target_browser_id": "limited"},
            {"video_id": "available-video", "target_browser_id": "available"},
        ],
        default_target_browser_id="",
    )
    with TestClient(app) as client:
        published = db.create_publish_task(
            target_browser_id="limited", tiktok_video_id="published-today", source_mode="realtime",
        )
        db.mark_task_published(published["id"], youtube_url="https://youtu.be/published-today")
        local = db.create_publish_task(
            target_browser_id="limited", tiktok_video_id="local:in-progress", source_mode="local",
        )
        assert db.pick_next_pending_task(set())["id"] == local["id"]
        rows = client.get("/api/tiktok/videos").json()["items"]
        ids = {row["tiktok_video_id"]: row["id"] for row in rows}

        blocked = client.post(
            "/api/tiktok/videos/enqueue", json={"video_ids": [ids["blocked-video"]], "immediate": True},
        )
        assert blocked.status_code == 400
        assert "窗口「满额窗口」已达今日发布总上限（2/2）" in blocked.json()["detail"]

        mixed = client.post(
            "/api/tiktok/videos/enqueue",
            json={"video_ids": [ids["blocked-video"], ids["available-video"]], "immediate": True},
        )
        assert mixed.status_code == 200
        assert mixed.json() == {"created": 1, "skipped": 1, "warning": blocked.json()["detail"]}
        tasks = client.get("/api/tasks/queue").json()["items"]
        assert {task["tiktok_video_id"] for task in tasks} == {"local:in-progress", "available-video"}
        videos = client.get("/api/tiktok/videos").json()["items"]
        assert {video["tiktok_video_id"]: video["selection_status"] for video in videos} == {
            "blocked-video": "unselected",
            "available-video": "queued",
        }

        queued = client.post(
            "/api/tiktok/videos/enqueue", json={"video_ids": [ids["blocked-video"]], "immediate": False},
        )
        assert queued.status_code == 200
        assert queued.json() == {"created": 1, "skipped": 0}
        assert len(client.get("/api/tasks/queue").json()["items"]) == 2


def test_windowed_mode_uvicorn_does_not_crash_when_stdio_none(tmp_path: Path, monkeypatch):
    import sys
    import uvicorn
    from backend.main import _ensure_stdio_for_windowed_mode, _uvicorn_log_config

    monkeypatch.setenv("ZIDONGBANYUN_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    _ensure_stdio_for_windowed_mode()
    assert sys.stdout is not None
    assert sys.stderr is not None

    app = create_app(data_dir=tmp_path / "data", browser_adapter_factory=lambda _s: MockBitBrowserAdapter())
    log_cfg = _uvicorn_log_config()
    assert log_cfg is None
    cfg = uvicorn.Config(app, host="127.0.0.1", port=18799, log_level="warning", log_config=log_cfg)
    assert cfg.log_config is None


def test_extract_ffmpeg_from_zip_and_tray_icon(tmp_path: Path):
    import zipfile
    from backend.main import _load_tray_image
    from backend.services.ffmpeg_installer import extract_ffmpeg_from_zip

    zpath = tmp_path / "ffmpeg-release-essentials.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("ffmpeg-7.1/README.txt", "readme")
        zf.writestr("ffmpeg-7.1/bin/ffmpeg.exe", b"MZ_FAKE_FFMPEG")
        zf.writestr("ffmpeg-7.1/bin/ffprobe.exe", b"MZ_FAKE_FFPROBE")

    out_bin = tmp_path / "tools" / "ffmpeg" / "bin"
    extracted = extract_ffmpeg_from_zip(zpath, out_bin)
    assert (out_bin / "ffmpeg.exe").read_bytes() == b"MZ_FAKE_FFMPEG"
    assert (out_bin / "ffprobe.exe").read_bytes() == b"MZ_FAKE_FFPROBE"
    assert not (out_bin / "README.txt").exists()
    assert extracted["ffmpeg"].endswith("ffmpeg.exe")

    tray_img = _load_tray_image()
    assert tray_img.size == (64, 64)


def test_dry_run_preview_and_video_stream_never_marks_published(tmp_path: Path):
    dl_file = tmp_path / "data" / "downloads" / "tt_dry1.mp4"
    proc_file = tmp_path / "data" / "processed" / "dryrun_v1_tt_dry1.mp4"

    def fake_download(video_url, tiktok_video_id, downloads_dir, **kwargs):
        downloads_dir.mkdir(parents=True, exist_ok=True)
        dl_file.write_bytes(b"\x00\x00\x00\x18ftypmp42_orig")
        return {"file_path": str(dl_file), "format_id": "play_h264", "meta": {"width": 1080, "height": 1920, "duration": 15.0}}

    def fake_dedup(src, out_path, opts, **kwargs):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42_dedup")
        return {
            "output_path": str(out_path),
            "encoder": "libx264",
            "applied_stages": ["清晰(20)", "抽帧", "画中画(2%)"],
            "output_meta": {"width": 1080, "height": 1920, "duration": 14.6},
        }

    app = create_app(
        data_dir=tmp_path / "data",
        browser_adapter_factory=lambda _s: MockBitBrowserAdapter(),
        scheduler_kwargs={"download_fn": fake_download, "dedup_fn": fake_dedup},
    )
    app.state.ctx.db.upsert_profile(
        {
            "browser_id": "bit_dry",
            "name": "Dry Profile",
            "publish_options": {"description_template": "By @{author} - {origin_title}", "append_shorts_tag": True},
        }
    )
    app.state.ctx.db.upsert_videos(
        [
            {
                "video_id": "dry_vid_1",
                "author_username": "demo_author",
                "title": "Cool flip",
                "description": "Cool flip desc",
                "video_url": "https://www.tiktok.com/@demo_author/video/dry_vid_1",
            }
        ],
        default_target_browser_id="bit_dry",
    )
    vid_pk = app.state.ctx.db.list_videos()["items"][0]["id"]

    with TestClient(app) as client:
        res = client.post(f"/api/tiktok/videos/{vid_pk}/dry-run", json={"force_dedup": True})
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["dedup_used"] is True
        assert body["final_title"] == "Cool flip #Shorts"
        assert "By @demo_author" in body["final_description"]
        assert body["encoder"] == "libx264"

        stream_resp = client.get(body["preview_url"])
        assert stream_resp.status_code == 200
        assert stream_resp.headers["content-type"] == "video/mp4"
        assert stream_resp.content == b"\x00\x00\x00\x18ftypmp42_dedup"

        # Dry-run MUST NEVER mark the video as published
        assert app.state.ctx.db.is_published("bit_dry", "dry_vid_1") is False
