import asyncio
import multiprocessing
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api import routes_settings
from backend.app import create_app
from backend.services import dedup_engine as media
from backend.services import scheduler as scheduler_module
from backend.services import tiktok_service as tiktok


def _blocking_extractor(marker: Path) -> None:
    marker.write_text(str(os.getpid()), encoding="ascii")
    time.sleep(60)


async def _wait_for_file(path: Path) -> None:
    async with asyncio.timeout(8):
        while not path.exists():
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_cancelling_extraction_reaps_the_spawned_process(tmp_path):
    marker = tmp_path / "worker.pid"
    event = threading.Event()
    work = asyncio.create_task(asyncio.to_thread(tiktok._run_ytdlp_cancellable, _blocking_extractor, event, 20, marker))
    try:
        await _wait_for_file(marker)
        pid = int(marker.read_text(encoding="ascii"))
        assert pid in {child.pid for child in multiprocessing.active_children()}
    finally:
        event.set()
        with pytest.raises(media.Cancelled):
            await asyncio.wait_for(work, timeout=2)
    assert pid not in {child.pid for child in multiprocessing.active_children()}


@pytest.mark.asyncio
async def test_scheduler_stop_drains_poller_and_kills_only_its_media(tmp_path, monkeypatch):
    app = create_app(data_dir=tmp_path)
    ctx = app.state.ctx
    profile = ctx.db.upsert_profile({"browser_id": "poll-window", "name": "poll window"})
    ctx.db.bind_creators_to_profile(profile["id"], [{"sec_uid": "poll-creator", "username": "polluser"}])
    polling = threading.Event()
    collector_finished = threading.Event()
    leases_released = []

    @asynccontextmanager
    async def lease(*args, cancel_event, **kwargs):
        try:
            yield "ws://local/poll"
        finally:
            leases_released.append((cancel_event.is_set(), collector_finished.is_set()))

    def collect(**kwargs):
        assert kwargs["cdp_ws_endpoint"] == "ws://local/poll"
        event = kwargs["cancel_event"]
        polling.set()
        try:
            assert event.wait(8)
            raise media.Cancelled("cancelled")
        finally:
            collector_finished.set()

    monkeypatch.setattr(scheduler_module, "open_bitbrowser_cdp_session", lease)
    monkeypatch.setattr(tiktok, "fetch_creator_video_candidates", collect)
    independent_cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    await ctx.scheduler.start()
    try:
        assert await asyncio.to_thread(polling.wait, 5)
        with media.media_process_scope("request", "dry-run"):
            with media._managed_popen(independent_cmd) as independent:
                with media.media_process_scope(ctx.scheduler._media_scope, 7):
                    with media._managed_popen(independent_cmd) as scheduled:
                        assert media._ACTIVE_PROCS[scheduled] == (ctx.scheduler._media_scope, 7)
                        assert media._ACTIVE_PROCS[independent] == ("request", "dry-run")
                        await asyncio.wait_for(ctx.scheduler.stop(), timeout=3)
                        assert scheduled.wait(timeout=2) != 0
                        assert independent.poll() is None
                        assert leases_released == [(True, True)]
                        assert not ctx.scheduler.running
                        media.kill_all_active_ffmpeg()
                        assert independent.wait(timeout=2) != 0
    finally:
        await ctx.scheduler.stop()


@pytest.mark.asyncio
async def test_dry_run_request_completes_across_scheduler_stop(tmp_path):
    entered, finish = threading.Event(), threading.Event()
    processes = []

    def download(url, video_id, downloads_dir, *, cancel_event, **kwargs):
        assert not cancel_event.is_set()
        file_path = downloads_dir / "preview.mp4"
        file_path.write_bytes(b"preview input")
        return {"file_path": str(file_path)}

    def dedup(source, output, options, *, cancel_event, **kwargs):
        with media._managed_popen([sys.executable, "-c", "import time; time.sleep(30)"]) as proc:
            processes.append(proc)
            entered.set()
            assert finish.wait(8)
            assert not cancel_event.is_set()
            assert proc.poll() is None
            output.write_bytes(b"preview output")
            return {"output_path": str(output)}

    app = create_app(data_dir=tmp_path, scheduler_kwargs={"download_fn": download, "dedup_fn": dedup})
    ctx = app.state.ctx
    ctx.db.upsert_videos([{"video_id": "preview"}], default_target_browser_id="")
    video_id = ctx.db.list_videos()["items"][0]["id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        await ctx.scheduler.start()
        request = asyncio.create_task(client.post(f"/api/tiktok/videos/{video_id}/dry-run", json={"force_dedup": True}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert media._ACTIVE_PROCS[processes[0]][0] == "request"
            await asyncio.wait_for(ctx.scheduler.stop(), timeout=3)
            assert not request.done() and processes[0].poll() is None
        finally:
            finish.set()
            response = await asyncio.wait_for(request, timeout=5)
            await ctx.scheduler.stop()
    assert response.status_code == 200 and response.json()["dedup_used"]
    assert processes[0] not in media._ACTIVE_PROCS


@pytest.mark.asyncio
async def test_stop_waits_for_submitted_result_without_retry(tmp_path):
    submitted = asyncio.Event()
    finish = asyncio.Event()

    def download(url, video_id, downloads_dir, **kwargs):
        path = downloads_dir / "source.mp4"
        path.write_bytes(b"fake media")
        return {"file_path": str(path)}

    async def upload(*args, begin_submission_cb, cancel_event, **kwargs):
        assert begin_submission_cb()
        submitted.set()
        await finish.wait()
        assert not cancel_event.is_set()
        return {"youtube_url": "https://www.youtube.com/shorts/testvideo"}

    app = create_app(data_dir=tmp_path, scheduler_kwargs={"download_fn": download, "upload_fn": upload})
    ctx = app.state.ctx
    ctx.db.upsert_profile({"browser_id": "upload-window", "name": "uploader"})
    task = ctx.db.create_publish_task(target_browser_id="upload-window", tiktok_video_id="video", source_mode="realtime")
    await ctx.scheduler.start()
    stopping = None
    try:
        await asyncio.wait_for(submitted.wait(), timeout=5)
        assert ctx.scheduler.cancel_task_execution(task["id"]) is None
        stopping = asyncio.create_task(ctx.scheduler.stop())
        await asyncio.wait_for(ctx.scheduler._stop_event.wait(), timeout=2)
        assert not stopping.done()
    finally:
        finish.set()
        await asyncio.wait_for(stopping or ctx.scheduler.stop(), timeout=5)
    saved = ctx.db.get_task(task["id"])
    assert saved["status"] == "published" and saved["retry_count"] == 0
    assert saved["youtube_url"].endswith("/testvideo") and not saved["submission_uncertain"]


@pytest.mark.asyncio
async def test_cancel_task_signals_download_before_releasing_cdp_lease(tmp_path, monkeypatch):
    started, finished = threading.Event(), threading.Event()
    lease_released = asyncio.Event()

    @asynccontextmanager
    async def lease(*args, cancel_event, **kwargs):
        try:
            yield "ws://local/download"
        finally:
            assert cancel_event.is_set() and finished.is_set()
            lease_released.set()

    def download(url, video_id, downloads_dir, *, cancel_event, cdp_ws_endpoint, **kwargs):
        assert cdp_ws_endpoint == "ws://local/download"
        started.set()
        try:
            assert cancel_event.wait(8)
            raise media.Cancelled("cancelled")
        finally:
            finished.set()

    monkeypatch.setattr(scheduler_module, "download_watermark_free_video", download)
    monkeypatch.setattr(scheduler_module, "open_bitbrowser_cdp_session", lease)
    monkeypatch.setattr(scheduler_module, "require_ffprobe", lambda _: "ffprobe")
    monkeypatch.setattr(scheduler_module, "has_verified_local_download", lambda *args, **kwargs: False)
    app = create_app(data_dir=tmp_path, scheduler_kwargs={"download_fn": download})
    ctx = app.state.ctx
    ctx.db.upsert_profile({"browser_id": "upload-window", "name": "uploader"})
    task = ctx.db.create_publish_task(target_browser_id="upload-window", tiktok_video_id="video", source_mode="realtime")
    await ctx.scheduler.start()
    try:
        assert await asyncio.to_thread(started.wait, 5)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post(f"/api/tasks/{task['id']}/cancel")
        assert response.status_code == 200 and response.json()["task"]["status"] == "cancelled"
        await asyncio.wait_for(lease_released.wait(), timeout=2)
        assert ctx.db.get_task(task["id"])["status"] == "cancelled"
    finally:
        await ctx.scheduler.stop()


@pytest.mark.asyncio
async def test_final_upload_checks_verified_file_even_when_collection_duration_has_no_limit(tmp_path, monkeypatch):
    def download(url, video_id, downloads_dir, **kwargs):
        path = downloads_dir / "source.mp4"
        path.write_bytes(b"fake media")
        return {"file_path": str(path), "meta": {"width": 720, "height": 1280, "duration": 15}}

    def probe(path, **kwargs):
        assert path.read_bytes() == b"fake media"
        return {"width": 720, "height": 1280, "duration": 181}

    async def upload(*args, **kwargs):
        pytest.fail("must verify the actual file before calling Studio")

    monkeypatch.setattr(scheduler_module, "probe_video", probe)
    monkeypatch.setattr(scheduler_module, "upload_youtube_short", upload)
    app = create_app(data_dir=tmp_path, scheduler_kwargs={"download_fn": download, "upload_fn": upload})
    ctx = app.state.ctx
    ctx.db.upsert_profile({"browser_id": "upload-window", "name": "uploader"})
    ctx.db.update_settings({"shorts_max_duration": 0})
    task = ctx.db.create_publish_task(target_browser_id="upload-window", tiktok_video_id="video", source_mode="realtime")
    result = await ctx.scheduler.execute_task_now(task["id"])
    assert result["status"] == "failed" and result["retry_count"] == 0
    assert "180" in result["error_message"] and not result["submission_uncertain"]


@pytest.mark.asyncio
async def test_cancelled_download_does_not_wait_for_another_download_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(tiktok, "require_ffprobe", lambda _: "fake-ffprobe")
    lock = tiktok._get_video_download_lock("same-video")
    event = threading.Event()
    with lock:
        work = asyncio.create_task(asyncio.to_thread(
            tiktok.download_watermark_free_video,
            "https://www.tiktok.com/@example/video/same-video",
            "same-video",
            tmp_path,
            cancel_event=event,
        ))
        await asyncio.sleep(0.15)
        assert not work.done()
        event.set()
        with pytest.raises(media.Cancelled):
            await asyncio.wait_for(work, timeout=2)
        assert lock.locked()
        assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_cancel_during_signed_pagination_closes_the_transport(monkeypatch):
    requested, closed = threading.Event(), threading.Event()
    event = threading.Event()

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            closed.set()

    async def get_page(*args, **kwargs):
        requested.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(tiktok.httpx, "AsyncClient", Client)
    monkeypatch.setattr(tiktok, "_get_tiktok_site_async", get_page)
    monkeypatch.setattr(tiktok, "_extract_via_ytdlp", lambda *a, **kw: pytest.fail("fallback after cancellation"))
    work = asyncio.create_task(asyncio.to_thread(
        tiktok.fetch_creator_video_candidates, sec_uid="test-user", stop_before_time=123, cancel_event=event,
    ))
    try:
        assert await asyncio.to_thread(requested.wait, 5)
    finally:
        event.set()
        with pytest.raises(media.Cancelled):
            await asyncio.wait_for(work, timeout=2)
    assert closed.is_set()


@pytest.mark.parametrize(
    ("outcome", "category", "status", "ok"),
    [
        (204, "ok", 204, True),
        (403, "risk_control", 403, False),
        (407, "proxy_authentication", 407, False),
        (429, "rate_limited", 429, False),
        (500, "http_error", 500, False),
        (httpx.ProxyError("407 Proxy Authentication Required"), "proxy_authentication", 407, False),
        (httpx.ConnectError("Disconnected from http://fake-user:fake-key@localhost:8080"), "network_error", None, False),
    ],
)
@pytest.mark.asyncio
async def test_proxy_results_classify_http_and_connect_failures(monkeypatch, outcome, category, status, ok):
    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, url):
            if isinstance(outcome, Exception):
                raise outcome
            return SimpleNamespace(status_code=outcome)

    monkeypatch.setattr(tiktok.httpx, "AsyncClient", Client)
    result = await tiktok.test_proxy_connectivity("http://fake-user:fake-key@localhost:8080")
    assert (result["category"], result["status_code"], result["ok"]) == (category, status, ok)
    assert result["message"]
    assert set(result["checks"]) == {"tiktok", "youtube"}
    for check in result["checks"].values():
        assert (check["category"], check["status_code"], check["ok"]) == (category, status, ok)
        assert check["latency_ms"] >= 0
    assert "fake-key" not in str(result)
    assert "fake-user" not in str(result)


@pytest.mark.asyncio
async def test_invalid_proxy_does_not_echo_url_suffix_or_credentials():
    result = await tiktok.test_proxy_connectivity("http://fake-user:fake-key@localhost/path?secret=fake-query")
    assert result["category"] == "configuration_error" and result["checks"] == {}
    assert "fake-" not in str(result)


def test_shorts_unknown_and_square_handling():
    portrait = {"width": 720, "height": 1280, "duration": 180}
    square = {**portrait, "height": 720}
    unknown_length = {**portrait, "duration": "nan"}
    unknown_height = {**portrait, "height": 0}
    landscape = {**portrait, "height": 400}
    videos = [portrait, square, unknown_length, unknown_height, landscape]
    assert tiktok.filter_shorts_videos(videos, vertical_only=True) == [portrait]
    assert tiktok.filter_shorts_videos(videos) == [portrait, square, unknown_height, landscape]
    assert tiktok.filter_shorts_videos(videos, max_duration=0) == videos
    for invalid in (unknown_length, unknown_height, landscape, {**portrait, "duration": 180.01}):
        assert tiktok.shorts_eligibility_error(invalid, max_duration=0, vertical_only=False, verify_upload=True)
    assert tiktok.shorts_eligibility_error(square, max_duration=0, vertical_only=False, verify_upload=True) is None
    rotated = {**landscape, "display_aspect_ratio": media._display_aspect_ratio(
        {"side_data_list": [{"rotation": -90}]}, 720, 400,
    )}
    assert tiktok.shorts_eligibility_error(rotated, max_duration=180, vertical_only=True, verify_upload=True) is None


def test_preflight_and_install_probe_off_event_loop(tmp_path, monkeypatch):
    class Adapter:
        async def test_connection(self):
            return {"ok": True}

    app = create_app(data_dir=tmp_path, browser_adapter_factory=lambda _: Adapter())
    monkeypatch.setattr(routes_settings, "find_ffmpeg_binary", lambda binary, _: binary)
    probe_calls = []

    def probe(path):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        probe_calls.append(path)
        return True

    def install(path, **kwargs):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return {"bin_dir": str(path), "ffmpeg_path": "installed"}

    monkeypatch.setattr(routes_settings, "nvenc_available", probe)
    monkeypatch.setattr(routes_settings, "install_portable_ffmpeg", install)
    with TestClient(app) as client:
        assert client.get("/api/settings/preflight").json()["ffmpeg"]["nvenc_available"]
        installed = client.post("/api/settings/install-ffmpeg")
        assert installed.status_code == 200 and installed.json()["encoder"] == "h264_nvenc"
    assert probe_calls == ["ffmpeg", "installed"]


def test_open_url_reports_browser_refusal_and_redacts_logs(tmp_path, monkeypatch):
    app = create_app(data_dir=tmp_path)
    url = "https://fake-user:fake-key@example.test/fake-path?secret=fake-query#fake-fragment"
    opened = []

    def fake_open(link):
        opened.append(link)
        return False

    monkeypatch.setattr(routes_settings.webbrowser, "open", fake_open)
    with TestClient(app) as client:
        response = client.post("/api/settings/open-url", json={"url": url})
        assert response.status_code == 200
        assert response.json()["ok"] is False and response.json()["url"] == url and response.json()["message"]
        assert client.post("/api/settings/open-url", json={"url": "file:///test"}).status_code == 400
        monkeypatch.setattr(routes_settings.webbrowser, "open", lambda _: True)
        assert client.post("/api/settings/open-url", json={"url": url}).json() == {"ok": True, "url": url}
    assert opened == [url]
    messages = "\n".join(entry["message"] for entry in app.state.ctx.log_bus.list_logs(limit=30))
    assert "example.test" in messages and "fake-" not in messages
