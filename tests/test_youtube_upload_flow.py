from __future__ import annotations

import asyncio
import json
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

    def nth(self, _):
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

    async def evaluate(self, _, request):
        # 23:45 on Dec 8 in the Studio browser. The app's host clock is not used.
        at = request["epoch"] or 1796744700000 + request["delay"] * 60000
        return {
            "zone": "Asia/Singapore", "offset": 480, "now": 1796744700000, "at": at,
            "date": "2026-12-09", "time": "00:45", "dates": ["Dec 9, 2026", "12/9/2026"],
            "times": ["12:45 AM"], "representable": True,
        }

    def locator(self, selector):
        return self.controls.get(selector, Control(visible=False))

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    async def screenshot(self, *, path, **_):
        Path(path).write_bytes(b"mock screenshot")
        self.screenshots.append(path)


class StudioOptions:
    def __init__(self, *options):
        self.options = options

    @property
    def first(self):
        return self.options[0]

    async def all(self):
        return list(self.options)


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
        PUBLIC_RADIO: public, uploader._SCHEDULE_TIMEZONE: Control(text="Local Time"),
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
        uploader._SCHEDULE_TIMEZONE: Control(text="Local Time"),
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


@pytest.fixture
def schedule_controls():
    field_date, field_time = Control(), Control()
    trigger = Control()
    controls = {
        SCHEDULE_RADIO: Control(select=True), DATE_TRIGGER: trigger,
        uploader._SCHEDULE_TIMEZONE: Control(text="Local Time"),
        DATE_FIELD: field_date, TIME_FIELD: field_time,
    }
    return SimpleNamespace(controls=controls, date=field_date, time=field_time, trigger=trigger)


def test_schedule_reads_normalized_committed_values_in_the_browser_timezone(clock, schedule_controls, monkeypatch):
    form = schedule_controls
    form.date.value = "Dec 8, 2026"
    form.time.value = "11:45 PM"
    page = StudioPage(form.controls)
    evaluate = AsyncMock(side_effect=page.evaluate)
    monkeypatch.setattr(page, "evaluate", evaluate)
    actions = []

    async def commit_date(key, **_):
        actions.append((key, form.date.value))
        form.date.visible = False
        form.trigger.text = "Dec 9, 2026"

    async def commit_time(key, **_):
        actions.append((key, form.time.value))
        form.time.value = "12:45 a.m."

    monkeypatch.setattr(form.date, "press", commit_date)
    monkeypatch.setattr(form.time, "press", commit_time)
    form.controls[uploader._SCHEDULE_TIMEZONE] = Control(text="(GMT+08:00) Local Time")

    target = asyncio.run(uploader._configure_visibility(page, {"visibility": "schedule"}))

    assert actions == [("Enter", "Dec 9, 2026"), ("Enter", "12:45 AM")]
    assert (target.date, target.time, target.zone) == ("2026-12-09", "00:45", "Asia/Singapore")
    assert [call.args[1] for call in evaluate.await_args_list] == [
        {"delay": 60, "epoch": None}, {"delay": 0, "epoch": target.epoch},
    ]


@pytest.mark.parametrize(("field", "label"), [("date", "定时发布日期"), ("time", "定时发布时间")])
def test_schedule_needs_matching_post_commit_readback(clock, schedule_controls, monkeypatch, field, label):
    control = getattr(schedule_controls, field)

    async def reset_value(*_, **__):
        control.value = ""

    monkeypatch.setattr(control, "press", reset_value)
    with pytest.raises(uploader.YouTubeUploadError, match=f"{label}读回值与目标不符"):
        asyncio.run(uploader._configure_visibility(StudioPage(schedule_controls.controls), {"visibility": "schedule"}))


@pytest.mark.parametrize("text", ["", "Time zone", "GMT-05:00", "GMT+08:3", "GMT+07:60"])
def test_schedule_blocks_unconfirmed_studio_timezone(clock, schedule_controls, text):
    # A browser-matching data attribute can't substitute for the displayed timezone.
    schedule_controls.controls[uploader._SCHEDULE_TIMEZONE] = Control(text=text, attrs={"data-timezone": "Asia/Singapore"})
    with pytest.raises(uploader.YouTubeUploadError, match="界面使用 Studio 本地时区"):
        asyncio.run(uploader._configure_visibility(StudioPage(schedule_controls.controls), {"visibility": "schedule"}))


@pytest.mark.parametrize("layout", ["missing", "hidden", "read_error"])
def test_schedule_stops_before_editing_when_timezone_cannot_be_read(clock, schedule_controls, monkeypatch, layout):
    selector = uploader._SCHEDULE_TIMEZONE
    if layout == "missing":
        schedule_controls.controls.pop(selector)
    elif layout == "hidden":
        schedule_controls.controls[selector].visible = False
    else:
        unreadable = AsyncMock(side_effect=TimeoutError("Studio removed the timezone control"))
        monkeypatch.setattr(schedule_controls.controls[selector], "inner_text", unreadable)

    with pytest.raises(uploader.YouTubeUploadError, match="未显示可读的时区"):
        asyncio.run(uploader._configure_visibility(StudioPage(schedule_controls.controls), {"visibility": "schedule"}))

    assert schedule_controls.trigger.clicks == []
    assert schedule_controls.time.presses == []


def test_schedule_rejects_the_repeated_wall_time_during_a_clock_change(clock, schedule_controls, monkeypatch):
    page = StudioPage(schedule_controls.controls)
    evaluate = page.evaluate

    async def ambiguous(*args):
        return {**await evaluate(*args), "representable": False}

    monkeypatch.setattr(page, "evaluate", ambiguous)
    with pytest.raises(uploader.YouTubeUploadError, match="无法唯一填写"):
        asyncio.run(uploader._configure_visibility(page, {"visibility": "schedule"}))


@pytest.mark.parametrize("value", [None, "", "unexpected", "PUBLIC"])
def test_rejects_unknown_visibility_without_clicking_any_radio(clock, value):
    public = Control(select=True)
    with pytest.raises(uploader.YouTubeUploadError, match="无效的 YouTube 发布可见性"):
        asyncio.run(uploader._configure_visibility(StudioPage({PUBLIC_RADIO: public}), {"visibility": value}))
    assert public.clicks == []


def add_advanced_details(page, monkeypatch, *, accept_language=True, expect_selection=True):
    category, language = uploader._DETAIL_FIELDS
    category_control = Control()
    language_control = Control(text="French")
    selected_category = Control(text="Music")
    category_option = Control(text="People & Blogs", attrs={"value": "22"})
    language_option = Control(text="English (United Kingdom)", attrs={"data-language-code": "en-GB"})
    generic_english = Control(text="English", attrs={"data-language-code": "en"})

    async def select_category(*, element, **_):
        assert element is category_option
        category_control.value = "22"
        selected_category.text = "People & Blogs"

    async def select_language(**_):
        language_option.clicks.append(False)
        if accept_language:
            language_control.text = "English (United Kingdom)"

    category_option.evaluate = AsyncMock(return_value="22")
    category_option.element_handle = AsyncMock(return_value=category_option)
    category_control.locator = lambda selector: (
        StudioOptions(category_option) if selector == "option" else selected_category
    )
    category_control.select_option = AsyncMock(side_effect=select_category)
    language_control.locator = lambda _: Control(visible=False)
    monkeypatch.setattr(language_option, "click", select_language)
    title_and_description = Control()
    youtube_controls = {
        "#textbox": title_and_description,
        "tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']": Control(select=True),
        "tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_NO']": Control(select=True),
    }
    if expect_selection:
        youtube_controls.update({
            category.native: category_control,
            language.trigger: language_control,
            uploader._DETAIL_OPTIONS: StudioOptions(generic_english, language_option),
        })
        for spec, local_selector, control in (
            (category, category.native, category_control), (language, language.trigger, language_control),
        ):
            for selector in (local_selector, f"{spec.native}, {spec.trigger}"):
                youtube_controls[", ".join(f"{part}:visible" for part in selector.split(", "))] = control
    page.controls.update(youtube_controls)
    return SimpleNamespace(category=category_control, language=language_control, language_option=language_option)


def test_optional_category_and_language_selection_checks_exact_values(clock, monkeypatch):
    page = StudioPage()
    controls = add_advanced_details(page, monkeypatch)
    options = {"category": "22", "language": "  en-GB "}

    selections = asyncio.run(uploader._fill_details(page, title="Test", description="", opts=options))

    assert [choice.field.key for choice in selections] == ["category", "language"]
    assert controls.category.value == "22"
    assert controls.language_option.clicks == [False]
    asyncio.run(uploader._verify_mounted_detail_selections(selections))


def test_blank_category_and_language_keep_studio_defaults(clock, monkeypatch):
    page = StudioPage()
    add_advanced_details(page, monkeypatch, expect_selection=False)
    selections = asyncio.run(uploader._fill_details(
        page, title="Test", description="", opts={"category": "  ", "language": ""},
    ))
    assert selections == ()


@pytest.mark.parametrize("kind", ["missing_field", "missing_option", "unchanged"])
def test_configured_video_language_requires_a_matching_readback(kind, clock, monkeypatch):
    page = StudioPage()
    add_advanced_details(page, monkeypatch, accept_language=False, expect_selection=kind != "missing_field")
    option = "English (United" if kind == "missing_option" else "en-GB"
    with pytest.raises(uploader.YouTubeUploadError, match="视频语言"):
        asyncio.run(uploader._fill_details(page, title="Test", description="", opts={"language": option}))


def test_rewritten_metadata_keeps_configured_rules_and_studio_length_limits(monkeypatch):
    rewrite = AsyncMock(return_value=(
        "[Daily] [Daily] @spammer unsafe #shortstory #SHORTS\n" + "🙂" * 100 + " #Shorts",
        "unsafe " + "🙂" * 5000,
    ))
    monkeypatch.setattr(uploader, "rewrite_title_description", rewrite)
    options = {
        "llm_rewrite_enabled": True, "title_prefix": "[Daily] ",
        "append_shorts_tag": True, "strip_mentions": True,
        "sensitive_words": [{"find": "unsafe", "replace": "safe"}],
    }

    title, description = asyncio.run(uploader.prepare_publish_metadata(
        raw_title="Source", publish_options=options, llm_config={"enabled": True},
    ))

    assert title.startswith("[Daily] safe #shortstory ")
    assert title.endswith(" #Shorts")
    assert title.split().count("#Shorts") == 1
    assert len(title.encode("utf-16-le")) <= 200
    assert description.startswith("safe 🙂")
    assert len(description.encode("utf-16-le")) <= 10000
    assert "unsafe" not in description
    assert rewrite.await_args.kwargs["origin_title"] == "[Daily] Source #Shorts"


@pytest.mark.parametrize("rewrite_fails", [False, True])
def test_local_metadata_is_the_fallback_for_unusable_rewrites(monkeypatch, rewrite_fails):
    rewrite = AsyncMock(return_value=("blocked @someone #Shorts", "blocked"))
    if rewrite_fails:
        rewrite.side_effect = uploader.LLMRewriteError("Request failed")
    monkeypatch.setattr(uploader, "rewrite_title_description", rewrite)
    options = {
        "llm_rewrite_enabled": True, "title_prefix": "[Daily] ", "title_suffix": " [End]",
        "append_shorts_tag": True, "strip_mentions": True,
        "sensitive_words": [{"find": "blocked", "replace": ""}],
    }

    title, description = asyncio.run(uploader.prepare_publish_metadata(
        raw_title="Keep this", publish_options=options, llm_config={"enabled": True},
    ))

    assert title == "[Daily] Keep this [End] #Shorts"
    assert description == "Keep this"


def test_echoed_title_suffix_is_applied_once(monkeypatch):
    monkeypatch.setattr(uploader, "rewrite_title_description", AsyncMock(return_value=(
        "[Daily] New title [End] #Shorts", "New description",
    )))
    options = {"llm_rewrite_enabled": True, "title_prefix": "[Daily] ", "title_suffix": " [End]", "append_shorts_tag": True}
    title, _ = asyncio.run(uploader.prepare_publish_metadata(
        raw_title="Original title", publish_options=options, llm_config={"enabled": True},
    ))
    assert title == "[Daily] New title [End] #Shorts"


@pytest.mark.parametrize(("source", "rewrite", "expected"), [
    ("Original", "Rewrite #SHORTS", "Original"),
    ("Original", "Rewrite #shortstory", "Rewrite #shortstory"),
    ("Original #Shorts", "Rewrite #Shorts", "Rewrite #Shorts"),
    ("Original #Shorts", "Rewrite #Shorts #SHORTS", "Original #Shorts"),
    ("Original #Shorts", "Rewrite omitted the tag", "Original #Shorts"),
])
def test_rewriting_keeps_original_shorts_tags_when_automatic_tagging_is_off(monkeypatch, source, rewrite, expected):
    monkeypatch.setattr(uploader, "rewrite_title_description", AsyncMock(return_value=(rewrite, "New description")))
    title, description = asyncio.run(uploader.prepare_publish_metadata(
        raw_title=source, publish_options={"llm_rewrite_enabled": True, "append_shorts_tag": False},
        llm_config={"enabled": True},
    ))

    assert title == expected
    assert description == "New description"


@pytest.mark.parametrize("invalid", [None, 42, "\x00", "\u200b\u200d", "text\x1f", "<invalid>", "\ud800"])
@pytest.mark.parametrize("field", ["title", "description"])
def test_invalid_model_fields_use_local_metadata_independently(monkeypatch, invalid, field):
    valid_text = "Family 👩‍👩‍👧"
    rewrite = (invalid, valid_text) if field == "title" else (valid_text, invalid)
    monkeypatch.setattr(uploader, "rewrite_title_description", AsyncMock(return_value=rewrite))
    result = asyncio.run(uploader.prepare_publish_metadata(
        raw_title="Original\x00 <source>", publish_options={"llm_rewrite_enabled": True}, llm_config={"enabled": True},
    ))

    expected = ("Original source", valid_text) if field == "title" else (valid_text, "Original source")
    assert result == expected


@pytest.mark.parametrize("model_title", [None, "\x00", "\u200b", "<invalid>"])
def test_metadata_fallback_applies_to_parsed_json_rewrite(monkeypatch, model_title):
    from backend.services import llm_rewriter

    reply = Mock()
    content = json.dumps({"title": model_title, "description": "Updated description"})
    reply.json.return_value = {"choices": [{"message": {"content": content}}]}
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = reply
    monkeypatch.setattr(llm_rewriter.httpx, "AsyncClient", Mock(return_value=client))

    result = asyncio.run(uploader.prepare_publish_metadata(
        raw_title="Original", publish_options={"llm_rewrite_enabled": True},
        llm_config={"enabled": True, "api_key": "mock-key"},
    ))

    assert result == ("Original", "Updated description")


@pytest.mark.parametrize("not_for_kids,altered", [(True, False), (False, True)])
def test_publication_declarations_wait_for_delayed_radio_and_read_back_both(clock, not_for_kids, altered):
    toggle = Control()
    audience = Control(select=True)

    class DelayedRadio(Control):
        async def wait_for(self, **_):
            while not await self.is_visible():
                await uploader.asyncio.sleep(0.25)

    synthesis = DelayedRadio(select=True, visible=lambda: bool(toggle.clicks) and clock.seconds >= 1.15)
    audience_name = "VIDEO_MADE_FOR_KIDS_NOT_MFK" if not_for_kids else "VIDEO_MADE_FOR_KIDS_MFK"
    synthesis_name = "VIDEO_HAS_ALTERED_CONTENT_YES" if altered else "VIDEO_HAS_ALTERED_CONTENT_NO"
    page = StudioPage({
        "#textbox": Control(),
        "#toggle-button": toggle,
        f"tp-yt-paper-radio-button[name='{audience_name}']": audience,
        f"tp-yt-paper-radio-button[name='{synthesis_name}']": synthesis,
    })

    asyncio.run(uploader._fill_details(
        page, title="title", description="",
        opts={"not_made_for_kids": not_for_kids, "altered_content": altered},
    ))

    assert audience.clicks == synthesis.clicks == toggle.clicks == [False]
    assert audience.attrs["aria-checked"] == synthesis.attrs["aria-checked"] == "true"
    assert clock.seconds >= 1.15


@pytest.mark.parametrize("failed_declaration", ["missing_audience", "audience_no", "synthesis_no", "contradictory"])
def test_publication_declarations_block_missing_and_explicitly_rejected_values(clock, failed_declaration):
    options = {"not_made_for_kids": True, "altered_content": False}
    accepts_audience = failed_declaration != "audience_no"
    accepts_synthesis = failed_declaration != "synthesis_no"
    page = StudioPage({
        "#textbox": Control(),
        "tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']": Control(
            visible=failed_declaration != "missing_audience", select=accepts_audience,
            attrs={"aria-checked": "false", "checked": ""},
        ),
        "tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_NO']": Control(
            select=accepts_synthesis, attrs={"aria-checked": "false", "checked": ""},
        ),
        "tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_YES']": Control(
            attrs={"aria-checked": "true" if failed_declaration == "contradictory" else "false"},
        ),
    })

    label = "儿童受众声明" if failed_declaration in {"missing_audience", "audience_no"} else "合成内容声明"
    with pytest.raises(uploader.YouTubeUploadError, match=label):
        asyncio.run(uploader._fill_details(page, title="title", description="", opts=options))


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
def test_fresh_page_level_processing_notice_does_not_confirm(clock, notice):
    page = StudioPage({
        "#done-button:visible": Control(visible=lambda: clock.seconds < 2),
        uploader.UPLOAD_DIALOG_SELECTOR: Control(),
        uploader.UPLOAD_NOTICE_SELECTOR: Control(visible=lambda: clock.seconds >= 2, text=notice),
    })

    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
        asyncio.run(uploader._wait_for_publish_confirmation(
            page, video_url="https://youtu.be/preview", timeout_seconds=5,
        ))
    assert clock.seconds == 5


def test_first_frame_unlinked_processing_dialog_does_not_confirm(clock):
    page = StudioPage({
        "#done-button:visible": Control(),
        uploader.PUBLISH_DIALOG_SELECTOR: Control(text="正在处理视频"),
        uploader.UPLOAD_NOTICE_SELECTOR: Control(text="正在处理视频"),
    })

    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
        asyncio.run(uploader._wait_for_publish_confirmation(
            page, video_url="https://youtu.be/overlay", timeout_seconds=5,
        ))
    assert clock.seconds == 5


@pytest.mark.parametrize("link_changes", [False, True])
def test_already_visible_dialog_needs_a_new_id_matching_this_upload(clock, link_changes):
    old_link, new_link = "https://youtu.be/OldVideo123", "https://youtu.be/NewVideo123"
    target_link = new_link if link_changes else old_link
    page = StudioPage({
        uploader.PUBLISH_DIALOG_SELECTOR: Control(text="Video processing"),
        "ytcp-video-share-dialog a#share-url[href]": Control(attrs={
            "href": lambda: new_link if link_changes and clock.seconds >= 2 else old_link,
        }),
    })
    confirmation = uploader._wait_for_publish_confirmation(page, video_url=target_link, timeout_seconds=5)
    if link_changes:
        assert asyncio.run(confirmation) == new_link
        assert clock.seconds == 3
    else:
        with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
            asyncio.run(confirmation)


@pytest.mark.parametrize("target,modal_id,old_id,expected", [
    ("", "", "", ""),
    ("", "QWErty_1234", "", "QWErty_1234"),
    ("", "QWErty_1234", "QWErty_1234", ""),
    ("S0me_Video1", "QWErty_1234", "", ""),
])
def test_fresh_dialog_needs_attribution_or_a_new_unique_id(clock, target, modal_id, old_id, expected):
    def modal_visible():
        return clock.seconds >= 2

    page = StudioPage({
        "#done-button:visible": Control(),
        uploader.PUBLISH_DIALOG_SELECTOR: Control(visible=modal_visible, text="Video processing"),
        "ytcp-video-share-dialog a#share-url[href]": Control(
            visible=lambda: bool(modal_id) and modal_visible(),
            attrs={"href": f"https://youtu.be/{modal_id}"},
        ),
    })
    confirm = uploader._wait_for_publish_confirmation(
        page,
        video_url=f"https://youtu.be/{target}" if target else "",
        existing_video_ids={old_id} if old_id else set(),
        timeout_seconds=5,
    )
    if expected:
        assert asyncio.run(confirm) == f"https://youtu.be/{expected}"
        assert clock.seconds == 3
    else:
        with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
            asyncio.run(confirm)


def test_unidentified_upload_does_not_adopt_a_generic_link_from_new_dialog(clock):
    visible = lambda: clock.seconds >= 2
    page = StudioPage({
        uploader.PUBLISH_DIALOG_SELECTOR: Control(visible=visible, text="Video processing"),
        f"{uploader.PROCESSING_DIALOG_SELECTOR} a[href]": Control(
            visible=visible, attrs={"href": "https://youtu.be/HelpVideo12"},
        ),
    })
    with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
        asyncio.run(uploader._wait_for_publish_confirmation(page, timeout_seconds=5))


@pytest.mark.parametrize("notice_id,accepted", [("", False), ("OldVideo123", False), ("NewVideo123", True)])
def test_explicit_success_toast_requires_this_upload_id(clock, notice_id, accepted):
    notice = "Video published" + (f" https://youtu.be/{notice_id}." if notice_id else "")
    page = StudioPage({
        "#done-button:visible": Control(visible=lambda: clock.seconds < 2),
        uploader.UPLOAD_NOTICE_SELECTOR: Control(visible=lambda: clock.seconds >= 2, text=notice),
    })
    confirm = uploader._wait_for_publish_confirmation(
        page, video_url="https://youtu.be/NewVideo123", timeout_seconds=5,
    )
    if accepted:
        assert asyncio.run(confirm) == "https://youtu.be/NewVideo123"
    else:
        with pytest.raises(uploader.YouTubePublishConfirmationUnknown, match="未收到 YouTube 发布确认"):
            asyncio.run(confirm)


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
    inject_file, fill_details, wait_ready = AsyncMock(), AsyncMock(return_value=()), AsyncMock()
    actual_fill_details = uploader._fill_details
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
        actual_fill_details=actual_fill_details,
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


@pytest.mark.parametrize("auto_close", [True, False])
def test_upload_releases_profile_lease_when_cancelled(upload_flow, auto_close):
    adapter = upload_flow.adapter
    adapter.acquire_profile = AsyncMock(return_value=SimpleNamespace(ws_endpoint="ws://localhost/leased"))
    adapter.release_profile = AsyncMock()

    def progress(pct, _):
        if pct == 18.0:
            upload_flow.cancel_event.set()

    with pytest.raises(uploader.YouTubeUploadCancelled):
        upload_flow.run(progress_cb=progress, publish_options={"auto_close_window": auto_close})

    adapter.acquire_profile.assert_awaited_once_with("profile-A")
    adapter.release_profile.assert_awaited_once_with("profile-A", keep_open=not auto_close)
    adapter.open_profile.assert_not_called()
    adapter.close_profile.assert_not_called()
    assert upload_flow.page.closed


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


@pytest.mark.parametrize(("change", "label"), [
    ("date", "定时发布日期"), ("time", "定时发布时间"), ("zone", "本地时区"),
    ("expired", "已过"), ("radio", "失去选中状态"),
    ("hidden_timezone", "未显示可读的时区"), ("unreadable_timezone", "界面使用 Studio 本地时区"),
])
def test_schedule_must_still_match_just_before_submission(upload_flow, schedule_controls, monkeypatch, change, label):
    page = upload_flow.page
    page.controls.update(schedule_controls.controls)
    evaluate = page.evaluate

    async def changed_clock(*args):
        readback = await evaluate(*args)
        if upload_flow.wait_ready.await_count:
            if change == "zone":
                readback["zone"] = "Asia/Shanghai"
            elif change == "expired":
                readback["now"] = readback["at"]
        return readback

    monkeypatch.setattr(page, "evaluate", changed_clock)

    def change_control(*_, **__):
        if change == "radio":
            schedule_controls.controls[SCHEDULE_RADIO].attrs["aria-checked"] = "false"
        elif change == "hidden_timezone":
            schedule_controls.controls[uploader._SCHEDULE_TIMEZONE].visible = False
        elif change == "unreadable_timezone":
            schedule_controls.controls[uploader._SCHEDULE_TIMEZONE].text = "Time zone"
        elif change in {"date", "time"}:
            getattr(schedule_controls, change).value = "mismatch"

    upload_flow.wait_ready.side_effect = change_control
    begin_submission = Mock(return_value=True)

    with pytest.raises(uploader.YouTubeUploadError, match=label):
        upload_flow.run(publish_options={"visibility": "schedule"}, begin_submission_cb=begin_submission)

    begin_submission.assert_not_called()
    assert upload_flow.done.clicks == [True]
    assert upload_flow.public.clicks == []


def test_verified_schedule_uses_the_bound_studio_confirmation(upload_flow, schedule_controls):
    page = upload_flow.page
    page.controls.update(schedule_controls.controls)

    def submitted():
        return False in upload_flow.done.clicks

    video_url = "https://youtu.be/BoundVideo1"
    page.controls.update({
        "#done-button:visible": upload_flow.done,
        "ytcp-video-info a[href], a.style-scope.ytcp-video-info[href]": Control(
            visible=lambda: upload_flow.wait_ready.await_count > 0 and not submitted(), attrs={"href": video_url},
        ),
        uploader.UPLOAD_NOTICE_SELECTOR: Control(visible=submitted, text=f"Video scheduled {video_url}"),
    })
    upload_flow.done.visible = lambda: not submitted()
    begin_submission = Mock(return_value=True)

    result = upload_flow.run(publish_options={"visibility": "schedule"}, begin_submission_cb=begin_submission)

    assert result["visibility"] == "schedule"
    assert result["youtube_url"] == video_url
    assert upload_flow.done.clicks == [True, False]
    assert upload_flow.public.clicks == []
    begin_submission.assert_called_once_with()


def test_changed_video_language_blocks_submission(upload_flow, monkeypatch):
    controls = add_advanced_details(upload_flow.page, monkeypatch)
    upload_flow.fill_details.side_effect = upload_flow.actual_fill_details

    def revert_language(*_, **__):
        controls.language.text = "French"

    upload_flow.wait_ready.side_effect = revert_language
    begin_submission = Mock(return_value=True)
    with pytest.raises(uploader.YouTubeUploadError, match="视频语言已失去选中状态"):
        upload_flow.run(publish_options={"language": "en-GB"}, begin_submission_cb=begin_submission)

    begin_submission.assert_not_called()
    assert upload_flow.done.clicks == [True]


def test_declaration_lost_after_upload_wait_blocks_submission(upload_flow):
    altered_no = Control(attrs={"aria-checked": "true"})
    upload_flow.page.controls["tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_NO']"] = altered_no

    def lose_declaration(*_, **__):
        altered_no.attrs["aria-checked"] = "false"

    upload_flow.wait_ready.side_effect = lose_declaration
    begin_submission = Mock(return_value=True)
    with pytest.raises(uploader.YouTubeUploadError, match="合成内容声明已失去选中状态"):
        upload_flow.run(begin_submission_cb=begin_submission)
    assert upload_flow.done.clicks == [True]
    begin_submission.assert_not_called()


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
