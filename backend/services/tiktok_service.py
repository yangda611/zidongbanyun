"""TikTok secUid batch resolution, creator video listing, and watermark-free MP4 download."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import importlib.util
import inspect
import itertools
import json
import os
import random
import re
import ssl
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlsplit

import httpx
import yt_dlp

from backend.services.dedup_engine import MediaError, verify_video_integrity
from backend.services.tiktok_signer import (
    build_base_params,
    generate_device_id,
    parse_cookie_string,
    sign_tiktok_web_query,
)

MAX_BYTES = 256 * 1024**2
MAX_PIXELS = 2_211_840

_STREAM_URL_CACHE: dict[str, tuple[float, list[str]]] = {}
_STREAM_URL_CACHE_TTL = 2400.0
_STREAM_URL_LOCK = threading.Lock()
_DOWNLOAD_LOCKS_GUARD = threading.Lock()
_DOWNLOAD_LOCKS: dict[str, threading.Lock] = {}
_MEDIA_LEASES_LOCK = threading.Lock()
_MEDIA_LEASES: dict[str, int] = {}


def _norm_lease_key(path: Path | str) -> str:
    try:
        return str(Path(path).resolve()).lower()
    except OSError:
        return str(path).lower()


_MEDIA_GRACE_UNTIL: dict[str, float] = {}


def expected_download_path(downloads_dir: Path | str, tiktok_video_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", tiktok_video_id or "video")
    return Path(downloads_dir) / f"tt_{safe_id}.mp4"


def acquire_media_lease(path: Path | str) -> None:
    """Increment the in-memory ref-counted lease protecting path from concurrent cleanup."""
    key = _norm_lease_key(path)
    with _MEDIA_LEASES_LOCK:
        _MEDIA_LEASES[key] = _MEDIA_LEASES.get(key, 0) + 1


def release_media_lease(path: Path | str) -> None:
    """Decrement the in-memory ref-counted lease for path."""
    key = _norm_lease_key(path)
    with _MEDIA_LEASES_LOCK:
        cnt = _MEDIA_LEASES.get(key, 0) - 1
        if cnt <= 0:
            _MEDIA_LEASES.pop(key, None)
        else:
            _MEDIA_LEASES[key] = cnt


def extend_media_grace(path: Path | str, seconds: float = 600.0) -> None:
    """Protect a freshly generated preview file from cleanup across the HTTP response->preview fetch gap."""
    key = _norm_lease_key(path)
    deadline = time.monotonic() + max(0.0, float(seconds))
    with _MEDIA_LEASES_LOCK:
        prev = _MEDIA_GRACE_UNTIL.get(key, 0.0)
        if deadline > prev:
            _MEDIA_GRACE_UNTIL[key] = deadline


@contextmanager
def hold_media_lease(path: Path | str):
    """Hold an in-memory ref-counted lease protecting a local media file from concurrent cleanup."""
    acquire_media_lease(path)
    try:
        yield
    finally:
        release_media_lease(path)


def _is_leased_locked(key: str) -> bool:
    if _MEDIA_LEASES.get(key, 0) > 0:
        return True
    until = _MEDIA_GRACE_UNTIL.get(key)
    if until is not None:
        if time.monotonic() < until:
            return True
        _MEDIA_GRACE_UNTIL.pop(key, None)
    return False


def is_media_leased(path: Path | str) -> bool:
    key = _norm_lease_key(path)
    with _MEDIA_LEASES_LOCK:
        return _is_leased_locked(key)


def try_unlink_unleased_media(
    path: Path | str,
    *,
    is_referenced_fn: Callable[[], bool] | None = None,
    fingerprint: tuple[int, int] | None = None,
) -> tuple[bool, int]:
    """Atomically check active leases/grace + DB active reference + optional fingerprint and unlink under lock."""
    p = Path(path)
    key = _norm_lease_key(p)
    with _MEDIA_LEASES_LOCK:
        if _is_leased_locked(key):
            return False, 0
        if is_referenced_fn is not None and is_referenced_fn():
            return False, 0
        try:
            st = p.stat()
            if fingerprint is not None and (st.st_size, st.st_mtime_ns) != fingerprint:
                return False, 0
            p.unlink()
            return True, int(st.st_size)
        except OSError:
            return False, 0


def _get_video_download_lock(safe_id: str) -> threading.Lock:
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_LOCKS.get(safe_id)
        if lock is None:
            lock = threading.Lock()
            _DOWNLOAD_LOCKS[safe_id] = lock
        return lock


def _is_full_http_body(status: int, headers: Any, received_len: int) -> bool:
    """Verify HTTP 200/206 response represents the full uncorrupted payload in the same encoding layer."""
    hdr = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    encoding = hdr.get("content-encoding", "").strip().lower()
    if status == 206:
        cr = hdr.get("content-range", "").strip()
        m = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+)$", cr, re.IGNORECASE)
        if not m:
            return False
        start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if start != 0 or end + 1 != total:
            return False
        return encoding != "" or received_len == total
    cl_raw = hdr.get("content-length", "").strip()
    if cl_raw.isdigit() and not encoding:
        expected = int(cl_raw)
        if expected > 0 and received_len != expected:
            return False
    return True


def _cache_item_stream_urls(item: dict[str, Any]) -> None:
    vid = str(item.get("id") or "").strip()
    if not vid:
        return
    video_info = item.get("video") or {}
    candidates: list[tuple[bool, bool, int, str]] = []
    for br in video_info.get("bitrateInfo") or []:
        if not isinstance(br, dict):
            continue
        codec = str(br.get("CodecType") or "").lower()
        bitrate = int(br.get("Bitrate") or 0)
        pa = br.get("PlayAddr") or {}
        w = int(pa.get("Width") or video_info.get("width") or 0)
        h = int(pa.get("Height") or video_info.get("height") or 0)
        for u in pa.get("UrlList") or []:
            if isinstance(u, str) and u.startswith("https://"):
                candidates.append(("264" in codec or "avc" in codec, (w * h) <= MAX_PIXELS, bitrate, u))
    play_addr = video_info.get("playAddr")
    if isinstance(play_addr, str) and play_addr.startswith("https://"):
        candidates.append((True, True, 0, play_addr))
    if not candidates:
        return
    candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    ordered = list(dict.fromkeys(c[3] for c in candidates))
    with _STREAM_URL_LOCK:
        _STREAM_URL_CACHE[vid] = (time.monotonic(), ordered)


def _get_cached_stream_urls(video_id: str) -> list[str]:
    with _STREAM_URL_LOCK:
        entry = _STREAM_URL_CACHE.get(str(video_id))
    if not entry:
        return []
    ts, urls = entry
    if time.monotonic() - ts > _STREAM_URL_CACHE_TTL:
        return []
    return list(urls)


@asynccontextmanager
async def open_bitbrowser_cdp_session(
    browser_adapter: Any | None,
    *,
    candidate_profile_ids: list[str] | None = None,
    on_error: Callable[[str], None] | None = None,
    startup_timeout: float = 15.0,
    cancel_event: threading.Event | None = None,
):
    """Yield a live BitBrowser CDP WebSocket URL, reusing an open/warm headless window to save daily opens."""
    if browser_adapter is None or (cancel_event and cancel_event.is_set()):
        yield ""
        return

    if hasattr(browser_adapter, "is_api_reachable"):
        try:
            reachable = await browser_adapter.is_api_reachable(timeout=2.0)
        except Exception as exc:
            if on_error and not (cancel_event and cancel_event.is_set()):
                on_error(str(exc))
            yield ""
            return
        if not reachable:
            if on_error and not (cancel_event and cancel_event.is_set()):
                on_error("比特浏览器本地 API 不可达，跳过 CDP 启动")
            yield ""
            return

    if cancel_event and cancel_event.is_set():
        yield ""
        return

    target_bid = ""
    opened_by_us = False
    ws_endpoint = ""
    keep_headless_warm = bool(getattr(browser_adapter, "default_headless", False))

    async def _startup() -> tuple[str, bool, str]:
        bid = ""
        opened = False
        alive_ids: list[str] = []
        if hasattr(browser_adapter, "list_alive_profile_ids"):
            alive_ids = await browser_adapter.list_alive_profile_ids()
        if alive_ids:
            bid = alive_ids[0]
            opened = False
        elif candidate_profile_ids:
            bid = next((str(b).strip() for b in candidate_profile_ids if str(b).strip()), "")
            opened = bool(bid)
        else:
            profiles = await browser_adapter.list_profiles(page_size=5)
            if profiles:
                bid = profiles[0].browser_id
                opened = True
        if not bid:
            return "", False, ""
        session = await browser_adapter.open_profile(bid)
        return bid, opened, str(session.ws_endpoint or "")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.5, float(startup_timeout))
    startup_task = asyncio.create_task(_startup())
    startup_failed_or_cancelled = False
    try:
        while not startup_task.done():
            if cancel_event and cancel_event.is_set():
                startup_failed_or_cancelled = True
                break
            rem = deadline - loop.time()
            if rem <= 0:
                if on_error:
                    on_error(f"比特浏览器启动超时（>{float(startup_timeout):.0f}s），已回退备用通道")
                startup_failed_or_cancelled = True
                break
            await asyncio.wait({startup_task}, timeout=min(0.2, rem))
        if not startup_failed_or_cancelled:
            target_bid, opened_by_us, ws_endpoint = startup_task.result()
    except Exception as exc:
        startup_failed_or_cancelled = True
        if on_error and not (cancel_event and cancel_event.is_set()):
            on_error(str(exc))
    finally:
        if not startup_task.done():
            startup_task.cancel()
            await asyncio.gather(startup_task, return_exceptions=True)

    if startup_failed_or_cancelled or not target_bid or not ws_endpoint:
        yield ""
        return

    try:
        yield ws_endpoint
    finally:
        # In headless silent mode, keep the actual invisible browser warm across tasks to save BitBrowser daily opens
        if hasattr(browser_adapter, "is_profile_headless"):
            is_actually_headless = bool(browser_adapter.is_profile_headless(target_bid))
        else:
            is_actually_headless = keep_headless_warm
        if opened_by_us and target_bid and ws_endpoint and not is_actually_headless:
            try:
                await browser_adapter.close_profile(target_bid)
            except Exception:
                pass

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tiktok.com/",
}


class TikTokServiceError(Exception):
    pass


class TikTokProxyError(TikTokServiceError):
    """Deterministic proxy configuration, scheme, or dependency error (do not retry)."""


class _TikTokPageBlocked(TikTokServiceError):
    pass


_ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
_INVISIBLE_FORMATTERS = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u200e", "\u200f")
_PROXY_CREDENTIAL_RE = re.compile(r"(://)([^/@\s]+)@")


def normalize_proxy_url(raw_proxy: str | None) -> str:
    """Validate and normalize proxy URL syntax (does NOT check runtime packages like socksio)."""
    text = (raw_proxy or "").strip()
    if not text:
        return ""
    if any(ch.isspace() for ch in text):
        raise TikTokProxyError("代理地址格式无效：不能包含空白字符")
    candidate = text if "://" in text else f"http://{text}"
    parsed = urlsplit(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        raise TikTokProxyError(
            f"不支持的代理协议 '{scheme or '空'}'，仅支持 http://、https://、socks5://、socks5h://"
        )
    hostname = parsed.hostname
    if not hostname:
        raise TikTokProxyError("代理地址缺少有效主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise TikTokProxyError("代理端口无效，必须为 1-65535 之间的整数") from exc
    if port is None or not (1 <= port <= 65535):
        raise TikTokProxyError("代理端口无效或缺失，必须为 1-65535 之间的整数")

    host_part = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    if "@" in parsed.netloc:
        userinfo, _, _ = parsed.netloc.rpartition("@")
        netloc = f"{userinfo}@{host_part}:{port}"
    else:
        netloc = f"{host_part}:{port}"
    return f"{scheme}://{netloc}"


def validate_proxy_runtime(normalized_proxy: str) -> str:
    """Verify runtime dependencies for a normalized proxy URL."""
    norm = (normalized_proxy or "").strip()
    if norm.lower().startswith(("socks5://", "socks5h://")):
        if importlib.util.find_spec("socksio") is None:
            raise TikTokProxyError(
                'SOCKS5 代理缺少 socksio 依赖，请执行 pip install "httpx[socks]" 或改用 http:// 代理'
            )
    return norm


def resolve_effective_proxy(
    override_proxy: str | None, global_proxy: str | None
) -> tuple[str, str]:
    """Resolve effective proxy URL and mode ('override' | 'global' | 'direct')."""
    ov = (override_proxy or "").strip()
    if ov:
        return normalize_proxy_url(ov), "override"
    gl = (global_proxy or "").strip()
    if gl:
        return normalize_proxy_url(gl), "global"
    return "", "direct"


def mask_proxy_url(proxy_url: str | None) -> str:
    """Mask user:pass@ credentials in proxy URLs for safe logging and UI display."""
    text = (proxy_url or "").strip()
    if not text:
        return ""
    if "://" in text:
        scheme, rest = text.split("://", 1)
        authority, slash, tail = rest.partition("/")
        if "@" in authority:
            _, _, hostport = authority.rpartition("@")
            return f"{scheme}://***@{hostport}{slash}{tail}"
        return text
    if "@" in text:
        _, _, hostport = text.rpartition("@")
        return f"***@{hostport}"
    return text


def proxy_for_ytdlp(normalized_proxy: str) -> str:
    """Upgrade socks5:// to socks5h:// so yt-dlp resolves DNS remotely through the proxy."""
    if normalized_proxy.startswith("socks5://"):
        return "socks5h://" + normalized_proxy[len("socks5://"):]
    return normalized_proxy


def _is_h2_available() -> bool:
    return importlib.util.find_spec("h2") is not None


def _build_httpx_timeout(remaining: float) -> httpx.Timeout:
    budget = max(0.2, float(remaining))
    return httpx.Timeout(
        connect=min(budget, 6.0),
        read=min(budget, 10.0),
        write=min(budget, 6.0),
        pool=min(budget, 6.0),
    )


def _build_httpx_client_kwargs(
    *,
    proxy_url: str = "",
    timeout: float = 12.0,
    headers: dict[str, str] | None = None,
    limits: httpx.Limits | None = None,
    follow_redirects: bool = True,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "timeout": _build_httpx_timeout(timeout),
        "follow_redirects": follow_redirects,
        "trust_env": False,
        "http2": _is_h2_available(),
    }
    if headers is not None:
        kwargs["headers"] = headers
    if limits is not None:
        kwargs["limits"] = limits
    norm_proxy = normalize_proxy_url(proxy_url) if (proxy_url or "").strip() else ""
    if norm_proxy:
        validate_proxy_runtime(norm_proxy)
        kwargs["proxy"] = norm_proxy
    return kwargs


class _StatelessNoOpCookies(httpx.Cookies):
    """Stateless cookie jar for pooled httpx.Client so concurrent workers never leak Set-Cookie."""

    def extract_cookies(self, response: httpx.Response) -> None:
        return None

    def set_cookie_header(self, request: httpx.Request) -> None:
        return None

    def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        return None

    def update(self, cookies: Any = None) -> None:
        return None


_TIKTOK_HYDRATION_SCRIPT = re.compile(
    r'<script\b[^>]*\s+id="(?:__UNIVERSAL_DATA_FOR_REHYDRATION__|SIGI_STATE)"[^>]*>\s*\{'
)
_TIKTOK_BLOCKED_HEADING = re.compile(
    r"<(?:title|h1)\b[^>]*>\s*(?:access denied|403 forbidden|account (?:banned|suspended)|账号已封禁|访问被拒绝)",
    re.IGNORECASE,
)


async def _wait_for_tiktok_page_ready(
    page: Any,
    captured_signal: asyncio.Event,
    timeout_seconds: float = 18.0,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    """Wait for hydrated HTML or a captured API response, which needs no HTML."""
    try:
        async with asyncio.timeout(timeout_seconds):
            while True:
                if cancel_event and cancel_event.is_set():
                    raise MediaError("下载任务已取消")
                path = urlparse(page.url).path.lower().split("/")
                if "login" in path:
                    raise _TikTokPageBlocked("TikTok 跳转到登录页，请在比特浏览器中登录 TikTok 后重试。")
                if {"blocked", "banned", "account-banned"}.intersection(path):
                    raise _TikTokPageBlocked("TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。")
                if captured_signal.is_set():
                    return ""
                try:
                    html = await page.content()
                except Exception as exc:
                    if not any(message in str(exc).lower() for message in (
                        "execution context was destroyed",
                        "page is navigating",
                        "cannot find context with specified id",
                    )):
                        raise
                else:
                    if _TIKTOK_BLOCKED_HEADING.search(html):
                        raise _TikTokPageBlocked("TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。")
                    if _TIKTOK_HYDRATION_SCRIPT.search(html):
                        return html
                    if captured_signal.is_set():
                        continue
                await asyncio.sleep(0.35)
    except TimeoutError as exc:
        raise TimeoutError("等待 TikTok 页面加载超时。") from exc


# ============================================================
# 1. Exact yt-dlp Watermark-Free Format Selection (from reference_dedup.py)
# ============================================================

def playback_format(formats: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the highest-quality watermark-free MP4 playback stream (<= 1080p, H.264 preferred)."""
    candidates: list[dict[str, Any]] = []
    for item in formats:
        note = (item.get("format_note") or "").lower()
        key = (item.get("format_id") or "").lower()
        size = item.get("filesize") or item.get("filesize_approx") or 0
        if (
            not key
            or "download" in key
            or "watermark" in note
            or "unplayable" in note
            or item.get("ext") != "mp4"
            or item.get("acodec") == "none"
            or item.get("vcodec") == "none"
            or size > MAX_BYTES
            or not (item.get("url") or "").startswith("https://")
        ):
            continue
        candidates.append(item)
    if not candidates:
        raise MediaError("TikTok did not expose an eligible MP4 playback format.")

    def rank(item: dict[str, Any]) -> tuple[Any, ...]:
        height, width = item.get("height") or 0, item.get("width") or 0
        codec = (item.get("vcodec") or "").lower()
        return (
            width * height <= MAX_PIXELS,
            codec.startswith(("avc", "h264")),
            "play" in (item.get("format_id") or "").lower(),
            height * width or height,
            item.get("tbr") or 0,
        )

    return max(candidates, key=rank)


# ============================================================
# 2. Username Normalization & secUid Batch Resolver
# ============================================================

def normalize_tiktok_username(raw: str) -> str:
    """Normalize 'gossip.hot94', '@gossip.hot94', or 'https://www.tiktok.com/@gossip.hot94?...' -> 'gossip.hot94'."""
    text = (raw or "").strip()
    for ch in _INVISIBLE_FORMATTERS:
        text = text.replace(ch, "")
    text = text.strip()
    if not text:
        return ""
    low = text.lower()
    if "tiktok.com" in low:
        if not low.startswith(("http://", "https://")):
            text = "https://" + text
        parsed = urlparse(text)
        m = re.search(r"/@([^/?#]+)", parsed.path)
        if m:
            return m.group(1).strip().lstrip("@")
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            return parts[0].strip().lstrip("@")
        return ""
    if low.startswith(("http://", "https://")):
        return ""
    return text.lstrip("@").split("?", 1)[0].split("/", 1)[0].strip()


def _parse_user_from_html(html: str, *, structured_only: bool = False) -> dict[str, Any] | None:
    """Extract user secUid, nickname, videoCount from TikTok profile HTML JSON blobs."""
    patterns = [
        r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        r'<script[^>]+id="SIGI_STATE"[^>]*>(.*?)</script>',
    ]
    for pat in patterns:
        match = re.search(pat, html, re.S)
        if not match:
            continue
        try:
            blob = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue

        # __UNIVERSAL_DATA_FOR_REHYDRATION__ layout
        default_scope = blob.get("__DEFAULT_SCOPE__") or {}
        user_detail = default_scope.get("webapp.user-detail") or {}
        status_code = user_detail.get("statusCode")
        if structured_only and status_code in (10202, 10221):
            raise _TikTokPageBlocked(f"账号不存在或已被封禁 (statusCode={status_code})")
        user_info = user_detail.get("userInfo") or {}
        user_obj = user_info.get("user") or {}
        stats_obj = user_info.get("stats") or {}
        if user_obj.get("secUid"):
            return {
                "sec_uid": str(user_obj.get("secUid", "")),
                "username": str(user_obj.get("uniqueId", "")),
                "display_name": str(user_obj.get("nickname", "")),
                "avatar_url": str(user_obj.get("avatarThumb") or user_obj.get("avatarMedium") or ""),
                "video_count": int(stats_obj.get("videoCount") or 0),
            }

        # SIGI_STATE layout
        user_module = blob.get("UserModule") or {}
        users = user_module.get("users") or {}
        stats = user_module.get("stats") or {}
        for uname, uobj in users.items():
            if isinstance(uobj, dict) and uobj.get("secUid"):
                st = stats.get(uname) or {}
                return {
                    "sec_uid": str(uobj.get("secUid", "")),
                    "username": str(uobj.get("uniqueId") or uname),
                    "display_name": str(uobj.get("nickname", "")),
                    "avatar_url": str(uobj.get("avatarThumb") or ""),
                    "video_count": int(st.get("videoCount") or 0),
                }

    if structured_only:
        return None

    # Regex fallback inside raw HTML
    sec_match = re.search(r'"secUid"\s*:\s*"([^"]+)"', html)
    if sec_match:
        vc_match = re.search(r'"videoCount"\s*:\s*(\d+)', html)
        nick_match = re.search(r'"nickname"\s*:\s*"([^"]*)"', html)
        return {
            "sec_uid": sec_match.group(1),
            "username": "",
            "display_name": nick_match.group(1) if nick_match else "",
            "avatar_url": "",
            "video_count": int(vc_match.group(1)) if vc_match else 0,
        }
    return None


def sanitize_proxy_text(text: str, norm_proxy: str = "") -> str:
    """Mask proxy credentials (including socks5h:// upgrades and raw URL user:pass@) in error/log text."""
    out = str(text or "")
    if norm_proxy:
        masked = mask_proxy_url(norm_proxy)
        if masked and masked != norm_proxy:
            out = out.replace(norm_proxy, masked)
        ytdlp_proxy = proxy_for_ytdlp(norm_proxy)
        if ytdlp_proxy and ytdlp_proxy != norm_proxy:
            ytdlp_masked = mask_proxy_url(ytdlp_proxy)
            if ytdlp_masked and ytdlp_masked != ytdlp_proxy:
                out = out.replace(ytdlp_proxy, ytdlp_masked)
    return _PROXY_CREDENTIAL_RE.sub(r"\1***@", out)


_sanitize_exc_text = sanitize_proxy_text


def _is_https_loopback_proxy(norm_proxy: str) -> bool:
    if not norm_proxy:
        return False
    parsed = urlsplit(norm_proxy)
    if (parsed.scheme or "").lower() != "https":
        return False
    return (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _is_tls_or_handshake_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.ConnectTimeout, ssl.SSLError)):
        return True
    if isinstance(exc.__cause__, ssl.SSLError) or isinstance(exc.__context__, ssl.SSLError):
        return True
    low = str(exc).lower()
    return any(tok in low for tok in ("handshake", "ssl", "tls", "wrong version"))


def _classify_transport_error(exc: BaseException, norm_proxy: str) -> tuple[str, bool]:
    """Return (user_friendly_chinese_error, is_fatal_no_cascade)."""
    if isinstance(exc, TikTokProxyError):
        return str(exc), True

    exc_text = _sanitize_exc_text(str(exc), norm_proxy)
    low = exc_text.lower()

    if isinstance(exc, httpx.ProxyError):
        if "407" in low or "proxy authentication" in low or "auth" in low:
            return "代理认证失败，请检查代理用户名与密码", True
        if "socksio" in low:
            return 'SOCKS5 代理缺少 socksio 依赖，请执行 pip install "httpx[socks]" 或改用 http:// 代理', True
        if _is_tls_or_handshake_error(exc):
            if _is_https_loopback_proxy(norm_proxy):
                return (
                    f"代理 TLS 握手超时（若本地代理为 Clash/v2rayN 等 HTTP 代理，请将 https:// 改为 http://）: {exc_text}",
                    True,
                )
            return f"代理 TLS 握手失败: {exc_text}", True
        masked = mask_proxy_url(norm_proxy)
        return (f"代理请求失败 ({masked}): {exc_text}" if masked else f"代理请求失败: {exc_text}"), True

    if isinstance(exc, httpx.ConnectError):
        if _is_tls_or_handshake_error(exc):
            if not norm_proxy:
                return (
                    f"请求超时 / TLS 握手超时（直连无法稳定访问 TikTok，请在「系统设置」或「临时代理」配置可用代理，或启动比特浏览器后重试）: {exc_text}",
                    True,
                )
            if _is_https_loopback_proxy(norm_proxy):
                return (
                    f"代理 TLS 握手超时（若本地代理为 Clash/v2rayN 等 HTTP 代理，请将 https:// 改为 http://）: {exc_text}",
                    True,
                )
            return f"连接 TikTok TLS 握手超时（请检查代理节点可用性或降低并发数）: {exc_text}", True
        if norm_proxy:
            masked = mask_proxy_url(norm_proxy)
            return f"无法连接代理服务器 ({masked})，请确认代理客户端已运行且端口正确", True
        return f"无法连接 TikTok 服务器: {exc_text}", True

    if isinstance(exc, (httpx.TimeoutException, ssl.SSLError)):
        if _is_tls_or_handshake_error(exc):
            if not norm_proxy:
                return (
                    f"请求超时 / TLS 握手超时（直连无法稳定访问 TikTok，请在「系统设置」或「临时代理」配置可用代理，或启动比特浏览器后重试）: {exc_text}",
                    True,
                )
            if _is_https_loopback_proxy(norm_proxy):
                return (
                    f"代理 TLS 握手超时（若本地代理为 Clash/v2rayN 等 HTTP 代理，请将 https:// 改为 http://）: {exc_text}",
                    True,
                )
            return f"连接 TikTok TLS 握手超时（请检查代理节点可用性或降低并发数）: {exc_text}", True
        if not norm_proxy:
            return (
                f"请求超时（直连无法稳定访问 TikTok，请在「系统设置」或「临时代理」配置可用代理，或启动比特浏览器后重试）: {exc_text}",
                True,
            )
        if _is_https_loopback_proxy(norm_proxy):
            return (
                f"代理连接超时（若本地代理为 Clash/v2rayN 等 HTTP 代理，请将 https:// 改为 http://）: {exc_text}",
                True,
            )
        return f"请求超时（请检查代理节点可用性或降低并发数）: {exc_text}", True

    if _is_tls_or_handshake_error(exc):
        if not norm_proxy:
            return (
                f"请求超时 / TLS 握手超时（直连无法稳定访问 TikTok，请在「系统设置」或「临时代理」配置可用代理，或启动比特浏览器后重试）: {exc_text}",
                True,
            )
        if _is_https_loopback_proxy(norm_proxy):
            return (
                f"代理 TLS 握手超时（若本地代理为 Clash/v2rayN 等 HTTP 代理，请将 https:// 改为 http://）: {exc_text}",
                True,
            )
        return f"连接 TikTok TLS 握手超时（请检查代理节点可用性或降低并发数）: {exc_text}", True

    return f"请求失败: {exc_text}", False


def _success_sec_uid_result(raw_input: str, fallback_username: str, parsed: dict[str, Any]) -> dict[str, Any]:
    return {
        "raw_input": raw_input,
        "username": parsed.get("username") or fallback_username,
        "status": "success",
        "error": "",
        "video_count": int(parsed.get("video_count") or 0),
        "sec_uid": parsed["sec_uid"],
        "display_name": parsed.get("display_name") or "",
        "avatar_url": parsed.get("avatar_url") or "",
    }


def _failed_sec_uid_result(raw_input: str, username: str, error: str) -> dict[str, Any]:
    return {
        "raw_input": raw_input,
        "username": username,
        "status": "failed",
        "error": error,
        "video_count": 0,
        "sec_uid": "",
        "display_name": "",
        "avatar_url": "",
    }


def _fetch_user_detail_signed_api(
    username: str,
    *,
    proxy_url: str = "",
    cookie: str = "",
    user_agent: str = "",
    device_id: str = "",
    timeout: float = 12.0,
    client: httpx.Client | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Call TikTok Web ``/api/user/detail/`` signed with DTK pure-Python X-Dynosaur/X-Gnarly.

    Returns ``(parsed_profile_dict | None, terminal_error_message)``.
    If ``terminal_error_message`` is non-empty (e.g. account does not exist), caller need not retry.
    Deterministic proxy/transport errors are surfaced so callers fail fast instead of cascading.
    """
    ua = (user_agent or "").strip() or DEFAULT_HEADERS["User-Agent"]
    cookie_map = parse_cookie_string(cookie)
    ms_token = cookie_map.get("msToken", "")

    params = {
        **build_base_params(user_agent=ua, device_id=device_id),
        "secUid": "",
        "uniqueId": username,
    }
    signed_query = sign_tiktok_web_query(params, ua, ms_token=ms_token)
    url = f"https://www.tiktok.com/api/user/detail/?{signed_query}"

    headers = {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.tiktok.com/",
        "Origin": "https://www.tiktok.com",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    req_timeout = _build_httpx_timeout(timeout)

    try:
        if client is not None:
            resp = client.get(url, headers=headers, timeout=req_timeout)
        else:
            client_kwargs = _build_httpx_client_kwargs(
                proxy_url=proxy_url,
                timeout=timeout,
                headers=headers,
            )
            with httpx.Client(**client_kwargs) as own_client:
                resp = own_client.get(url)
        if resp.status_code != 200 or not resp.text.strip():
            return None, ""
        if not resp.text.lstrip().startswith("{"):
            return None, ""
        data = resp.json()
    except (TikTokProxyError, httpx.ProxyError, httpx.ConnectError, httpx.TimeoutException, ssl.SSLError):
        raise
    except httpx.TransportError as exc:
        if _is_tls_or_handshake_error(exc):
            raise
        return None, ""
    except Exception:
        return None, ""

    if not isinstance(data, dict):
        return None, ""

    status_code = data.get("statusCode")
    if status_code in (10202, 10221):
        return None, f"账号不存在或已被封禁 (statusCode={status_code})"

    user_info = data.get("userInfo") or {}
    user_obj = user_info.get("user") or {}
    stats_obj = user_info.get("stats") or {}
    sec_uid = str(user_obj.get("secUid") or "").strip()
    if sec_uid:
        return {
            "sec_uid": sec_uid,
            "username": str(user_obj.get("uniqueId") or username),
            "display_name": str(user_obj.get("nickname") or ""),
            "avatar_url": str(user_obj.get("avatarThumb") or user_obj.get("avatarMedium") or ""),
            "video_count": int(stats_obj.get("videoCount") or 0),
        }, ""
    return None, ""


async def _resolve_sec_uids_via_cdp(
    usernames: list[str],
    cdp_ws_endpoint: str,
    *,
    concurrency: int = 5,
    cancel_event: threading.Event | None = None,
    on_item_done: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Load TikTok profile pages inside BitBrowser CDP and extract full structured user metadata."""
    if not usernames or not cdp_ws_endpoint or (cancel_event and cancel_event.is_set()):
        return {}

    from playwright.async_api import async_playwright

    resolved: dict[str, dict[str, Any]] = {}
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_ws_endpoint, timeout=20000)
        try:
            context = browser.contexts[0] if browser.contexts else await browser.new_context()

            async def _resolve_one(uname: str) -> None:
                if cancel_event and cancel_event.is_set():
                    return
                page = await context.new_page()
                captured_user: dict[str, Any] = {}
                captured_signal = asyncio.Event()

                async def _on_resp(
                    resp: Any,
                    *,
                    user: dict[str, Any] = captured_user,
                    signal: asyncio.Event = captured_signal,
                    username: str = uname,
                ) -> None:
                    if "/api/user/detail/" not in (resp.url or ""):
                        return
                    try:
                        data = await resp.json()
                        status_code = data.get("statusCode")
                        if status_code in (10202, 10221):
                            user["error"] = f"账号不存在或已被封禁 (statusCode={status_code})"
                            signal.set()
                            return
                        ui = data.get("userInfo") or {}
                        u = ui.get("user") or {}
                        st = ui.get("stats") or {}
                        if u.get("secUid"):
                            user.update(
                                {
                                    "sec_uid": str(u["secUid"]),
                                    "username": str(u.get("uniqueId") or username),
                                    "display_name": str(u.get("nickname") or ""),
                                    "avatar_url": str(u.get("avatarThumb") or u.get("avatarMedium") or ""),
                                    "video_count": int(st.get("videoCount") or 0),
                                }
                            )
                            signal.set()
                    except Exception:
                        pass

                page.on("response", _on_resp)
                try:
                    await page.goto(
                        f"https://www.tiktok.com/@{uname}",
                        wait_until="domcontentloaded",
                        timeout=15000,
                    )
                    if cancel_event and cancel_event.is_set():
                        return
                    html = await _wait_for_tiktok_page_ready(
                        page,
                        captured_signal,
                        timeout_seconds=12.0,
                        cancel_event=cancel_event,
                    )
                    parsed = captured_user or _parse_user_from_html(html, structured_only=True)
                    if parsed and (parsed.get("sec_uid") or parsed.get("error")):
                        resolved[uname] = parsed
                        if on_item_done:
                            on_item_done(uname, parsed)
                except _TikTokPageBlocked as exc:
                    err_dict = {"error": str(exc)}
                    resolved[uname] = err_dict
                    if on_item_done:
                        on_item_done(uname, err_dict)
                except Exception:
                    # Soft miss (timeout / closed target / cancel / no secUid):
                    # Do NOT emit terminal "failed" here so HTTP fallback can still resolve it.
                    pass
                finally:
                    try:
                        page.remove_listener("response", _on_resp)
                    except Exception:
                        pass
                    try:
                        await page.close()
                    except Exception:
                        pass

            if len(usernames) > 1 and int(concurrency) > 1:
                sem = asyncio.Semaphore(max(1, min(int(concurrency), 4, len(usernames))))

                async def _bounded_resolve(uname: str) -> None:
                    if cancel_event and cancel_event.is_set():
                        return
                    async with sem:
                        if cancel_event and cancel_event.is_set():
                            return
                        await _resolve_one(uname)

                await asyncio.gather(*(_bounded_resolve(u) for u in usernames))
            else:
                for uname in usernames:
                    if cancel_event and cancel_event.is_set():
                        break
                    await _resolve_one(uname)
        finally:
            try:
                await browser.close()
            except Exception:
                pass
    return resolved


def fetch_sec_uid_single(
    raw_input: str,
    *,
    proxy_url: str = "",
    cookie: str = "",
    user_agent: str = "",
    device_id: str = "",
    timeout: float = 12.0,
    client: httpx.Client | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Fetch secUid & profile metadata for a single TikTok username/URL within a monotonic deadline."""
    username = normalize_tiktok_username(raw_input)
    if cancel_event and cancel_event.is_set():
        return _failed_sec_uid_result(raw_input, username, "已取消")
    if not username:
        return _failed_sec_uid_result(raw_input, "", "输入内容无效，无法解析用户名")

    try:
        norm_proxy = normalize_proxy_url(proxy_url)
        if norm_proxy:
            validate_proxy_runtime(norm_proxy)
    except TikTokProxyError as exc:
        return _failed_sec_uid_result(raw_input, username, str(exc))

    deadline = time.monotonic() + max(1.0, float(timeout))

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _sleep_bounded(seconds: float) -> bool:
        if cancel_event and cancel_event.is_set():
            return False
        delay = min(seconds, max(0.0, _remaining() - 0.25))
        if delay <= 0:
            return False
        if cancel_event is not None:
            return not cancel_event.wait(delay)
        time.sleep(delay)
        return True

    last_error = ""

    # Tier 1: DTK pure-Python signed /api/user/detail/ (fast, bypasses /login HTML redirect)
    if cookie and cookie.strip():
        for attempt in range(2):
            if cancel_event and cancel_event.is_set():
                return _failed_sec_uid_result(raw_input, username, "已取消")
            rem = _remaining()
            if rem <= 0.2:
                break
            try:
                parsed, terminal_err = _fetch_user_detail_signed_api(
                    username,
                    proxy_url=norm_proxy,
                    cookie=cookie,
                    user_agent=user_agent,
                    device_id=device_id,
                    timeout=rem,
                    client=client,
                )
            except (TikTokProxyError, httpx.ProxyError, httpx.ConnectError, httpx.TimeoutException, ssl.SSLError, httpx.TransportError) as exc:
                msg, is_fatal = _classify_transport_error(exc, norm_proxy)
                if is_fatal:
                    return _failed_sec_uid_result(raw_input, username, msg)
                last_error = msg
                if attempt == 0 and _remaining() > 1.5 and _sleep_bounded(random.uniform(0.2, 0.3)):
                    continue
                break
            if terminal_err:
                return _failed_sec_uid_result(raw_input, username, terminal_err)
            if parsed and parsed.get("sec_uid"):
                return _success_sec_uid_result(raw_input, username, parsed)
            if attempt == 0 and not _sleep_bounded(random.uniform(0.2, 0.3)):
                break

    if cancel_event and cancel_event.is_set():
        return _failed_sec_uid_result(raw_input, username, "已取消")

    # Tier 2: Direct HTML profile parse (plus isolated response-cookie signed probe)
    headers = dict(DEFAULT_HEADERS)
    if user_agent and user_agent.strip():
        headers["User-Agent"] = user_agent.strip()
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()

    @contextmanager
    def _borrow_client():
        if client is not None:
            yield client
            return
        client_kwargs = _build_httpx_client_kwargs(
            proxy_url=norm_proxy,
            timeout=max(0.5, _remaining()),
            headers=headers,
        )
        with httpx.Client(**client_kwargs) as own_client:
            if hasattr(own_client, "_cookies"):
                own_client._cookies = _StatelessNoOpCookies()
            yield own_client

    try:
        with _borrow_client() as active_client:
            for attempt in range(2):
                if cancel_event and cancel_event.is_set():
                    return _failed_sec_uid_result(raw_input, username, "已取消")
                rem = _remaining()
                if rem <= 0.2:
                    if not last_error:
                        last_error = "请求超时"
                    break
                try:
                    resp = active_client.get(
                        f"https://www.tiktok.com/@{username}",
                        headers=headers,
                        timeout=_build_httpx_timeout(rem),
                    )
                    if resp.status_code == 404:
                        return _failed_sec_uid_result(raw_input, username, "账号不存在 (HTTP 404)")
                    resp.raise_for_status()
                    parsed = _parse_user_from_html(resp.text)
                    if parsed and parsed.get("sec_uid"):
                        return _success_sec_uid_result(raw_input, username, parsed)

                    # Isolated response-cookie probe (reads only this Response's Set-Cookie)
                    resp_cookies = {k: v for k, v in resp.cookies.items() if v}
                    if (
                        ("msToken" in resp_cookies or "ttwid" in resp_cookies)
                        and _remaining() > 1.0
                        and not (cancel_event and cancel_event.is_set())
                    ):
                        probe_cookie = "; ".join(f"{k}={v}" for k, v in resp_cookies.items())
                        if cookie and cookie.strip():
                            probe_cookie = f"{cookie.strip()}; {probe_cookie}"
                        try:
                            probe_parsed, probe_err = _fetch_user_detail_signed_api(
                                username,
                                proxy_url=norm_proxy,
                                cookie=probe_cookie,
                                user_agent=user_agent,
                                device_id=device_id,
                                timeout=_remaining(),
                                client=active_client,
                            )
                            if probe_err:
                                return _failed_sec_uid_result(raw_input, username, probe_err)
                            if probe_parsed and probe_parsed.get("sec_uid"):
                                return _success_sec_uid_result(raw_input, username, probe_parsed)
                        except (TikTokProxyError, httpx.ProxyError, httpx.ConnectError, httpx.TimeoutException, ssl.SSLError) as exc:
                            msg, _ = _classify_transport_error(exc, norm_proxy)
                            return _failed_sec_uid_result(raw_input, username, msg)
                        except Exception:
                            pass

                    final_url = str(resp.url or "").lower()
                    if "/login" in final_url or "enter_method=mandatory" in final_url:
                        last_error = "当前直连 IP 触发 TikTok 强制登录跳转（请保持比特浏览器运行以自动借用访客会话，或在设置中配置代理/Cookie）"
                    else:
                        last_error = "页面未返回 secUid（可能触发 TikTok 风控，建议保持比特浏览器运行或配置代理/Cookie）"
                    break
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        return _failed_sec_uid_result(raw_input, username, "账号不存在 (HTTP 404)")
                    last_error = f"TikTok 返回 HTTP {exc.response.status_code}"
                    if exc.response.status_code >= 500 and attempt == 0 and _remaining() > 1.5:
                        if _sleep_bounded(random.uniform(0.2, 0.4)):
                            continue
                    break
                except (TikTokProxyError, httpx.ProxyError, httpx.ConnectError, httpx.TimeoutException, ssl.SSLError) as exc:
                    msg, _ = _classify_transport_error(exc, norm_proxy)
                    return _failed_sec_uid_result(raw_input, username, msg)
                except httpx.TransportError as exc:
                    msg, is_fatal = _classify_transport_error(exc, norm_proxy)
                    if is_fatal:
                        return _failed_sec_uid_result(raw_input, username, msg)
                    last_error = msg
                    if attempt == 0 and _remaining() > 1.5 and _sleep_bounded(random.uniform(0.2, 0.4)):
                        continue
                    break
                except Exception as exc:
                    last_error = f"请求失败: {_sanitize_exc_text(str(exc), norm_proxy)}"
                    break
    except (TikTokProxyError, httpx.ProxyError, httpx.ConnectError, httpx.TimeoutException, ssl.SSLError) as exc:
        msg, _ = _classify_transport_error(exc, norm_proxy)
        return _failed_sec_uid_result(raw_input, username, msg)

    if cancel_event and cancel_event.is_set():
        return _failed_sec_uid_result(raw_input, username, "已取消")

    # Tier 3: Bounded fallback via yt-dlp profile metadata probe (never runs after fatal proxy/TLS/404/timeout)
    rem = _remaining()
    if rem > 1.5:
        try:
            ydl_opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "playlistend": 3,
                "socket_timeout": min(rem, 8.0),
                "retries": 0,
                "extractor_retries": 0,
            }
            if norm_proxy:
                ydl_opts["proxy"] = proxy_for_ytdlp(norm_proxy)
            if cookie and cookie.strip():
                ydl_opts["http_headers"] = {"Cookie": cookie.strip()}
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"https://www.tiktok.com/@{username}", download=False)
                if isinstance(info, dict):
                    sec = info.get("uploader_id") or info.get("channel_id") or ""
                    entries = info.get("entries") or ()
                    if isinstance(entries, (list, tuple)):
                        entry_count = len(entries)
                    else:
                        entry_count = sum(1 for _ in itertools.islice(entries, 1000))
                    if sec:
                        return {
                            "raw_input": raw_input,
                            "username": info.get("uploader") or username,
                            "status": "success",
                            "error": "",
                            "video_count": entry_count,
                            "sec_uid": str(sec),
                            "display_name": str(info.get("title") or info.get("uploader") or ""),
                            "avatar_url": "",
                        }
        except Exception as exc:
            if not last_error:
                last_error = f"请求失败: {_sanitize_exc_text(str(exc), norm_proxy)}"

    return _failed_sec_uid_result(raw_input, username, last_error or "无法获取 secUid")


async def batch_fetch_sec_uids(
    inputs: list[str],
    *,
    proxy_url: str = "",
    cookie: str = "",
    user_agent: str = "",
    device_id: str = "",
    cdp_ws_endpoint: str = "",
    concurrency: int = 5,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Resolve multiple TikTok usernames/URLs into secUids (BitBrowser CDP primary when live, HTTP/DTK fallback)."""
    cleaned = [line.strip() for line in inputs if line and line.strip()]
    if not cleaned:
        return []

    results: list[dict[str, Any] | None] = [None] * len(cleaned)
    normalized = [normalize_tiktok_username(item) for item in cleaned]

    for idx, uname in enumerate(normalized):
        if not uname:
            item_res = _failed_sec_uid_result(cleaned[idx], "", "输入内容无效，无法解析用户名")
            results[idx] = item_res
            if on_progress:
                on_progress(idx, item_res)

    try:
        norm_proxy = normalize_proxy_url(proxy_url)
        if norm_proxy:
            validate_proxy_runtime(norm_proxy)
    except TikTokProxyError as exc:
        err_msg = str(exc)
        for idx in range(len(cleaned)):
            if results[idx] is None:
                item_res = _failed_sec_uid_result(cleaned[idx], normalized[idx], err_msg)
                results[idx] = item_res
                if on_progress:
                    on_progress(idx, item_res)
        return [r for r in results if r is not None]

    if cancel_event and cancel_event.is_set():
        for idx in range(len(cleaned)):
            if results[idx] is None:
                item_res = _failed_sec_uid_result(cleaned[idx], normalized[idx], "已取消")
                results[idx] = item_res
                if on_progress:
                    on_progress(idx, item_res)
        return [r for r in results if r is not None]

    def _apply_cdp_result(uname: str, parsed: dict[str, Any]) -> None:
        for i in range(len(cleaned)):
            if results[i] is None and normalized[i] == uname:
                if parsed.get("sec_uid"):
                    results[i] = _success_sec_uid_result(cleaned[i], uname, parsed)
                elif parsed.get("error"):
                    results[i] = _failed_sec_uid_result(cleaned[i], uname, str(parsed["error"]))
                else:
                    continue
                if on_progress:
                    on_progress(i, results[i])

    # Primary when BitBrowser CDP is available so TikTok uses the browser session.
    if cdp_ws_endpoint:
        pending_usernames = list(
            dict.fromkeys(normalized[i] for i in range(len(cleaned)) if results[i] is None)
        )
        if pending_usernames:
            try:
                sig = inspect.signature(_resolve_sec_uids_via_cdp)
                if "on_item_done" in sig.parameters:
                    cdp_map = await _resolve_sec_uids_via_cdp(
                        pending_usernames,
                        cdp_ws_endpoint,
                        concurrency=concurrency,
                        cancel_event=cancel_event,
                        on_item_done=_apply_cdp_result,
                    )
                else:
                    cdp_map = await _resolve_sec_uids_via_cdp(pending_usernames, cdp_ws_endpoint)
            except Exception:
                cdp_map = {}
            for uname, parsed in (cdp_map or {}).items():
                if parsed:
                    _apply_cdp_result(uname, parsed)

    if cancel_event and cancel_event.is_set():
        for idx in range(len(cleaned)):
            if results[idx] is None:
                item_res = _failed_sec_uid_result(cleaned[idx], normalized[idx], "已取消")
                results[idx] = item_res
                if on_progress:
                    on_progress(idx, item_res)
        return [r for r in results if r is not None]

    # Fallback pool (DTK signed API + HTML + yt-dlp) for any remaining unresolved items
    remaining_indices = [i for i in range(len(cleaned)) if results[i] is None]
    if remaining_indices:
        workers = max(1, min(20, int(concurrency)))

        def _run_pool() -> dict[int, dict[str, Any]]:
            out: dict[int, dict[str, Any]] = {}
            thread_local = threading.local()
            created_clients: list[httpx.Client] = []
            clients_lock = threading.Lock()
            client_kwargs = _build_httpx_client_kwargs(
                proxy_url=norm_proxy,
                timeout=12.0,
                limits=httpx.Limits(
                    max_connections=max(4, workers),
                    max_keepalive_connections=max(4, workers),
                ),
            )

            def _get_worker_client() -> httpx.Client:
                worker_client = getattr(thread_local, "client", None)
                if worker_client is None:
                    worker_client = httpx.Client(**client_kwargs)
                    if hasattr(worker_client, "_cookies"):
                        worker_client._cookies = _StatelessNoOpCookies()
                    thread_local.client = worker_client
                    with clients_lock:
                        created_clients.append(worker_client)
                return worker_client

            def _run_one(pos: int, item_idx: int) -> dict[str, Any]:
                stagger = min(0.25, pos * 0.05) if pos < workers else 0.0
                if stagger > 0:
                    if cancel_event is not None:
                        if cancel_event.wait(stagger):
                            return _failed_sec_uid_result(cleaned[item_idx], normalized[item_idx], "已取消")
                    else:
                        time.sleep(stagger)
                worker_client = _get_worker_client()
                return fetch_sec_uid_single(
                    cleaned[item_idx],
                    proxy_url=norm_proxy,
                    cookie=cookie,
                    user_agent=user_agent,
                    device_id=device_id,
                    client=worker_client,
                    cancel_event=cancel_event,
                )

            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    future_map = {
                        pool.submit(_run_one, pos, idx): idx
                        for pos, idx in enumerate(remaining_indices)
                    }
                    for fut in as_completed(future_map):
                        idx = future_map[fut]
                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = _failed_sec_uid_result(
                                cleaned[idx],
                                normalized[idx],
                                sanitize_proxy_text(str(exc), norm_proxy),
                            )
                        out[idx] = res
                        if on_progress:
                            on_progress(idx, res)
            finally:
                with clients_lock:
                    clients_to_close = list(created_clients)
                    created_clients.clear()
                for c in clients_to_close:
                    try:
                        c.close()
                    except Exception:
                        pass
            return out

        pool_out = await asyncio.to_thread(_run_pool)
        for idx, val in pool_out.items():
            results[idx] = val

    return [r for r in results if r is not None]


# ============================================================
# 3. Creator Video List Fetching
# ============================================================

def _extract_via_ytdlp(
    username: str,
    sec_uid: str,
    count: int,
    proxy_url: str = "",
    cookie: str = "",
) -> list[dict[str, Any]]:
    target_url = f"https://www.tiktok.com/@{username}" if username else f"https://www.tiktok.com/user/{sec_uid}"
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": count,
        "socket_timeout": 25,
    }
    if proxy_url:
        ydl_opts["proxy"] = proxy_url.strip()
    if cookie:
        ydl_opts["http_headers"] = {"Cookie": cookie.strip(), **DEFAULT_HEADERS}
    else:
        ydl_opts["http_headers"] = dict(DEFAULT_HEADERS)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target_url, download=False)
        if not isinstance(info, dict):
            return []
        entries = info.get("entries") or []
        videos: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            vid = str(entry.get("id") or "").strip()
            if not vid:
                continue
            thumb = entry.get("thumbnail") or ""
            if not thumb and isinstance(entry.get("thumbnails"), list) and entry["thumbnails"]:
                thumb = entry["thumbnails"][-1].get("url") or ""
            author = str(entry.get("uploader") or entry.get("channel") or username or "")
            url = str(entry.get("url") or entry.get("webpage_url") or "")
            if not url.startswith("http"):
                url = f"https://www.tiktok.com/@{author or 'user'}/video/{vid}"
            videos.append(
                {
                    "video_id": vid,
                    "sec_uid": sec_uid,
                    "author_username": author,
                    "title": str(entry.get("title") or entry.get("description") or f"TikTok Video {vid}").strip(),
                    "description": str(entry.get("description") or entry.get("title") or "").strip(),
                    "duration": float(entry.get("duration") or 0),
                    "width": int(entry.get("width") or 0),
                    "height": int(entry.get("height") or 0),
                    "create_time": int(entry.get("timestamp") or 0),
                    "play_count": int(entry.get("view_count") or 0),
                    "digg_count": int(entry.get("like_count") or 0),
                    "cover_url": str(thumb),
                    "video_url": url,
                }
            )
        return videos


def _extract_via_web_api(
    username: str,
    sec_uid: str,
    count: int,
    proxy_url: str = "",
    cookie: str = "",
    *,
    user_agent: str = "",
    device_id: str = "",
) -> list[dict[str, Any]]:
    """Fetch creator post list via DTK pure-Python signed ``/api/post/item_list/``."""
    if not sec_uid:
        return []
    ua = (user_agent or "").strip() or DEFAULT_HEADERS["User-Agent"]
    cookie_map = parse_cookie_string(cookie)
    ms_token = cookie_map.get("msToken", "")
    dev_id = (device_id or "").strip() or generate_device_id()

    headers = {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.tiktok.com/",
        "Origin": "https://www.tiktok.com",
    }
    if cookie and cookie.strip():
        headers["Cookie"] = cookie.strip()
    client_kwargs: dict[str, Any] = {"timeout": 20.0, "headers": headers, "follow_redirects": True}
    if proxy_url and proxy_url.strip():
        client_kwargs["proxy"] = proxy_url.strip()

    videos: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor = "0"
    base_p = build_base_params(user_agent=ua, device_id=dev_id)

    with httpx.Client(**client_kwargs) as client:
        seq = 1
        while len(videos) < count:
            batch = min(35, count - len(videos))
            params = {
                **base_p,
                "secUid": sec_uid,
                "cursor": cursor,
                "count": str(batch),
                "coverFormat": "2",
                "needPinnedItemIds": "true",
                "locate_item_id": "",
                "post_item_list_request_type": "0",
            }
            signed_query = sign_tiktok_web_query(params, ua, ms_token=ms_token, sequence=seq)
            seq += 1
            resp = client.get(f"https://www.tiktok.com/api/post/item_list/?{signed_query}")
            if resp.status_code != 200 or not resp.text.strip() or not resp.text.lstrip().startswith("{"):
                break
            data = resp.json()
            items = data.get("itemList") or []
            if not items:
                break
            for item in items:
                vid = str(item.get("id") or "").strip()
                if not vid or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                author_info = item.get("author") or {}
                author_uname = str(author_info.get("uniqueId") or username or "")
                video_info = item.get("video") or {}
                stats = item.get("stats") or {}
                videos.append(
                    {
                        "video_id": vid,
                        "sec_uid": sec_uid,
                        "author_username": author_uname,
                        "title": str(item.get("desc") or f"TikTok Video {vid}").strip(),
                        "description": str(item.get("desc") or "").strip(),
                        "duration": float(video_info.get("duration") or 0),
                        "width": int(video_info.get("width") or 0),
                        "height": int(video_info.get("height") or 0),
                        "create_time": int(item.get("createTime") or 0),
                        "play_count": int(stats.get("playCount") or 0),
                        "digg_count": int(stats.get("diggCount") or 0),
                        "cover_url": str(video_info.get("originCover") or video_info.get("cover") or ""),
                        "video_url": f"https://www.tiktok.com/@{author_uname or 'user'}/video/{vid}",
                    }
                )
            if not data.get("hasMore"):
                break
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
            time.sleep(random.uniform(0.4, 0.9))
    return videos[:count]


def filter_shorts_videos(
    videos: list[dict[str, Any]],
    *,
    max_duration: float = 180.0,
    vertical_only: bool = False,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for v in videos:
        dur = float(v.get("duration") or 0)
        if max_duration > 0 and dur > 0 and dur > max_duration:
            continue
        if vertical_only:
            w = int(v.get("width") or 0)
            h = int(v.get("height") or 0)
            if w > 0 and h > 0 and w > h:
                continue
        filtered.append(v)
    return filtered


def _extract_via_playwright_cdp(
    username: str,
    sec_uid: str,
    count: int,
    cdp_ws_endpoint: str,
) -> list[dict[str, Any]]:
    """Render a TikTok profile page inside an existing BitBrowser CDP session."""
    if not cdp_ws_endpoint:
        return []

    async def _run() -> list[dict[str, Any]]:
        from playwright.async_api import async_playwright

        target_url = f"https://www.tiktok.com/@{username}" if username else f"https://www.tiktok.com/user/{sec_uid}"
        captured_items: list[dict[str, Any]] = []
        captured_signal = asyncio.Event()
        seen_ids: set[str] = set()
        has_more = True

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_ws_endpoint, timeout=20000)
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await context.new_page()
                try:
                    async def _on_response(resp: Any) -> None:
                        nonlocal has_more
                        if "/api/post/item_list/" not in (resp.url or ""):
                            return
                        try:
                            data = await resp.json()
                            for item in data.get("itemList") or []:
                                vid = str(item.get("id") or "").strip()
                                if not vid or vid in seen_ids:
                                    continue
                                seen_ids.add(vid)
                                _cache_item_stream_urls(item)
                                author_info = item.get("author") or {}
                                author_uname = str(author_info.get("uniqueId") or username or "")
                                video_info = item.get("video") or {}
                                stats = item.get("stats") or {}
                                captured_items.append(
                                    {
                                        "video_id": vid,
                                        "sec_uid": sec_uid,
                                        "author_username": author_uname,
                                        "title": str(item.get("desc") or f"TikTok Video {vid}").strip(),
                                        "description": str(item.get("desc") or "").strip(),
                                        "duration": float(video_info.get("duration") or 0),
                                        "width": int(video_info.get("width") or 0),
                                        "height": int(video_info.get("height") or 0),
                                        "create_time": int(item.get("createTime") or 0),
                                        "play_count": int(stats.get("playCount") or 0),
                                        "digg_count": int(stats.get("diggCount") or 0),
                                        "cover_url": str(video_info.get("originCover") or video_info.get("cover") or ""),
                                        "video_url": f"https://www.tiktok.com/@{author_uname or 'user'}/video/{vid}",
                                    }
                                )
                            if not data.get("hasMore", True):
                                has_more = False
                            if "itemList" in data or "hasMore" in data:
                                captured_signal.set()
                        except Exception:
                            pass

                    page.on("response", _on_response)
                    await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    await _wait_for_tiktok_page_ready(page, captured_signal)
                    for _ in range(min(32, count // 15 + 3)):
                        if len(captured_items) >= count or not has_more:
                            break
                        await page.mouse.wheel(0, 2400)
                        await asyncio.sleep(1.5)
                    return captured_items[:count]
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

    return asyncio.run(_run())


def fetch_creator_video_candidates(
    *,
    username: str = "",
    sec_uid: str = "",
    count: int = 50,
    proxy_url: str = "",
    cookie: str = "",
    user_agent: str = "",
    device_id: str = "",
    cdp_ws_endpoint: str = "",
) -> list[dict[str, Any]]:
    """Fetch creator videos before applying the Shorts eligibility filters."""
    errors: list[str] = []
    videos: list[dict[str, Any]] = []
    tried_web_api = False

    # Primary when BitBrowser CDP is live, with fresh stream URLs captured from the page.
    if cdp_ws_endpoint:
        try:
            videos = _extract_via_playwright_cdp(username, sec_uid, count, cdp_ws_endpoint)
        except _TikTokPageBlocked:
            raise
        except Exception as exc:
            errors.append(f"playwright_cdp: {exc}")

    # Fallback 1: DTK signed /api/post/item_list/ when cookie available
    if not videos and sec_uid and cookie and cookie.strip():
        tried_web_api = True
        try:
            videos = _extract_via_web_api(
                username,
                sec_uid,
                count,
                proxy_url=proxy_url,
                cookie=cookie,
                user_agent=user_agent,
                device_id=device_id,
            )
        except Exception as exc:
            errors.append(f"web_api: {exc}")

    # Fallback 2: yt-dlp
    if not videos:
        for attempt in range(2):
            try:
                videos = _extract_via_ytdlp(username, sec_uid, count, proxy_url=proxy_url, cookie=cookie)
                if videos:
                    break
            except Exception as exc:
                errors.append(f"yt-dlp: {exc}")
            if attempt == 0:
                time.sleep(random.uniform(0.5, 1.2))

    # Fallback 3: TikTok Signed Web API (if not already tried above)
    if not videos and sec_uid and not tried_web_api:
        try:
            videos = _extract_via_web_api(
                username,
                sec_uid,
                count,
                proxy_url=proxy_url,
                cookie=cookie,
                user_agent=user_agent,
                device_id=device_id,
            )
        except Exception as exc:
            errors.append(f"web_api: {exc}")

    if not videos and errors:
        raise TikTokServiceError("获取博主作品列表失败: " + " ; ".join(errors))

    return videos


def fetch_creator_videos(
    *,
    username: str = "",
    sec_uid: str = "",
    count: int = 50,
    proxy_url: str = "",
    cookie: str = "",
    user_agent: str = "",
    device_id: str = "",
    max_duration: float = 180.0,
    vertical_only: bool = False,
    cdp_ws_endpoint: str = "",
) -> list[dict[str, Any]]:
    """Fetch creator videos that match the configured Shorts filters."""
    videos = fetch_creator_video_candidates(
        username=username,
        sec_uid=sec_uid,
        count=count,
        proxy_url=proxy_url,
        cookie=cookie,
        user_agent=user_agent,
        device_id=device_id,
        cdp_ws_endpoint=cdp_ws_endpoint,
    )
    return filter_shorts_videos(videos, max_duration=max_duration, vertical_only=vertical_only)


# ============================================================
# 4. Watermark-Free Single Video Download + FFprobe Integrity Check
# ============================================================

def _write_netscape_cookies_file(
    cdp_cookies: list[dict[str, Any]] | None = None,
    cookie_header: str = "",
) -> Path | None:
    """Write cookies in Netscape format for yt-dlp's cookiefile option."""
    lines = ["# Netscape HTTP Cookie File"]
    added = 0
    for c in cdp_cookies or []:
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        domain = str(c.get("domain") or ".tiktok.com").strip()
        if not name or not domain:
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure", True) else "FALSE"
        expires = int(float(c.get("expires") or 0))
        if expires < 0:
            expires = 0
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
        added += 1

    if added == 0 and cookie_header and cookie_header.strip():
        for name, value in parse_cookie_string(cookie_header).items():
            lines.append(f".tiktok.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
            added += 1

    if added == 0:
        return None
    fh = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", prefix="t2y_tt_ck_", delete=False, encoding="utf-8")
    try:
        fh.write("\n".join(lines) + "\n")
    finally:
        fh.close()
    return Path(fh.name)


def _extract_video_detail_item_from_html(html: str) -> dict[str, Any] | None:
    """Extract webapp.video-detail.itemInfo.itemStruct from TikTok HTML rehydration JSON."""
    if not html:
        return None
    m = re.search(
        r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
        html,
        re.DOTALL,
    )
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except Exception:
        return None
    scope = data.get("__DEFAULT_SCOPE__") or {}
    vd = scope.get("webapp.video-detail") or {}
    item_struct = (vd.get("itemInfo") or {}).get("itemStruct")
    return item_struct if isinstance(item_struct, dict) else None


def _download_via_playwright_cdp(
    video_url: str,
    tiktok_video_id: str,
    tmp_path: Path,
    cdp_ws_endpoint: str,
    *,
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    cookie_jar_out: list[dict[str, Any]] | None = None,
) -> str:
    """Download watermark-free MP4 using BitBrowser CDP (cached stream, single video page, or profile intercept)."""
    if not cdp_ws_endpoint:
        return ""

    author = normalize_tiktok_username(video_url)

    async def _run() -> str:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_ws_endpoint, timeout=20000)
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context()

                async def _try_urls(urls: list[str]) -> bool:
                    for u in urls:
                        if cancel_event and cancel_event.is_set():
                            raise MediaError("下载任务已取消")
                        try:
                            resp = await context.request.get(
                                u,
                                headers={"Referer": "https://www.tiktok.com/"},
                                timeout=90000,
                            )
                            if resp.status not in (200, 206):
                                continue
                            ct = (resp.headers.get("content-type") or "").lower()
                            if "html" in ct or "text" in ct:
                                continue
                            body = await resp.body()
                            if len(body) < 16 * 1024:
                                continue
                            if len(body) > MAX_BYTES:
                                raise MediaError("下载体积超过 256 MiB 上限。")
                            if not _is_full_http_body(resp.status, resp.headers, len(body)):
                                continue
                            tmp_path.write_bytes(body)
                            return True
                        except MediaError:
                            raise
                        except Exception:
                            continue
                    return False

                # 1) Try recently cached watermark-free stream URLs first (instant!)
                cached_urls = _get_cached_stream_urls(tiktok_video_id)
                if cached_urls:
                    if progress_cb:
                        progress_cb(25.0, "正在通过浏览器通道高速下载无水印视频...")
                    if await _try_urls(cached_urls):
                        return "cdp_cached_play"

                # 2) Visit direct video page first, then fall back to creator profile page if needed
                if progress_cb:
                    progress_cb(15.0, "正在通过比特浏览器获取最新无水印流地址...")
                page = await context.new_page()
                found_urls: list[str] = []
                captured_signal = asyncio.Event()
                try:
                    async def _on_resp(resp: Any) -> None:
                        u = resp.url or ""
                        if "/api/post/item_list/" not in u and "/api/item/detail/" not in u:
                            return
                        try:
                            data = await resp.json()
                            items = list(data.get("itemList") or [])
                            item_struct = (data.get("itemInfo") or {}).get("itemStruct")
                            if isinstance(item_struct, dict):
                                items.append(item_struct)
                            for item in items:
                                if not isinstance(item, dict):
                                    continue
                                _cache_item_stream_urls(item)
                                if str(item.get("id") or "") == str(tiktok_video_id):
                                    found_urls[:] = _get_cached_stream_urls(tiktok_video_id)
                            if "itemList" in data or isinstance(item_struct, dict):
                                captured_signal.set()
                        except Exception:
                            pass

                    page.on("response", _on_resp)

                    # 2a) Direct single-video URL (works even for older backlog videos far down the profile!)
                    if video_url and "/video/" in video_url:
                        try:
                            await page.goto(video_url, wait_until="domcontentloaded", timeout=30000)
                            html = await _wait_for_tiktok_page_ready(
                                page, captured_signal, timeout_seconds=15.0, cancel_event=cancel_event
                            )
                            item_struct = _extract_video_detail_item_from_html(html)
                            if item_struct:
                                _cache_item_stream_urls(item_struct)
                                found_urls[:] = _get_cached_stream_urls(tiktok_video_id)
                            if not found_urls:
                                await asyncio.sleep(1.5)
                                found_urls[:] = _get_cached_stream_urls(tiktok_video_id)
                        except _TikTokPageBlocked:
                            raise
                        except MediaError:
                            raise
                        except Exception:
                            pass

                    # 2b) Fallback: creator profile page /api/post/item_list/ with deeper scroll
                    if not found_urls and author:
                        captured_signal.clear()
                        probe_url = f"https://www.tiktok.com/@{author}"
                        await page.goto(probe_url, wait_until="domcontentloaded", timeout=30000)
                        await _wait_for_tiktok_page_ready(page, captured_signal, cancel_event=cancel_event)
                        for step in range(20):
                            if found_urls:
                                break
                            if cancel_event and cancel_event.is_set():
                                raise MediaError("下载任务已取消")
                            if step in (3, 6, 9, 12, 15, 18):
                                try:
                                    await page.mouse.wheel(0, 2800)
                                except Exception:
                                    pass
                            await asyncio.sleep(0.75)
                finally:
                    try:
                        await page.close()
                    except Exception:
                        pass

                if found_urls:
                    if progress_cb:
                        progress_cb(40.0, "正在下载无水印 MP4 视频...")
                    if await _try_urls(found_urls):
                        return "cdp_play_addr"

                if cookie_jar_out is not None:
                    try:
                        ck = await context.cookies(["https://www.tiktok.com"])
                        cookie_jar_out.extend(ck)
                    except Exception:
                        pass
                return ""
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass

    return asyncio.run(_run())


def has_verified_local_download(
    downloads_dir: Path,
    tiktok_video_id: str,
    *,
    custom_ffmpeg_path: str = "",
) -> bool:
    """Return True if a ffprobe-verified local MP4 cache already exists for tiktok_video_id."""
    target_path = expected_download_path(downloads_dir, tiktok_video_id)
    with hold_media_lease(target_path):
        if not target_path.is_file():
            return False
        try:
            if target_path.stat().st_size < 16 * 1024:
                return False
            verify_video_integrity(target_path, custom_ffmpeg_path=custom_ffmpeg_path)
            return True
        except Exception:
            return False


def download_watermark_free_video(
    video_url: str,
    tiktok_video_id: str,
    downloads_dir: Path,
    *,
    proxy_url: str = "",
    cookie: str = "",
    cdp_ws_endpoint: str = "",
    custom_ffmpeg_path: str = "",
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Resolve watermark-free MP4 stream (local cache / BitBrowser CDP primary, yt-dlp fallback) & verify with ffprobe."""
    downloads_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", tiktok_video_id or "video")
    target_path = expected_download_path(downloads_dir, tiktok_video_id)
    video_lock = _get_video_download_lock(safe_id)

    with video_lock, hold_media_lease(target_path):
        tmp_path = downloads_dir / f"tt_{safe_id}.{os.getpid()}_{uuid.uuid4().hex[:8]}.downloading.mp4"

        # 0) Reuse already-downloaded, ffprobe-verified local MP4 so retries never hammer TikTok or re-download >50MB files
        if target_path.is_file():
            try:
                if target_path.stat().st_size >= 16 * 1024:
                    meta = verify_video_integrity(target_path, custom_ffmpeg_path=custom_ffmpeg_path)
                    if progress_cb:
                        progress_cb(100.0, "复用本地已下载无水印视频")
                    return {
                        "file_path": str(target_path),
                        "format_id": "local_cache",
                        "meta": meta,
                    }
            except Exception:
                pass

        if progress_cb:
            progress_cb(5.0, "正在解析无水印视频流...")

        chosen_format_id = ""
        cdp_cookies: list[dict[str, Any]] = []
        temp_cookie_file: Path | None = None
        try:
            # Primary when BitBrowser CDP is live: bypasses TikTok login wall & CDN 403
            if cdp_ws_endpoint:
                try:
                    chosen_format_id = _download_via_playwright_cdp(
                        video_url,
                        tiktok_video_id,
                        tmp_path,
                        cdp_ws_endpoint,
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                        cookie_jar_out=cdp_cookies,
                    )
                except _TikTokPageBlocked as exc:
                    raise MediaError(str(exc)) from exc
                except MediaError:
                    raise
                except Exception:
                    chosen_format_id = ""

            # Fallback: yt-dlp playback_format() (with live BitBrowser or configured cookies!)
            if not chosen_format_id:
                ydl_opts: dict[str, Any] = {
                    "quiet": True,
                    "no_warnings": True,
                    "socket_timeout": 30,
                    "http_headers": dict(DEFAULT_HEADERS),
                }
                if proxy_url:
                    ydl_opts["proxy"] = proxy_url.strip()
                effective_cookie = cookie.strip() if cookie else ""
                if not effective_cookie and cdp_cookies:
                    effective_cookie = "; ".join(
                        f"{c['name']}={c['value']}" for c in cdp_cookies if c.get("name")
                    )
                if effective_cookie:
                    ydl_opts["http_headers"]["Cookie"] = effective_cookie
                temp_cookie_file = _write_netscape_cookies_file(cdp_cookies, effective_cookie)
                if temp_cookie_file is not None:
                    ydl_opts["cookiefile"] = str(temp_cookie_file)

                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(video_url, download=False)
                except Exception as exc:
                    msg = str(exc)
                    if "requiring login" in msg.lower() or "login" in msg.lower():
                        raise MediaError(
                            f"TikTok 要求登录或触发风控（视频 {tiktok_video_id}），"
                            "请在比特浏览器中登录 TikTok 或在「系统设置」填写 Cookie / 更换代理后重试。"
                        ) from exc
                    raise

                if not isinstance(info, dict):
                    raise MediaError("无法解析 TikTok 视频信息。")
                formats = info.get("formats") or []
                chosen = playback_format(formats)
                chosen_format_id = str(chosen.get("format_id") or "")
                stream_url = chosen["url"]
                req_headers = dict(DEFAULT_HEADERS)
                req_headers.update(chosen.get("http_headers") or {})
                if effective_cookie and "Cookie" not in req_headers:
                    req_headers["Cookie"] = effective_cookie

                client_kwargs: dict[str, Any] = {
                    "timeout": httpx.Timeout(30.0, read=120.0),
                    "follow_redirects": True,
                    "headers": req_headers,
                }
                if proxy_url:
                    client_kwargs["proxy"] = proxy_url.strip()

                with httpx.Client(**client_kwargs) as client:
                    with client.stream("GET", stream_url) as resp:
                        resp.raise_for_status()
                        total_len = int(resp.headers.get("content-length") or 0)
                        if total_len > MAX_BYTES:
                            raise MediaError(f"视频文件体积超过上限 ({total_len} bytes > {MAX_BYTES} bytes)。")
                        downloaded = 0
                        with tmp_path.open("wb") as fh:
                            for chunk in resp.iter_bytes(chunk_size=128 * 1024):
                                if cancel_event and cancel_event.is_set():
                                    raise MediaError("下载任务已取消")
                                if not chunk:
                                    continue
                                downloaded += len(chunk)
                                if downloaded > MAX_BYTES:
                                    raise MediaError("下载体积超过 256 MiB 上限。")
                                fh.write(chunk)
                                if progress_cb and total_len > 0:
                                    pct = 10.0 + (downloaded / total_len) * 80.0
                                    progress_cb(round(min(90.0, pct), 1), f"下载中 {downloaded // 1024} KB")
                        if not _is_full_http_body(resp.status_code, resp.headers, downloaded):
                            raise MediaError(f"视频流下载不完整（已接收 {downloaded} 字节，预期 {total_len} 字节）。")

            if progress_cb:
                progress_cb(95.0, "正在执行 ffprobe 完整性校验...")

            meta = verify_video_integrity(tmp_path, custom_ffmpeg_path=custom_ffmpeg_path)
            tmp_path.replace(target_path)
        finally:
            tmp_path.unlink(missing_ok=True)
            if temp_cookie_file is not None:
                temp_cookie_file.unlink(missing_ok=True)

        if progress_cb:
            progress_cb(100.0, "无水印下载与校验完成")

        return {
            "file_path": str(target_path),
            "format_id": chosen_format_id,
            "meta": meta,
        }


# ============================================================
# 5. Proxy Connectivity Test
# ============================================================

async def test_proxy_connectivity(proxy_url: str = "") -> dict[str, Any]:
    """Test network/proxy connectivity to TikTok & YouTube."""
    masked = mask_proxy_url(proxy_url)
    results: dict[str, Any] = {"ok": False, "proxy_url": masked, "checks": {}}
    norm_proxy = ""
    try:
        norm_proxy = normalize_proxy_url(proxy_url)
        if norm_proxy:
            validate_proxy_runtime(norm_proxy)
            results["proxy_url"] = mask_proxy_url(norm_proxy)
        client_kwargs = _build_httpx_client_kwargs(
            proxy_url=norm_proxy,
            timeout=10.0,
            headers=DEFAULT_HEADERS,
        )
    except TikTokProxyError as exc:
        results["ok"] = False
        results["message"] = str(exc)
        return results
    except Exception as exc:
        results["ok"] = False
        results["message"] = f"代理配置无效或连接失败: {_sanitize_exc_text(str(exc), proxy_url)}"
        return results

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            for name, url in (
                ("tiktok", "https://www.tiktok.com/robots.txt"),
                ("youtube", "https://www.youtube.com/robots.txt"),
            ):
                t0 = time.monotonic()
                try:
                    r = await client.get(url)
                    ms = int((time.monotonic() - t0) * 1000)
                    results["checks"][name] = {"ok": r.status_code < 500, "status_code": r.status_code, "latency_ms": ms}
                except Exception as exc:
                    results["checks"][name] = {
                        "ok": False,
                        "error": _sanitize_exc_text(str(exc), norm_proxy),
                    }
        results["ok"] = all(c.get("ok") for c in results["checks"].values())
        results["message"] = "代理连通性正常" if results["ok"] else "部分或全部目标不可达，请检查代理配置"
    except Exception as exc:
        results["ok"] = False
        results["message"] = f"代理配置无效或连接失败: {_sanitize_exc_text(str(exc), norm_proxy)}"
    return results
