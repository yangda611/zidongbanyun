"""Tests for YouTube account state classifier, metadata builder, and FastAPI REST + WebSocket endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.adapters.browser_base import BrowserAdapter, BrowserProfileInfo, BrowserSessionInfo
from backend.app import create_app
from backend.services.youtube_uploader import (
    AccountCheckResult,
    build_publish_metadata,
    classify_studio_page,
)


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
        shot = app.state.ctx.data_dirs["error_screenshots"] / "err_sample.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\n")
        shot_resp = client.get("/api/tasks/screenshots/err_sample.png")
        assert shot_resp.status_code == 200
        assert shot_resp.headers["content-type"] == "image/png"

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
