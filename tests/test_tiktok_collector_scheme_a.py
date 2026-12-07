"""Tests for Scheme A+ TikTok collector: warm single-tab in-page fetch, msToken readiness,
4-category outcome classification, dedicated collector setting, cooldown/failover,
yt-dlp/web_api fallback hardening, and one-click access readiness check."""

from __future__ import annotations

import json
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import DEFAULT_SETTINGS
from backend.services import tiktok_service

VALID_SEC_UID_64 = "MS4wLjABAAAA" + ("aB1_" * 16)
assert len(VALID_SEC_UID_64) == 12 + 64


@pytest.fixture(autouse=True)
def _clean_cooldowns_and_cache():
    tiktok_service.reset_collector_cooldowns()
    with tiktok_service._STREAM_URL_LOCK:
        tiktok_service._STREAM_URL_CACHE.clear()
    yield
    tiktok_service.reset_collector_cooldowns()
    with tiktok_service._STREAM_URL_LOCK:
        tiktok_service._STREAM_URL_CACHE.clear()


class _FakeWarmPage:
    """Simulated Playwright Page supporting evaluate, route, goto, cookies and optional tagging."""

    def __init__(
        self,
        context: "_FakeWarmContext",
        *,
        url: str = "about:blank",
        tagged: bool = False,
        fetch_handler=None,
        state_factory=None,
        goto_hook=None,
        html_content: str = "<html></html>",
    ):
        self._ctx = context
        self.url = url
        self.tagged = tagged
        self._fetch_handler = fetch_handler
        self._state_factory = state_factory
        self._goto_hook = goto_hook
        self._html_content = html_content
        self.closed = False
        self.goto_calls: list[str] = []
        self.fetch_urls: list[str] = []
        self.route_handler = None
        self.listeners: dict[str, list[Any]] = {}
        self.mouse = SimpleNamespace(wheel=self._wheel)
        self.paused_videos = False

    def is_closed(self) -> bool:
        return self.closed

    def on(self, event: str, cb: Any) -> None:
        self.listeners.setdefault(event, []).append(cb)

    def remove_listener(self, event: str, cb: Any) -> None:
        if event in self.listeners and cb in self.listeners[event]:
            self.listeners[event].remove(cb)

    async def route(self, pattern: str, handler: Any) -> None:
        assert pattern == "**/*"
        self.route_handler = handler

    async def goto(self, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 20000) -> None:
        self.goto_calls.append(url)
        self.url = url
        if self._goto_hook is not None:
            await self._goto_hook(self, url)

    async def content(self) -> str:
        return self._html_content

    async def _wheel(self, dx: int, dy: int) -> None:
        return None

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if "Boolean(window.__t2yCollectorTab)" in script:
            return self.tagged
        if "window.__t2yCollectorTab = true" in script:
            self.tagged = True
            return None
        if "querySelectorAll('video')" in script:
            self.paused_videos = True
            return None
        if "sdkPatched" in script:
            if self._state_factory is not None:
                return self._state_factory(self)
            return {
                "sdkPatched": True,
                "isCaptcha": False,
                "userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/148.0.0.0 Safari/537.36",
                "language": "en-GB",
                "timezone": "Europe/London",
                "screenWidth": 1440,
                "screenHeight": 900,
                "deviceId": "7715860374163834382",
                "title": "TikTok - Make Your Day",
                "url": self.url,
            }
        if "window.fetch(arg.url" in script:
            url = str((arg or {}).get("url") or "")
            self.fetch_urls.append(url)
            if self._fetch_handler is not None:
                return await self._fetch_handler(url, arg)
            return {
                "ok": False,
                "status": 200,
                "url": url,
                "redirected": False,
                "tt_orcas_res": "",
                "text": "",
                "error": "",
                "aborted": False,
            }
        raise AssertionError(f"Unexpected evaluate script: {script[:80]}")

    async def close(self) -> None:
        self.closed = True
        if self in self._ctx.pages:
            self._ctx.pages.remove(self)


class _FakeWarmContext:
    def __init__(self, *, cookie_factory=None, page_factory=None):
        self.pages: list[_FakeWarmPage] = []
        self._cookie_factory = cookie_factory
        self._page_factory = page_factory
        self.new_page_count = 0

    async def cookies(self, urls=None) -> list[dict[str, Any]]:
        if self._cookie_factory is not None:
            return self._cookie_factory()
        return [
            {"name": "msToken", "value": "m" * 152, "domain": ".tiktok.com"},
            {"name": "ttwid", "value": "tw_123", "domain": ".tiktok.com"},
        ]

    async def new_page(self) -> _FakeWarmPage:
        self.new_page_count += 1
        if self._page_factory is not None:
            page = self._page_factory(self, self.new_page_count)
        else:
            page = _FakeWarmPage(self)
        self.pages.append(page)
        return page


def _install_fake_playwright(monkeypatch, context_by_ws: dict[str, _FakeWarmContext] | _FakeWarmContext):
    from playwright import async_api

    async def connect(ws_url, **kwargs):
        ctx = context_by_ws[ws_url] if isinstance(context_by_ws, dict) else context_by_ws

        async def disconnect():
            # CDP browser.close() detaches without closing Chromium pages.
            return None

        return SimpleNamespace(contexts=[ctx], close=disconnect)

    @asynccontextmanager
    async def _pw():
        yield SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

    monkeypatch.setattr(async_api, "async_playwright", _pw)


# ---------------------------------------------------------------------------
# 1. Settings persistence & default
# ---------------------------------------------------------------------------

def test_collector_browser_id_setting_default_and_trim(tmp_path):
    assert DEFAULT_SETTINGS["tiktok_collector_browser_id"] == ""
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        r = client.get("/api/settings")
        assert r.status_code == 200
        assert r.json()["settings"]["tiktok_collector_browser_id"] == ""

        r2 = client.put("/api/settings", json={"tiktok_collector_browser_id": "  bid_collector_01  "})
        assert r2.status_code == 200
        assert r2.json()["settings"]["tiktok_collector_browser_id"] == "bid_collector_01"

        r3 = client.put("/api/settings", json={"tiktok_collector_browser_id": "   "})
        assert r3.status_code == 200
        assert r3.json()["settings"]["tiktok_collector_browser_id"] == ""


# ---------------------------------------------------------------------------
# 2. Cooldown registry & open_bitbrowser_cdp_session selection priority
# ---------------------------------------------------------------------------

def test_cooldown_registry_lifecycle(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tiktok_service.time, "monotonic", lambda: now[0])

    assert not tiktok_service.is_collector_profile_cooling("win1")
    dur = tiktok_service.mark_collector_profile_cooldown("win1", "captcha", category="risk_control")
    assert dur == tiktok_service.COLLECTOR_COOLDOWN_RISK_SECONDS
    assert tiktok_service.is_collector_profile_cooling("win1")
    info = tiktok_service.get_collector_profile_cooldown("win1")
    assert info is not None and info["reason"] == "captcha" and info["category"] == "risk_control"

    now[0] += dur + 1.0
    assert not tiktok_service.is_collector_profile_cooling("win1")
    assert tiktok_service.get_collector_profile_cooldown("win1") is None

    tiktok_service.mark_collector_profile_cooldown("win2", "timeout", category="network_error", seconds=45)
    assert tiktok_service.is_collector_profile_cooling("win2")
    tiktok_service.clear_collector_profile_cooldown("win2")
    assert not tiktok_service.is_collector_profile_cooling("win2")


class _MockBitAdapter:
    def __init__(self, *, alive=None, profiles=None, reachable=True, default_headless=False):
        self.alive = list(alive or [])
        self.profiles = list(profiles or [])
        self.reachable = reachable
        self.default_headless = default_headless
        self.opened: list[str] = []
        self.closed: list[str] = []
        self.list_profiles_calls = 0

    async def is_api_reachable(self, timeout: float = 2.0) -> bool:
        return self.reachable

    async def list_alive_profile_ids(self) -> list[str]:
        return list(self.alive)

    async def list_profiles(self, page_size: int = 20):
        self.list_profiles_calls += 1
        return [SimpleNamespace(browser_id=b) for b in self.profiles]

    async def open_profile(self, bid: str):
        self.opened.append(bid)
        return SimpleNamespace(ws_endpoint=f"ws://127.0.0.1:9222/{bid}")

    async def close_profile(self, bid: str):
        self.closed.append(bid)


@pytest.mark.asyncio
async def test_open_bitbrowser_cdp_session_selection_and_cooldown():
    # Dedicated preferred_browser_id strictly beats an unrelated alive YouTube window
    adapter = _MockBitAdapter(alive=["yt_open"], profiles=["yt_open", "dedicated_tt"], default_headless=False)
    selected: list[str] = []
    async with tiktok_service.open_bitbrowser_cdp_session(
        adapter,
        candidate_profile_ids=["yt_open"],
        preferred_browser_id="dedicated_tt",
        on_selected=selected.append,
    ) as ws:
        assert ws == "ws://127.0.0.1:9222/dedicated_tt"
    assert selected == ["dedicated_tt"]
    assert adapter.closed == ["dedicated_tt"]  # opened_by_us was True and non-headless

    # If preferred_browser_id is already alive, do NOT close it on exit
    adapter_alive = _MockBitAdapter(alive=["dedicated_tt", "yt_open"], default_headless=False)
    async with tiktok_service.open_bitbrowser_cdp_session(
        adapter_alive,
        preferred_browser_id="dedicated_tt",
    ) as ws:
        assert ws == "ws://127.0.0.1:9222/dedicated_tt"
    assert adapter_alive.closed == []

    # Auto mode demotes cooling window behind healthy candidate
    tiktok_service.mark_collector_profile_cooldown("win_a", "login_redirect")
    adapter_cool = _MockBitAdapter(alive=["win_a"], profiles=["win_a", "win_b"], default_headless=True)
    async with tiktok_service.open_bitbrowser_cdp_session(
        adapter_cool,
        candidate_profile_ids=["win_a", "win_b"],
    ) as ws:
        assert ws == "ws://127.0.0.1:9222/win_b"
    assert adapter_cool.list_profiles_calls == 0  # win_b already healthy

    # exclude_browser_ids skips just-failed window
    adapter_ex = _MockBitAdapter(alive=["win_a", "win_b"], default_headless=True)
    async with tiktok_service.open_bitbrowser_cdp_session(
        adapter_ex,
        candidate_profile_ids=["win_a", "win_b", "win_c"],
        exclude_browser_ids={"win_a", "win_b"},
    ) as ws:
        assert ws == "ws://127.0.0.1:9222/win_c"

    # When ALL windows are cooling, still pick first instead of deadlocking
    tiktok_service.mark_collector_profile_cooldown("win_b", "captcha")
    adapter_all_cool = _MockBitAdapter(alive=["win_a"], profiles=["win_a", "win_b"], default_headless=True)
    async with tiktok_service.open_bitbrowser_cdp_session(
        adapter_all_cool,
        candidate_profile_ids=["win_a", "win_b"],
    ) as ws:
        assert ws == "ws://127.0.0.1:9222/win_a"


# ---------------------------------------------------------------------------
# 3. 4-category outcome classification
# ---------------------------------------------------------------------------

def test_classify_tiktok_outcome_categories_and_no_caption_false_positive():
    assert tiktok_service.classify_tiktok_outcome(
        status_code=200,
        payload={
            "statusCode": 0,
            "itemList": [{"id": "1", "desc": "funny captcha verify to continue joke!"}],
        },
        body_text='{"statusCode":0,"itemList":[{"id":"1","desc":"funny captcha verify to continue joke!"}]}',
    )["category"] == "ok"

    assert tiktok_service.classify_tiktok_outcome(status_code=404)["category"] == "business_error"
    for code in (10202, 10221, 10222):
        res = tiktok_service.classify_tiktok_outcome(status_code=200, payload={"statusCode": code})
        assert res["category"] == "business_error"

    for code in (10000, 10101, 2483):
        res = tiktok_service.classify_tiktok_outcome(status_code=200, payload={"statusCode": code})
        assert res["category"] == "risk_control"

    login_proxy = tiktok_service.classify_tiktok_outcome(
        status_code=200,
        final_url="https://www.tiktok.com/login?enter_method=mandatory",
        proxy_used=True,
    )
    assert login_proxy["category"] == "risk_control"
    assert "当前代理 IP" in login_proxy["message"]

    login_direct = tiktok_service.classify_tiktok_outcome(
        status_code=200,
        final_url="https://www.tiktok.com/login",
        proxy_used=False,
    )
    assert login_direct["category"] == "risk_control"
    assert "当前直连 IP" in login_direct["message"]

    orcas = tiktok_service.classify_tiktok_outcome(
        status_code=200,
        headers={"tt_orcas_res": "1"},
        body_text="",
    )
    assert orcas["category"] == "risk_control"
    assert orcas["reason"] == "tt_orcas_res"

    for st in (403, 429):
        assert tiktok_service.classify_tiktok_outcome(status_code=st)["category"] == "risk_control"
    for st in (407, 502, 504):
        assert tiktok_service.classify_tiktok_outcome(status_code=st)["category"] == "network_error"

    assert tiktok_service.classify_tiktok_outcome(exc=TimeoutError("slow"))["category"] == "network_error"
    assert tiktok_service.classify_tiktok_outcome(
        status_code=200,
        body_text='<div id="captcha_container" class="secsdk-captcha-wrapper"></div>',
    )["category"] == "risk_control"


# ---------------------------------------------------------------------------
# 4. Warm tab reuse, resource blocking, msToken >= 144 polling, captcha detection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_warm_tab_reuse_resource_blocker_and_mstoken_polling(monkeypatch):
    cookie_polls = {"n": 0}

    def cookie_factory():
        cookie_polls["n"] += 1
        # First 2 polls return TikTok's 128-char bootstrap token, 3rd returns 152-char real SDK token.
        tok = "a" * (128 if cookie_polls["n"] < 3 else 152)
        return [
            {"name": "msToken", "value": tok, "domain": ".tiktok.com"},
            {"name": "ttwid", "value": "tw_ok", "domain": ".tiktok.com"},
        ]

    ctx = _FakeWarmContext(cookie_factory=cookie_factory)

    async def fast_sleep(_):
        return None

    monkeypatch.setattr(tiktok_service.asyncio, "sleep", fast_sleep)

    ws = "ws://127.0.0.1:9222/warm_reuse"
    page1, meta1 = await tiktok_service._acquire_warm_collector_tab(ctx, ws, ready_timeout=10.0)
    assert page1 is not None
    assert page1.tagged is True
    assert page1.paused_videos is True
    assert ctx.new_page_count == 1
    assert cookie_polls["n"] == 3
    assert meta1["ready"] is True
    assert meta1["ms_token_len"] == 152
    assert meta1["ms_token_ok"] is True
    assert meta1["reused"] is False

    # Verify resource blocker aborts ONLY image/media/font and continues document/script/xhr/fetch
    assert page1.route_handler is not None
    events: list[tuple[str, str]] = []
    for rtype in ("image", "media", "font", "document", "script", "stylesheet", "xhr", "fetch"):
        async def _abort(rt=rtype):
            events.append((rt, "abort"))

        async def _cont(rt=rtype):
            events.append((rt, "continue"))

        await page1.route_handler(
            SimpleNamespace(request=SimpleNamespace(resource_type=rtype), abort=_abort, continue_=_cont)
        )
    assert dict(events) == {
        "image": "abort",
        "media": "abort",
        "font": "abort",
        "document": "continue",
        "script": "continue",
        "stylesheet": "continue",
        "xhr": "continue",
        "fetch": "continue",
    }

    # Second acquisition reuses the SAME live tab with zero new goto calls
    page2, meta2 = await tiktok_service._acquire_warm_collector_tab(ctx, ws, ready_timeout=10.0)
    assert page2 is page1
    assert ctx.new_page_count == 1
    assert len(page1.goto_calls) == 1
    assert meta2["reused"] is True


@pytest.mark.asyncio
async def test_warm_tab_captcha_dom_closes_tab_and_raises():
    def state_factory(page):
        return {
            "sdkPatched": False,
            "isCaptcha": True,
            "title": "TikTok",
            "url": page.url,
        }

    ctx = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, state_factory=state_factory))
    with pytest.raises(tiktok_service._TikTokPageBlocked, match="验证码"):
        await tiktok_service._acquire_warm_collector_tab(ctx, "ws://127.0.0.1:9222/cap", ready_timeout=2.0)
    assert ctx.pages == []  # failed/captcha tab was closed and discarded


# ---------------------------------------------------------------------------
# 5. In-page window.fetch for secUid (happy path, 10202, tt_orcas_res fallback)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_in_page_secuid_fetch_no_manual_sig_business_and_soft_fallback(monkeypatch):
    seen_urls: list[str] = []
    fallback_nav_urls: list[str] = []

    async def fetch_handler(url: str, arg: Any):
        seen_urls.append(url)
        # Must NOT append manual fake signatures; native webmssdk owns signing.
        for forbidden in ("X-Dynosaur=", "X-Gnarly=", "X-Bogus="):
            assert forbidden not in url
        if "uniqueId=alice" in url:
            body = {
                "statusCode": 0,
                "userInfo": {
                    "user": {"secUid": "SEC_ALICE", "uniqueId": "alice", "nickname": "Alice"},
                    "stats": {"videoCount": 42},
                },
            }
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}
        if "uniqueId=ghost" in url:
            body = {"statusCode": 10202}
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}
        if "uniqueId=softmiss" in url:
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "1", "text": "", "error": "", "aborted": False}
        raise AssertionError(url)

    def page_factory(c, n):
        if n == 1:
            return _FakeWarmPage(c, fetch_handler=fetch_handler)
        blob = {
            "__DEFAULT_SCOPE__": {
                "webapp.user-detail": {
                    "userInfo": {
                        "user": {"secUid": "SEC_SOFT", "uniqueId": "softmiss", "nickname": "Soft"},
                        "stats": {"videoCount": 7},
                    }
                }
            }
        }

        async def goto_hook(pg, url):
            fallback_nav_urls.append(url)

        return _FakeWarmPage(
            c,
            goto_hook=goto_hook,
            html_content=f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob)}</script>',
        )

    ctx = _FakeWarmContext(page_factory=page_factory)
    _install_fake_playwright(monkeypatch, ctx)

    # Ensure HTTP fallback is NOT invoked for any of these 3 (alice=in-page ok, ghost=10202 terminal, softmiss=full-page fallback ok)
    monkeypatch.setattr(
        tiktok_service,
        "fetch_sec_uid_single",
        lambda *a, **kw: pytest.fail("HTTP fallback should not run when CDP resolved all items"),
    )

    diag: dict[str, Any] = {}
    res = await tiktok_service.batch_fetch_sec_uids(
        ["@alice", "@ghost", "@softmiss"],
        cdp_ws_endpoint="ws://127.0.0.1:9222/sec",
        concurrency=3,
        cdp_diagnostics=diag,
    )
    by_user = {r["username"]: r for r in res}
    assert by_user["alice"]["status"] == "success"
    assert by_user["alice"]["sec_uid"] == "SEC_ALICE"
    assert by_user["alice"]["video_count"] == 42
    assert by_user["ghost"]["status"] == "failed"
    assert "10202" in by_user["ghost"]["error"]
    assert by_user["softmiss"]["status"] == "success"
    assert by_user["softmiss"]["sec_uid"] == "SEC_SOFT"
    assert fallback_nav_urls == ["https://www.tiktok.com/@softmiss"]
    assert diag.get("in_page_hits") == 1
    assert len(ctx.pages) == 1 and ctx.pages[0].tagged is True  # warm tab kept alive, fallback tab closed


# ---------------------------------------------------------------------------
# 6. In-page window.fetch for creator video list (pagination, resolve sec_uid, cache, 10202)
# ---------------------------------------------------------------------------

def test_in_page_creator_video_list_pagination_and_stream_cache(monkeypatch):
    async def fetch_handler(url: str, arg: Any):
        if "/api/user/detail/" in url:
            body = {
                "statusCode": 0,
                "userInfo": {"user": {"secUid": VALID_SEC_UID_64, "uniqueId": "maker"}, "stats": {"videoCount": 3}},
            }
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}
        if "/api/post/item_list/" in url and "cursor=0" in url:
            body = {
                "statusCode": 0,
                "hasMore": True,
                "cursor": "c2",
                "itemList": [
                    {
                        "id": "101",
                        "desc": "first video",
                        "author": {"uniqueId": "maker"},
                        "video": {"duration": 15, "width": 1080, "height": 1920, "playAddr": "https://cdn.tiktok.com/101.mp4"},
                        "stats": {"playCount": 1000, "diggCount": 50},
                    }
                ],
            }
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}
        if "/api/post/item_list/" in url and "cursor=c2" in url:
            body = {
                "statusCode": 0,
                "hasMore": False,
                "cursor": "c2",
                "itemList": [
                    {
                        "id": "102",
                        "desc": "second video",
                        "author": {"uniqueId": "maker"},
                        "video": {"duration": 22, "width": 1080, "height": 1920, "playAddr": "https://cdn.tiktok.com/102.mp4"},
                        "stats": {"playCount": 2000, "diggCount": 80},
                    }
                ],
            }
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}
        raise AssertionError(url)

    ctx = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=fetch_handler))
    _install_fake_playwright(monkeypatch, ctx)
    monkeypatch.setattr(tiktok_service, "_extract_via_ytdlp", lambda *a, **kw: pytest.fail("yt-dlp must not run"))

    items = tiktok_service.fetch_creator_video_candidates(
        username="maker",
        sec_uid="",
        count=20,
        cdp_ws_endpoint="ws://127.0.0.1:9222/posts",
    )
    assert [i["video_id"] for i in items] == ["101", "102"]
    assert items[0]["sec_uid"] == VALID_SEC_UID_64
    assert tiktok_service._get_cached_stream_urls("101") == ["https://cdn.tiktok.com/101.mp4"]
    assert tiktok_service._get_cached_stream_urls("102") == ["https://cdn.tiktok.com/102.mp4"]


def test_in_page_creator_video_list_business_error_stops_ytdlp(monkeypatch):
    async def fetch_handler(url: str, arg: Any):
        return {
            "ok": True,
            "status": 200,
            "url": url,
            "redirected": False,
            "tt_orcas_res": "",
            "text": json.dumps({"statusCode": 10202}),
            "error": "",
            "aborted": False,
        }

    ctx = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=fetch_handler))
    _install_fake_playwright(monkeypatch, ctx)
    monkeypatch.setattr(tiktok_service, "_extract_via_ytdlp", lambda *a, **kw: pytest.fail("yt-dlp must not run on 10202"))

    with pytest.raises(tiktok_service.TikTokServiceError, match="10202"):
        tiktok_service.fetch_creator_video_candidates(
            username="gone",
            sec_uid=VALID_SEC_UID_64,
            count=10,
            cdp_ws_endpoint="ws://127.0.0.1:9222/gone",
        )


def test_in_page_creator_video_list_empty_body_falls_back_to_full_page(monkeypatch):
    async def empty_fetch(url: str, arg: Any):
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "1", "text": "", "error": "", "aborted": False}

    def page_factory(c, n):
        if n == 1:
            return _FakeWarmPage(c, fetch_handler=empty_fetch)

        async def goto_hook(pg, url):
            async def _json():
                return {"itemList": [{"id": "777", "desc": "from page"}], "hasMore": False}

            for cb in pg.listeners.get("response", []):
                await cb(SimpleNamespace(url="https://www.tiktok.com/api/post/item_list/", json=_json))

        return _FakeWarmPage(c, goto_hook=goto_hook)

    ctx = _FakeWarmContext(page_factory=page_factory)
    _install_fake_playwright(monkeypatch, ctx)

    items = tiktok_service.fetch_creator_video_candidates(
        username="creator",
        sec_uid=VALID_SEC_UID_64,
        count=10,
        cdp_ws_endpoint="ws://127.0.0.1:9222/fb",
    )
    assert [i["video_id"] for i in items] == ["777"]


# ---------------------------------------------------------------------------
# 7. Multi-window failover (auto mode capped at 2 vs strict dedicated window)
# ---------------------------------------------------------------------------

def test_secuid_route_auto_failover_switches_once_and_strict_preferred_does_not(tmp_path, monkeypatch):
    adapter = _MockBitAdapter(alive=["w1"], profiles=["w1", "w2", "w3"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)

    async def goto_login(pg, url):
        pg.url = "https://www.tiktok.com/login?enter_method=mandatory"

    async def ok_fetch(url: str, arg: Any):
        body = {
            "statusCode": 0,
            "userInfo": {"user": {"secUid": "SEC_OK_W2", "uniqueId": "demo"}, "stats": {"videoCount": 9}},
        }
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}

    ctx_w1 = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, goto_hook=goto_login))
    ctx_w2 = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=ok_fetch))
    _install_fake_playwright(
        monkeypatch,
        {
            "ws://127.0.0.1:9222/w1": ctx_w1,
            "ws://127.0.0.1:9222/w2": ctx_w2,
        },
    )

    with TestClient(app) as client:
        client.post("/api/profiles", json={"browser_id": "w1", "name": "Win1"})
        client.post("/api/profiles", json={"browser_id": "w2", "name": "Win2"})
        client.post("/api/profiles", json={"browser_id": "w3", "name": "Win3"})

        # Auto mode: w1 hits login wall -> cooled -> switches to w2 -> succeeds
        r = client.post("/api/tiktok/secuid/batch", json={"inputs": ["@demo"], "concurrency": 2})
        assert r.status_code == 200
        data = r.json()
        assert data["success_count"] == 1
        assert data["items"][0]["sec_uid"] == "SEC_OK_W2"
        assert adapter.opened == ["w1", "w2"]
        assert tiktok_service.is_collector_profile_cooling("w1")
        assert not tiktok_service.is_collector_profile_cooling("w2")

        # Strict dedicated mode: pinned to w1 -> must NOT open w2 or w3
        tiktok_service.reset_collector_cooldowns()
        adapter.opened.clear()
        client.put("/api/settings", json={"tiktok_collector_browser_id": "w1"})
        r2 = client.post("/api/tiktok/secuid/batch", json={"inputs": ["@demo"], "concurrency": 2})
        assert r2.status_code == 200
        assert r2.json()["success_count"] == 0
        assert adapter.opened == ["w1"]


@pytest.mark.asyncio
async def test_scheduler_poll_auto_failover_capped_at_2_windows(tmp_path, monkeypatch):
    adapter = _MockBitAdapter(alive=["w1"], profiles=["w1", "w2", "w3"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)
    ctx = app.state.ctx
    p1 = ctx.db.upsert_profile({"browser_id": "w1", "name": "W1"})
    ctx.db.upsert_profile({"browser_id": "w2", "name": "W2"})
    ctx.db.upsert_profile({"browser_id": "w3", "name": "W3"})
    ctx.db.bind_creators_to_profile(p1["id"], [{"sec_uid": VALID_SEC_UID_64, "username": "maker"}])

    ws_calls: list[str] = []

    def fake_cdp(username, sec_uid, count, ws):
        ws_calls.append(ws)
        if ws.endswith("/w1"):
            raise tiktok_service._TikTokPageBlocked("TikTok 弹出滑块/图形验证码", reason="captcha")
        if ws.endswith("/w2"):
            return [
                {
                    "video_id": "9001",
                    "sec_uid": sec_uid,
                    "author_username": username,
                    "title": "hello",
                    "description": "hello",
                    "duration": 12.0,
                    "width": 1080,
                    "height": 1920,
                    "create_time": 1796600000,
                    "play_count": 500,
                    "digg_count": 20,
                    "cover_url": "",
                    "video_url": f"https://www.tiktok.com/@{username}/video/9001",
                }
            ]
        pytest.fail("Should never open a 3rd window")

    monkeypatch.setattr(tiktok_service, "_extract_via_playwright_cdp", fake_cdp)
    summary = await ctx.scheduler.poll_all_creators_once()
    assert summary["errors"] == 0
    assert summary["baselines_set"] == 1
    assert ws_calls == ["ws://127.0.0.1:9222/w1", "ws://127.0.0.1:9222/w2"]
    assert tiktok_service.is_collector_profile_cooling("w1")

    # Also verify cap at 2 when BOTH w1 and w2 fail (never touches w3)
    tiktok_service.reset_collector_cooldowns()
    adapter.opened.clear()
    ws_calls.clear()

    def always_blocked(username, sec_uid, count, ws):
        ws_calls.append(ws)
        raise tiktok_service._TikTokPageBlocked("TikTok 跳转到登录页", reason="login_redirect")

    monkeypatch.setattr(tiktok_service, "_extract_via_playwright_cdp", always_blocked)
    summary2 = await ctx.scheduler.poll_all_creators_once()
    assert summary2["errors"] == 1
    assert len(adapter.opened) == 2
    assert "w3" not in adapter.opened


# ---------------------------------------------------------------------------
# 8. yt-dlp & web_api fallback hardening + proxy/direct login wording
# ---------------------------------------------------------------------------

def test_ytdlp_uses_tiktokuser_secuid_socks5h_and_no_duplicate_retry(monkeypatch):
    seen_opts: list[dict[str, Any]] = []
    seen_urls: list[str] = []

    class FakeYDL:
        def __init__(self, opts):
            seen_opts.append(dict(opts))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            seen_urls.append(url)
            raise RuntimeError(
                "ERROR: [tiktok:user] demo: Unable to extract secondary user ID via socks5://alice:s3cr3t@127.0.0.1:10808"
            )

    monkeypatch.setattr(tiktok_service.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(tiktok_service, "_extract_via_web_api", lambda *a, **kw: [])
    monkeypatch.setattr(tiktok_service, "validate_proxy_runtime", lambda p: None)

    with pytest.raises(tiktok_service.TikTokServiceError) as exc_info:
        tiktok_service.fetch_creator_video_candidates(
            username="demo",
            sec_uid=VALID_SEC_UID_64,
            count=10,
            proxy_url="socks5://alice:s3cr3t@127.0.0.1:10808",
        )
    # Must NOT retry a second time on deterministic "Unable to extract secondary user ID"
    assert len(seen_urls) == 1
    assert seen_urls[0] == f"tiktokuser:{VALID_SEC_UID_64}"
    assert seen_opts[0]["proxy"] == "socks5h://alice:s3cr3t@127.0.0.1:10808"
    msg = str(exc_info.value)
    assert "s3cr3t" not in msg
    assert msg.count("Unable to extract secondary user ID") == 1


def test_extract_via_web_api_sets_trust_env_false(monkeypatch):
    captured_kwargs: dict[str, Any] = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)
            self._cookies = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url):
            return SimpleNamespace(status_code=200, text="", headers={"tt_orcas_res": "1"}, url=url)

    monkeypatch.setattr(tiktok_service.httpx, "Client", FakeClient)
    out = tiktok_service._extract_via_web_api("demo", VALID_SEC_UID_64, 10, proxy_url="http://127.0.0.1:7897")
    assert out == []
    assert captured_kwargs["trust_env"] is False
    assert captured_kwargs["proxy"] == "http://127.0.0.1:7897"


def test_fetch_sec_uid_single_distinguishes_proxy_vs_direct_login_message(monkeypatch):
    monkeypatch.setattr(tiktok_service, "_fetch_user_detail_signed_api", lambda *a, **kw: (None, ""))

    class NoOpYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return None

    monkeypatch.setattr(tiktok_service.yt_dlp, "YoutubeDL", NoOpYDL)

    class LoginRespClient:
        def get(self, url, **kwargs):
            return SimpleNamespace(
                status_code=200,
                text="<html><body>Login</body></html>",
                url="https://www.tiktok.com/login?enter_method=mandatory",
                cookies={},
                raise_for_status=lambda: None,
            )

    direct_res = tiktok_service.fetch_sec_uid_single("@demo", proxy_url="", client=LoginRespClient())
    assert direct_res["status"] == "failed"
    assert "当前直连 IP" in direct_res["error"]

    proxy_res = tiktok_service.fetch_sec_uid_single("@demo", proxy_url="http://127.0.0.1:7897", client=LoginRespClient())
    assert proxy_res["status"] == "failed"
    assert "当前代理 IP" in proxy_res["error"]

    class CaptchaRespClient:
        def get(self, url, **kwargs):
            return SimpleNamespace(
                status_code=200,
                text='<div id="captcha_container" class="secsdk-captcha-wrapper"></div>',
                url="https://www.tiktok.com/@demo",
                cookies={},
                raise_for_status=lambda: None,
            )

    cap_res = tiktok_service.fetch_sec_uid_single("@demo", proxy_url="", client=CaptchaRespClient())
    assert cap_res["status"] == "failed"
    assert "验证码" in cap_res["error"]
    assert "name 'html'" not in cap_res["error"]


def test_review_regressions_business_error_at_password_chromium_failover_and_empty_json():
    # _parse_user_from_html raises _TikTokBusinessError (not _TikTokPageBlocked) on 10202/10222
    blob_10202 = {"__DEFAULT_SCOPE__": {"webapp.user-detail": {"statusCode": 10202}}}
    html_10202 = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob_10202)}</script>'
    with pytest.raises(tiktok_service._TikTokBusinessError, match="10202"):
        tiktok_service._parse_user_from_html(html_10202, structured_only=True)

    # Empty {} or unknown non-zero statusCode on HTTP 200 is "unknown", not "ok"
    assert tiktok_service.classify_tiktok_outcome(status_code=200, payload={})["category"] == "unknown"
    assert tiktok_service.classify_tiktok_outcome(status_code=200, payload={"statusCode": 10002})["category"] == "unknown"

    # Chromium proxy errors trigger failover with network_error
    for err in (
        "获取博主作品列表失败: playwright_cdp: Page.goto: net::ERR_PROXY_CONNECTION_FAILED",
        "获取博主作品列表失败: playwright_cdp: Page.goto: net::ERR_TIMED_OUT",
        "获取博主作品列表失败: playwright_cdp: Target page, context or browser has been closed",
    ):
        ok_fo, cat = tiktok_service.is_collector_failover_error(tiktok_service.TikTokServiceError(err))
        assert ok_fo is True and cat == "network_error"

    # Password with '@' and whitespace around raw proxy_url must be completely masked
    leaked = "connect failed via socks5://alice:p@ssword@127.0.0.1:10808 and http://bob:x@y@10.0.0.1:8080"
    sanitized = tiktok_service.sanitize_proxy_text(leaked, "  socks5://alice:p@ssword@127.0.0.1:10808  ")
    assert "ssword" not in sanitized
    assert "alice" not in sanitized
    assert "bob" not in sanitized
    assert "x@y" not in sanitized
    assert "127.0.0.1:10808" in sanitized
    assert "10.0.0.1:8080" in sanitized


@pytest.mark.asyncio
async def test_mixed_business_and_risk_control_with_defer_preserves_terminal_and_flushes_on_partial_ok(tmp_path, monkeypatch):
    # 1) Partial success + risk_control: risk error is flushed into resolved (not dropped into HTTP fallback)
    async def mixed_ok_risk(url: str, arg: Any):
        if "uniqueId=good" in url:
            body = {"statusCode": 0, "userInfo": {"user": {"secUid": "SEC_GOOD", "uniqueId": "good"}, "stats": {"videoCount": 1}}}
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}
        body = {"statusCode": 2483}
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}

    ctx = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=mixed_ok_risk))
    _install_fake_playwright(monkeypatch, ctx)
    monkeypatch.setattr(
        tiktok_service,
        "fetch_sec_uid_single",
        lambda *a, **kw: pytest.fail("HTTP fallback must not run when risk error is flushed on partial success"),
    )
    diag: dict[str, Any] = {}
    res = await tiktok_service.batch_fetch_sec_uids(
        ["@good", "@gated"],
        cdp_ws_endpoint="ws://127.0.0.1:9222/mixed_ok",
        cdp_diagnostics=diag,
        defer_fallback_on_cdp_failure=True,
    )
    by_u = {r["username"]: r for r in res}
    assert by_u["good"]["status"] == "success"
    assert by_u["gated"]["status"] == "failed"
    assert "2483" in by_u["gated"]["error"]

    # 2) Business error (10202) + hard risk_control (10000): window 1 fails over to window 2 WITHOUT re-querying @ghost!
    w2_seen: list[str] = []

    async def w1_fetch(url: str, arg: Any):
        if "uniqueId=ghost" in url:
            return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps({"statusCode": 10202}), "error": "", "aborted": False}
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps({"statusCode": 10000}), "error": "", "aborted": False}

    async def w2_fetch(url: str, arg: Any):
        w2_seen.append(url)
        body = {"statusCode": 0, "userInfo": {"user": {"secUid": "SEC_ALICE", "uniqueId": "alice"}, "stats": {"videoCount": 5}}}
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}

    adapter = _MockBitAdapter(alive=["w1"], profiles=["w1", "w2"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)
    _install_fake_playwright(
        monkeypatch,
        {
            "ws://127.0.0.1:9222/w1": _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=w1_fetch)),
            "ws://127.0.0.1:9222/w2": _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=w2_fetch)),
        },
    )
    with TestClient(app) as client:
        client.post("/api/profiles", json={"browser_id": "w1", "name": "W1"})
        client.post("/api/profiles", json={"browser_id": "w2", "name": "W2"})
        r = client.post("/api/tiktok/secuid/batch", json={"inputs": ["@ghost", "@alice"], "concurrency": 2})
        assert r.status_code == 200
        items = {it["username"]: it for it in r.json()["items"]}
        assert items["ghost"]["status"] == "failed" and "10202" in items["ghost"]["error"]
        assert items["alice"]["status"] == "success" and items["alice"]["sec_uid"] == "SEC_ALICE"
        assert len(w2_seen) == 1 and "uniqueId=alice" in w2_seen[0]


@pytest.mark.asyncio
async def test_cdp_connect_exception_marks_network_error_and_strict_preferred_excluded_returns_empty(monkeypatch):
    # Top-level CDP exception sets diag outcome=network_error instead of silent swallow
    async def boom_cdp(*args, **kwargs):
        raise RuntimeError("connect_over_cdp ECONNREFUSED")

    monkeypatch.setattr(tiktok_service, "_resolve_sec_uids_via_cdp", boom_cdp)
    diag: dict[str, Any] = {}
    await tiktok_service.batch_fetch_sec_uids(
        ["@demo"],
        cdp_ws_endpoint="ws://127.0.0.1:9222/dead",
        cdp_diagnostics=diag,
        defer_fallback_on_cdp_failure=True,
    )
    assert diag["outcome"] == "network_error"
    assert "ECONNREFUSED" in diag["error"]

    # Explicit preferred_browser_id inside exclude_browser_ids yields "" (never leaks to unrelated alive window)
    adapter = _MockBitAdapter(alive=["yt_other"], profiles=["yt_other", "pinned"], default_headless=True)
    async with tiktok_service.open_bitbrowser_cdp_session(
        adapter,
        preferred_browser_id="pinned",
        exclude_browser_ids={"pinned"},
    ) as ws:
        assert ws == ""
    assert adapter.opened == []


def test_api_test_tiktok_access_port_validation_and_sample_username_sanitization(tmp_path, monkeypatch):
    adapter = _MockBitAdapter(alive=["win_tt"], profiles=["win_tt"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)
    seen_urls: list[str] = []

    async def empty_ok_fetch(url: str, arg: Any):
        seen_urls.append(url)
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": "{}", "error": "", "aborted": False}

    _install_fake_playwright(
        monkeypatch,
        {"ws://127.0.0.1:9222/win_tt": _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=empty_ok_fetch))},
    )
    with TestClient(app) as client:
        # Invalid port rejected with 422
        bad = client.post("/api/settings/test-tiktok-access", json={"port": 99999})
        assert bad.status_code == 422

        # Malformed sample_username falls back to "tiktok" and empty {} does NOT return category="ok"
        r = client.post(
            "/api/settings/test-tiktok-access",
            json={"mode": "bitbrowser", "sample_username": "bad&inject=1"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is False
        assert body["category"] != "ok"
        assert body["sample_username"] == "tiktok"
        assert seen_urls and "uniqueId=tiktok" in seen_urls[0] and "inject=1" not in seen_urls[0]


# ---------------------------------------------------------------------------
# 10. Cold-start direct profile landing, ERR_HTTP_RESPONSE_CODE_FAILURE & fallback UX
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_single_user_cold_start_lands_directly_on_profile_and_skips_homepage(monkeypatch):
    blob = {
        "__DEFAULT_SCOPE__": {
            "webapp.user-detail": {
                "userInfo": {
                    "user": {"secUid": "SEC_SOUL", "uniqueId": "soulserenader", "nickname": "Soul"},
                    "stats": {"videoCount": 18},
                }
            }
        }
    }
    html = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob)}</script>'

    # Even if msToken is short/not ready yet, single-user cold start returns immediately from landing HTML!
    ctx = _FakeWarmContext(
        cookie_factory=lambda: [{"name": "msToken", "value": "short", "domain": ".tiktok.com"}],
        page_factory=lambda c, n: _FakeWarmPage(c, html_content=html),
    )
    _install_fake_playwright(monkeypatch, ctx)

    async def fail_sleep(_):
        pytest.fail("Single-user cold start with landing hydration must not block waiting for msToken")

    monkeypatch.setattr(tiktok_service.asyncio, "sleep", fail_sleep)

    diag: dict[str, Any] = {}
    res = await tiktok_service.batch_fetch_sec_uids(
        ["https://www.tiktok.com/@soulserenader"],
        cdp_ws_endpoint="ws://127.0.0.1:9222/soul",
        cdp_diagnostics=diag,
    )
    assert len(res) == 1
    assert res[0]["status"] == "success"
    assert res[0]["sec_uid"] == "SEC_SOUL"
    assert res[0]["video_count"] == 18
    assert diag.get("landing_hits") == 1
    assert len(ctx.pages) == 1
    assert ctx.pages[0].goto_calls == ["https://www.tiktok.com/@soulserenader"]
    assert ctx.pages[0].fetch_urls == []
    assert ctx.pages[0].tagged is True


def test_access_probe_captures_http_403_on_err_http_response_code_failure_and_falls_back_to_profile(tmp_path, monkeypatch):
    adapter = _MockBitAdapter(alive=["win_tt"], profiles=["win_tt"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)

    # Case A: Both "/" and "/@tiktok" throw ERR_HTTP_RESPONSE_CODE_FAILURE after HTTP 403 -> risk_control + HTTP 403 + profile_id
    async def goto_403(pg, url):
        for cb in list(pg.listeners.get("response", [])):
            await cb(
                SimpleNamespace(
                    url=url,
                    status=403,
                    request=SimpleNamespace(resource_type="document"),
                )
            )
        raise RuntimeError(f"Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at {url}")

    _install_fake_playwright(
        monkeypatch,
        {"ws://127.0.0.1:9222/win_tt": _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, goto_hook=goto_403))},
    )
    with TestClient(app) as client:
        prof = client.post("/api/profiles", json={"browser_id": "win_tt", "name": "youtebe测试1"}).json()["profile"]
        r = client.post("/api/settings/test-tiktok-access", json={"mode": "bitbrowser", "browser_id": "win_tt"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is False
        assert body["category"] == "risk_control"
        assert "403" in body["message"]
        assert body["profile_id"] == prof["id"]
        assert body["profile_name"] == "youtebe测试1"

        # Case B: "/" throws ERR_HTTP_RESPONSE_CODE_FAILURE (403) while "/@tiktok" loads hydration successfully -> ok=True!
        blob = {
            "__DEFAULT_SCOPE__": {
                "webapp.user-detail": {
                    "userInfo": {
                        "user": {"secUid": VALID_SEC_UID_64, "uniqueId": "tiktok"},
                        "stats": {"videoCount": 99},
                    }
                }
            }
        }
        profile_html = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob)}</script>'

        async def goto_home_403_profile_ok(pg, url):
            if url.rstrip("/") == "https://www.tiktok.com":
                for cb in list(pg.listeners.get("response", [])):
                    await cb(SimpleNamespace(url=url, status=403, request=SimpleNamespace(resource_type="document")))
                raise RuntimeError(f"Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at {url}")
            pg._html_content = profile_html

        _install_fake_playwright(
            monkeypatch,
            {"ws://127.0.0.1:9222/win_tt": _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, goto_hook=goto_home_403_profile_ok))},
        )
        r2 = client.post("/api/settings/test-tiktok-access", json={"mode": "bitbrowser", "browser_id": "win_tt"})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["ok"] is True
        assert body2["sample_sec_uid_found"] is True
        assert "403" in body2["message"]


def test_http_fallback_error_preserves_cdp_reason_and_zero_success_logs_warn(tmp_path, monkeypatch):
    adapter = _MockBitAdapter(alive=["w1"], profiles=["w1"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)

    async def timeout_goto(pg, url):
        raise TimeoutError("Page.goto timeout 20000ms exceeded")

    _install_fake_playwright(
        monkeypatch,
        {"ws://127.0.0.1:9222/w1": _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, goto_hook=timeout_goto))},
    )

    monkeypatch.setattr(
        tiktok_service,
        "fetch_sec_uid_single",
        lambda raw, **kw: {
            "raw_input": raw,
            "username": "soulserenader",
            "status": "failed",
            "error": tiktok_service._login_redirect_message(True),
            "video_count": 0,
            "sec_uid": "",
            "display_name": "",
            "avatar_url": "",
        },
    )

    with TestClient(app) as client:
        client.post("/api/profiles", json={"browser_id": "w1", "name": "youtebe测试1"})
        client.put(
            "/api/settings",
            json={"tiktok_collector_browser_id": "w1", "proxy_url": "http://127.0.0.1:10808"},
        )
        r = client.post("/api/tiktok/secuid/batch", json={"inputs": ["@soulserenader"], "concurrency": 1})
        assert r.status_code == 200
        data = r.json()
        assert data["success_count"] == 0
        err_msg = data["items"][0]["error"]
        assert "youtebe测试1" in err_msg
        assert "超时" in err_msg
        assert "保持比特浏览器采集窗口运行" not in err_msg

        # 0 / 1 batch must NOT be logged at green SUCCESS level
        recent_logs = app.state.ctx.log_bus.list_logs(limit=30)
        done_logs = [e for e in recent_logs if "secUid 批量获取完成" in str(e.get("message") or "")]
        assert done_logs and done_logs[-1]["level"].upper() == "WARN"



# ---------------------------------------------------------------------------
# 9. POST /api/settings/test-tiktok-access (BitBrowser + Proxy + credential masking)
# ---------------------------------------------------------------------------

def test_api_test_tiktok_access_bitbrowser_and_proxy_masking(tmp_path, monkeypatch):
    adapter = _MockBitAdapter(alive=["win_tt"], profiles=["win_tt"], default_headless=True)
    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda s: adapter)

    async def ok_fetch(url: str, arg: Any):
        body = {
            "statusCode": 0,
            "userInfo": {"user": {"secUid": VALID_SEC_UID_64, "uniqueId": "tiktok"}, "stats": {"videoCount": 10}},
        }
        return {"ok": True, "status": 200, "url": url, "redirected": False, "tt_orcas_res": "", "text": json.dumps(body), "error": "", "aborted": False}

    ctx_ok = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, fetch_handler=ok_fetch))
    _install_fake_playwright(monkeypatch, {"ws://127.0.0.1:9222/win_tt": ctx_ok})

    with TestClient(app) as client:
        client.post("/api/profiles", json={"browser_id": "win_tt", "name": "采集专用窗"})

        # 1) BitBrowser happy path
        r = client.post("/api/settings/test-tiktok-access", json={"mode": "bitbrowser", "browser_id": "win_tt"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["mode_used"] == "bitbrowser"
        assert body["profile_name"] == "采集专用窗"
        assert body["ms_token_len"] == 152
        assert body["ms_token_ok"] is True
        assert body["sdk_patched"] is True
        assert body["sample_sec_uid_found"] is True

        # 2) BitBrowser blocked path
        async def goto_login(pg, url):
            pg.url = "https://www.tiktok.com/login"

        ctx_blocked = _FakeWarmContext(page_factory=lambda c, n: _FakeWarmPage(c, goto_hook=goto_login))
        _install_fake_playwright(monkeypatch, {"ws://127.0.0.1:9222/win_tt": ctx_blocked})
        r_blk = client.post("/api/settings/test-tiktok-access", json={"mode": "bitbrowser", "browser_id": "win_tt"})
        assert r_blk.status_code == 200
        blk = r_blk.json()
        assert blk["ok"] is False
        assert blk["category"] == "risk_control"
        assert "登录" in blk["message"]

        # 3) Explicit empty string browser_id in draft overrides saved dedicated window (auto mode)
        client.put("/api/settings", json={"tiktok_collector_browser_id": "saved_missing"})
        _install_fake_playwright(monkeypatch, {"ws://127.0.0.1:9222/win_tt": ctx_ok})
        r_auto = client.post("/api/settings/test-tiktok-access", json={"mode": "bitbrowser", "browser_id": ""})
        assert r_auto.status_code == 200
        assert r_auto.json()["browser_id"] == "win_tt"

        # 4) Proxy mode with credential masking on failure
        class FailAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url):
                raise httpx.ConnectTimeout("timed out via http://bob:topsecret99@127.0.0.1:8888")

        monkeypatch.setattr(tiktok_service.httpx, "AsyncClient", FailAsyncClient)
        r_px = client.post(
            "/api/settings/test-tiktok-access",
            json={"mode": "proxy", "proxy_url": "http://bob:topsecret99@127.0.0.1:8888"},
        )
        assert r_px.status_code == 200
        px = r_px.json()
        assert px["ok"] is False
        assert px["category"] == "network_error"
        assert "topsecret99" not in json.dumps(px, ensure_ascii=False)
        assert "bob" not in json.dumps(px, ensure_ascii=False)


def test_download_via_cdp_attaches_mute_guard_and_blocker_with_unroute_retry(tmp_path, monkeypatch):
    import sys
    import types

    calls = {"routes": 0, "unroutes": 0, "init_scripts": [], "evals": [], "gotos": []}
    video_id = "7770001112223334445"
    stream_url = "https://v16.tiktokcdn.com/fake_no_wm.mp4"
    mp4_bytes = b"0" * (20 * 1024)

    class _FakeResp:
        def __init__(self, status=200, headers=None, body=b""):
            self.status = status
            self.headers = headers or {}
            self._body = body

        async def body(self):
            return self._body

    class _FakeRequest:
        async def get(self, url, **_kwargs):
            assert url == stream_url
            return _FakeResp(
                status=200,
                headers={"content-type": "video/mp4", "content-length": str(len(mp4_bytes))},
                body=mp4_bytes,
            )

    class _FakePage:
        def __init__(self):
            self.url = "about:blank"
            self.closed = False

        def on(self, _event, _handler):
            pass

        async def route(self, _pattern, _handler):
            calls["routes"] += 1

        async def unroute(self, _pattern):
            calls["unroutes"] += 1

        async def add_init_script(self, script):
            calls["init_scripts"].append(script)

        async def evaluate(self, script):
            calls["evals"].append(script)

        async def goto(self, url, **_kwargs):
            calls["gotos"].append(url)
            if len(calls["gotos"]) == 1:
                raise RuntimeError("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE")
            self.url = url

        async def content(self):
            payload = {
                "__DEFAULT_SCOPE__": {
                    "webapp.video-detail": {
                        "itemInfo": {
                            "itemStruct": {
                                "id": video_id,
                                "video": {"playAddr": stream_url},
                            }
                        }
                    }
                }
            }
            return (
                '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
                + json.dumps(payload)
                + "</script>"
            )

        async def close(self):
            self.closed = True

    fake_page = _FakePage()

    class _FakeContext:
        request = _FakeRequest()

        async def new_page(self):
            return fake_page

        async def cookies(self, _urls=None):
            return []

    class _FakeBrowser:
        contexts = [_FakeContext()]

        async def close(self):
            pass

    class _FakeChromium:
        async def connect_over_cdp(self, _ws, timeout=20000):
            return _FakeBrowser()

    class _FakePlaywrightCM:
        async def __aenter__(self):
            return SimpleNamespace(chromium=_FakeChromium())

        async def __aexit__(self, *exc):
            return False

    fake_pw_mod = types.ModuleType("playwright.async_api")
    fake_pw_mod.async_playwright = lambda: _FakePlaywrightCM()
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)
    monkeypatch.setattr(tiktok_service, "_get_cached_stream_urls", lambda vid: _cache.get(str(vid), []))
    _cache: dict[str, list[str]] = {}
    monkeypatch.setattr(
        tiktok_service,
        "_cache_item_stream_urls",
        lambda item: _cache.__setitem__(str(item.get("id")), [item["video"]["playAddr"]]),
    )

    async def _fast_ready(page, *_args, **_kwargs):
        return await page.content()

    monkeypatch.setattr(tiktok_service, "_wait_for_tiktok_page_ready", _fast_ready)

    out_path = tmp_path / "out.mp4"
    mode = tiktok_service._download_via_playwright_cdp(
        f"https://www.tiktok.com/@demo/video/{video_id}",
        video_id,
        out_path,
        "ws://127.0.0.1:9222/devtools/browser/dl",
    )
    assert mode == "cdp_play_addr"
    assert out_path.read_bytes() == mp4_bytes
    assert calls["routes"] == 1
    assert calls["unroutes"] == 1
    assert len(calls["gotos"]) == 2
    assert len(calls["init_scripts"]) == 1
    assert "__t2yMediaMuteGuard" in calls["init_scripts"][0]
    assert len(calls["evals"]) == 1
    assert "__t2yMediaMuteGuard" in calls["evals"][0]
    assert fake_page.closed is True
