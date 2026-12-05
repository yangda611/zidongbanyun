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

    async def open_profile(self, browser_id: str, args: list[str] | None = None) -> BrowserSessionInfo:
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
