"""YouTube Studio account health checker & Shorts auto-uploader via Playwright CDP."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from backend.adapters.browser_base import BrowserAdapter, BrowserAdapterError
from backend.config import DEFAULT_PUBLISH_OPTIONS, deep_merge
from backend.services.llm_rewriter import rewrite_title_description


class YouTubeUploadError(Exception):
    """Raised when YouTube Shorts upload fails; optionally carries error screenshot path."""

    def __init__(self, message: str, screenshot_path: str = ""):
        super().__init__(message)
        self.screenshot_path = screenshot_path


@dataclass
class AccountCheckResult:
    status: str  # normal | not_logged_in | abnormal
    detail: str
    channel_name: str = ""
    screenshot_path: str = ""


# ============================================================
# Metadata & Title Preparation (SPEC Defaults: Original Title, Public, Not Made For Kids)
# ============================================================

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

    title = base_title
    if opts.get("strip_mentions"):
        title = re.sub(r"@[\w.\-]+", "", title)

    for rule in opts.get("sensitive_words") or []:
        if isinstance(rule, dict):
            find_s = str(rule.get("find") or "")
            rep_s = str(rule.get("replace") or "")
            if find_s:
                title = title.replace(find_s, rep_s)

    title = re.sub(r"\s{2,}", " ", title).strip()

    prefix = str(opts.get("title_prefix") or "")
    suffix = str(opts.get("title_suffix") or "")
    if prefix:
        title = f"{prefix}{title}"
    if suffix:
        title = f"{title}{suffix}"

    if opts.get("append_shorts_tag") and "#shorts" not in title.lower():
        if len(title) + 8 <= 100:
            title = f"{title} #Shorts".strip()
        else:
            title = f"{title[:92].rstrip()} #Shorts"

    title = title.strip()[:100]
    if not title:
        title = "Shorts"

    template = str(opts.get("description_template") or "{origin_title}")
    description = (
        template.replace("{origin_title}", base_title)
        .replace("{author}", author or "")
        .replace("{hashtags}", hashtags)
        .strip()
    )
    for rule in opts.get("sensitive_words") or []:
        if isinstance(rule, dict) and rule.get("find"):
            description = description.replace(str(rule["find"]), str(rule.get("replace") or ""))

    return title, description[:5000]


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
        rw_title, rw_desc = await rewrite_title_description(
            origin_title=title,
            origin_description=desc,
            author=author,
            llm_config=llm_config,
            proxy_url=proxy_url,
        )
        title = re.sub(r"[\r\n]+", " ", rw_title).strip()[:100] or title
        desc = rw_desc.strip()[:5000] or desc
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

NOT_LOGGED_IN_URLS = (
    "accounts.google.com/v3/signin",
    "accounts.google.com/servicelogin",
    "accounts.google.com/signin",
    "accounts.google.com/interactive",
)

VERIFY_CHALLENGE_URLS = (
    "accounts.google.com/v3/signin/challenge",
    "accounts.google.com/signin/v2/challenge",
    "accounts.google.com/speedbump",
    "accounts.google.com/disabled",
)


def classify_studio_page(url: str, body_text: str, has_upload_entry: bool) -> AccountCheckResult:
    """Classify YouTube Studio page state into normal / not_logged_in / abnormal."""
    url_low = (url or "").lower()
    text_low = (body_text or "").lower()

    if any(p in url_low for p in VERIFY_CHALLENGE_URLS):
        return AccountCheckResult(
            status="abnormal",
            detail=f"触发 Google 安全验证或账号受限跳转 ({url[:120]})",
        )

    if any(p in url_low for p in NOT_LOGGED_IN_URLS) or "accounts.google.com" in url_low:
        return AccountCheckResult(
            status="not_logged_in",
            detail="未登录 Google/YouTube 账号（已重定向至登录页），请在比特浏览器中手动登录。",
        )

    for reason, keywords in ABNORMAL_PATTERNS:
        if any(kw in text_low for kw in keywords):
            return AccountCheckResult(status="abnormal", detail=reason)

    if "studio.youtube.com" in url_low and has_upload_entry:
        return AccountCheckResult(status="normal", detail="YouTube Studio 正常，可上传")

    if "studio.youtube.com" in url_low and ("sign in" in text_low or "登录" in text_low) and not has_upload_entry:
        return AccountCheckResult(status="not_logged_in", detail="YouTube Studio 提示需要登录")

    if "studio.youtube.com" in url_low:
        return AccountCheckResult(
            status="abnormal",
            detail="已打开 YouTube Studio 但未检测到上传入口或频道仪表盘（可能页面加载异常或频道受限）",
        )

    return AccountCheckResult(
        status="abnormal",
        detail=f"访问 YouTube Studio 落入异常页面: {url[:120]}",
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


async def _inspect_studio_page(page: Any, *, ready_timeout_seconds: float = 25.0) -> AccountCheckResult:
    try:
        try:
            await page.bring_to_front()
        except Exception:
            pass
        await page.goto("https://studio.youtube.com", wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:
        msg = str(exc)
        if "ERR_PROXY" in msg or "ERR_TUNNEL" in msg or "ERR_CONNECTION" in msg or "Timeout" in msg:
            return AccountCheckResult(status="abnormal", detail=f"窗口代理不可达或网络超时: {msg[:160]}")
        return AccountCheckResult(status="abnormal", detail=f"打开 YouTube Studio 失败: {msg[:160]}")

    # YouTube Studio is a heavy SPA that redirects to /channel/UC... and hydrates asynchronously
    # after domcontentloaded (often 4-15s over proxy). Poll until ready or an explicit login/error
    # state appears instead of doing a single fixed sleep + non-waiting is_visible() check.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(3.0, float(ready_timeout_seconds))
    url = page.url
    body_text = ""
    has_upload = False

    while True:
        url = page.url
        url_low = (url or "").lower()

        if (
            any(p in url_low for p in VERIFY_CHALLENGE_URLS)
            or any(p in url_low for p in NOT_LOGGED_IN_URLS)
            or "accounts.google.com" in url_low
        ):
            await asyncio.sleep(0.5)
            try:
                body_text = await page.inner_text("body", timeout=3000)
            except Exception:
                body_text = ""
            url = page.url
            break

        try:
            body_text = await page.inner_text("body", timeout=3000)
        except Exception:
            # Navigation / SPA redirect can transiently destroy execution context
            body_text = ""

        has_upload = await _has_visible_upload_entry(page)
        if has_upload:
            # Let channel sidebar & any warning banners finish hydrating briefly
            await asyncio.sleep(0.6)
            url = page.url
            try:
                body_text = await page.inner_text("body", timeout=3000)
            except Exception:
                pass
            break

        text_low = (body_text or "").lower()
        if text_low.strip():
            if any(any(kw in text_low for kw in kws) for _, kws in ABNORMAL_PATTERNS):
                await asyncio.sleep(0.5)
                url = page.url
                try:
                    body_text = await page.inner_text("body", timeout=3000)
                except Exception:
                    pass
                break
            if "studio.youtube.com" in url_low and ("sign in" in text_low or "登录" in text_low):
                try:
                    ready_state = await page.evaluate("document.readyState")
                except Exception:
                    ready_state = ""
                if ready_state == "complete":
                    break

        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.5)

    result = classify_studio_page(url, body_text, has_upload)
    if (
        result.status == "abnormal"
        and "studio.youtube.com" in (url or "").lower()
        and not (body_text or "").strip()
        and not has_upload
    ):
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
    return result


# ============================================================
# Public Account Health Check Entrypoint
# ============================================================

async def check_youtube_account_status(
    browser_adapter: BrowserAdapter,
    browser_id: str,
    *,
    close_after: bool = True,
    screenshot_dir: Path | None = None,
) -> AccountCheckResult:
    """Open BitBrowser profile, attach via Playwright CDP, inspect YouTube Studio status."""
    from playwright.async_api import async_playwright

    was_already_open = False
    if close_after:
        try:
            alive_ids = await browser_adapter.list_alive_profile_ids()
            was_already_open = browser_id in set(alive_ids)
        except Exception:
            was_already_open = False

    try:
        session = await browser_adapter.open_profile(browser_id)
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
        if close_after and not was_already_open:
            await browser_adapter.close_profile(browser_id)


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
) -> dict[str, Any]:
    """Attach to BitBrowser profile over CDP and upload video to YouTube Studio as Shorts."""
    from playwright.async_api import async_playwright

    opts = deep_merge(DEFAULT_PUBLISH_OPTIONS, publish_options or {})
    if not Path(video_path).is_file():
        raise YouTubeUploadError(f"待上传视频文件不存在: {video_path}")

    if progress_cb:
        progress_cb(5.0, "正在启动比特浏览器窗口...")

    auto_close = bool(opts.get("auto_close_window", True))
    was_already_open = False
    if auto_close:
        try:
            alive_ids = await browser_adapter.list_alive_profile_ids()
            was_already_open = browser_id in set(alive_ids)
        except Exception:
            was_already_open = False

    try:
        session = await browser_adapter.open_profile(browser_id)
    except BrowserAdapterError as exc:
        raise YouTubeUploadError(f"比特浏览器窗口启动失败: {exc}") from exc

    try:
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
                status_res = await _inspect_studio_page(page)
                if status_res.status != "normal":
                    shot = await _capture_error_screenshot(page, screenshot_dir, browser_id, tag="upload_auth")
                    raise YouTubeUploadError(
                        f"账号状态不可发布 [{status_res.status}]: {status_res.detail}",
                        screenshot_path=shot,
                    )

                # Step 1: Open upload dialog & attach file
                if progress_cb:
                    progress_cb(25.0, "正在打开上传弹窗并注入视频文件...")
                await _trigger_upload_file(page, video_path)

                # Step 2: Fill title & description
                if progress_cb:
                    progress_cb(42.0, "正在填写标题与描述...")
                await _fill_details(page, title=title, description=description, opts=opts)

                # Step 3: Click Next through Video Elements & Checks to Visibility
                if progress_cb:
                    progress_cb(60.0, "正在配置可见性与发布选项...")
                for _ in range(3):
                    next_btn = page.locator("#next-button").first
                    if await next_btn.is_visible(timeout=5000):
                        await next_btn.click()
                        await asyncio.sleep(1.2)

                # Step 4: Set visibility (default Public) & schedule if requested
                await _configure_visibility(page, opts)

                # Step 5: Wait for upload & processing checks to finish
                if progress_cb:
                    progress_cb(75.0, "等待 YouTube 上传与校验完成...")
                video_url = await _extract_studio_video_url(page)
                await _wait_for_upload_ready(page, progress_cb=progress_cb)

                # Step 6: Click Publish / Done
                if progress_cb:
                    progress_cb(94.0, "正在点击发布按钮...")
                done_btn = page.locator("#done-button").first
                await done_btn.wait_for(state="visible", timeout=15000)
                await done_btn.click()
                await asyncio.sleep(3.5)

                # Extract final link from confirmation dialog if available
                final_url = await _extract_studio_video_url(page) or video_url
                if progress_cb:
                    progress_cb(100.0, "YouTube Shorts 发布成功")

                return {
                    "youtube_url": final_url,
                    "channel_name": status_res.channel_name,
                    "title": title,
                    "visibility": opts.get("visibility", "public"),
                }

            except YouTubeUploadError:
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
        if auto_close and not was_already_open:
            await browser_adapter.close_profile(browser_id)


async def _trigger_upload_file(page: Any, video_path: Path) -> None:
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

    await file_input.set_input_files(str(video_path))
    # Wait for details dialog title box to appear
    await page.locator("#textbox").first.wait_for(state="visible", timeout=45000)
    await asyncio.sleep(1.0)


async def _fill_details(page: Any, *, title: str, description: str, opts: dict[str, Any]) -> None:
    textboxes = page.locator("#textbox")
    # Title is the first #textbox in details panel
    title_box = textboxes.nth(0)
    await title_box.click()
    await title_box.fill("")
    await title_box.fill(title[:100])
    await asyncio.sleep(0.4)

    # Description is the second #textbox
    if await textboxes.count() >= 2 and description:
        desc_box = textboxes.nth(1)
        await desc_box.click()
        await desc_box.fill(description[:5000])
        await asyncio.sleep(0.3)

    # Audience: Default "Not made for kids"
    if opts.get("not_made_for_kids", True):
        kid_radio = page.locator("tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']").first
    else:
        kid_radio = page.locator("tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_MFK']").first
    if await kid_radio.is_visible(timeout=5000):
        await kid_radio.click()

    # Expand "Show more" only if advanced options are enabled
    need_more = bool(
        opts.get("altered_content")
        or opts.get("tags")
        or opts.get("category")
        or opts.get("language")
        or (opts.get("comments_mode") and opts.get("comments_mode") != "allow_all")
    )
    if need_more:
        toggle = page.locator("#toggle-button").first
        if await toggle.is_visible(timeout=3000):
            await toggle.click()
            await asyncio.sleep(0.8)

        if opts.get("altered_content"):
            altered_yes = page.locator(
                "tp-yt-paper-radio-button[name='VIDEO_HAS_ALTERED_CONTENT_YES']"
            ).first
            if await altered_yes.is_visible(timeout=2000):
                await altered_yes.click()

        tags = opts.get("tags") or []
        if tags:
            tag_input = page.locator("#tags-container input#text-input, input[aria-label*='Tags'], input[aria-label*='标签']").first
            if await tag_input.is_visible(timeout=2500):
                await tag_input.fill(",".join(str(t).strip() for t in tags if str(t).strip()))
                await tag_input.press("Enter")

        # Optional playlist selection (best-effort)
        playlist_name = str(opts.get("playlist") or "").strip()
        if playlist_name:
            try:
                pl_trigger = page.locator("ytcp-video-metadata-playlists ytcp-dropdown-trigger, #playlist-dropdown").first
                if await pl_trigger.is_visible(timeout=2000):
                    await pl_trigger.click()
                    await asyncio.sleep(0.5)
                    item = page.locator(f"ytcp-checkbox-label:has-text('{playlist_name}')").first
                    if await item.is_visible(timeout=2000):
                        await item.click()
                        done_pl = page.locator("ytcp-button.done-button, button:has-text('Done'), button:has-text('完成')").first
                        if await done_pl.is_visible(timeout=1500):
                            await done_pl.click()
            except Exception:
                pass

        # Optional comments policy (best-effort)
        comments_mode = str(opts.get("comments_mode") or "allow_all").strip()
        if comments_mode and comments_mode != "allow_all":
            try:
                mode_radio_map = {
                    "disable": "OFF",
                    "hold_all": "HOLD_ALL",
                    "hold_inappropriate": "ON",
                }
                radio_val = mode_radio_map.get(comments_mode)
                if radio_val:
                    cm_radio = page.locator(
                        f"ytcp-comment-moderation-settings tp-yt-paper-radio-button[name='{radio_val}']"
                    ).first
                    if await cm_radio.is_visible(timeout=2000):
                        await cm_radio.click()
            except Exception:
                pass


async def _configure_visibility(page: Any, opts: dict[str, Any]) -> None:
    vis = str(opts.get("visibility") or "public").lower()
    if vis == "schedule":
        sched_radio = page.locator("#schedule-radio-button").first
        if await sched_radio.is_visible(timeout=4000):
            await sched_radio.click()
            await asyncio.sleep(0.6)
            delay_min = max(15, int(opts.get("schedule_delay_minutes") or 60))
            target_dt = datetime.now() + timedelta(minutes=delay_min)
            # Set target date first so cross-midnight schedules land on the right day
            try:
                date_trigger = page.locator("#datepicker-trigger").first
                if await date_trigger.is_visible(timeout=2000):
                    await date_trigger.click()
                    await asyncio.sleep(0.4)
                    date_input = page.locator("ytcp-date-picker input").first
                    if await date_input.is_visible(timeout=2000):
                        await date_input.fill(target_dt.strftime("%Y-%m-%d"))
                        await date_input.press("Enter")
                        await asyncio.sleep(0.4)
            except Exception:
                pass
            time_input = page.locator("#time-of-day-trigger input, input[aria-label*='Time']").first
            if await time_input.is_visible(timeout=2000):
                await time_input.fill(target_dt.strftime("%H:%M"))
                await time_input.press("Enter")
            return

    radio_map = {
        "public": "PUBLIC",
        "unlisted": "UNLISTED",
        "private": "PRIVATE",
    }
    radio_name = radio_map.get(vis, "PUBLIC")
    radio = page.locator(f"tp-yt-paper-radio-button[name='{radio_name}']").first
    await radio.wait_for(state="visible", timeout=10000)
    await radio.click()
    await asyncio.sleep(0.5)


async def _extract_studio_video_url(page: Any) -> str:
    for sel in ("a.style-scope.ytcp-video-info[href*='youtu']", "a[href*='youtube.com/shorts']", "a[href*='youtu.be']"):
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=1500):
                href = await loc.get_attribute("href")
                if href and href.startswith("http"):
                    return href
        except Exception:
            continue
    return ""


async def _wait_for_upload_ready(
    page: Any,
    *,
    timeout_seconds: int = 300,
    progress_cb: Callable[[float, str], None] | None = None,
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        try:
            status_loc = page.locator(".progress-label, span.progress-label").first
            status_text = (await status_loc.inner_text(timeout=1500)).strip() if await status_loc.count() else ""
        except Exception:
            status_text = ""

        low = status_text.lower()
        if any(
            done_kw in low
            for done_kw in ("checks complete", "check complete", "processing complete", "finished processing", "检查完毕", "处理完毕", "未发现问题")
        ):
            return

        if progress_cb and status_text:
            progress_cb(84.0, f"YouTube 处理状态: {status_text[:60]}")

        # Check if Done button is enabled and upload percentage reached 100%
        try:
            done_btn = page.locator("#done-button").first
            disabled = await done_btn.get_attribute("disabled")
            if disabled is None and ("uploading" not in low and "正在上传" not in low):
                return
        except Exception:
            pass

        await asyncio.sleep(2.5)
    raise YouTubeUploadError(f"等待 YouTube 上传与处理超时（超过 {timeout_seconds} 秒）")
