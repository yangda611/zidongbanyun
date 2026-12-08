"""Tests for TikTok watermark-free stream selection, username normalization, HTML parsing, and Shorts filter."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from backend.services.dedup_engine import MediaError
from backend.services.tiktok_service import (
    MAX_BYTES,
    _parse_user_from_html,
    filter_shorts_videos,
    normalize_tiktok_username,
    playback_format,
)


def test_playback_format_filters_watermark_and_prefers_1080p_h264_play():
    formats = [
        {
            "format_id": "download_addr-0",
            "format_note": "watermarked",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "h264",
            "width": 1080,
            "height": 1920,
            "tbr": 5000,
            "url": "https://cdn.tiktok.com/watermarked.mp4",
        },
        {
            "format_id": "bytevc1_1080p",
            "format_note": "playback",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "hevc",
            "width": 1080,
            "height": 1920,
            "tbr": 3200,
            "url": "https://cdn.tiktok.com/hevc.mp4",
        },
        {
            "format_id": "play_addr_h264_1080p",
            "format_note": "playback",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "avc1.64002a",
            "width": 1080,
            "height": 1920,
            "tbr": 2800,
            "url": "https://cdn.tiktok.com/best_h264.mp4",
        },
        {
            "format_id": "play_oversize",
            "format_note": "playback",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "avc1",
            "width": 1080,
            "height": 1920,
            "filesize": MAX_BYTES + 1024,
            "url": "https://cdn.tiktok.com/too_big.mp4",
        },
    ]
    chosen = playback_format(formats)
    assert chosen["format_id"] == "play_addr_h264_1080p"


def test_playback_format_raises_when_no_eligible_stream():
    with pytest.raises(MediaError):
        playback_format(
            [
                {
                    "format_id": "download",
                    "format_note": "watermark",
                    "ext": "mp4",
                    "acodec": "aac",
                    "vcodec": "h264",
                    "url": "https://cdn.tiktok.com/w.mp4",
                }
            ]
        )


def test_normalize_tiktok_username():
    assert normalize_tiktok_username("gossip.hot94") == "gossip.hot94"
    assert normalize_tiktok_username("@gossip.hot94") == "gossip.hot94"
    assert normalize_tiktok_username("https://www.tiktok.com/@gossip.hot94?lang=en") == "gossip.hot94"
    assert normalize_tiktok_username("tiktok.com/@creator_01/") == "creator_01"
    assert normalize_tiktok_username("   ") == ""


def test_parse_user_from_universal_rehydration_html():
    blob = {
        "__DEFAULT_SCOPE__": {
            "webapp.user-detail": {
                "userInfo": {
                    "user": {
                        "secUid": "MS4wLjABAAAA_TEST_SEC_UID_123",
                        "uniqueId": "gossip.hot94",
                        "nickname": "Gossip Hot",
                        "avatarThumb": "https://p16.tiktokcdn.com/avatar.jpeg",
                    },
                    "stats": {"videoCount": 142},
                }
            }
        }
    }
    html = f'<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob)}</script></html>'
    parsed = _parse_user_from_html(html)
    assert parsed is not None
    assert parsed["sec_uid"] == "MS4wLjABAAAA_TEST_SEC_UID_123"
    assert parsed["username"] == "gossip.hot94"
    assert parsed["video_count"] == 142


def test_filter_shorts_videos():
    items = [
        {"video_id": "1", "duration": 45, "width": 1080, "height": 1920},
        {"video_id": "2", "duration": 210, "width": 1080, "height": 1920},
        {"video_id": "3", "duration": 30, "width": 1920, "height": 1080},
    ]
    res_default = filter_shorts_videos(items, max_duration=180, vertical_only=False)
    assert [v["video_id"] for v in res_default] == ["1", "3"]

    res_vert = filter_shorts_videos(items, max_duration=60, vertical_only=True)
    assert [v["video_id"] for v in res_vert] == ["1"]


def test_fetch_creator_videos_playwright_cdp_fallback(monkeypatch):
    from backend.services import tiktok_service

    monkeypatch.setattr(tiktok_service, "_extract_via_ytdlp", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("blocked")))
    monkeypatch.setattr(tiktok_service, "_extract_via_web_api", lambda *a, **kw: [])
    monkeypatch.setattr(
        tiktok_service,
        "_extract_via_playwright_cdp",
        lambda u, s, c, ws: [{"video_id": "pw_1", "duration": 25, "width": 1080, "height": 1920}],
    )

    out = tiktok_service.fetch_creator_videos(
        username="creator",
        sec_uid="SEC_X",
        count=10,
        cdp_ws_endpoint="ws://127.0.0.1:9222/devtools/browser/1",
    )
    assert [v["video_id"] for v in out] == ["pw_1"]


@pytest.fixture
def install_cdp_page(monkeypatch):
    from playwright import async_api

    def install(page, *, request=None):
        async def new_page():
            return page

        async def connect(*args, **kwargs):
            return SimpleNamespace(
                contexts=[SimpleNamespace(new_page=new_page, request=request)],
                close=page.close,
            )

        @asynccontextmanager
        async def playwright():
            yield SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

        monkeypatch.setattr(async_api, "async_playwright", playwright)

    return install


@pytest.mark.parametrize("cold_start", [False, True], ids=["warm", "cold"])
def test_creator_cdp_waits_for_profile_then_scrolls_to_end(monkeypatch, install_cdp_page, cold_start):
    from backend.services import tiktok_service

    class ProfilePage:
        def __init__(self):
            self.url = "about:blank"
            self.mouse = SimpleNamespace(wheel=self.wheel)
            self.scrolls = 0
            self.content_reads = 0
            self.elapsed = 0.0

        def on(self, event, callback):
            assert event == "response"
            self.on_response = callback

        async def goto(self, url, *, wait_until, timeout):
            assert wait_until == "domcontentloaded"
            self.url = url
            if not cold_start:
                await self.send_page()

        async def content(self):
            self.content_reads += 1
            if self.content_reads == 1:
                raise RuntimeError("Unable to retrieve content because the page is navigating")
            if self.content_reads == 2:
                raise RuntimeError("Execution context was destroyed, most likely because of a navigation")
            if self.elapsed >= 8.0:
                await self.send_page()
            return "<html></html>"

        async def wheel(self, *args):
            assert not cold_start or self.elapsed >= 8.0
            self.scrolls += 1
            await self.send_page()

        async def send_page(self):
            async def json_response():
                start = self.scrolls * 25
                return {
                    "itemList": [{"id": str(i)} for i in range(start, start + 25)],
                    "hasMore": self.scrolls < 8,
                }

            await self.on_response(
                SimpleNamespace(url="https://www.tiktok.com/api/post/item_list/", json=json_response)
            )

        async def close(self):
            pass

    page = ProfilePage()

    async def tick(seconds):
        page.elapsed += seconds

    def unexpected_fallback(*args, **kwargs):
        pytest.fail("A hydrated CDP page should provide the list without yt-dlp")

    install_cdp_page(page)
    monkeypatch.setattr(tiktok_service.asyncio, "sleep", tick)
    monkeypatch.setattr(tiktok_service, "_extract_via_ytdlp", unexpected_fallback)
    candidates = tiktok_service.fetch_creator_video_candidates(
        username="creator", count=250, cdp_ws_endpoint="ws://localhost:9222",
    )
    assert len(candidates) == 225
    assert len({candidate["video_id"] for candidate in candidates}) == 225
    assert page.scrolls == 8
    assert (page.content_reads > 2) is cold_start


@pytest.mark.asyncio
@pytest.mark.parametrize("hydration_id", ["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE"])
async def test_resolve_sec_uid_cdp_parses_hydration_after_navigation(
    monkeypatch, install_cdp_page, hydration_id,
):
    from backend.services import tiktok_service

    user = {"secUid": "SEC_CREATOR", "uniqueId": "creator", "nickname": "Creator"}
    stats = {"videoCount": 17}
    if hydration_id == "SIGI_STATE":
        blob = {"UserModule": {"users": {"creator": user}, "stats": {"creator": stats}}}
    else:
        blob = {"__DEFAULT_SCOPE__": {"webapp.user-detail": {"userInfo": {"user": user, "stats": stats}}}}

    class ProfilePage:
        content_reads = 0

        def on(self, event, callback):
            assert event == "response"

        def remove_listener(self, event, callback):
            assert event == "response"

        async def goto(self, url, **kwargs):
            self.url = url

        async def content(self):
            self.content_reads += 1
            if self.content_reads == 1:
                raise RuntimeError("Execution context was destroyed")
            return f'<script id="{hydration_id}">{json.dumps(blob)}</script>'

        async def close(self):
            pass

    async def tick(_):
        pass

    page = ProfilePage()
    install_cdp_page(page)
    monkeypatch.setattr(tiktok_service.asyncio, "sleep", tick)

    [result] = await tiktok_service.batch_fetch_sec_uids(["creator"], cdp_ws_endpoint="ws://localhost:9222")

    assert page.content_reads == 2
    assert result["status"] == "success"
    assert result["sec_uid"] == "SEC_CREATOR"
    assert result["video_count"] == 17


def test_download_cdp_waits_for_stream_response_after_navigation(monkeypatch, install_cdp_page, tmp_path):
    from backend.services import tiktok_service

    stream_url = "https://cdn.tiktok.com/ready.mp4"
    video_bytes = b"v" * (16 * 1024)
    elapsed = 0.0

    class ProfilePage:
        def on(self, event, callback):
            assert event == "response"
            self.on_response = callback

        async def goto(self, url, **kwargs):
            self.url = url

        async def content(self):
            if elapsed < 0.5:
                raise RuntimeError("Unable to retrieve content because the page is navigating")
            if elapsed >= 8.0:
                async def json_response():
                    return {"itemList": [{"id": "123", "video": {"playAddr": stream_url}}]}

                await self.on_response(
                    SimpleNamespace(url="https://www.tiktok.com/api/post/item_list/", json=json_response)
                )
            return "<html></html>"

        async def close(self):
            pass

    async def tick(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def download(url, path, **kwargs):
        assert url == stream_url
        path.write_bytes(video_bytes)

    install_cdp_page(ProfilePage())
    monkeypatch.setattr(tiktok_service, "_stream_media_to_file", download)
    monkeypatch.setattr(tiktok_service, "verify_video_integrity", lambda *_a, **_kw: {"duration": 1.0})
    monkeypatch.setattr(tiktok_service.asyncio, "sleep", tick)
    monkeypatch.setattr(tiktok_service, "_STREAM_URL_CACHE", {})

    path = tmp_path / "captured.mp4"
    source = tiktok_service._download_via_playwright_cdp(
        "https://www.tiktok.com/@creator/video/123", "123", path, "ws://localhost:9222",
    )

    assert source == "cdp_play_addr"
    assert path.read_bytes() == video_bytes


@pytest.mark.parametrize("operation", ["list", "download"])
@pytest.mark.parametrize(
    ("page_path", "html", "message"),
    [
        ("/login", None, "跳转到登录页"),
        ("/@creator", "<title>Access Denied</title>", "页面访问受限"),
    ],
)
def test_cdp_blocked_page_returns_chinese_error_without_fallback(
    monkeypatch, install_cdp_page, tmp_path, operation, page_path, html, message,
):
    from backend.services import tiktok_service

    class BlockedPage:
        def on(self, event, callback):
            assert event == "response"

        async def goto(self, url, **kwargs):
            self.url = f"https://www.tiktok.com{page_path}"

        async def content(self):
            if html is None:
                pytest.fail("The login URL should stop the readiness wait immediately")
            return html

        async def close(self):
            pass

    def unexpected_fallback(*args, **kwargs):
        pytest.fail("An explicit login or block page should be reported immediately")

    install_cdp_page(BlockedPage())
    monkeypatch.setattr(tiktok_service, "_extract_via_ytdlp", unexpected_fallback)
    monkeypatch.setattr(tiktok_service.yt_dlp, "YoutubeDL", unexpected_fallback)
    monkeypatch.setattr(tiktok_service, "_STREAM_URL_CACHE", {})
    if operation == "list":
        with pytest.raises(tiktok_service.TikTokServiceError, match=message):
            tiktok_service.fetch_creator_video_candidates(
                username="creator", cdp_ws_endpoint="ws://localhost:9222",
            )
    else:
        monkeypatch.setattr(tiktok_service, "require_ffprobe", lambda *_: "ffprobe")
        with pytest.raises(MediaError, match=message):
            tiktok_service.download_watermark_free_video(
                "https://www.tiktok.com/@creator/video/123", "123", tmp_path, cdp_ws_endpoint="ws://localhost:9222",
            )


def test_tiktok_signer_browser_query_and_signature_order():
    import random
    from backend.services.tiktok_signer import (
        build_base_params,
        encode_browser_query,
        parse_cookie_string,
        sign_tiktok_web_query,
    )

    q = encode_browser_query([("browser_version", "5.0 (Windows)"), ("root_referer", "https://www.tiktok.com/")])
    assert q == "browser_version=5.0%20(Windows)&root_referer=https://www.tiktok.com/"

    cookies = parse_cookie_string("ttwid=abc123; msToken=tok_xyz; foo=bar=baz")
    assert cookies == {"ttwid": "abc123", "msToken": "tok_xyz", "foo": "bar=baz"}

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/148.0.0.0 Safari/537.36"
    bp = build_base_params(user_agent=ua, device_id="7715860374163834382")
    assert bp["device_id"] == "7715860374163834382"
    assert bp["browser_version"] == "5.0 (Windows)"

    signed = sign_tiktok_web_query(
        {**bp, "secUid": "", "uniqueId": "ridhztempesto"},
        ua,
        ms_token="tok_xyz",
        timestamp=1796490000,
        nonce=123456,
        nonce2=654321,
        rng=random.Random(42),
    )
    assert "&X-Dynosaur=" in signed
    assert "&msToken=tok_xyz&X-Bogus=1&X-Gnarly=" in signed
    assert signed.index("&X-Dynosaur=") < signed.index("&msToken=") < signed.index("&X-Bogus=1") < signed.index("&X-Gnarly=")


def test_fetch_sec_uid_single_uses_dtk_signed_api_first(monkeypatch):
    from backend.services import tiktok_service

    called = {}

    def fake_signed(username, **kwargs):
        called["username"] = username
        called["cookie"] = kwargs.get("cookie")
        return (
            {
                "sec_uid": "MS4wLjABAAAA_DTK_SIGNED_123",
                "username": username,
                "display_name": "Ridhz",
                "avatar_url": "https://img/a.jpg",
                "video_count": 637,
            },
            "",
        )

    monkeypatch.setattr(tiktok_service, "_fetch_user_detail_signed_api", fake_signed)
    res = tiktok_service.fetch_sec_uid_single(
        "https://www.tiktok.com/@ridhztempesto",
        cookie="ttwid=abc; msToken=tok",
    )
    assert res["status"] == "success"
    assert res["sec_uid"] == "MS4wLjABAAAA_DTK_SIGNED_123"
    assert res["video_count"] == 637
    assert called["username"] == "ridhztempesto"


def test_download_watermark_free_reuses_valid_local_cache(monkeypatch, tmp_path):
    from backend.services import tiktok_service

    cached = tmp_path / "tt_7715505661567667464.mp4"
    cached.write_bytes(b"0" * (32 * 1024))
    monkeypatch.setattr(tiktok_service, "require_ffprobe", lambda *_: "ffprobe")
    monkeypatch.setattr(
        tiktok_service,
        "verify_video_integrity",
        lambda path, **_kw: {"duration": 25.0, "width": 1080, "height": 1920},
    )
    monkeypatch.setattr(
        tiktok_service,
        "_download_via_playwright_cdp",
        lambda *_a, **_kw: pytest.fail("Should reuse valid local cache without hitting CDP"),
    )

    res = tiktok_service.download_watermark_free_video(
        "https://www.tiktok.com/@4ltc1/video/7715505661567667464",
        "7715505661567667464",
        tmp_path,
        cdp_ws_endpoint="ws://localhost:9222",
    )
    assert res["format_id"] == "local_cache"
    assert res["file_path"] == str(cached)


def test_failed_backlog_video_not_auto_redispatched(tmp_path):
    from backend.db.database import Database

    db = Database(tmp_path / "test.db")
    db.upsert_profile({"browser_id": "acc_1", "name": "Test1"})
    db.upsert_videos(
        [
            {"video_id": "v1", "title": "First", "create_time": 200},
            {"video_id": "v2", "title": "Second", "create_time": 100},
        ],
        default_target_browser_id="acc_1",
        default_selection_status="queued",
    )
    v_first = db.get_next_queued_backlog_video("acc_1")
    assert v_first["tiktok_video_id"] == "v1"
    task = db.create_publish_task(
        target_browser_id="acc_1",
        tiktok_video_id="v1",
        source_mode="backlog",
        title="First",
        max_retries=0,
    )
    db.mark_task_failed(task["id"], error_message="boom", retry_count=0, requeue=False)

    # Next backlog pick must skip failed v1 and pick v2 instead of looping duplicate tasks
    v_next = db.get_next_queued_backlog_video("acc_1")
    assert v_next["tiktok_video_id"] == "v2"
