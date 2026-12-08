"""YouTube Studio account health checker & Shorts auto-uploader via Playwright CDP."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from threading import Event
from typing import Any, Awaitable, Callable, TypeGuard
from unicodedata import category as unicode_category, normalize
from urllib.parse import parse_qs, urlsplit

from backend.adapters.browser_base import BrowserAdapter, BrowserAdapterError, BrowserSessionInfo
from backend.config import DEFAULT_PUBLISH_OPTIONS, deep_merge
from backend.services.llm_rewriter import LLMRewriteError, rewrite_title_description


logger = logging.getLogger(__name__)


class YouTubeUploadError(Exception):
    """Raised when YouTube Shorts upload fails; optionally carries error screenshot path."""

    def __init__(self, message: str, screenshot_path: str = "", *, explicit_studio_error: bool = False):
        super().__init__(message)
        self.screenshot_path = screenshot_path
        self.explicit_studio_error = explicit_studio_error


class YouTubeUploadCancelled(YouTubeUploadError):
    """The upload stopped before submitting to YouTube."""


class YouTubePublishConfirmationUnknown(YouTubeUploadError):
    """YouTube may have accepted the submission, but the result could not be verified."""

    def __init__(self, message: str):
        super().__init__(f"{message}。请先在 YouTube Studio 核实视频状态，再决定是否手动重试")


@dataclass
class AccountCheckResult:
    status: str  # normal | not_logged_in | abnormal
    detail: str
    channel_name: str = ""
    screenshot_path: str = ""


# ============================================================
# Metadata & Title Preparation (SPEC Defaults: Original Title, Public, Not Made For Kids)
# ============================================================

_SHORTS_TAG = re.compile(r"(?<!\w)#shorts(?!\w)", re.IGNORECASE)
_STUDIO_INVALID_TEXT = re.compile(r"[<>\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")


def _sensitive_rules(opts: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (str(rule["find"]), str(rule.get("replace") or ""))
        for rule in opts.get("sensitive_words") or []
        if isinstance(rule, dict) and rule.get("find")
    ]


def _replace_sensitive(text: str, rules: list[tuple[str, str]]) -> str:
    for find, replacement in rules:
        text = text.replace(find, replacement)
    return text


def _truncate_studio_text(text: str, limit: int) -> str:
    # Studio counts UTF-16 code units. Do not split a supplementary character.
    return text.encode("utf-16-le", errors="ignore")[:limit * 2].decode("utf-16-le", errors="ignore")


def _has_visible_metadata(text: str) -> bool:
    return any(unicode_category(char)[0] in "LNPS" for char in text)


def _valid_studio_rewrite(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and not _STUDIO_INVALID_TEXT.search(value) and _has_visible_metadata(value)


def _format_title(value: str, opts: dict[str, Any], rules: list[tuple[str, str]]) -> str:
    title = " ".join(value.split())
    if opts.get("strip_mentions"):
        title = re.sub(r"@[\w.\-]+", "", title).strip()
    append_shorts = opts.get("append_shorts_tag")
    if append_shorts:
        title = " ".join(_SHORTS_TAG.sub("", title).split())

    prefix = str(opts.get("title_prefix") or "")
    suffix = str(opts.get("title_suffix") or "")
    # A rewrite can echo the original title, including configured affixes.
    for existing in dict.fromkeys((prefix, _replace_sensitive(prefix, rules))):
        while existing and title.startswith(existing):
            title = title.removeprefix(existing)
    for existing in dict.fromkeys((suffix, _replace_sensitive(suffix, rules))):
        while existing and title.endswith(existing):
            title = title.removesuffix(existing)
    if not _has_visible_metadata(_STUDIO_INVALID_TEXT.sub("", _replace_sensitive(title, rules))):
        return ""
    safe_title = _STUDIO_INVALID_TEXT.sub("", _replace_sensitive(f"{prefix}{title}{suffix}", rules))
    title = " ".join(safe_title.split())
    if opts.get("strip_mentions"):
        title = " ".join(re.sub(r"@[\w.\-]+", "", title).split())

    if append_shorts:
        title = " ".join(_SHORTS_TAG.sub("", title).split())
        title = _SHORTS_TAG.sub("", _truncate_studio_text(title, 92)).rstrip()
        if title:
            title += " #Shorts"
    else:
        title = _truncate_studio_text(title, 100).rstrip()
    return title if _has_visible_metadata(title) and not any(find in title for find, _ in rules) else ""


def _format_description(value: str, rules: list[tuple[str, str]]) -> str:
    safe_text = _STUDIO_INVALID_TEXT.sub("", _replace_sensitive(value, rules)).strip()
    description = _truncate_studio_text(safe_text, 5000)
    if not _has_visible_metadata(description) or any(find in description for find, _ in rules):
        return ""
    return description


def build_publish_metadata(
    *,
    raw_title: str,
    raw_description: str = "",
    author: str = "",
    publish_options: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Prepare YouTube Shorts title (<= 100 chars) and description according to configured rules."""
    opts = deep_merge(DEFAULT_PUBLISH_OPTIONS, publish_options or {})

    base_title = re.sub(r"[\r\n]+", " ", raw_title or "").strip()
    if not base_title:
        base_title = "Short Video"

    # Extract hashtags before any cleaning
    hashtags = " ".join(re.findall(r"#\S+", base_title + " " + (raw_description or "")))

    rules = _sensitive_rules(opts)
    title = _format_title(base_title, opts, rules) or _format_title("Shorts", opts, rules)
    if not title:
        raise YouTubeUploadError("标题设置与敏感词规则冲突，无法生成发布标题")
    template = str(opts.get("description_template") or "{origin_title}")
    description = (
        template.replace("{origin_title}", base_title)
        .replace("{author}", author or "")
        .replace("{hashtags}", hashtags)
        .strip()
    )
    return title, _format_description(description, rules)


async def prepare_publish_metadata(
    *,
    raw_title: str,
    raw_description: str = "",
    author: str = "",
    publish_options: dict[str, Any] | None = None,
    llm_config: dict[str, Any] | None = None,
    proxy_url: str = "",
) -> tuple[str, str]:
    opts = deep_merge(DEFAULT_PUBLISH_OPTIONS, publish_options or {})
    title, desc = build_publish_metadata(
        raw_title=raw_title,
        raw_description=raw_description,
        author=author,
        publish_options=opts,
    )
    if opts.get("llm_rewrite_enabled") and llm_config and llm_config.get("enabled"):
        try:
            rw_title, rw_desc = await rewrite_title_description(
                origin_title=title,
                origin_description=desc,
                author=author,
                llm_config=llm_config,
                proxy_url=proxy_url,
            )
        except LLMRewriteError:
            logger.warning("AI 改写失败，使用本地生成的标题和描述")
            return title, desc
        rules = _sensitive_rules(opts)
        if _valid_studio_rewrite(rw_title) and rw_title != title:
            candidate = _format_title(rw_title, opts, rules)
            # With automatic tagging off, keep the local title if the model changes its Shorts tags.
            keeps_shorts_tags = _SHORTS_TAG.findall(candidate) == _SHORTS_TAG.findall(title)
            if candidate and (opts.get("append_shorts_tag") or keeps_shorts_tags):
                title = candidate
        if _valid_studio_rewrite(rw_desc) and rw_desc != desc:
            desc = _format_description(rw_desc, rules) or desc
    return title, desc


# ============================================================
# Page State Classifier (normal / not_logged_in / abnormal)
# ============================================================

ABNORMAL_PATTERNS = [
    ("账号被停用/封禁", [
        "account has been suspended", "account has been terminated", "channel was removed",
        "unable to access a google product", "您的账号已被停用", "频道已被移除", "账号已暂停",
    ]),
    ("触发 Google 安全验证/验证码", [
        "verify it's you", "confirm it's you", "unusual activity", "captcha",
        "verify your phone", "验证您的身份", "异常活动", "输入验证码", "手机号验证",
    ]),
    ("上传功能受限/版权或社区警告", [
        "uploading is disabled", "can't upload videos", "upload limit",
        "无法上传视频", "上传功能已停用", "达到每日上传上限",
    ]),
    ("频道尚未创建或不可访问", [
        "create a channel", "oops, something went wrong", "创建频道", "无法访问此频道",
    ]),
]

VERIFY_CHALLENGE_PATHS = (
    "/v3/signin/challenge",
    "/signin/v2/challenge",
    "/speedbump",
    "/disabled",
)


def _landing_site(url: str) -> tuple[str, str]:
    try:
        parts = urlsplit(url or "")
        return parts.hostname or "", parts.path
    except ValueError:
        return "", ""


def _landing_description(url: str) -> str:
    host, path = _landing_site(url)
    return f"{host}{path or '/'}"[:160] if host else "未检测到落地域名"


def classify_studio_page(url: str, body_text: str, has_upload_entry: bool) -> AccountCheckResult:
    """Classify YouTube Studio page state into normal / not_logged_in / abnormal."""
    host, path = _landing_site(url)
    text_low = (body_text or "").lower()

    if host == "accounts.google.com":
        if path.lower().startswith(VERIFY_CHALLENGE_PATHS) or any(
            kw in text_low for kw in ABNORMAL_PATTERNS[1][1]
        ):
            return AccountCheckResult(
                status="abnormal",
                detail=f"触发 Google 安全验证或账号受限跳转 ({_landing_description(url)})",
            )
        return AccountCheckResult(
            status="not_logged_in",
            detail=f"未登录 Google/YouTube 账号，请在比特浏览器中手动登录。({_landing_description(url)})",
        )

    for reason, keywords in ABNORMAL_PATTERNS:
        if any(kw in text_low for kw in keywords):
            return AccountCheckResult(status="abnormal", detail=reason)

    if host == "studio.youtube.com" and has_upload_entry:
        return AccountCheckResult(status="normal", detail="YouTube Studio 正常，可上传")

    if host == "studio.youtube.com" and ("sign in" in text_low or "登录" in text_low):
        return AccountCheckResult(status="not_logged_in", detail="YouTube Studio 提示需要登录")

    if host == "studio.youtube.com":
        return AccountCheckResult(
            status="abnormal",
            detail="已打开 YouTube Studio 但未检测到上传入口或频道仪表盘（可能页面加载异常或频道受限）",
        )

    return AccountCheckResult(
        status="abnormal",
        detail=f"访问 YouTube Studio 落入异常页面: {_landing_description(url)}",
    )


async def _capture_error_screenshot(page: Any, screenshot_dir: Path, browser_id: str, tag: str = "err") -> str:
    try:
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_bid = re.sub(r"[^a-zA-Z0-9_-]", "_", browser_id)[:32]
        path = screenshot_dir / f"{tag}_{safe_bid}_{ts}.png"
        await page.screenshot(path=str(path), full_page=False, timeout=10000)
        return str(path)
    except Exception:
        return ""


UPLOAD_ENTRY_SELECTORS: tuple[str, ...] = (
    # Modern YouTube Studio (Wiz header & dashboard) — language-independent
    "ytcp-button.ytcpAppHeaderCreateIcon",
    "#upload-icon",
    "ytcp-icon-button#upload-icon",
    "#upload-button",
    "ytcp-button#upload-button",
    "#select-files-button",
    # Legacy YouTube Studio Polymer header
    "#create-icon",
    "ytcp-button#create-icon",
    # Multilingual aria-label fallbacks
    "button[aria-label*='Create']",
    "button[aria-label*='Upload']",
    "button[aria-label*='创建']",
    "button[aria-label*='上传']",
    "button[aria-label*='建立']",
    "button[aria-label*='上傳']",
)

CREATE_BUTTON_SELECTOR = ", ".join((
    "ytcp-button.ytcpAppHeaderCreateIcon",
    "#create-icon",
    "ytcp-button#create-icon",
    "button[aria-label*='Create']",
    "button[aria-label*='创建']",
    "button[aria-label*='建立']",
))


async def _has_visible_upload_entry(page: Any) -> bool:
    for sel in UPLOAD_ENTRY_SELECTORS:
        try:
            if await page.locator(sel).first.is_visible():
                return True
        except Exception:
            continue
    try:
        if await page.locator("input[type='file'][name='Filedata']").count() > 0:
            return True
    except Exception:
        pass
    return False


async def _studio_body_text(page: Any) -> str:
    try:
        return await page.inner_text("body", timeout=3000)
    except Exception:
        # A redirect can temporarily destroy the execution context.
        return ""


def _is_passive_google_redirect(url: str, path: str) -> bool:
    query = parse_qs(urlsplit(url).query)
    path = path.lower()
    return (
        any(value.lower() == "true" for value in query.get("passive", []))
        or "/checkcookie" in path
        or (path.startswith("/servicelogin") and any(
            _landing_site(destination)[0] == "studio.youtube.com" for destination in query.get("continue", [])
        ))
    )


async def _inspect_google_interaction(page: Any, url: str, path: str) -> AccountCheckResult | None:
    try:
        challenge = path.lower().startswith(VERIFY_CHALLENGE_PATHS) or await page.locator(
            "input[name='captcha']:visible, input[name='ca']:visible, iframe[src*='recaptcha']:visible"
        ).first.is_visible()
        if challenge:
            return AccountCheckResult(
                status="abnormal",
                detail=f"触发 Google 安全验证或账号受限跳转 ({_landing_description(url)})",
            )
        if await page.locator("input[type='email']:visible, input[type='password']:visible").first.is_visible():
            return classify_studio_page(url, "", False)
    except Exception:
        pass
    return None


def _check_upload_cancelled(cancel_event: Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise YouTubeUploadCancelled("发布任务已取消")


async def _inspect_studio_page(
    page: Any, *, ready_timeout_seconds: float = 25.0, cancel_event: Event | None = None
) -> AccountCheckResult:
    _check_upload_cancelled(cancel_event)
    try:
        try:
            await page.bring_to_front()
        except Exception:
            pass
        _check_upload_cancelled(cancel_event)
        await page.goto("https://studio.youtube.com", wait_until="domcontentloaded", timeout=45000)
    except YouTubeUploadCancelled:
        raise
    except Exception as exc:
        msg = str(exc)
        landing = _landing_description(page.url)
        net_error = re.search(r"\bERR_[A-Z_]+\b", msg)
        reason = net_error.group() if net_error else type(exc).__name__
        if reason == "ERR_ABORTED" or "interrupted by another navigation" in msg.lower():
            logger.info("YouTube Studio 初始导航被重定向打断 (%s)，继续检查落地页面 %s", reason, landing)
        else:
            logger.info("YouTube Studio 导航失败 (%s)，最终落地 %s", reason, landing)
            if any(pattern in msg for pattern in ("ERR_PROXY", "ERR_TUNNEL", "ERR_CONNECTION", "Timeout")):
                return AccountCheckResult(status="abnormal", detail=f"窗口代理不可达或网络超时 ({reason})，落地 {landing}")
            return AccountCheckResult(status="abnormal", detail=f"打开 YouTube Studio 失败 ({reason})，落地 {landing}")

    # YouTube Studio is a heavy SPA that redirects to /channel/UC... and hydrates asynchronously
    # after domcontentloaded (often 4-15s over proxy). Poll until ready or an explicit login/error
    # state appears instead of doing a single fixed sleep + non-waiting is_visible() check.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(3.0, float(ready_timeout_seconds))
    google_deadline: float | None = None
    interactive_key: tuple[str, str] | None = None
    interactive_since = 0.0
    result: AccountCheckResult | None = None
    url = page.url
    body_text = ""
    has_upload = False

    while loop.time() < deadline:
        _check_upload_cancelled(cancel_event)
        url = page.url
        host, path = _landing_site(url)
        body_text, has_upload = "", False
        now = loop.time()
        if host == "accounts.google.com":
            if google_deadline is None:
                google_deadline = now + 10.0
                deadline = max(deadline, google_deadline + 3.0)
            interaction = await _inspect_google_interaction(page, url, path)
            if page.url != url:
                continue
            passive = _is_passive_google_redirect(url, path)
            key = (path, interaction.status) if interaction else None
            if key != interactive_key:
                interactive_key = key
                interactive_since = now
            if interaction and now - interactive_since >= 2.0 and (not passive or now >= google_deadline):
                result = interaction
                break
            # A Studio continue= URL can appear even on a real login form, so DOM evidence
            # takes precedence. Give redirects without a form the full Google grace period.
            if now >= google_deadline and not interaction:
                break
            await asyncio.sleep(0.5)
            continue

        interactive_key = None
        body_text = await _studio_body_text(page)
        if page.url != url:
            continue
        has_upload = host == "studio.youtube.com" and await _has_visible_upload_entry(page)
        if has_upload:
            # Let channel sidebar & any warning banners finish hydrating briefly
            await asyncio.sleep(0.6)
            if page.url != url:
                continue
            body_text = await _studio_body_text(page) or body_text
            if page.url != url:
                continue
            break

        text_low = (body_text or "").lower()
        if text_low.strip():
            if any(any(kw in text_low for kw in kws) for _, kws in ABNORMAL_PATTERNS):
                await asyncio.sleep(0.5)
                if page.url != url:
                    continue
                body_text = await _studio_body_text(page) or body_text
                if page.url != url:
                    continue
                break
            if host == "studio.youtube.com" and ("sign in" in text_low or "登录" in text_low):
                try:
                    ready_state = await page.evaluate("document.readyState")
                except Exception:
                    ready_state = ""
                if ready_state == "complete" and page.url == url:
                    break

        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.5)

    if result is None:
        if page.url != url:
            url, body_text, has_upload = page.url, "", False
        host, _ = _landing_site(url)
        if host == "accounts.google.com":
            result = AccountCheckResult(
                status="abnormal",
                detail=f"Google 登录跳转未在等待时间内返回 YouTube Studio ({_landing_description(url)})",
            )
        else:
            result = classify_studio_page(url, body_text, has_upload)
        if host == "studio.youtube.com" and not body_text.strip() and not has_upload:
            result.detail = "已打开 YouTube Studio 但页面长时间空白未完成渲染（可能代理较慢或网络异常）"

    if result.status == "normal":
        # Try extracting channel name from Studio sidebar
        for ch_sel in ("#entity-name", ".entity-name", "ytcp-entity-name"):
            try:
                loc = page.locator(ch_sel).first
                if await loc.is_visible():
                    name = (await loc.inner_text(timeout=1500)).strip()
                    if name:
                        result.channel_name = name[:100]
                        result.detail = f"正常（频道：{result.channel_name}）"
                        break
            except Exception:
                continue
    landing = _landing_description(url)
    logger.info("YouTube Studio 状态 %s，最终落地 %s", result.status, landing)
    if landing not in result.detail:
        result.detail = f"{result.detail}（落地 {landing}）"
    return result


# ============================================================
# Public Account Health Check Entrypoint
# ============================================================

async def _open_operation_profile(
    adapter: BrowserAdapter,
    browser_id: str,
    *,
    close_after: bool,
    cancel_event: Event | None = None,
) -> tuple[BrowserSessionInfo, Callable[[], Awaitable[None]]]:
    acquire = getattr(adapter, "acquire_profile", None)
    release = getattr(adapter, "release_profile", None)
    if callable(acquire) and callable(release):
        _check_upload_cancelled(cancel_event)
        session = await acquire(browser_id)

        async def release_lease() -> None:
            await release(browser_id, keep_open=not close_after)

        return session, release_lease

    was_already_open = False
    if close_after:
        try:
            was_already_open = browser_id in set(await adapter.list_alive_profile_ids())
        except Exception:
            pass
    _check_upload_cancelled(cancel_event)
    session = await adapter.open_profile(browser_id)

    async def release_legacy_session() -> None:
        is_headless = getattr(adapter, "is_profile_headless", None)
        keep_warm = is_headless(browser_id) if callable(is_headless) else getattr(adapter, "default_headless", False)
        if close_after and not was_already_open and not keep_warm:
            await adapter.close_profile(browser_id)

    return session, release_legacy_session


async def check_youtube_account_status(
    browser_adapter: BrowserAdapter,
    browser_id: str,
    *,
    close_after: bool = True,
    screenshot_dir: Path | None = None,
) -> AccountCheckResult:
    """Open BitBrowser profile, attach via Playwright CDP, inspect YouTube Studio status."""
    from playwright.async_api import async_playwright

    try:
        session, release = await _open_operation_profile(browser_adapter, browser_id, close_after=close_after)
    except BrowserAdapterError as exc:
        return AccountCheckResult(status="abnormal", detail=f"比特浏览器启动失败: {exc}")

    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(session.ws_endpoint, timeout=30000)
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await context.new_page()
                try:
                    result = await _inspect_studio_page(page)
                    if result.status == "abnormal" and screenshot_dir:
                        result.screenshot_path = await _capture_error_screenshot(
                            page, screenshot_dir, browser_id, tag="check"
                        )
                    return result
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass
    except Exception as exc:
        return AccountCheckResult(status="abnormal", detail=f"CDP 接管或检测异常: {exc}")
    finally:
        await release()


# ============================================================
# YouTube Shorts Automated Uploader (Playwright CDP)
# ============================================================

async def upload_youtube_short(
    browser_adapter: BrowserAdapter,
    browser_id: str,
    video_path: Path,
    *,
    title: str,
    description: str,
    publish_options: dict[str, Any] | None = None,
    screenshot_dir: Path,
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event: Event | None = None,
    begin_submission_cb: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Attach to BitBrowser profile over CDP and upload video to YouTube Studio as Shorts."""
    from playwright.async_api import async_playwright

    _check_upload_cancelled(cancel_event)
    opts = deep_merge(DEFAULT_PUBLISH_OPTIONS, publish_options or {})
    visibility = _publish_visibility(opts)
    if not Path(video_path).is_file():
        raise YouTubeUploadError(f"待上传视频文件不存在: {video_path}")

    if progress_cb:
        progress_cb(5.0, "正在启动比特浏览器窗口...")

    try:
        session, release = await _open_operation_profile(
            browser_adapter,
            browser_id,
            close_after=bool(opts.get("auto_close_window", True)),
            cancel_event=cancel_event,
        )
    except BrowserAdapterError as exc:
        raise YouTubeUploadError(f"比特浏览器窗口启动失败: {exc}") from exc

    try:
        _check_upload_cancelled(cancel_event)
        async with async_playwright() as p:
            if progress_cb:
                progress_cb(12.0, "正在通过 CDP 接管浏览器...")
            browser = await p.chromium.connect_over_cdp(session.ws_endpoint, timeout=30000)
            page = None
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await context.new_page()

                if progress_cb:
                    progress_cb(18.0, "正在打开 YouTube Studio 并校验账号状态...")
                _check_upload_cancelled(cancel_event)
                status_res = await _inspect_studio_page(page, cancel_event=cancel_event)
                _check_upload_cancelled(cancel_event)
                if status_res.status != "normal":
                    shot = await _capture_error_screenshot(page, screenshot_dir, browser_id, tag="upload_auth")
                    raise YouTubeUploadError(
                        f"账号状态不可发布 [{status_res.status}]: {status_res.detail}",
                        screenshot_path=shot,
                    )

                # Step 1: Open upload dialog & attach file
                if progress_cb:
                    progress_cb(25.0, "正在打开上传弹窗并注入视频文件...")
                _check_upload_cancelled(cancel_event)
                existing_video_ids = set(await _studio_video_urls(page))
                existing_video_ids.update(await _studio_video_urls(page, after_submission=True))
                await _trigger_upload_file(page, video_path, cancel_event=cancel_event)

                # Step 2: Fill title & description
                if progress_cb:
                    progress_cb(42.0, "正在填写标题与描述...")
                _check_upload_cancelled(cancel_event)
                detail_selections = await _fill_details(page, title=title, description=description, opts=opts)

                # Step 3: Click Next through Video Elements & Checks to Visibility
                if progress_cb:
                    progress_cb(60.0, "正在配置可见性与发布选项...")
                for _ in range(3):
                    _check_upload_cancelled(cancel_event)
                    next_btn = page.locator("#next-button").first
                    if await next_btn.is_visible(timeout=5000):
                        await next_btn.click()
                        await asyncio.sleep(1.2)

                # Step 4: Set visibility & schedule if requested
                _check_upload_cancelled(cancel_event)
                schedule = await _configure_visibility(page, opts)

                # Step 5: Wait for upload & processing checks to finish
                if progress_cb:
                    progress_cb(75.0, "等待 YouTube 上传与校验完成...")
                await _wait_for_upload_ready(page, progress_cb=progress_cb, cancel_event=cancel_event)

                # Step 6: Click Publish / Done
                if progress_cb:
                    progress_cb(94.0, "正在点击发布按钮...")
                _check_upload_cancelled(cancel_event)
                done_btn = page.locator("#done-button").first
                await done_btn.click(trial=True, timeout=10000)
                if not await _is_upload_button_ready(done_btn):
                    raise YouTubeUploadError("YouTube 发布按钮当前不可用")
                video_url = await _extract_studio_video_url(page)
                pre_submit_notices = set(await _visible_studio_texts(page, UPLOAD_NOTICE_SELECTOR))
                _raise_upload_notice_error(list(pre_submit_notices))
                pre_submit_dialog_ids = set(await _studio_video_urls(page, after_submission=True))
                pre_submit_publish_dialog = bool(pre_submit_dialog_ids) or await _any_visible(page, PUBLISH_DIALOG_SELECTOR)
                await _verify_mounted_declarations(page, opts)
                await _verify_mounted_detail_selections(detail_selections)
                if schedule is not None:
                    await _verify_schedule(page, schedule)
                elif not await _is_visibility_selected(_visibility_radio(page, visibility)):
                    raise YouTubeUploadError(f"YouTube 可见性选项 {visibility} 已失去选中状态，已停止提交")
                _check_upload_cancelled(cancel_event)
                if begin_submission_cb is not None and not begin_submission_cb():
                    raise YouTubeUploadCancelled("发布任务已取消")
                try:
                    await done_btn.click(timeout=10000)
                    final_url = await _wait_for_publish_confirmation(
                        page,
                        video_url=video_url,
                        existing_video_ids=existing_video_ids,
                        pre_submit_notices=pre_submit_notices,
                        pre_submit_publish_dialog=pre_submit_publish_dialog,
                        pre_submit_dialog_ids=pre_submit_dialog_ids,
                    )
                except YouTubeUploadError:
                    raise
                except Exception as exc:
                    raise YouTubePublishConfirmationUnknown("提交后无法核实 YouTube 的发布结果") from exc
                if progress_cb:
                    progress_cb(100.0, "YouTube Shorts 发布成功")

                return {
                    "youtube_url": final_url,
                    "channel_name": status_res.channel_name,
                    "title": title,
                    "visibility": visibility,
                }

            except YouTubeUploadCancelled:
                raise
            except YouTubeUploadError as exc:
                if page is not None and not exc.screenshot_path:
                    exc.screenshot_path = await _capture_error_screenshot(page, screenshot_dir, browser_id, tag="upload_err")
                raise
            except Exception as exc:
                shot = ""
                if page is not None:
                    shot = await _capture_error_screenshot(page, screenshot_dir, browser_id, tag="upload_err")
                raise YouTubeUploadError(f"YouTube Shorts 自动上传失败: {exc}", screenshot_path=shot) from exc
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
                try:
                    await browser.close()
                except Exception:
                    pass
    finally:
        await release()


_CDP_FILE_UPLOAD_THRESHOLD_BYTES = 45 * 1024 * 1024


async def _set_file_input_via_cdp(page: Any, video_path: Path) -> bool:
    """Attach local file directly via CDP DOM.setFileInputFiles, bypassing Playwright's 50MB remote transfer cap."""
    ctx = getattr(page, "context", None)
    if ctx is None or not hasattr(ctx, "new_cdp_session"):
        return False
    abs_path = str(Path(video_path).resolve())
    cdp = await ctx.new_cdp_session(page)
    try:
        eval_res = await cdp.send(
            "Runtime.evaluate",
            {
                "expression": """(() => {
                    const findInput = (root) => {
                        if (!root || !root.querySelector) return null;
                        const direct = root.querySelector("input[type='file'][name='Filedata'], input[type='file']");
                        if (direct) return direct;
                        const all = root.querySelectorAll('*');
                        for (const el of all) {
                            if (el.shadowRoot) {
                                const found = findInput(el.shadowRoot);
                                if (found) return found;
                            }
                        }
                        return null;
                    };
                    return findInput(document);
                })()""",
                "returnByValue": False,
            },
        )
        obj_id = ((eval_res or {}).get("result") or {}).get("objectId")
        if not obj_id:
            return False
        await cdp.send("DOM.setFileInputFiles", {"files": [abs_path], "objectId": obj_id})
        return True
    finally:
        try:
            await cdp.detach()
        except Exception:
            pass


async def _trigger_upload_file(page: Any, video_path: Path, *, cancel_event: Event | None = None) -> None:
    file_input = page.locator("input[type='file'][name='Filedata'], input[type='file']").first
    if not await file_input.count():
        # Click direct Upload icon/button, or Create -> Upload Videos
        clicked = False
        for sel in ("#upload-icon", "ytcp-icon-button#upload-icon", "#upload-button", "ytcp-button#upload-button"):
            loc = page.locator(sel).first
            try:
                if await loc.is_visible():
                    await loc.click()
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            create_btn = page.locator(CREATE_BUTTON_SELECTOR).first
            await create_btn.wait_for(state="visible", timeout=10000)
            await create_btn.click()
            await asyncio.sleep(0.8)
            upload_item = page.locator(
                "#text-item-0, tp-yt-paper-item:has-text('Upload videos'), tp-yt-paper-item:has-text('上传视频'), tp-yt-paper-item:has-text('上傳影片')"
            ).first
            await upload_item.wait_for(state="visible", timeout=8000)
            await upload_item.click()
        file_input = page.locator("input[type='file'][name='Filedata'], input[type='file']").first
        await file_input.wait_for(state="attached", timeout=15000)

    _check_upload_cancelled(cancel_event)
    file_size = Path(video_path).stat().st_size if Path(video_path).is_file() else 0
    attached_via_cdp = False
    if file_size >= _CDP_FILE_UPLOAD_THRESHOLD_BYTES:
        attached_via_cdp = await _set_file_input_via_cdp(page, video_path)
    if not attached_via_cdp:
        try:
            await file_input.set_input_files(str(video_path))
        except Exception as exc:
            msg = str(exc).lower()
            if "50mb" in msg or "not co-located" in msg:
                if not await _set_file_input_via_cdp(page, video_path):
                    raise
            else:
                raise
    # Wait for details dialog title box to appear
    await page.locator("#textbox").first.wait_for(state="visible", timeout=45000)
    await asyncio.sleep(1.0)


_AUDIENCE_DECLARATION = "儿童受众声明"
_ALTERED_CONTENT_DECLARATION = "合成内容声明"


def _declaration_choices(opts: dict[str, Any]) -> tuple[tuple[str, str, str], ...]:
    not_for_kids = opts.get("not_made_for_kids", True)
    altered = opts.get("altered_content", False)
    if not isinstance(not_for_kids, bool) or not isinstance(altered, bool):
        raise YouTubeUploadError("儿童受众和合成内容声明必须为布尔值")
    audience = ["VIDEO_MADE_FOR_KIDS_MFK", "VIDEO_MADE_FOR_KIDS_NOT_MFK"]
    synthesis = ["VIDEO_HAS_ALTERED_CONTENT_NO", "VIDEO_HAS_ALTERED_CONTENT_YES"]
    return (
        (_AUDIENCE_DECLARATION, audience[not_for_kids], audience[not not_for_kids]),
        (_ALTERED_CONTENT_DECLARATION, synthesis[altered], synthesis[not altered]),
    )


def _declaration_radio(page: Any, value: str) -> Any:
    return page.locator(f"tp-yt-paper-radio-button[name='{value}']").first


async def _radio_checked(radio: Any) -> bool:
    aria_checked = await radio.get_attribute("aria-checked", timeout=1000)
    if aria_checked is not None:
        return aria_checked == "true"
    return await radio.get_attribute("checked", timeout=1000) not in (None, "false")


async def _declaration_matches(expected: Any, opposite: Any) -> bool:
    return bool(
        await expected.count() and await _radio_checked(expected)
        and not (await opposite.count() and await _radio_checked(opposite))
    )


async def _set_declaration(page: Any, choice: tuple[str, str, str]) -> None:
    label, desired, rejected = choice
    radio, opposite = (_declaration_radio(page, key) for key in (desired, rejected))
    try:
        await radio.wait_for(state="visible", timeout=8000)
        await radio.click(timeout=5000)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        while True:
            if await radio.is_visible() and await _declaration_matches(radio, opposite):
                return
            if loop.time() >= deadline:
                break
            await asyncio.sleep(0.25)
    except Exception as exc:
        raise YouTubeUploadError(f"{label}缺失或无法点击、读回") from exc
    raise YouTubeUploadError(f"YouTube 未接受{label}的指定选项")


async def _verify_mounted_declarations(page: Any, opts: dict[str, Any]) -> None:
    for label, desired, rejected in _declaration_choices(opts):
        radio, opposite = (_declaration_radio(page, key) for key in (desired, rejected))
        try:
            # The Details step may unmount; it was read back while visible before leaving it.
            if not await radio.count() and not await opposite.count():
                continue
            if await _declaration_matches(radio, opposite):
                continue
        except Exception as exc:
            raise YouTubeUploadError(f"无法在提交前读回{label}") from exc
        raise YouTubeUploadError(f"{label}已失去选中状态，已停止提交")


@dataclass(frozen=True)
class _DetailField:
    key: str
    label: str
    native: str
    trigger: str


_DETAIL_FIELDS = (
    _DetailField(
        "category", "视频类别",
        "select#category, select[name='category']",
        "ytcp-video-category-select ytcp-dropdown-trigger, #category ytcp-dropdown-trigger, "
        "#category-dropdown ytcp-dropdown-trigger, #category-container ytcp-dropdown-trigger, "
        "ytcp-dropdown-trigger#category, ytcp-dropdown-trigger#category-dropdown",
    ),
    _DetailField(
        "language", "视频语言",
        "select#video-language, select[name='video-language'], select[name='language']",
        "ytcp-video-language-select ytcp-dropdown-trigger, ytcp-language-picker#video-language "
        "ytcp-dropdown-trigger, #video-language ytcp-dropdown-trigger, #video-language-dropdown ytcp-dropdown-trigger, "
        "ytcp-dropdown-trigger#video-language, ytcp-dropdown-trigger#video-language-dropdown",
    ),
)
_DETAIL_OPTIONS = (
    "ytcp-text-dropdown tp-yt-paper-item:visible, ytcp-text-dropdown [role='option']:visible, "
    "tp-yt-paper-listbox[role='listbox'] tp-yt-paper-item:visible, [role='listbox'] [role='option']:visible"
)


@dataclass(frozen=True)
class _DetailSelection:
    field: _DetailField
    control: Any
    native: bool
    value: str
    text: str


def _studio_label(value: str) -> str:
    return " ".join(normalize("NFKC", value).split()).casefold()


async def _studio_option_value(option: Any, *, names: tuple[str, ...] = ()) -> str:
    for name in ("value", "data-value", "data-category-id", "data-language-code", *names):
        value = await option.get_attribute(name, timeout=1000)
        if value:
            return _studio_label(value)
    return ""


def _visible_detail_control(page: Any, selector: str) -> Any:
    return page.locator(", ".join(f"{part}:visible" for part in selector.split(", "))).first


async def _detail_selection_matches(selection: _DetailSelection) -> bool:
    control = selection.control
    if await control.get_attribute("aria-invalid", timeout=1000) == "true":
        return False
    if selection.native:
        option = control.locator("option:checked").first
        return (
            _studio_label(await control.input_value(timeout=1000)) == selection.value
            and _studio_label(await option.inner_text(timeout=1000)) == selection.text
        )

    value = await _studio_option_value(control)
    if value and selection.value:
        return value == selection.value
    selected_label = control.locator("#text, #selected-label, .selected-label").first
    text = await (selected_label if await selected_label.count() else control).inner_text(timeout=1000)
    return bool(selection.text) and _studio_label(text) == selection.text


async def _set_detail_field(page: Any, field: _DetailField, requested: str) -> _DetailSelection:
    native = _visible_detail_control(page, field.native)
    trigger = _visible_detail_control(page, field.trigger)
    try:
        if await native.is_visible():
            control = native
            options = control.locator("option")
            is_native = True
        else:
            control = trigger
            await control.wait_for(state="visible", timeout=5000)
            await control.click(timeout=5000)
            options = page.locator(_DETAIL_OPTIONS)
            await options.first.wait_for(state="visible", timeout=5000)
            is_native = False

        requested = _studio_label(requested)
        matches = []
        for option in await options.all():
            value = await _studio_option_value(option, names=("test-id", "name"))
            label = _studio_label(await option.inner_text(timeout=1000))
            if requested in (value, label):
                matches.append((option, value, label))
        if len(matches) != 1:
            raise YouTubeUploadError(f"YouTube {field.label}的指定选项缺失或不唯一")
        option, value, label = matches[0]
        if is_native:
            raw_value = await option.evaluate("option => option.value", timeout=1000)
            await control.select_option(element=await option.element_handle(timeout=1000), timeout=5000)
            value = _studio_label(raw_value)
        else:
            await option.click(timeout=5000)
        selection = _DetailSelection(field, control, is_native, value, label)
        deadline = asyncio.get_running_loop().time() + 2.0
        while True:
            if await _detail_selection_matches(selection):
                # Keep an unfiltered locator so a mounted Details view can be rechecked while hidden.
                selector = field.native if is_native else field.trigger
                return _DetailSelection(field, page.locator(selector).first, is_native, value, label)
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.25)
    except YouTubeUploadError:
        raise
    except Exception as exc:
        raise YouTubeUploadError(f"YouTube {field.label}控件缺失或无法选择、读回") from exc
    raise YouTubeUploadError(f"YouTube 未接受指定的{field.label}")


async def _verify_mounted_detail_selections(selections: tuple[_DetailSelection, ...]) -> None:
    for selection in selections:
        try:
            if not await selection.control.count() or await _detail_selection_matches(selection):
                continue
        except Exception as exc:
            raise YouTubeUploadError(f"无法在提交前读回{selection.field.label}") from exc
        raise YouTubeUploadError(f"{selection.field.label}已失去选中状态，已停止提交")


async def _fill_details(
    page: Any, *, title: str, description: str, opts: dict[str, Any]
) -> tuple[_DetailSelection, ...]:
    audience, altered = _declaration_choices(opts)
    textboxes = page.locator("#textbox")
    # Title is the first #textbox in details panel
    title_box = textboxes.nth(0)
    await title_box.click()
    await title_box.fill("")
    await title_box.fill(title[:100])
    await asyncio.sleep(0.4)

    # Description is the second #textbox
    if await textboxes.count() >= 2:
        desc_box = textboxes.nth(1)
        await desc_box.click()
        await desc_box.fill(description[:5000])
        await asyncio.sleep(0.3)

    await _set_declaration(page, audience)

    # Optional playlist selection (rendered above "Show more" in YouTube Studio; match exact name first)
    playlist_name = str(opts.get("playlist") or "").strip()
    if playlist_name:
        try:
            pl_trigger = page.locator("ytcp-video-metadata-playlists ytcp-dropdown-trigger, #playlist-dropdown").first
            if await pl_trigger.is_visible(timeout=2000):
                await pl_trigger.click()
                await asyncio.sleep(0.5)
                exact_pat = re.compile(rf"^\s*{re.escape(playlist_name)}\s*$")
                item = page.locator("ytcp-checkbox-label").filter(has_text=exact_pat).first
                if await item.is_visible(timeout=2000):
                    await item.click()
                    done_pl = page.locator("ytcp-button.done-button, button:has-text('Done'), button:has-text('完成')").first
                    if await done_pl.is_visible(timeout=1500):
                        await done_pl.click()
        except Exception:
            pass

    detail_fields = [(field, str(opts.get(field.key) or "").strip()) for field in _DETAIL_FIELDS]
    detail_fields = [(field, value) for field, value in detail_fields if value]
    altered_radio = _declaration_radio(page, altered[1])
    needs_expansion = not await altered_radio.is_visible()
    for field, _ in detail_fields:
        if not await _visible_detail_control(page, f"{field.native}, {field.trigger}").count():
            needs_expansion = True
            break
    if needs_expansion:
        toggle = page.locator("#toggle-button").first
        try:
            await toggle.wait_for(state="visible", timeout=5000)
            if await toggle.get_attribute("aria-expanded", timeout=1000) != "true":
                await toggle.click(timeout=5000)
        except Exception:
            # Some Studio layouts don't need an expansion control; wait for the required radio itself.
            pass
    await _set_declaration(page, altered)

    selections = []
    for field, value in detail_fields:
        selections.append(await _set_detail_field(page, field, value))

    tags = opts.get("tags") or []
    if tags:
        tag_input = page.locator("#tags-container input#text-input, input[aria-label*='Tags'], input[aria-label*='标签']").first
        if await tag_input.is_visible(timeout=2500):
            await tag_input.fill(",".join(str(t).strip() for t in tags if str(t).strip()))
            await tag_input.press("Enter")

    comments_mode = str(opts.get("comments_mode") or "allow_all").strip()
    mode_radio_map = {"disable": "OFF", "hold_all": "HOLD_ALL", "hold_inappropriate": "ON"}
    radio_val = mode_radio_map.get(comments_mode)
    if radio_val:
        try:
            cm_radio = page.locator(
                f"ytcp-comment-moderation-settings tp-yt-paper-radio-button[name='{radio_val}']"
            ).first
            if await cm_radio.is_visible(timeout=2000):
                await cm_radio.click()
        except Exception:
            pass
    return tuple(selections)


def _publish_visibility(opts: dict[str, Any]) -> str:
    visibility = opts.get("visibility", "public")
    if visibility not in ("public", "unlisted", "private", "schedule"):
        raise YouTubeUploadError(f"无效的 YouTube 发布可见性：{visibility}")
    return visibility


async def _click_visibility_control(control: Any, label: str) -> None:
    try:
        await control.wait_for(state="visible", timeout=5000)
        await control.click(timeout=5000)
    except Exception as exc:
        raise YouTubeUploadError(f"{label}缺失、不可见或无法点击") from exc


_SCHEDULE_DATE_TRIGGER = "#datepicker-trigger"
_SCHEDULE_DATE_INPUT = "ytcp-date-picker input:visible"
_SCHEDULE_TIME_TRIGGER = "#time-of-day-trigger"
_SCHEDULE_TIME_INPUT = "#time-of-day-trigger input:visible, input[aria-label*='Time']:visible"
_SCHEDULE_TIMEZONE = (
    "#timezone-trigger:visible, #time-zone-trigger:visible, #timezone-dropdown:visible, #timezone-select:visible"
)
_SCHEDULE_PAGE_CLOCK = """({delay, epoch}) => {
    const now = Date.now();
    const at = epoch ?? Math.ceil((now + delay * 60000) / 60000) * 60000;
    const local = new Date(at);
    const year = local.getFullYear(), month = local.getMonth(), day = local.getDate();
    const hour = local.getHours(), minute = local.getMinutes();
    const pad = (n) => String(n).padStart(2, '0');
    const locale = document.documentElement.lang || navigator.language;
    const dates = ['numeric', '2-digit', 'short', 'long'].map((layout) =>
        new Intl.DateTimeFormat(locale, {
            year: 'numeric', month: layout, day: layout === '2-digit' ? layout : 'numeric',
        }).format(local)
    );
    const times = [new Intl.DateTimeFormat(locale, {hour: 'numeric', minute: '2-digit', hour12: true}).format(local)];
    const offset = local.getTimezoneOffset();
    // A repeated wall time during a DST transition cannot encode a unique publish instant.
    const ambiguous = [-86400000, 86400000].some((delta) => {
        const other = new Date(at + delta).getTimezoneOffset();
        return other !== offset && new Date(at + (other - offset) * 60000).getTimezoneOffset() === other;
    });
    return {
        now, at, dates, times,
        zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        offset: -offset,
        date: `${year}-${pad(month + 1)}-${pad(day)}`,
        time: `${pad(hour)}:${pad(minute)}`,
        representable: !ambiguous,
    };
}"""


@dataclass(frozen=True)
class _ScheduleTarget:
    epoch: int
    zone: str
    offset: int
    date: str
    time: str
    date_labels: tuple[str, ...]
    time_labels: tuple[str, ...]


async def _studio_schedule_target(
    page: Any, *, delay: int = 0, epoch: int | None = None,
) -> _ScheduleTarget:
    try:
        clock = await page.evaluate(_SCHEDULE_PAGE_CLOCK, {"delay": delay, "epoch": epoch})
        target_day = date.fromisoformat(clock["date"])
        time = datetime.strptime(clock["time"], "%H:%M").time()
        if not clock["zone"] or (epoch is not None and clock["at"] != epoch):
            raise ValueError("Invalid Studio clock")
        if clock["at"] <= clock["now"]:
            raise YouTubeUploadError("YouTube 定时发布时间已过，已停止提交")
        if clock["representable"] is not True:
            raise YouTubeUploadError("YouTube 定时发布时间在 Studio 本地时区无法唯一填写")

        target_date = target_day.isoformat()
        target_time = time.isoformat(timespec="minutes")
        hour_12 = time.hour % 12 or 12
        am_pm = "AM" if time.hour < 12 else "PM"
        return _ScheduleTarget(
            clock["at"], clock["zone"], clock["offset"], target_date, target_time,
            (target_date, *clock["dates"], f"{target_day.year}年{target_day.month}月{target_day.day}日"),
            (target_time, *clock["times"], f"{hour_12}:{time.minute:02} {am_pm}"),
        )
    except YouTubeUploadError:
        raise
    except Exception as exc:
        raise YouTubeUploadError("无法读回 YouTube Studio 本地时区或时间") from exc


async def _verify_studio_timezone(page: Any, target: _ScheduleTarget) -> None:
    control = page.locator(_SCHEDULE_TIMEZONE).first
    try:
        await control.wait_for(state="visible", timeout=5000)
        label = _studio_label(await control.inner_text(timeout=1000))
        zone = await control.get_attribute("data-timezone", timeout=1000)
    except Exception as exc:
        raise YouTubeUploadError("YouTube 定时发布界面未显示可读的时区，已停止提交") from exc
    if zone and zone != target.zone:
        raise YouTubeUploadError("YouTube 定时发布界面时区与 Studio 本地时区不一致")
    offset = re.search(r"\b(?:gmt|utc)\s*([+\-−])\s*([0-9:]+)(?![\w:])", label)
    if offset:
        sign, digits = offset.groups()
        parts = re.fullmatch(r"([0-9]{1,2})(?::?([0-9]{2}))?", digits)
        if parts:
            hours, minutes = (int(value or 0) for value in parts.groups())
            displayed = (hours * 60 + minutes) * (-1 if sign in "-−" else 1)
            if minutes < 60 and displayed == target.offset:
                return
    elif label in {target.zone.casefold(), "local time", "本地时间", "當地時間", "当地时间"}:
        return
    elif target.offset == 0 and label in {"utc", "gmt"}:
        return
    raise YouTubeUploadError("无法确认 YouTube 定时发布界面使用 Studio 本地时区")


def _schedule_label(value: str, *, time_field: bool) -> str:
    value = _studio_label(re.sub(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", value))
    value = re.sub(r"(?<!\d)0+(?=\d)", "", value)
    if time_field:
        value = value.replace(" ", "").replace("a.m.", "am").replace("p.m.", "pm")
        return re.sub(r"(\d:\d+):0(?=\D|$)", r"\1", value)
    return value


def _schedule_matches(value: str, expected: tuple[str, ...], *, time_field: bool) -> bool:
    return _schedule_label(value, time_field=time_field) in {
        _schedule_label(label, time_field=time_field) for label in expected
    }


async def _fill_schedule_input(field: Any, expected: tuple[str, ...], label: str, *, time_field: bool = False) -> None:
    try:
        await field.wait_for(state="visible", timeout=5000)
        kind = await field.get_attribute("type", timeout=1000)
        candidates = list(expected[:1] if kind in {"date", "time"} else expected)
        if len(candidates) > 1:
            # Prefer the text format already used by the Studio control.
            current = await field.input_value(timeout=1000)
            shape = re.compile(r"\d+|[^\W\d_]+")
            current_shape = shape.sub("0", _schedule_label(current, time_field=time_field))
            candidates.sort(key=lambda value: shape.sub("0", _schedule_label(value, time_field=time_field)) != current_shape)
        for value in dict.fromkeys(candidates):
            await field.fill(value, timeout=5000)
            if not _schedule_matches(await field.input_value(timeout=1000), expected, time_field=time_field):
                continue
            await field.press("Enter", timeout=2000)
            return
        raise YouTubeUploadError(f"{label}未接受填写值")
    except YouTubeUploadError:
        raise
    except Exception as exc:
        raise YouTubeUploadError(f"{label}输入框缺失、不可见或填写失败") from exc


async def _verify_schedule_control(
    page: Any, field_selector: str, trigger_selector: str, expected: tuple[str, ...], label: str,
    *, time_field: bool = False,
) -> None:
    field = page.locator(field_selector).first
    trigger = page.locator(trigger_selector).first
    try:
        if await field.is_visible():
            control = field
            value = await field.input_value(timeout=1000)
        elif await trigger.is_visible():
            control = trigger
            value = (
                await trigger.get_attribute("value", timeout=1000)
                or await trigger.get_attribute("aria-valuetext", timeout=1000)
                or await trigger.inner_text(timeout=1000)
            )
        else:
            raise YouTubeUploadError(f"{label}控件缺失，无法读回")
        if await control.get_attribute("aria-invalid", timeout=1000) == "true":
            raise YouTubeUploadError(f"{label}未通过校验")
        if not _schedule_matches(value, expected, time_field=time_field):
            raise YouTubeUploadError(f"{label}读回值与目标不符，已停止提交")
    except YouTubeUploadError:
        raise
    except Exception as exc:
        raise YouTubeUploadError(f"无法读回{label}") from exc


async def _verify_schedule(page: Any, target: _ScheduleTarget) -> None:
    readback = await _studio_schedule_target(page, epoch=target.epoch)
    if (readback.zone, readback.offset, readback.date, readback.time) != (
        target.zone, target.offset, target.date, target.time,
    ):
        raise YouTubeUploadError("YouTube Studio 本地时区或定时发布时间已变更，已停止提交")
    await _verify_studio_timezone(page, target)
    if not await _is_visibility_selected(_visibility_radio(page, "schedule")):
        raise YouTubeUploadError("定时发布选项已失去选中状态，已停止提交")
    await _verify_schedule_control(
        page, _SCHEDULE_DATE_INPUT, _SCHEDULE_DATE_TRIGGER, readback.date_labels, "定时发布日期",
    )
    await _verify_schedule_control(
        page, _SCHEDULE_TIME_INPUT, _SCHEDULE_TIME_TRIGGER, readback.time_labels, "定时发布时间", time_field=True,
    )


def _visibility_radio(page: Any, visibility: str) -> Any:
    selector = (
        "#schedule-radio-button" if visibility == "schedule"
        else f"tp-yt-paper-radio-button[name='{visibility.upper()}']"
    )
    return page.locator(selector).first


async def _is_visibility_selected(radio: Any) -> bool:
    return await radio.is_visible() and await _radio_checked(radio)


async def _configure_visibility(page: Any, opts: dict[str, Any]) -> _ScheduleTarget | None:
    visibility = _publish_visibility(opts)
    scheduled = visibility == "schedule"
    label = "定时发布选项" if scheduled else f"可见性选项 {visibility}"
    radio = _visibility_radio(page, visibility)
    await _click_visibility_control(radio, label)

    target = None
    if scheduled:
        try:
            delay_minutes = max(15, int(opts.get("schedule_delay_minutes", 60)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise YouTubeUploadError("定时发布延迟分钟数无效") from exc
        target = await _studio_schedule_target(page, delay=delay_minutes)
        await _verify_studio_timezone(page, target)

        # Set the date first so schedules after midnight use the next day.
        await _click_visibility_control(page.locator(_SCHEDULE_DATE_TRIGGER).first, "定时发布日期选择器")
        await _fill_schedule_input(
            page.locator(_SCHEDULE_DATE_INPUT).first, target.date_labels, "定时发布日期",
        )
        await _fill_schedule_input(
            page.locator(_SCHEDULE_TIME_INPUT).first, target.time_labels, "定时发布时间", time_field=True,
        )

    deadline = asyncio.get_running_loop().time() + 2.0
    try:
        while await radio.is_visible():
            if await _is_visibility_selected(radio):
                if target is not None:
                    await _verify_schedule(page, target)
                return target
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.25)
    except YouTubeUploadError:
        raise
    except Exception as exc:
        raise YouTubeUploadError(f"无法确认{label}的选中状态") from exc
    raise YouTubeUploadError(f"{label}未处于选中状态")


async def _studio_video_urls(
    page: Any, *, after_submission: bool = False, allow_generic_links: bool = True,
) -> dict[str, str]:
    share_dialog = "ytcp-video-share-dialog"
    processing_dialog = "ytcp-uploads-still-processing-dialog"
    if not after_submission:
        groups = (
            (
                ("ytcp-video-info a[href], a.style-scope.ytcp-video-info[href]", "href"),
                ("ytcp-video-info input[readonly]", "value"),
            ),
            (("ytcp-uploads-dialog a#video-url[href], ytcp-video-upload-dialog a#video-url[href]", "href"),),
        )
    elif await _any_visible(page, PUBLISH_DIALOG_SELECTOR):
        groups = (
            (
                (f"{share_dialog} a#share-url[href]", "href"),
                (f"{share_dialog} input[readonly]", "value"),
                (f"{processing_dialog} a#share-url[href]", "href"),
                (f"{processing_dialog} input[readonly]", "value"),
            ),
            (
                (f"{share_dialog} a[href]", "href"),
                (f"{PROCESSING_DIALOG_SELECTOR} a[href]", "href"),
                (f"{processing_dialog} a[href]", "href"),
            ),
        )
        if not allow_generic_links:
            groups = groups[:1]
    else:
        return {}
    for group in groups:
        urls: dict[str, str] = {}
        for selector, attribute in group:
            try:
                for loc in await page.locator(selector).all():
                    if not await loc.is_visible():
                        continue
                    url = (
                        await loc.input_value(timeout=1000) if attribute == "value"
                        else await loc.get_attribute("href", timeout=1000)
                    )
                    video_id = _extract_youtube_video_id(url or "")
                    if video_id:
                        urls.setdefault(video_id, url)
            except Exception:
                continue
        if urls:
            return urls
    return {}


async def _extract_studio_video_url(page: Any) -> str:
    urls = await _studio_video_urls(page)
    return next(iter(urls.values())) if len(urls) == 1 else ""


PROCESSING_DIALOG_SELECTOR = "ytcp-uploads-still-processing-dialog:visible"
PROCESSING_DIALOG_ALL_SELECTOR = ", ".join((
    PROCESSING_DIALOG_SELECTOR,
    "ytcp-uploads-still-processing-dialog tp-yt-paper-dialog[opened]:visible",
    "ytcp-uploads-still-processing-dialog #dialog:visible",
))
PUBLISH_DIALOG_SELECTOR = ", ".join((
    "ytcp-video-share-dialog:visible",
    "ytcp-video-share-dialog tp-yt-paper-dialog[opened]:visible",
    "ytcp-video-share-dialog #dialog:visible",
    PROCESSING_DIALOG_ALL_SELECTOR,
))
UPLOAD_DIALOG_SELECTOR = ", ".join((
    "ytcp-uploads-dialog tp-yt-paper-dialog[opened]:visible",
    "ytcp-video-upload-dialog tp-yt-paper-dialog[opened]:visible",
    "ytcp-uploads-dialog:visible",
    "ytcp-video-upload-dialog:visible",
))
UPLOAD_NOTICE_SELECTOR = ", ".join((
    PUBLISH_DIALOG_SELECTOR,
    "tp-yt-paper-dialog[opened]:not(:has(#textbox)):visible",
    "ytcp-dialog[open]:not(:has(#textbox)):visible",
    "[role='dialog']:not(:has(#textbox)):visible",
    "[role='alert']:visible",
    "[role='alertdialog']:visible",
    "#error-message:visible, #error-text:visible, .error-message:visible",
    "tp-yt-paper-toast:visible",
    "ytcp-toast:visible",
    ".progress-label:visible",
))
UPLOAD_ERROR_TEXT = re.compile(
    r"upload(?:ing)? (?:failed|error|abandoned|aborted|cancelled|canceled)|processing (?:failed|error|abandoned)|"
    r"(?:publish(?:ing)?|schedul(?:ing|e)|sav(?:ing|e)) (?:failed|error)|"
    r"(?:could(?:n't| not)|cannot|can't|unable to) (?:upload|publish|schedule|save|process)|"
    r"(?:error|problem) (?:uploading|publishing|scheduling|saving|processing)|"
    r"something went wrong|an error occurred|daily upload limit|"
    r"(?:上传|上傳|处理|處理|发布|發佈|發布|保存|储存|儲存|安排|定时|排程)(?:失败|失敗|出错|出錯|错误|錯誤)|"
    r"(?:无法|無法|未能|不能)(?:上传|上傳|发布|發佈|發布|保存|儲存|安排|定时|排程)|达到每日上传上限",
    re.IGNORECASE,
)
PUBLISH_CONFIRMATION_TEXT = re.compile(
    r"\bvideo (?:(?:has been|was|is) )?(?:published|saved|scheduled)\b|"
    r"视频已(?:发布|保存|安排|定时)|影片已(?:發布|發佈|發表|儲存|排程)|"
    r"(?:^|\n)\s*(?:已发布|已保存|已安排发布时间|已儲存|已排程)\s*(?:$|\n)|"
    r"正在处理视频|正在處理影片|(?:处理完毕后|處理完畢後|處理完成後)[\s\S]*?YouTube\s*上[线線]|"
    r"\bvideo processing\b|\bwe(?:['’]re| are) still processing your video\b|\byour video will be live\b",
    re.IGNORECASE,
)
EXPLICIT_PUBLISHED_TEXT = re.compile(
    r"\bvideo (?:(?:has been|was|is) )?(?:published|saved|scheduled)\b|"
    r"视频已(?:发布|保存|安排|定时)|影片已(?:發布|發佈|發表|儲存|排程)|"
    r"(?:^|\n)\s*(?:已发布|已保存|已安排发布时间|已儲存|已排程)\s*(?:$|\n)",
    re.IGNORECASE,
)
_YT_URL_IN_TEXT = re.compile(r"https?://(?:youtu\.be/[^\s\"'<>]+|(?:www\.|m\.)?youtube\.com/[^\s\"'<>]+)", re.IGNORECASE)


def _extract_youtube_video_id(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or parts.username is not None:
        return ""
    path = parts.path
    video_id = ""
    if host == "youtu.be":
        video_id = path.strip("/")
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if path.startswith("/shorts/"):
            video_id = path[len("/shorts/"):].strip("/")
        elif path == "/watch":
            values = parse_qs(parts.query).get("v", [])
            video_id = values[0] if len(values) == 1 else ""
    return video_id if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id) else ""


def _notice_video_ids(text: str) -> set[str]:
    return {_extract_youtube_video_id(match.group(0).rstrip(").,，。")) for match in _YT_URL_IN_TEXT.finditer(text)} - {""}


def _notice_targets_other_video(text: str, target_vid: str) -> bool:
    if not target_vid or not text:
        return False
    found_ids = _notice_video_ids(text)
    return bool(found_ids) and target_vid not in found_ids


UPLOAD_COMPLETE_TEXT = (
    "checks complete", "check complete", "processing complete", "finished processing", "no issues found",
    "检查完毕", "检查完成", "处理完毕", "处理完成", "未发现问题", "檢查完畢", "處理完成", "未發現問題",
)
UPLOAD_ACTIVE_TEXT = (
    "uploading", "processing", "checking", "checks in progress", "checks will begin",
    "正在上传", "正在处理", "正在检查", "正在上傳", "正在處理", "正在檢查",
    "上传中", "处理中", "检查中", "上傳中", "處理中", "檢查中",
)


async def _any_visible(page: Any, selector: str) -> bool:
    try:
        for loc in await page.locator(selector).all():
            try:
                if await loc.is_visible():
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False


async def _visible_studio_texts(page: Any, selector: str) -> list[str]:
    texts = []
    try:
        locs = await page.locator(selector).all()
    except Exception:
        return texts
    for loc in locs:
        try:
            if not await loc.is_visible():
                continue
            text = (await loc.inner_text(timeout=750)).strip()
            if text:
                texts.append(text)
        except Exception:
            # The element can disappear while the next dialog is opening.
            continue
    return texts


def _raise_upload_notice_error(
    notices: list[str],
    *,
    post_submit: bool = False,
    target_vid: str = "",
) -> None:
    for notice in notices:
        if target_vid and _notice_targets_other_video(notice, target_vid):
            continue
        match = UPLOAD_ERROR_TEXT.search(notice)
        if match:
            line = notice[notice.rfind("\n", 0, match.start()) + 1:].splitlines()[0].strip()
            # Never auto-clear submission_uncertain once Publish/Done has been clicked: a page-level
            # notice cannot reliably prove YouTube did not accept the commit.
            raise YouTubeUploadError(
                f"YouTube 提示上传或发布失败：{line[:160]}",
                explicit_studio_error=not post_submit,
            )


async def _is_upload_button_ready(button: Any) -> bool:
    try:
        return (
            await button.is_visible()
            and await button.get_attribute("disabled", timeout=1000) is None
            and await button.get_attribute("aria-disabled", timeout=1000) != "true"
            and await button.is_enabled(timeout=1000)
        )
    except Exception:
        return False


async def _wait_for_upload_ready(
    page: Any,
    *,
    timeout_seconds: float = 300,
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event: Event | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    enabled_since: float | None = None
    while loop.time() < deadline:
        _check_upload_cancelled(cancel_event)
        _raise_upload_notice_error(await _visible_studio_texts(page, UPLOAD_NOTICE_SELECTOR))
        status_text = " ".join(await _visible_studio_texts(page, ".progress-label:visible"))
        status = status_text.lower()

        if progress_cb and status_text:
            progress_cb(84.0, f"YouTube 处理状态: {status_text[:60]}")

        done_btn = page.locator("#done-button").first
        if await _is_upload_button_ready(done_btn):
            _check_upload_cancelled(cancel_event)
            incomplete_status = status
            for text in UPLOAD_COMPLETE_TEXT:
                incomplete_status = incomplete_status.replace(text, "")
            active = any(text in incomplete_status for text in UPLOAD_ACTIVE_TEXT) or any(
                int(percent) < 100 for percent in re.findall(r"\b(\d{1,3})\s*%", status)
            )
            if active:
                enabled_since = None
            elif incomplete_status != status:
                return
            else:
                now = loop.time()
                if enabled_since is None:
                    enabled_since = now
                elif now - enabled_since >= 5.0:
                    return
        else:
            enabled_since = None

        await asyncio.sleep(min(2.5, max(0.0, deadline - loop.time())))
    raise YouTubeUploadError(f"等待 YouTube 上传与处理超时（超过 {timeout_seconds} 秒）")


async def _wait_for_publish_confirmation(
    page: Any,
    *,
    video_url: str = "",
    timeout_seconds: float = 45,
    existing_video_ids: set[str] | None = None,
    pre_submit_notices: set[str] | None = None,
    pre_submit_publish_dialog: bool | None = None,
    pre_submit_dialog_ids: set[str] | None = None,
) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    confirmed_since: float | None = None
    confirmed_url = ""
    close_processing_dialog = False
    existing_video_ids = existing_video_ids or set()
    if pre_submit_notices is None:
        pre_submit_notices = set(await _visible_studio_texts(page, UPLOAD_NOTICE_SELECTOR))
    if pre_submit_publish_dialog is None:
        pre_submit_publish_dialog = await _any_visible(page, PUBLISH_DIALOG_SELECTOR)
    if pre_submit_dialog_ids is None:
        pre_submit_dialog_ids = set(await _studio_video_urls(page, after_submission=True))
    previous_dialog_ids = existing_video_ids | pre_submit_dialog_ids
    dialog_can_be_new = not pre_submit_publish_dialog
    target_vid = _extract_youtube_video_id(video_url)
    if target_vid in existing_video_ids:
        target_vid = ""
    while loop.time() < deadline:
        if page.is_closed() or _landing_site(page.url)[0] != "studio.youtube.com":
            raise YouTubePublishConfirmationUnknown(
                f"YouTube 确认发布前页面异常离开 Studio ({_landing_description(page.url)})"
            )
        notices = await _visible_studio_texts(page, UPLOAD_NOTICE_SELECTOR)
        done_visible = await _any_visible(page, "#done-button:visible")
        publish_dialog_visible = await _any_visible(page, PUBLISH_DIALOG_SELECTOR)
        dialog_can_be_new |= not publish_dialog_visible
        fresh_dialog = publish_dialog_visible and dialog_can_be_new
        _raise_upload_notice_error(
            notices,
            post_submit=True,
            target_vid=target_vid,
        )

        candidate = ""
        urls = (
            await _studio_video_urls(page, after_submission=True, allow_generic_links=bool(target_vid))
            if publish_dialog_visible else {}
        )
        if len(urls) == 1:
            post_id, post_url = next(iter(urls.items()))
            id_matches_upload = bool(target_vid and post_id == target_vid)
            id_from_new_dialog = fresh_dialog and not target_vid
            if post_id not in previous_dialog_ids and (id_matches_upload or id_from_new_dialog):
                candidate = post_url
        elif not urls and fresh_dialog and target_vid and not pre_submit_publish_dialog:
            modal_texts = await _visible_studio_texts(page, PUBLISH_DIALOG_SELECTOR)
            if any(PUBLISH_CONFIRMATION_TEXT.search(text) for text in modal_texts):
                candidate = video_url
        candidate_from_new_dialog = bool(candidate and fresh_dialog)
        if not candidate and not urls and not done_visible and target_vid:
            for notice in notices:
                if (
                    notice not in pre_submit_notices and EXPLICIT_PUBLISHED_TEXT.search(notice)
                    and _notice_video_ids(notice) == {target_vid}
                ):
                    candidate = video_url
                    break

        now = loop.time()
        if not candidate:
            confirmed_since = None
        elif confirmed_since is None or (candidate, candidate_from_new_dialog) != (confirmed_url, close_processing_dialog):
            confirmed_since = now
            confirmed_url = candidate
            close_processing_dialog = candidate_from_new_dialog
        elif now - confirmed_since >= 1.0:
            break

        await asyncio.sleep(min(0.5, max(0.0, deadline - loop.time())))
    else:
        raise YouTubePublishConfirmationUnknown(f"未收到 YouTube 发布确认（缺少正向确认信号，超过 {timeout_seconds} 秒）")

    if not close_processing_dialog:
        return confirmed_url
    try:
        for proc_sel in (PROCESSING_DIALOG_SELECTOR, PROCESSING_DIALOG_ALL_SELECTOR):
            if await _any_visible(page, proc_sel):
                for dlg in await page.locator(proc_sel).all():
                    if await dlg.is_visible():
                        await dlg.get_by_role(
                            "button", name=re.compile(r"^(?:Close|关闭|關閉)$", re.IGNORECASE),
                        ).first.click(timeout=1000)
                        break
                break
    except Exception:
        pass
    return confirmed_url
