"""Regression tests for TikTok scan coverage and credential boundaries."""

import asyncio
import threading
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import httpx
import pytest

from backend.services import dedup_engine, tiktok_service as service


def _install_transport(monkeypatch, request_handler):
    client_cls = httpx.AsyncClient
    monkeypatch.setattr(
        service.httpx, "AsyncClient",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(request_handler), **kwargs),
    )


def _post(vid, timestamp, **kwargs):
    return {"id": vid, "createTime": timestamp, **kwargs}


def _page(items, *, cursor="", more=False):
    return {"statusCode": 0, "itemList": items, "cursor": cursor, "hasMore": more}


def test_signed_pagination_distinguishes_same_second_and_pinned_old_post(monkeypatch):
    monkeypatch.setattr(service.random, "uniform", lambda *_: 0)
    pages = {
        "0": _page([_post("pinned-old", 30, isPinnedItem=True), _post("new", 110)], cursor="1", more=True),
        "1": _page([_post("watermark", 100), _post("same-second-1", 100)], cursor="2", more=True),
        "2": _page([_post("same-second-2", 100), _post("older", 90)], cursor="3", more=True),
    }
    visited = []

    def request(req):
        cursor = req.url.params["cursor"]
        visited.append(cursor)
        return httpx.Response(200, json=pages[cursor])

    _install_transport(monkeypatch, request)
    videos = service._extract_via_web_api("maker", "SEC", 100, stop_before_time=100)
    assert visited == ["0", "1", "2"]
    assert videos.complete and videos.reached_boundary and not videos.exhausted
    assert [v["video_id"] for v in videos.raw_videos] == [
        "pinned-old", "new", "watermark", "same-second-1", "same-second-2", "older",
    ]


@pytest.mark.parametrize("failure", ["response", "cursor", "no-progress", "unordered", "deadline", "pages"])
def test_signed_pagination_reports_partial_and_never_marks_gap_covered(monkeypatch, failure):
    monkeypatch.setattr(service.random, "uniform", lambda *_: 0)
    if failure == "pages":
        monkeypatch.setattr(service, "_MAX_CREATOR_PAGES", 2)
    elif failure == "deadline":
        monkeypatch.setattr(service, "_SIGNED_SCAN_SECONDS", 0.25)
    visited = []

    async def request(req):
        cursor = req.url.params["cursor"]
        visited.append(cursor)
        if cursor == "0":
            return httpx.Response(200, json=_page([_post("head", 500)], cursor="1", more=True))
        if failure == "response":
            return httpx.Response(503, text="Unreachable")
        if failure == "deadline":
            await asyncio.sleep(10)
        if failure == "no-progress":
            return httpx.Response(200, json=_page([_post("head", 500)], cursor="2", more=True))
        if failure == "unordered":
            return httpx.Response(200, json=_page([_post("old", 90), _post("later", 600), _post("older", 80)]))
        next_cursor = "0" if failure == "cursor" else "2"
        return httpx.Response(200, json=_page([_post("second", 400)], cursor=next_cursor, more=True))

    _install_transport(monkeypatch, request)
    videos = service._extract_via_web_api("maker", "SEC", 100, stop_before_time=100)
    assert visited == ["0", "1"]
    assert videos and videos[0]["video_id"] == "head"
    assert not videos.complete and not videos.reached_boundary and not videos.exhausted
    assert videos.reason


def test_explicit_empty_is_success_while_malformed_first_response_is_error(monkeypatch):
    payload = _page([])
    _install_transport(monkeypatch, lambda req: httpx.Response(200, json=payload))
    empty = service._extract_via_web_api("maker", "SEC", 50, stop_before_time=100)
    assert empty == []
    assert empty.complete and empty.exhausted

    payload.pop("itemList")
    payload["hasMore"] = True
    with pytest.raises(service.TikTokServiceError):
        service._extract_via_web_api("maker", "SEC", 50, stop_before_time=100)


def test_empty_cdp_result_does_not_fall_back(monkeypatch):
    monkeypatch.setattr(
        service, "_extract_via_playwright_cdp",
        lambda *a, **kw: service.CreatorVideoResults([], complete=True, exhausted=True),
    )
    monkeypatch.setattr(service, "_extract_via_ytdlp", lambda *a, **kw: pytest.fail("Explicit empty is final"))
    result = service.fetch_creator_videos(cdp_ws_endpoint="ws://localhost:9222")
    assert result == [] and result.complete and result.exhausted


@pytest.mark.asyncio
async def test_site_cookie_revalidated_on_each_redirect():
    observed = []

    def respond(req):
        observed.append((str(req.url), req.headers.get("cookie")))
        if req.url.path == "/@maker":
            return httpx.Response(302, headers={"location": "/api/user/detail/"})
        if req.url.path == "/api/user/detail/":
            return httpx.Response(302, headers={"location": "/stream.mp4"})
        return httpx.Response(302, headers={"location": "https://www.tiktok.com.attacker.invalid/@copy"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True)
    async with client:
        with pytest.raises(service.TikTokServiceError, match="未授权"):
            await service._get_tiktok_site_async(
                client, "https://www.tiktok.com/@maker", service.DEFAULT_HEADERS,
                service._site_cookie_header("sessionid=secret"),
                deadline=asyncio.get_running_loop().time() + 2,
            )
    assert [cookie for _, cookie in observed] == ["sessionid=secret", "sessionid=secret", None]
    assert service._site_cookie_header("sessionid=secret\r\nX-Injected: yes") == ""
    assert service._site_cookie_header("sessionid=bad value") == ""


def test_ytdlp_cookie_jar_only_emits_valid_site_credentials():
    with service._scoped_ytdlp(
        {"quiet": True, "no_warnings": True},
        "sessionid=secret",
        [
            {"name": "browserid", "value": "valid", "domain": ".tiktok.com"},
            {"name": "thirdparty", "value": "discard", "domain": "cdn.tiktok.com"},
            {"name": "injected", "value": "evil\nheader", "domain": "www.tiktok.com"},
        ],
    ) as ydl:
        assert ydl.cookiejar.get_cookie_header("https://www.tiktok.com/@maker") == "browserid=valid; sessionid=secret"
        assert "Cookie" not in ydl.params["http_headers"]
        for url in (
            "https://www.tiktok.com/stream.mp4", "https://cdn.tiktok.com/stream.mp4",
            "https://www.tiktok.com.evil.test/@maker", "http://www.tiktok.com/@maker",
            "https://www.tiktok.com:444/@maker",
        ):
            assert ydl.cookiejar.get_cookie_header(url) is None


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def test_cdp_download_releases_each_response_enforces_cap_and_probes_candidates(monkeypatch, tmp_path):
    urls = [f"https://cdn.tiktok.com/{key}.mp4" for key in ("large", "invalid", "valid")]
    bad = _Stream([b"x" * 10_000, b"x" * 10_000, b"x" * 10_000, b"unused"])
    invalid = _Stream([b"i" * 16_500])
    valid = _Stream([b"v" * 17_000])
    redirected = _Stream([])
    requested = []

    def request(req):
        assert all(not h in req.headers for h in ("cookie", "authorization", "proxy-authorization"))
        requested.append(str(req.url))
        if str(req.url) == urls[1]:
            return httpx.Response(
                302, headers={"location": "https://other.test/video", "set-cookie": "leak=bad"},
                stream=redirected,
            )
        stream = {urls[0]: bad, urls[2]: valid, "https://other.test/video": invalid}[str(req.url)]
        return httpx.Response(200, stream=stream, headers={"content-type": "video/mp4"})

    _install_transport(monkeypatch, request)
    monkeypatch.setattr(service, "MAX_BYTES", 25_000)
    monkeypatch.setattr(service, "_get_cached_stream_urls", lambda _: urls)
    seen_by_probe = []

    def verify(path, **kwargs):
        seen_by_probe.append(path.read_bytes()[:1])
        if seen_by_probe[-1] == b"i":
            raise dedup_engine.MediaError("ffprobe could not open stream")
        return {"duration": 10}

    monkeypatch.setattr(service, "verify_video_integrity", verify)
    from playwright import async_api

    async def unexpected_page():
        pytest.fail("The third cached candidate is usable")

    async def close():
        pass

    async def connect(*args, **kwargs):
        return SimpleNamespace(contexts=[SimpleNamespace(new_page=unexpected_page)], close=close)

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))

    monkeypatch.setattr(async_api, "async_playwright", playwright)
    meta = {}
    path = tmp_path / "out.mp4"
    assert service._download_via_playwright_cdp(
        "https://www.tiktok.com/@maker/video/1", "1", path, "ws://localhost",
        ffprobe_exe="mock-ffprobe", verified_meta_out=meta,
    ) == "cdp_cached_play"
    assert requested == [urls[0], urls[1], "https://other.test/video", urls[2]]
    assert seen_by_probe == [b"i", b"v"] and meta == {"duration": 10}
    assert path.stat().st_size == 17_000
    assert bad.read == 3
    assert all(stream.closed for stream in (bad, invalid, valid, redirected))


def test_missing_ffprobe_fails_before_downloading_or_removing_source(monkeypatch, tmp_path):
    monkeypatch.setattr(dedup_engine, "find_ffmpeg_binary", lambda *_: None)
    monkeypatch.setattr(service, "_download_via_playwright_cdp", lambda *a, **kw: pytest.fail("Unexpected network"))
    existing = tmp_path / "tt_1.mp4"
    existing.write_bytes(b"existing cache")
    with pytest.raises(dedup_engine.MissingFFprobe, match="一键安装"):
        service.download_watermark_free_video(
            "https://www.tiktok.com/@maker/video/1", "1", tmp_path, cdp_ws_endpoint="ws://localhost",
        )
    assert existing.read_bytes() == b"existing cache"


def test_downloader_falls_back_after_cdp_and_strips_extractor_headers(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "require_ffprobe", lambda *_: "mock-ffprobe")
    monkeypatch.setattr(service, "_download_via_playwright_cdp", lambda *a, **kw: "")
    monkeypatch.setattr(service, "verify_video_integrity", lambda *a, **kw: {"duration": 10})
    extractor_site_calls = []
    media_calls = []

    class Extractor:
        def extract_info(self, url, *, download):
            assert download is False
            extractor_site_calls.append(url)
            return {"formats": [{
                "format_id": "play", "ext": "mp4", "url": "https://cdn.tiktok.com/candidate.mp4",
                "http_headers": {"Cookie": "from-extractor", "Authorization": "also-secret"},
            }]}

    @contextmanager
    def scoped_extractor(options, cookie, browser_cookies):
        assert cookie == "sessionid=secret"
        assert not any(name.lower() == "cookie" for name in options["http_headers"])
        yield Extractor()

    def stream(req):
        media_calls.append(str(req.url))
        assert req.headers.get("cookie") is None
        assert req.headers.get("authorization") is None
        if req.url.host == "cdn.tiktok.com":
            return httpx.Response(307, headers={"location": "https://third-party.test/download"})
        return httpx.Response(200, stream=_Stream([b"v" * 17_000]))

    monkeypatch.setattr(service, "_scoped_ytdlp", scoped_extractor)
    _install_transport(monkeypatch, stream)
    result = service.download_watermark_free_video(
        "http://www.tiktok.com/@maker/video/1", "1", tmp_path, cookie="sessionid=secret",
        cdp_ws_endpoint="ws://localhost",
    )
    assert extractor_site_calls == ["https://www.tiktok.com/@maker/video/1"]
    assert media_calls == ["https://cdn.tiktok.com/candidate.mp4", "https://third-party.test/download"]
    assert result["format_id"] == "play"
    assert [file.name for file in tmp_path.iterdir()] == ["tt_1.mp4"]


@pytest.mark.asyncio
async def test_collector_releases_managed_window_even_without_endpoint():
    calls = []

    class Adapter:
        async def acquire_profile(self, browser_id):
            calls.append(("acquire", browser_id))
            return SimpleNamespace(ws_endpoint="")

        async def release_profile(self, browser_id):
            calls.append(("release", browser_id))

    async with service.open_bitbrowser_cdp_session(Adapter(), preferred_browser_id="shared") as endpoint:
        assert not endpoint
    assert calls == [("acquire", "shared"), ("release", "shared")]


@pytest.mark.asyncio
async def test_collector_releases_lease_while_cancellation_is_requested_during_open():
    calls = []
    cancelled = threading.Event()

    class Adapter:
        async def acquire_profile(self, browser_id):
            calls.append(("acquire", browser_id))
            cancelled.set()
            return SimpleNamespace(ws_endpoint="ws://localhost")

        async def release_profile(self, browser_id):
            calls.append(("release", browser_id))

    async with service.open_bitbrowser_cdp_session(
        Adapter(), preferred_browser_id="shared", cancel_event=cancelled,
    ) as endpoint:
        assert not endpoint
    assert calls == [("acquire", "shared"), ("release", "shared")]


@pytest.mark.asyncio
async def test_cancelling_during_release_never_releases_another_reference():
    release_started = asyncio.Event()
    release_calls = 0

    class Adapter:
        async def acquire_profile(self, browser_id):
            return SimpleNamespace(ws_endpoint="")

        async def release_profile(self, browser_id):
            nonlocal release_calls
            release_calls += 1
            release_started.set()
            await asyncio.sleep(30)

    async def collect():
        async with service.open_bitbrowser_cdp_session(Adapter(), preferred_browser_id="shared"):
            pass

    task = asyncio.create_task(collect())
    await release_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert release_calls == 1
