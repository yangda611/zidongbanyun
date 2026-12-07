from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.adapters.bitbrowser import BitBrowserAdapter, BrowserAdapterError
from backend.services import youtube_uploader as uploader


SCHEDULE_RADIO = "#schedule-radio-button"
DATE_TRIGGER = "#datepicker-trigger"
DATE_FIELD = "ytcp-date-picker input:visible"
TIME_FIELD = "#time-of-day-trigger input:visible, input[aria-label*='Time']:visible"
PUBLIC_RADIO = "tp-yt-paper-radio-button[name='PUBLIC']"
LOGIN_INPUT = "input[type='email']:visible, input[type='password']:visible"


@pytest.fixture
def clock(monkeypatch):
    time = SimpleNamespace(seconds=0.0)
    time.time = lambda: time.seconds

    async def sleep(seconds):
        time.seconds += seconds

    monkeypatch.setattr(uploader, "asyncio", SimpleNamespace(get_running_loop=lambda: time, sleep=sleep))
    return time


class Control:
    def __init__(self, *, visible=True, text="", attrs=None, select=False, reject_input=False):
        self.visible = visible
        self.text = text
        self.attrs = attrs or {}
        self.select = select
        self.reject_input = reject_input
        self.value = ""
        self.clicks = []
        self.presses = []

    @property
    def first(self):
        return self

    async def all(self):
        return [self] if await self.is_visible() else []

    async def count(self):
        return int(await self.is_visible())

    async def is_visible(self, **_):
        return self.visible() if callable(self.visible) else self.visible

    async def wait_for(self, **_):
        if not await self.is_visible():
            raise TimeoutError("Control is hidden or missing")

    async def is_enabled(self, **_):
        return True

    async def click(self, *, trial=False, **_):
        self.clicks.append(trial)
        if self.select and not trial:
            self.attrs["aria-checked"] = "true"

    async def fill(self, value, **_):
        if not self.reject_input:
            self.value = value

    async def input_value(self, **_):
        return self.value

    async def press(self, key, **_):
        self.presses.append(key)

    async def get_attribute(self, name, **_):
        value = self.attrs.get(name)
        return value() if callable(value) else value

    async def inner_text(self, **_):
        return self.text() if callable(self.text) else self.text


class StudioPage:
    def __init__(self, controls=None, *, url="https://studio.youtube.com/channel/UC_TEST"):
        self.controls = controls or {}
        self._url = url
        self.closed = False
        self.screenshots = []

    @property
    def url(self):
        return self._url() if callable(self._url) else self._url

    async def goto(self, *_args, **_kwargs):
        pass

    async def bring_to_front(self):
        pass

    async def inner_text(self, *_args, **_kwargs):
        return "Studio dashboard"

    def locator(self, selector):
        return self.controls.get(selector, Control(visible=False))

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    async def screenshot(self, *, path, **_):
        Path(path).write_bytes(b"mock screenshot")
        self.screenshots.append(path)


@pytest.mark.parametrize("transition", [
    "ServiceLogin?passive=true&token=secret",
    "CheckCookie?token=secret",
    "ServiceLogin?continue=https%3A%2F%2Fstudio.youtube.com%2F&token=secret",
])
def test_studio_waits_for_google_sso_redirect(clock, caplog, transition):
    def returned():
        return clock.seconds >= 6

    page = StudioPage({
        LOGIN_INPUT: Control(visible=lambda: not returned()),
        "ytcp-button.ytcpAppHeaderCreateIcon": Control(visible=returned),
        "#entity-name": Control(visible=returned, text="novel tweets"),
    }, url=lambda: (
        "https://studio.youtube.com/channel/UC_TEST?token=secret#session"
        if returned() else f"https://accounts.google.com/{transition}"
    ))

    with caplog.at_level(logging.INFO, logger=uploader.__name__):
        result = asyncio.run(uploader._inspect_studio_page(page, ready_timeout_seconds=3))

    assert result.status == "normal"
    assert result.channel_name == "novel tweets"
    assert "studio.youtube.com/channel/UC_TEST" in result.detail
    assert "secret" not in result.detail
    assert clock.seconds >= 6
    assert "studio.youtube.com/channel/UC_TEST" in caplog.text
    assert "secret" not in caplog.text
    assert "#session" not in caplog.text


@pytest.mark.parametrize(("url", "form_visible", "status", "elapsed"), [
    ("/v3/signin/identifier?email=secret", True, "not_logged_in", 2),
    ("/v3/signin/challenge/pwd?token=secret", False, "abnormal", 2),
    ("/CheckCookie?token=secret", False, "abnormal", 10),
])
def test_studio_distinguishes_stable_login_challenge_and_pending_sso(clock, url, form_visible, status, elapsed):
    page = StudioPage({LOGIN_INPUT: Control(visible=form_visible)}, url=f"https://accounts.google.com{url}")
    result = asyncio.run(uploader._inspect_studio_page(page, ready_timeout_seconds=3))
    assert result.status == status
    assert clock.seconds == elapsed
    assert "accounts.google.com" in result.detail
    assert "secret" not in result.detail


def test_studio_recovers_when_initial_navigation_is_interrupted(clock, monkeypatch):
    page = StudioPage({"ytcp-button.ytcpAppHeaderCreateIcon": Control()})
    monkeypatch.setattr(page, "goto", AsyncMock(side_effect=RuntimeError("net::ERR_ABORTED")))
    assert asyncio.run(uploader._inspect_studio_page(page)).status == "normal"


@pytest.mark.parametrize(("selector", "label"), [
    (SCHEDULE_RADIO, "定时发布选项"),
    (DATE_TRIGGER, "日期选择器"),
    (DATE_FIELD, "定时发布日期"),
    (TIME_FIELD, "定时发布时间"),
])
def test_schedule_missing_or_hidden_controls_never_select_public(clock, selector, label):
    public = Control(select=True)
    controls = {
        SCHEDULE_RADIO: Control(select=True), DATE_TRIGGER: Control(), DATE_FIELD: Control(), TIME_FIELD: Control(),
        PUBLIC_RADIO: public,
    }
    controls[selector] = Control(visible=False)

    with pytest.raises(uploader.YouTubeUploadError, match=label):
        asyncio.run(uploader._configure_visibility(StudioPage(controls), {"visibility": "schedule"}))
    assert public.clicks == []


def test_schedule_rejects_input_or_unselected_radio_and_never_clicks_public(clock):
    public = Control(select=True)
    date, time = Control(reject_input=True), Control()
    schedule = Control()
    page = StudioPage({
        PUBLIC_RADIO: public, SCHEDULE_RADIO: schedule, DATE_TRIGGER: Control(), DATE_FIELD: date, TIME_FIELD: time,
    })

    with pytest.raises(uploader.YouTubeUploadError, match="未接受填写值"):
        asyncio.run(uploader._configure_visibility(page, {"visibility": "schedule"}))
    date.reject_input = False
    with pytest.raises(uploader.YouTubeUploadError, match="未处于选中状态"):
        asyncio.run(uploader._configure_visibility(page, {"visibility": "schedule"}))
    schedule.select = True
    asyncio.run(uploader._configure_visibility(page, {"visibility": "schedule"}))
    assert date.presses == ["Enter", "Enter"]
    assert time.presses == ["Enter", "Enter"]
    assert public.clicks == []


@pytest.mark.parametrize("value", [None, "", "unexpected", "PUBLIC"])
def test_rejects_unknown_visibility_without_clicking_any_radio(clock, value):
    public = Control(select=True)
    with pytest.raises(uploader.YouTubeUploadError, match="无效的 YouTube 发布可见性"):
        asyncio.run(uploader._configure_visibility(StudioPage({PUBLIC_RADIO: public}), {"visibility": value}))
    assert public.clicks == []


@pytest.mark.parametrize("visibility", ["public", "private", "unlisted"])
def test_standard_visibility_must_actually_be_selected(clock, visibility):
    radio = Control()
    page = StudioPage({f"tp-yt-paper-radio-button[name='{visibility.upper()}']": radio})
    with pytest.raises(uploader.YouTubeUploadError, match="未处于选中状态"):
        asyncio.run(uploader._configure_visibility(page, {"visibility": visibility}))
    radio.select = True
    asyncio.run(uploader._configure_visibility(page, {"visibility": visibility}))
    assert radio.clicks == [False, False]


@pytest.mark.parametrize(("attr", "value"), [("disabled", ""), ("disabled", "false"), ("aria-disabled", "true")])
def test_checks_complete_does_not_override_disabled_done_button(clock, attr, value):
    done = Control(attrs={attr: lambda: value if clock.seconds < 5 else None})
    page = StudioPage({"#done-button": done, ".progress-label:visible": Control(text="Checks complete")})

    with pytest.raises(uploader.YouTubeUploadError, match="超时"):
        asyncio.run(uploader._wait_for_upload_ready(page, timeout_seconds=4))
    asyncio.run(uploader._wait_for_upload_ready(page, timeout_seconds=5))
    assert clock.seconds >= 5


def test_empty_progress_waits_for_stable_clickable_done_button(clock):
    done = Control(visible=lambda: clock.seconds >= 2.5)
    asyncio.run(uploader._wait_for_upload_ready(StudioPage({"#done-button": done}), timeout_seconds=10))
    assert clock.seconds == 7.5


def test_publish_waits_for_share_dialog_and_extracts_video_link(clock):
    def share_visible():
        return clock.seconds >= 4

    page = StudioPage({
        uploader.UPLOAD_DIALOG_SELECTOR: Control(visible=lambda: not share_visible()),
        uploader.PUBLISH_DIALOG_SELECTOR: Control(visible=share_visible),
        "ytcp-video-share-dialog a#share-url[href]": Control(
            visible=share_visible, attrs={"href": "https://youtu.be/confirmed"},
        ),
        "ytcp-video-share-dialog a[href]": Control(
            visible=share_visible, attrs={"href": "https://youtu.be/unrelated"},
        ),
    })

    link = asyncio.run(
        uploader._wait_for_publish_confirmation(page, video_url="https://youtube.com/shorts/confirmed")
    )
    assert link == "https://youtu.be/confirmed"
    assert clock.seconds >= 4

    # Mismatched post-submit dialog video ID MUST NOT confirm another video's submission
    mismatched_page = StudioPage({
        uploader.PUBLISH_DIALOG_SELECTOR: Control(),
        "ytcp-video-share-dialog a#share-url[href]": Control(attrs={"href": "https://youtu.be/other_vid"}),
    })
    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
        asyncio.run(
            uploader._wait_for_publish_confirmation(
                mismatched_page, video_url="https://youtu.be/target_vid", timeout_seconds=2
            )
        )


def test_extract_video_link_from_read_only_wizard_field():
    link = Control()
    link.value = "https://youtube.com/shorts/wizard"
    page = StudioPage({"ytcp-video-info input[readonly]": link})

    assert asyncio.run(uploader._extract_studio_video_url(page)) == link.value


@pytest.mark.parametrize("notice", [
    "正在处理视频",
    "正在處理影片",
    "视频的标清 (SD) 版处理完毕后，\n你的视频才会在 YouTube 上线",
    "Video processing",
    "We’re still processing your video",
    "Your video will be live once processing finishes",
])
def test_processing_notice_confirms_only_after_done_button_disappears(clock, notice):
    page = StudioPage({
        "#done-button:visible": Control(visible=lambda: clock.seconds < 2),
        uploader.UPLOAD_DIALOG_SELECTOR: Control(),
        uploader.UPLOAD_NOTICE_SELECTOR: Control(text=notice),
    })

    assert asyncio.run(uploader._wait_for_publish_confirmation(page, video_url="https://youtu.be/preview")) == (
        "https://youtu.be/preview"
    )
    assert clock.seconds == 3


def test_publish_dialog_confirms_even_when_background_done_button_stays_mounted(clock):
    # Real YouTube Studio overlays ytcp-uploads-still-processing-dialog on top of the upload wizard
    # backdrop while the old #done-button remains mounted underneath.
    page = StudioPage({
        "#done-button:visible": Control(),
        uploader.PUBLISH_DIALOG_SELECTOR: Control(),
        uploader.UPLOAD_NOTICE_SELECTOR: Control(text="正在处理视频"),
    })

    assert asyncio.run(
        uploader._wait_for_publish_confirmation(page, video_url="https://youtu.be/overlay", timeout_seconds=5)
    ) == "https://youtu.be/overlay"
    assert clock.seconds == 1


def test_publish_requires_positive_confirmation_even_if_dialog_closes(clock):
    page = StudioPage({uploader.UPLOAD_DIALOG_SELECTOR: Control(visible=lambda: clock.seconds < 2)})
    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
        asyncio.run(
            uploader._wait_for_publish_confirmation(
                page, video_url="https://youtu.be/original", timeout_seconds=5
            )
        )
    assert clock.seconds >= 5


def test_publish_rejects_stuck_dialog_redirect_and_delayed_error(clock):
    page = StudioPage({uploader.UPLOAD_DIALOG_SELECTOR: Control()})
    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
        asyncio.run(uploader._wait_for_publish_confirmation(page, timeout_seconds=3))

    redirect = StudioPage(url="https://accounts.google.com/ServiceLogin?token=secret")
    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="异常离开 Studio") as exc:
        asyncio.run(uploader._wait_for_publish_confirmation(redirect))
    assert "secret" not in str(exc.value)

    error = StudioPage({uploader.UPLOAD_NOTICE_SELECTOR: Control(
        visible=lambda: clock.seconds >= 4, text="Video publishing failed. Try again."
    )})
    with pytest.raises(uploader.YouTubeUploadError, match="Video publishing failed") as exc:
        asyncio.run(uploader._wait_for_publish_confirmation(error))
    assert type(exc.value) is uploader.YouTubeUploadError


@pytest.fixture
def upload_flow(clock, monkeypatch, tmp_path):
    from playwright import async_api

    cancel_event = Event()
    done = Control()
    public = Control(attrs={"checked": ""})
    page = StudioPage({"#done-button": done, PUBLIC_RADIO: public})
    browser = SimpleNamespace(contexts=[SimpleNamespace(new_page=AsyncMock(return_value=page))], close=AsyncMock())
    chromium = SimpleNamespace(connect_over_cdp=AsyncMock(return_value=browser))
    adapter = SimpleNamespace(
        list_alive_profile_ids=AsyncMock(return_value=[]),
        open_profile=AsyncMock(return_value=SimpleNamespace(ws_endpoint="ws://localhost/test")),
        close_profile=AsyncMock(),
    )

    class PlaywrightContext:
        async def __aenter__(self):
            return SimpleNamespace(chromium=chromium)

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(async_api, "async_playwright", PlaywrightContext)
    inspect = AsyncMock(return_value=uploader.AccountCheckResult("normal", "Studio OK"))
    inject_file, fill_details, wait_ready = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(uploader, "_inspect_studio_page", inspect)
    monkeypatch.setattr(uploader, "_trigger_upload_file", inject_file)
    monkeypatch.setattr(uploader, "_fill_details", fill_details)
    monkeypatch.setattr(uploader, "_wait_for_upload_ready", wait_ready)
    video_path = tmp_path / "test.mp4"
    video_path.write_bytes(b"mock mp4")

    def run(**kwargs):
        return asyncio.run(uploader.upload_youtube_short(
            adapter, "profile-A", video_path, title="Test", description="Test",
            screenshot_dir=tmp_path, cancel_event=cancel_event, **kwargs,
        ))

    return SimpleNamespace(
        run=run, cancel_event=cancel_event, page=page, done=done, public=public, adapter=adapter,
        inspect=inspect, inject_file=inject_file, fill_details=fill_details, wait_ready=wait_ready,
    )


@pytest.mark.parametrize("confirmation_url", [None, "https://youtu.be/confirmed"])
def test_upload_accepts_still_processing_dialog_and_returns_video_url(clock, upload_flow, confirmation_url):
    processing_selector = "ytcp-uploads-still-processing-dialog:visible"
    assert processing_selector in uploader.PUBLISH_DIALOG_SELECTOR.split(", ")
    preview_url = "https://youtube.com/shorts/confirmed"

    def submitted():
        return False in upload_flow.done.clicks

    upload_flow.done.visible = lambda: not submitted()
    close = Control(text="关闭")
    processing = Control(
        visible=submitted,
        text="正在处理视频\n视频的标清 (SD) 版处理完毕后，你的视频才会在 YouTube 上线\n检查完毕。未发现任何问题。",
    )
    processing.get_by_role = Mock(return_value=close)
    upload_flow.page.controls.update({
        "#done-button:visible": upload_flow.done,
        uploader.UPLOAD_DIALOG_SELECTOR: Control(visible=lambda: not submitted()),
        uploader.PUBLISH_DIALOG_SELECTOR: processing,
        uploader.UPLOAD_NOTICE_SELECTOR: Control(visible=submitted, text="检查完毕。未发现任何问题。"),
        processing_selector: processing,
        f"{processing_selector} a[href]": Control(
            visible=lambda: submitted() and confirmation_url is not None, attrs={"href": confirmation_url},
        ),
        "ytcp-video-info a[href], a.style-scope.ytcp-video-info[href]": Control(
            visible=lambda: upload_flow.wait_ready.await_count > 0 and not submitted(), attrs={"href": preview_url},
        ),
        "ytcp-dialog[open]:not(:has(#textbox)) a[href], ytcp-toast a[href], tp-yt-paper-toast a[href]": Control(
            visible=submitted, attrs={"href": "https://youtu.be/unrelated"},
        ),
    })
    progress = []

    result = upload_flow.run(progress_cb=lambda pct, _: progress.append(pct), begin_submission_cb=lambda: True)

    assert result["youtube_url"] == (confirmation_url or preview_url)
    assert clock.seconds == 1
    assert upload_flow.done.clicks == [True, False]
    assert progress[-1] == 100.0
    assert upload_flow.page.screenshots == []
    assert processing.get_by_role.call_args.args == ("button",)
    assert processing.get_by_role.call_args.kwargs["name"].fullmatch("关闭")
    assert close.clicks == [False]


@pytest.mark.parametrize("cancel_at", [5.0, 18.0, 25.0, 42.0, 94.0])
def test_upload_cancellation_stops_before_each_sensitive_stage(upload_flow, cancel_at):
    def progress(pct, _):
        if pct == cancel_at:
            upload_flow.cancel_event.set()

    with pytest.raises(uploader.YouTubeUploadCancelled):
        upload_flow.run(progress_cb=progress)

    assert upload_flow.adapter.open_profile.await_count == int(cancel_at > 5.0)
    assert upload_flow.inspect.await_count == int(cancel_at > 18.0)
    assert upload_flow.inject_file.await_count == int(cancel_at > 25.0)
    assert upload_flow.fill_details.await_count == int(cancel_at > 42.0)
    assert upload_flow.done.clicks == []
    assert upload_flow.page.screenshots == []


def test_denied_submission_never_clicks_publish(upload_flow):
    with pytest.raises(uploader.YouTubeUploadCancelled):
        upload_flow.run(begin_submission_cb=lambda: False)
    assert upload_flow.done.clicks == [True]


def test_visibility_lost_after_upload_wait_blocks_submission(upload_flow):
    radio = upload_flow.public

    def lose_visibility(*_, **__):
        radio.attrs.clear()

    upload_flow.wait_ready.side_effect = lose_visibility
    with pytest.raises(uploader.YouTubeUploadError, match="已失去选中状态") as exc:
        upload_flow.run()
    assert upload_flow.done.clicks == [True]
    assert Path(exc.value.screenshot_path).is_file()


def test_publish_error_creates_screenshot_and_never_reports_success(upload_flow):
    upload_flow.page.controls[uploader.UPLOAD_NOTICE_SELECTOR] = Control(
        visible=lambda: False in upload_flow.done.clicks, text="Could not publish video"
    )
    progress = []
    with pytest.raises(uploader.YouTubeUploadError, match="Could not publish") as exc:
        upload_flow.run(progress_cb=lambda pct, _: progress.append(pct), begin_submission_cb=lambda: True)
    assert upload_flow.done.clicks == [True, False]
    assert Path(exc.value.screenshot_path).is_file()
    assert 100.0 not in progress


def test_error_during_actual_click_keeps_publication_unconfirmed(upload_flow, monkeypatch):
    original_click = upload_flow.done.click

    async def interrupted_click(*, trial=False, **kwargs):
        await original_click(trial=trial, **kwargs)
        if not trial:
            raise RuntimeError("Connection to the browser was interrupted")

    monkeypatch.setattr(upload_flow.done, "click", interrupted_click)
    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="先在 YouTube Studio 核实视频状态") as exc:
        upload_flow.run(begin_submission_cb=lambda: True)
    assert upload_flow.done.clicks == [True, False]
    assert Path(exc.value.screenshot_path).is_file()


def test_recently_closed_bitbrowser_waits_for_old_pid_before_headless_open(monkeypatch):
    async def run():
        start_close = asyncio.Event()
        release_close = asyncio.Event()
        requests = []
        pids = iter(({"profile-A": 123}, {}))

        async def post(self, url, payload, **_):
            requests.append((url, payload))
            if url == "/browser/close":
                start_close.set()
                await release_close.wait()
                return {"data": {}}
            if url == "/browser/pids/all":
                return {"data": next(pids)}
            return {"data": {"ws": "ws://localhost:9876/devtools/browser/new"}}

        monkeypatch.setattr(BitBrowserAdapter, "_post", post)
        closing = BitBrowserAdapter()
        opening = BitBrowserAdapter(default_headless=True)
        close = asyncio.create_task(closing.close_profile("profile-A"))
        await start_close.wait()
        open_ = asyncio.create_task(opening.open_profile("profile-A"))
        await asyncio.sleep(0)
        assert [url for url, _ in requests] == ["/browser/close"]
        release_close.set()
        assert await close
        assert (await open_).ws_endpoint.endswith("/new")
        assert [url for url, _ in requests] == ["/browser/close", "/browser/pids/all", "/browser/pids/all", "/browser/open"]
        assert requests[-1][1]["args"] == ["--headless=new", "--mute-audio"]

    asyncio.run(run())


def test_closing_profile_is_not_reported_as_already_open(monkeypatch):
    async def run():
        async def post(self, url, *_args, **_kwargs):
            data = {"profile-A": 123, "profile-B": 456} if url == "/browser/pids/all" else {}
            return {"data": data}

        monkeypatch.setattr(BitBrowserAdapter, "_post", post)
        assert await BitBrowserAdapter().close_profile("profile-A")
        assert await BitBrowserAdapter().list_alive_profile_ids() == ["profile-B"]

    asyncio.run(run())


def test_trigger_upload_file_uses_cdp_for_over_50mb_error(tmp_path):
    video = tmp_path / "big_short.mp4"
    video.write_bytes(b"0" * 1024)
    cdp_calls = []

    class FakeCdp:
        async def send(self, method, params=None):
            cdp_calls.append((method, params))
            if method == "Runtime.evaluate":
                return {"result": {"objectId": "obj-file-input-1"}}
            return {}

        async def detach(self):
            cdp_calls.append(("detach", None))

    file_input = Control()

    async def fail_50mb(_path):
        raise RuntimeError("Cannot transfer files larger than 50Mb to a browser not co-located with the server")

    file_input.set_input_files = fail_50mb
    page = StudioPage({
        "input[type='file'][name='Filedata'], input[type='file']": file_input,
        "#textbox": Control(),
    })
    page.context = SimpleNamespace(new_cdp_session=AsyncMock(return_value=FakeCdp()))

    asyncio.run(uploader._trigger_upload_file(page, video))
    assert any(
        m == "DOM.setFileInputFiles" and p == {"files": [str(video.resolve())], "objectId": "obj-file-input-1"}
        for m, p in cdp_calls
    )


def test_bitbrowser_reuses_warm_headless_session_without_extra_open(monkeypatch):
    async def run():
        open_calls = []

        async def post(self, url, payload, **_):
            if url == "/browser/open":
                open_calls.append(payload)
                return {"data": {"ws": "ws://localhost:9876/devtools/browser/warm1"}}
            if url == "/browser/pids/all":
                return {"data": {"profile-warm": 999}}
            return {"data": {}}

        monkeypatch.setattr(BitBrowserAdapter, "_post", post)
        a1 = BitBrowserAdapter(default_headless=True)
        a2 = BitBrowserAdapter(default_headless=True)
        s1 = await a1.open_profile("profile-warm")
        s2 = await a2.open_profile("profile-warm")
        assert s1.ws_endpoint == s2.ws_endpoint
        # Second call reused warm headless session -> /browser/open only called ONCE!
        assert len(open_calls) == 1
        assert open_calls[0]["args"] == ["--headless=new", "--mute-audio"]
        await BitBrowserAdapter.close_all_managed_headless_sessions()

    asyncio.run(run())


def test_bitbrowser_headless_mute_args_and_visible_unmuted(monkeypatch):
    async def run():
        open_calls = []

        async def post(self, url, payload, **_):
            if url == "/browser/open":
                open_calls.append(payload)
                args = payload.get("args") or []
                if payload["id"] == "prof-fallback" and "--headless=new" in args:
                    raise BrowserAdapterError("legacy chrome rejects headless=new")
                return {"data": {"ws": f"ws://localhost:9876/devtools/browser/{payload['id']}"}}
            return {"data": {}}

        monkeypatch.setattr(BitBrowserAdapter, "_post", post)
        adapter = BitBrowserAdapter(default_headless=True)

        # 1) Manual visible launch stays unmuted
        await adapter.open_profile("prof-visible", headless=False)
        assert "args" not in open_calls[-1]

        # 2) Fallback from --headless=new to --headless keeps --mute-audio
        await adapter.open_profile("prof-fallback")
        assert open_calls[-2]["args"] == ["--headless=new", "--mute-audio"]
        assert open_calls[-1]["args"] == ["--headless", "--mute-audio"]

        # 3) Explicit --mute-audio is not duplicated
        await adapter.open_profile("prof-dedupe", args=["--mute-audio", "--window-size=1280,720"])
        assert open_calls[-1]["args"] == ["--headless=new", "--mute-audio", "--window-size=1280,720"]

        # 4) Explicit --headless flag still appends --mute-audio once
        await adapter.open_profile("prof-explicit", args=["--headless=new"])
        assert open_calls[-1]["args"] == ["--headless=new", "--mute-audio"]

        await BitBrowserAdapter.close_all_managed_headless_sessions()

    asyncio.run(run())
