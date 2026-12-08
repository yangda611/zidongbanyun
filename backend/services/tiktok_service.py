"""TikTok secUid batch resolution, creator video listing, and watermark-free MP4 download."""

from __future__ import annotations

import asyncio
from http.cookiejar import Cookie, DefaultCookiePolicy
from collections.abc import Collection, Mapping
from contextlib import asynccontextmanager, contextmanager
import importlib.util
import inspect
import itertools
import json
import math
import multiprocessing
import os
import random
import re
import ssl
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit

import httpx
import yt_dlp

from backend.services.cancellation import run_cancellable_thread, wait_with_cancel_event
from backend.services.dedup_engine import Cancelled, MediaError, MissingFFprobe, require_ffprobe, verify_video_integrity
from backend.services.tiktok_signer import (
    build_base_params,
    encode_browser_query,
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
    unlink_fn: Callable[[Path], bool] | None = None,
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
            if unlink_fn is None:
                p.unlink()
            elif not unlink_fn(p):
                return False, 0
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


@contextmanager
def _hold_download_lock(lock: threading.Lock, event: threading.Event | None):
    while not lock.acquire(timeout=0.1):
        _check_download_cancelled(event)
    try:
        _check_download_cancelled(event)
        yield
    finally:
        lock.release()


def _is_full_http_body(status: int, headers: Any, received_len: int) -> bool:
    """Verify HTTP 200/206 response represents the full uncorrupted payload in the same encoding layer."""
    hdr = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    encoding = hdr.get("content-encoding", "").strip().lower()
    if encoding == "identity":
        encoding = ""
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


MIN_TIKTOK_MSTOKEN_LENGTH = 144
COLLECTOR_COOLDOWN_RISK_SECONDS = 300.0
COLLECTOR_COOLDOWN_NETWORK_SECONDS = 90.0
_HEAVY_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_YTDLP_SEC_UID_RE = re.compile(r"MS4wLjABAAAA[\w-]{64}")
_BUSINESS_STATUS_CODES = frozenset({10202, 10204, 10217, 10221, 10222})
_RISK_STATUS_CODES = frozenset({10000, 10101, 2483})
_BUSINESS_HTTP_STATUSES = frozenset({404, 410, 451})
_RISK_HTTP_STATUSES = frozenset({401, 403, 405, 412, 429})
_NETWORK_HTTP_STATUSES = frozenset({407, 408, 502, 503, 504, 520, 521, 522, 523, 524})
_MARKER_SCAN_CHARS = 4096

_COLLECTOR_COOLDOWNS_LOCK = threading.Lock()
_COLLECTOR_COOLDOWNS: dict[str, tuple[float, str, str]] = {}
_WARM_TAB_LOCKS_GUARD = threading.Lock()
_WARM_TAB_LOCKS: dict[str, threading.Lock] = {}


def mark_collector_profile_cooldown(
    browser_id: str,
    reason: str = "",
    *,
    category: str = "risk_control",
    seconds: float | None = None,
) -> float:
    """Place a BitBrowser collector profile into temporary cooldown and return duration seconds."""
    bid = str(browser_id or "").strip()
    if not bid:
        return 0.0
    if seconds is None:
        duration = (
            COLLECTOR_COOLDOWN_NETWORK_SECONDS
            if category == "network_error"
            else COLLECTOR_COOLDOWN_RISK_SECONDS
        )
    else:
        duration = max(0.0, float(seconds))
    if duration <= 0.0:
        clear_collector_profile_cooldown(bid)
        return 0.0
    until = time.monotonic() + duration
    with _COLLECTOR_COOLDOWNS_LOCK:
        _COLLECTOR_COOLDOWNS[bid] = (until, str(reason or "").strip(), str(category or "risk_control"))
    return duration


def get_collector_profile_cooldown(browser_id: str) -> dict[str, Any] | None:
    """Return active cooldown metadata for ``browser_id``, or ``None`` if healthy/expired."""
    bid = str(browser_id or "").strip()
    if not bid:
        return None
    now = time.monotonic()
    with _COLLECTOR_COOLDOWNS_LOCK:
        entry = _COLLECTOR_COOLDOWNS.get(bid)
        if not entry:
            return None
        until, reason, category = entry
        remaining = until - now
        if remaining <= 0.0:
            _COLLECTOR_COOLDOWNS.pop(bid, None)
            return None
        return {
            "browser_id": bid,
            "remaining_seconds": round(remaining, 1),
            "reason": reason,
            "category": category,
        }


def is_collector_profile_cooling(browser_id: str) -> bool:
    return get_collector_profile_cooldown(browser_id) is not None


def clear_collector_profile_cooldown(browser_id: str) -> None:
    bid = str(browser_id or "").strip()
    if not bid:
        return
    with _COLLECTOR_COOLDOWNS_LOCK:
        _COLLECTOR_COOLDOWNS.pop(bid, None)


def reset_collector_cooldowns() -> None:
    with _COLLECTOR_COOLDOWNS_LOCK:
        _COLLECTOR_COOLDOWNS.clear()


@asynccontextmanager
async def _hold_warm_tab_lock(
    cdp_ws_endpoint: str,
    *,
    cancel_event: threading.Event | None = None,
    timeout: float = 30.0,
):
    """Cross-event-loop & cross-thread lock guarding warm collector tab acquisition."""
    key = str(cdp_ws_endpoint or "").strip().lower()
    with _WARM_TAB_LOCKS_GUARD:
        tlock = _WARM_TAB_LOCKS.get(key)
        if tlock is None:
            tlock = threading.Lock()
            _WARM_TAB_LOCKS[key] = tlock
    deadline = time.monotonic() + max(1.0, float(timeout))
    acquired = False
    while not acquired:
        if cancel_event and cancel_event.is_set():
            raise asyncio.CancelledError()
        acquired = tlock.acquire(blocking=False)
        if acquired:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError("等待 TikTok 常驻采集标签页锁超时")
        await asyncio.sleep(0.05)
    try:
        yield
    finally:
        if acquired:
            tlock.release()


@asynccontextmanager
async def open_bitbrowser_cdp_session(
    browser_adapter: Any | None,
    *,
    candidate_profile_ids: list[str] | None = None,
    preferred_browser_id: str = "",
    exclude_browser_ids: Collection[str] | None = None,
    on_selected: Callable[[str], None] | None = None,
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

    preferred = str(preferred_browser_id or "").strip()
    excluded = {str(x).strip() for x in (exclude_browser_ids or ()) if str(x).strip()}

    target_bid = ""
    opened_by_us = False
    ws_endpoint = ""
    keep_headless_warm = bool(getattr(browser_adapter, "default_headless", False))
    acquire = getattr(browser_adapter, "acquire_profile", None)
    release = getattr(browser_adapter, "release_profile", None)
    uses_lease = callable(acquire) and callable(release)

    async def _startup() -> tuple[str, bool, str]:
        alive_ids: list[str] = []
        if hasattr(browser_adapter, "list_alive_profile_ids"):
            raw_alive = await browser_adapter.list_alive_profile_ids()
            alive_ids = [str(b).strip() for b in (raw_alive or []) if str(b).strip()]
        alive_set = set(alive_ids)

        ordered: list[str] = []
        seen: set[str] = set()

        def _push(raw_id: Any) -> None:
            val = str(raw_id or "").strip()
            if val and val not in seen and val not in excluded:
                seen.add(val)
                ordered.append(val)

        if preferred:
            # Explicit dedicated collector profile always takes strict priority (never fall back to unrelated windows).
            bid = "" if preferred in excluded else preferred
        else:
            for item in alive_ids:
                _push(item)
            for item in (candidate_profile_ids or ()):
                _push(item)

            has_healthy = any(not is_collector_profile_cooling(item) for item in ordered)
            if (not ordered or not has_healthy) and hasattr(browser_adapter, "list_profiles"):
                try:
                    profiles = await browser_adapter.list_profiles(page_size=20)
                except Exception:
                    if not ordered:
                        raise
                    profiles = []
                for prof in (profiles or []):
                    _push(getattr(prof, "browser_id", ""))

            non_cooling = [item for item in ordered if not is_collector_profile_cooling(item)]
            cooling = [item for item in ordered if is_collector_profile_cooling(item)]
            ranked = non_cooling + cooling
            bid = ranked[0] if ranked else ""

        if not bid:
            return "", False, ""
        opened = bid not in alive_set
        session = await (acquire(bid) if uses_lease else browser_adapter.open_profile(bid))
        return bid, opened, str(getattr(session, "ws_endpoint", "") or "")

    async def _release(bid: str, opened: bool, ws: str) -> None:
        if not bid:
            return
        try:
            if uses_lease:
                await release(bid)
                return
            is_headless = getattr(browser_adapter, "is_profile_headless", None)
            if opened and ws and not (bool(is_headless(bid)) if callable(is_headless) else keep_headless_warm):
                await browser_adapter.close_profile(bid)
        except Exception:
            pass

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.5, float(startup_timeout))
    startup_task = asyncio.create_task(_startup())
    startup_failed_or_cancelled = False
    disposed = False

    async def _dispose_startup() -> None:
        nonlocal target_bid, opened_by_us, ws_endpoint, disposed
        if disposed:
            return
        if not startup_task.done():
            startup_task.cancel()
        if not target_bid:
            result, = await asyncio.gather(startup_task, return_exceptions=True)
            if isinstance(result, tuple):
                target_bid, opened_by_us, ws_endpoint = result
        disposed = True
        await _release(target_bid, opened_by_us, ws_endpoint)

    try:
        try:
            while not startup_task.done():
                if cancel_event and cancel_event.is_set():
                    startup_failed_or_cancelled = True
                    break
                rem = deadline - loop.time()
                if rem <= 0:
                    startup_failed_or_cancelled = True
                    if on_error:
                        on_error(f"比特浏览器启动超时（>{float(startup_timeout):.0f}s），已回退备用通道")
                    break
                await asyncio.wait({startup_task}, timeout=min(0.2, rem))
            if not startup_failed_or_cancelled:
                target_bid, opened_by_us, ws_endpoint = startup_task.result()
        except Exception as exc:
            startup_failed_or_cancelled = True
            if on_error and not (cancel_event and cancel_event.is_set()):
                on_error(str(exc))

        if startup_failed_or_cancelled or not target_bid or not ws_endpoint or (cancel_event and cancel_event.is_set()):
            await _dispose_startup()
            yield ""
            return

        if on_selected:
            try:
                on_selected(target_bid)
            except Exception:
                pass
        yield ws_endpoint
    finally:
        await _dispose_startup()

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
    def __init__(self, message: str, *, category: str = "risk_control", reason: str = ""):
        super().__init__(message)
        self.category = category
        self.reason = reason


class _TikTokBusinessError(TikTokServiceError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.category = "business_error"


_ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
_INVISIBLE_FORMATTERS = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u200e", "\u200f")
_PROXY_CREDENTIAL_RE = re.compile(r"(://)([^/\s,'\"\])]+)@")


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


_TIKTOK_SITE_HOSTS = frozenset({"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"})
_TIKTOK_SITE_API = frozenset({
    "/api/creator/item_list/", "/api/post/item_list/", "/api/user/detail/", "/api/item/detail/",
})
_TIKTOK_SITE_PATHS = re.compile(
    r"/(?:@[A-Za-z0-9_.-]+(?:/(?:video|photo)/[A-Za-z0-9_-]+)?|"
    r"(?:user|t)/[A-Za-z0-9_-]+|login|share/video/[0-9]+|embed/(?:v2/)?[A-Za-z0-9@_.-]+)/?"
)
_REDIRECT_CODES = {301, 302, 303, 307, 308}


def _is_tiktok_site_url(url: str) -> bool:
    try:
        parts = urlsplit(str(url or ""))
        return (
            parts.scheme == "https"
            and parts.hostname in _TIKTOK_SITE_HOSTS
            and parts.port in (None, 443)
            and parts.username is None
            and parts.password is None
            and not any(ord(ch) <= 32 or ch == "\\" for ch in str(url))
        )
    except ValueError:
        return False


def _is_tiktok_credential_url(url: str) -> bool:
    if not _is_tiktok_site_url(url):
        return False
    parts = urlsplit(url)
    if parts.hostname in {"vm.tiktok.com", "vt.tiktok.com"}:
        return bool(re.fullmatch(r"/[A-Za-z0-9_-]+/?", parts.path))
    path = parts.path or "/"
    return path == "/" or path.rstrip("/") + "/" in _TIKTOK_SITE_API or bool(_TIKTOK_SITE_PATHS.fullmatch(path))


def _site_cookie_header(cookie: str) -> str:
    return "; ".join(f"{name}={value}" for name, value in parse_cookie_string(cookie).items())


def _site_request_headers(url: str, headers: Mapping[str, str], cookie: str) -> dict[str, str]:
    scoped = {name: value for name, value in headers.items() if name.lower() != "cookie"}
    if cookie and _is_tiktok_credential_url(url):
        scoped["Cookie"] = cookie
    return scoped


def _site_redirect_target(response: Any, url: str) -> str:
    if response.status_code not in _REDIRECT_CODES:
        return ""
    location = _header_value_ci(getattr(response, "headers", None), "location")
    if not location:
        raise TikTokServiceError("TikTok 站点返回了无效的重定向。")
    target = urljoin(url, location)
    if not _is_tiktok_site_url(target):
        raise TikTokServiceError("TikTok 站点重定向到了未授权的目标。")
    return target


def _get_tiktok_site(
    client: httpx.Client, url: str, headers: Mapping[str, str], cookie: str, *, deadline: float,
) -> httpx.Response:
    if not _is_tiktok_site_url(url):
        raise TikTokServiceError("无效的 TikTok 站点地址。")
    for _ in range(9):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise httpx.ReadTimeout("TikTok 站点请求超时")
        response = client.get(
            url, headers=_site_request_headers(url, headers, cookie),
            timeout=_build_httpx_timeout(remaining), follow_redirects=False,
        )
        url = _site_redirect_target(response, url)
        if not url:
            return response
    raise TikTokServiceError("TikTok 站点重定向次数过多。")


async def _get_tiktok_site_async(
    client: httpx.AsyncClient, url: str, headers: Mapping[str, str], cookie: str, *, deadline: float,
) -> httpx.Response:
    if not _is_tiktok_site_url(url):
        raise TikTokServiceError("无效的 TikTok 站点地址。")
    async with asyncio.timeout_at(deadline):
        for _ in range(9):
            response = await client.get(url, headers=_site_request_headers(url, headers, cookie), follow_redirects=False)
            url = _site_redirect_target(response, url)
            if not url:
                return response
    raise TikTokServiceError("TikTok 站点重定向次数过多。")


class _TikTokSiteCookiePolicy(DefaultCookiePolicy):
    def return_ok(self, cookie: Cookie, request: Any) -> bool:
        return _is_tiktok_credential_url(request.get_full_url()) and super().return_ok(cookie, request)

    def set_ok(self, cookie: Cookie, request: Any) -> bool:
        return _is_tiktok_credential_url(request.get_full_url()) and super().set_ok(cookie, request)


@contextmanager
def _scoped_ytdlp(options: dict[str, Any], cookie: str = "", browser_cookies: list[dict[str, Any]] | None = None):
    """Keep configured/browser credentials in a site-only cookie jar throughout extraction."""
    configured = parse_cookie_string(cookie)
    cookies = list(browser_cookies or ())
    cookies.extend({"name": key, "value": value, "domain": ".tiktok.com"} for key, value in configured.items())
    with yt_dlp.YoutubeDL(options) as ydl:
        jar = getattr(ydl, "cookiejar", None)
        if jar is not None:
            jar.set_policy(_TikTokSiteCookiePolicy())
            # urllib's redirect handler reapplies the same cookie policy at every hop.
            # Native curl and requests can use separate cookie stores during redirects.
            director = ydl._request_director
            for key, handler in tuple(director.handlers.items()):
                if handler.RH_NAME != "urllib":
                    handler.close()
                    del director.handlers[key]
            for data in cookies:
                name, value = str(data.get("name") or ""), str(data.get("value") or "")
                domain = str(data.get("domain") or "").lower()
                path = str(data.get("path") or "/")
                if (
                    domain.lstrip(".") not in _TIKTOK_SITE_HOSTS
                    or parse_cookie_string(f"{name}={value}") != {name: value}
                    or not path.startswith("/")
                    or any(ord(ch) < 32 or ord(ch) >= 127 for ch in path)
                ):
                    continue
                expires = _coerce_int(data.get("expires"))
                expires = expires if expires is not None and expires > 0 else None
                jar.set_cookie(Cookie(
                    version=0, name=name, value=value, port=None, port_specified=False,
                    domain=domain, domain_specified=domain.startswith("."), domain_initial_dot=domain.startswith("."),
                    path=path, path_specified=True, secure=True, expires=expires, discard=expires is None,
                    comment=None, comment_url=None, rest={},
                ))
        elif cookies:
            raise TikTokServiceError("下载提取器不支持受限的 TikTok Cookie")
        yield ydl


_TIKTOK_HYDRATION_SCRIPT = re.compile(
    r'<script\b[^>]*\s+id="(?:__UNIVERSAL_DATA_FOR_REHYDRATION__|SIGI_STATE)"[^>]*>\s*\{'
)
_TIKTOK_BLOCKED_HEADING = re.compile(
    r"<(?:title|h1)\b[^>]*>\s*(?:access denied|403 forbidden|account (?:banned|suspended)|账号已封禁|访问被拒绝)",
    re.IGNORECASE,
)
_TIKTOK_CAPTCHA_STRUCTURAL_RE = re.compile(
    r'(?:id|class)=["\'][^"\']*(?:captcha_container|secsdk-captcha|tt-captcha|captcha-verify|tiktok-verify-page)[^"\']*["\']'
    r'|<iframe\b[^>]*\bsrc=["\'][^"\']*(?:captcha|verifycenter)[^"\']*["\']'
    r'|<title\b[^>]*>[^<]*(?:captcha|verify to continue|security verification)[^<]*</title>',
    re.IGNORECASE,
)
_TIKTOK_CAPTCHA_TEXT_RE = re.compile(
    r"(?:secsdk-captcha|tt-captcha|captcha-verify|verifycenter|captcha_container|tiktok-verify-page|verify_event|"
    r"drag the slider to fit the puzzle|verify to continue)",
    re.IGNORECASE,
)


def _header_value_ci(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v or "").strip()
    return ""


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
            return int(s)
    return None


def _login_redirect_message(proxy_used: bool) -> str:
    if proxy_used:
        return "当前代理 IP 触发 TikTok 强制登录跳转（请更换更干净的代理节点、保持比特浏览器采集窗口运行，或在设置中配置 Cookie）"
    return "当前直连 IP 触发 TikTok 强制登录跳转（请保持比特浏览器运行以自动借用访客会话，或在设置中配置代理/Cookie）"


def _is_captcha_html(html: str) -> bool:
    if not html:
        return False
    if _TIKTOK_HYDRATION_SCRIPT.search(html):
        # Even if hydrated shell exists, check structural captcha containers only (never user descriptions).
        return bool(_TIKTOK_CAPTCHA_STRUCTURAL_RE.search(html[:16384]))
    head = html[:_MARKER_SCAN_CHARS]
    if _TIKTOK_CAPTCHA_STRUCTURAL_RE.search(head):
        return True
    if len(html) <= _MARKER_SCAN_CHARS and _TIKTOK_CAPTCHA_TEXT_RE.search(head):
        return True
    return False


def classify_tiktok_outcome(
    *,
    status_code: int | None = None,
    headers: Mapping[str, str] | None = None,
    payload: Any = None,
    body_text: str = "",
    final_url: str = "",
    exc: BaseException | None = None,
    proxy_used: bool = False,
) -> dict[str, str]:
    """Classify a TikTok HTTP/CDP response into ok, business_error, risk_control, network_error, or unknown.

    Mirrors DTK's rule ordering: inspect structured JSON envelopes before scanning raw body markers
    so normal video descriptions mentioning words like "captcha" never false-positive.
    """
    if exc is not None:
        if isinstance(exc, _TikTokBusinessError):
            return {"category": "business_error", "reason": "business_exception", "message": str(exc)}
        if isinstance(exc, _TikTokPageBlocked):
            return {
                "category": getattr(exc, "category", "risk_control") or "risk_control",
                "reason": getattr(exc, "reason", "") or "page_blocked",
                "message": str(exc),
            }
        if isinstance(exc, httpx.HTTPStatusError):
            status_code = exc.response.status_code if exc.response is not None else status_code
        elif isinstance(
            exc,
            (
                TikTokProxyError,
                httpx.ProxyError,
                httpx.ConnectError,
                httpx.TimeoutException,
                ssl.SSLError,
                TimeoutError,
            ),
        ):
            return {"category": "network_error", "reason": type(exc).__name__.lower(), "message": str(exc)}

    url_low = str(final_url or "").lower()
    if url_low:
        path_parts = urlparse(url_low).path.split("/")
        if "login" in path_parts or "enter_method=mandatory" in url_low:
            return {
                "category": "risk_control",
                "reason": "login_redirect",
                "message": _login_redirect_message(proxy_used),
            }
        if {"blocked", "banned", "account-banned"}.intersection(path_parts):
            return {
                "category": "risk_control",
                "reason": "page_blocked",
                "message": "TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。",
            }

    orcas_gate = _header_value_ci(headers, "tt_orcas_res")

    # 1. Inspect structured JSON envelope first (never scan captions of valid JSON payloads).
    if isinstance(payload, Mapping):
        env_code = _coerce_int(payload.get("statusCode"))
        if env_code is None:
            env_code = _coerce_int(payload.get("status_code"))
        if env_code in _BUSINESS_STATUS_CODES:
            if env_code == 10222:
                return {
                    "category": "business_error",
                    "reason": f"status_{env_code}",
                    "message": "该 TikTok 账号为私密账号，无法免登录采集 (statusCode=10222)",
                }
            return {
                "category": "business_error",
                "reason": f"status_{env_code}",
                "message": f"账号不存在或已被封禁 (statusCode={env_code})",
            }
        if env_code in _RISK_STATUS_CODES:
            if env_code == 2483:
                return {
                    "category": "risk_control",
                    "reason": "status_2483",
                    "message": "TikTok 要求先登录账号才能访问该接口 (statusCode=2483)",
                }
            return {
                "category": "risk_control",
                "reason": f"status_{env_code}",
                "message": f"TikTok 触发风控/人机验证 (statusCode={env_code})，请在采集窗口过一次验证码或更换更干净的代理节点",
            }
        if payload.get("verify_event") or payload.get("captcha"):
            return {
                "category": "risk_control",
                "reason": "captcha",
                "message": "TikTok 弹出滑块/图形验证码，请在比特浏览器采集窗口中手动完成验证或更换更干净的代理节点后重试。",
            }
        if env_code == -1:
            return {
                "category": "risk_control",
                "reason": "tt_orcas_res" if orcas_gate else "status_-1",
                "message": "TikTok 拒绝了当前请求签名或访客会话 (statusCode=-1)",
            }

        user_info = payload.get("userInfo")
        has_sec_uid = isinstance(user_info, Mapping) and bool(
            isinstance(user_info.get("user"), Mapping) and str(user_info["user"].get("secUid") or "").strip()
        )
        has_items = isinstance(payload.get("itemList"), list)
        if has_sec_uid or has_items:
            return {"category": "ok", "reason": "ok", "message": ""}
        if orcas_gate:
            return {
                "category": "risk_control",
                "reason": "tt_orcas_res",
                "message": "TikTok 返回网关风控标记 (tt_orcas_res)，当前签名或访客令牌未通过校验",
            }
        if env_code == 0 and payload:
            return {"category": "ok", "reason": "status_0", "message": ""}

    # 2. HTTP status codes
    if status_code is not None:
        if status_code in _BUSINESS_HTTP_STATUSES:
            return {
                "category": "business_error",
                "reason": f"http_{status_code}",
                "message": f"账号或资源不存在 (HTTP {status_code})",
            }
        if status_code in _NETWORK_HTTP_STATUSES:
            return {
                "category": "network_error",
                "reason": f"http_{status_code}",
                "message": f"网络或代理网关异常 (HTTP {status_code})",
            }
        if status_code in _RISK_HTTP_STATUSES:
            return {
                "category": "risk_control",
                "reason": f"http_{status_code}",
                "message": f"TikTok 拒绝访问或触发限流 (HTTP {status_code})，请更换更干净的代理节点或稍后重试",
            }

    # 3. tt_orcas_res header on empty / hollow / non-JSON response
    text_stripped = (body_text or "").strip()
    if orcas_gate and (not text_stripped or not isinstance(payload, Mapping)):
        return {
            "category": "risk_control",
            "reason": "tt_orcas_res",
            "message": "TikTok 返回空响应并带有网关风控标记 (tt_orcas_res)",
        }

    # 4. Raw body markers (only scanned on bounded prefix when structured OK envelope is absent)
    if text_stripped:
        head = text_stripped[:_MARKER_SCAN_CHARS]
        if _TIKTOK_BLOCKED_HEADING.search(head):
            return {
                "category": "risk_control",
                "reason": "page_blocked",
                "message": "TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。",
            }
        if _is_captcha_html(text_stripped):
            return {
                "category": "risk_control",
                "reason": "captcha",
                "message": "TikTok 弹出滑块/图形验证码，请在比特浏览器采集窗口中手动完成验证或更换更干净的代理节点后重试。",
            }
    elif status_code == 200:
        return {
            "category": "unknown",
            "reason": "empty_body",
            "message": "TikTok 返回 HTTP 200 空响应",
        }

    if status_code == 200 and payload is not None:
        if isinstance(payload, Mapping):
            env_code = _coerce_int(payload.get("statusCode"))
            if env_code is None:
                env_code = _coerce_int(payload.get("status_code"))
            if payload and env_code in (None, 0):
                return {"category": "ok", "reason": "ok", "message": ""}
            return {
                "category": "unknown",
                "reason": f"status_{env_code}" if env_code is not None else "empty_json",
                "message": (
                    f"TikTok 返回未识别状态码 (statusCode={env_code})"
                    if env_code is not None
                    else "TikTok 返回空 JSON 响应"
                ),
            }
        return {"category": "ok", "reason": "ok", "message": ""}

    return {
        "category": "unknown",
        "reason": f"http_{status_code}" if status_code is not None else "unknown",
        "message": f"TikTok 返回异常响应 (HTTP {status_code})" if status_code is not None else "TikTok 返回异常响应",
    }


_CDP_NETWORK_ERROR_MARKERS = (
    "超时",
    "timeout",
    "timed_out",
    "err_http_response_code_failure",
    "err_proxy_",
    "err_tunnel_",
    "err_connection_",
    "err_name_not_resolved",
    "err_ssl_",
    "econnrefused",
    "target page, context or browser has been closed",
)
_CDP_RISK_ERROR_MARKERS = ("登录", "验证码", "captcha", "access denied", "页面访问受限")


def is_collector_failover_error(exc: BaseException) -> tuple[bool, str]:
    """Return ``(should_failover, category)`` for a creator fetch/poll exception."""
    outcome = classify_tiktok_outcome(exc=exc)
    cat = outcome.get("category", "unknown")
    if cat == "business_error":
        return False, cat
    if cat in ("risk_control", "network_error"):
        return True, cat
    low = str(exc or "").lower()
    if "playwright_cdp:" in low:
        if any(m in low for m in _CDP_RISK_ERROR_MARKERS):
            return True, "risk_control"
        if any(m in low for m in _CDP_NETWORK_ERROR_MARKERS):
            return True, "network_error"
    return False, cat


def _context_supports_warm_collector(context: Any) -> bool:
    """Return True for full Playwright BrowserContext instances supporting warm collector tabs."""
    return hasattr(context, "pages") and callable(getattr(context, "cookies", None))


def _is_tiktok_hostname(url: str) -> bool:
    host = (urlsplit(str(url or "")).hostname or "").lower().rstrip(".")
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _check_tiktok_url_block(url: str) -> _TikTokPageBlocked | None:
    low = str(url or "").lower()
    if not low:
        return None
    parts = urlparse(low).path.split("/")
    if "login" in parts or "enter_method=mandatory" in low:
        return _TikTokPageBlocked(
            "TikTok 跳转到登录页，请在比特浏览器中登录 TikTok 或更换更干净的代理节点后重试。",
            reason="login_redirect",
        )
    if {"blocked", "banned", "account-banned"}.intersection(parts):
        return _TikTokPageBlocked(
            "TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。",
            reason="page_blocked",
        )
    return None


async def _attach_heavy_resource_blocker(page: Any) -> None:
    """Block image/media/font loads on collector tabs while keeping document/script/xhr/fetch intact."""
    if getattr(page, "_t2y_resource_blocker_attached", False):
        return
    route_fn = getattr(page, "route", None)
    if not callable(route_fn):
        return

    async def _route_handler(route: Any) -> None:
        try:
            req = getattr(route, "request", None)
            rtype = str(getattr(req, "resource_type", "") or "").lower()
            if rtype in _HEAVY_RESOURCE_TYPES:
                await route.abort()
                return
            await route.continue_()
        except Exception:
            try:
                await route.continue_()
            except Exception:
                pass

    try:
        await route_fn("**/*", _route_handler)
        try:
            setattr(page, "_t2y_resource_blocker_attached", True)
        except Exception:
            pass
    except Exception:
        pass


_PAUSE_VIDEOS_JS = """() => {
  try {
    const silence = (el) => {
      if (!el) return;
      try {
        el.muted = true;
        el.defaultMuted = true;
        el.volume = 0;
        if (typeof el.pause === 'function') el.pause();
      } catch (_) {}
    };
    document.querySelectorAll('video').forEach(silence);
    document.querySelectorAll('audio').forEach(silence);
    if (!window.__t2yMediaMuteGuard) {
      window.__t2yMediaMuteGuard = true;
      const isMedia = (t) => {
        const tag = String((t && t.tagName) || '').toUpperCase();
        return tag === 'VIDEO' || tag === 'AUDIO';
      };
      const onPlay = (ev) => {
        const t = ev && ev.target;
        if (isMedia(t)) silence(t);
      };
      const onVolume = (ev) => {
        const t = ev && ev.target;
        if (isMedia(t) && (!t.muted || t.volume > 0)) {
          try { t.muted = true; t.volume = 0; } catch (_) {}
        }
      };
      document.addEventListener('play', onPlay, true);
      document.addEventListener('playing', onPlay, true);
      document.addEventListener('volumechange', onVolume, true);
    }
  } catch (_) {}
}"""


async def _attach_media_mute_init_script(page: Any) -> None:
    """Install early capture-phase mute/pause guard for newly navigated collector tabs."""
    if getattr(page, "_t2y_media_mute_init_attached", False):
        return
    init_fn = getattr(page, "add_init_script", None)
    if not callable(init_fn):
        return
    try:
        await init_fn(f"({_PAUSE_VIDEOS_JS})();")
        try:
            setattr(page, "_t2y_media_mute_init_attached", True)
        except Exception:
            pass
    except Exception:
        pass


async def _silence_page_media(page: Any) -> None:
    """Mute/pause existing media elements and attach the persistent in-page mute guard."""
    eval_fn = getattr(page, "evaluate", None)
    if not callable(eval_fn):
        return
    try:
        await eval_fn(_PAUSE_VIDEOS_JS)
    except Exception:
        pass

_COLLECTOR_STATE_JS = """() => {
  const fetchStr = (() => {
    try { return Function.prototype.toString.call(window.fetch); } catch (_) { return ''; }
  })();
  const sdkPatched = Boolean(fetchStr) && !fetchStr.includes('[native code]');
  const captchaSelectors = [
    '#captcha_container',
    '.secsdk-captcha-wrapper',
    '.captcha-verify-container',
    '[id*="captcha-verify"]',
    '.tiktok-verify-page',
    'iframe[src*="captcha"]',
    'iframe[src*="verifycenter"]'
  ];
  let isCaptcha = false;
  try {
    for (const sel of captchaSelectors) {
      const el = document.querySelector(sel);
      if (el) {
        const rect = typeof el.getBoundingClientRect === 'function' ? el.getBoundingClientRect() : { width: 1, height: 1 };
        const style = typeof window.getComputedStyle === 'function' ? window.getComputedStyle(el) : null;
        if (!style || (style.display !== 'none' && style.visibility !== 'hidden' && (rect.width > 0 || rect.height > 0))) {
          isCaptcha = true;
          break;
        }
      }
    }
  } catch (_) {}
  let deviceId = '';
  try {
    const el = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
    if (el && el.textContent) {
      const m = el.textContent.match(/"wid":"(\\d{16,22})"/);
      if (m) deviceId = m[1];
    }
  } catch (_) {}
  let tz = '';
  try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (_) {}
  return {
    sdkPatched,
    isCaptcha,
    userAgent: (typeof navigator !== 'undefined' && navigator.userAgent) ? String(navigator.userAgent) : '',
    language: (typeof navigator !== 'undefined' && navigator.language) ? String(navigator.language) : '',
    timezone: String(tz || ''),
    screenWidth: (typeof screen !== 'undefined' && screen.width) ? Number(screen.width) : 1920,
    screenHeight: (typeof screen !== 'undefined' && screen.height) ? Number(screen.height) : 1080,
    deviceId,
    title: (typeof document !== 'undefined' && document.title) ? String(document.title) : '',
    url: (typeof location !== 'undefined' && location.href) ? String(location.href) : ''
  };
}"""

_IN_PAGE_FETCH_JS = """async (arg) => {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    try { controller.abort(); } catch (_) {}
  }, arg.timeoutMs || 10000);
  try {
    const resp = await window.fetch(arg.url, {
      method: 'GET',
      credentials: 'same-origin',
      redirect: 'error',
      headers: { 'Accept': 'application/json, text/plain, */*' },
      signal: controller.signal
    });
    const text = await resp.text();
    let orcas = '';
    try { orcas = resp.headers.get('tt_orcas_res') || ''; } catch (_) {}
    return {
      ok: Boolean(resp.ok),
      status: Number(resp.status || 0),
      url: String(resp.url || arg.url),
      redirected: Boolean(resp.redirected),
      tt_orcas_res: String(orcas),
      text: String(text || ''),
      error: '',
      aborted: false
    };
  } catch (err) {
    const name = err && err.name ? String(err.name) : '';
    const msg = err && err.message ? String(err.message) : String(err || '');
    return {
      ok: false,
      status: 0,
      url: String(arg.url || ''),
      redirected: false,
      tt_orcas_res: '',
      text: '',
      error: msg,
      aborted: name === 'AbortError'
    };
  } finally {
    clearTimeout(timer);
  }
}"""


async def _read_tiktok_cookie_map(context: Any) -> dict[str, str]:
    cookies_fn = getattr(context, "cookies", None)
    if not callable(cookies_fn):
        return {}
    try:
        items = await cookies_fn(["https://www.tiktok.com"])
    except TypeError:
        try:
            items = await cookies_fn()
        except Exception:
            return {}
    except Exception:
        return {}
    out: dict[str, str] = {}
    for c in items or []:
        if not isinstance(c, Mapping):
            continue
        domain = str(c.get("domain") or "").lower().lstrip(".")
        if domain and not (domain == "tiktok.com" or domain.endswith(".tiktok.com")):
            continue
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "")
        if name and (name not in out or len(val) > len(out[name])):
            out[name] = val
    return out


async def _probe_collector_page_state(page: Any, context: Any) -> dict[str, Any]:
    cookies = await _read_tiktok_cookie_map(context)
    ms_token = cookies.get("msToken", "")
    state: dict[str, Any] = {}
    eval_fn = getattr(page, "evaluate", None)
    if callable(eval_fn):
        try:
            raw = await eval_fn(_COLLECTOR_STATE_JS)
            if isinstance(raw, Mapping):
                state = dict(raw)
        except Exception:
            state = {}
    device_id = str(state.get("deviceId") or "").strip()
    if not device_id:
        for ck in ("tt_webid_v2", "tt_webid"):
            cand = cookies.get(ck, "").strip()
            if cand.isdigit() and 16 <= len(cand) <= 22:
                device_id = cand
                break
    ms_len = len(ms_token)
    sdk_patched = bool(state.get("sdkPatched"))
    return {
        "ready": bool(sdk_patched and ms_len >= MIN_TIKTOK_MSTOKEN_LENGTH),
        "ms_token_len": ms_len,
        "ms_token_ok": ms_len >= MIN_TIKTOK_MSTOKEN_LENGTH,
        "sdk_patched": sdk_patched,
        "has_ttwid": bool(cookies.get("ttwid")),
        "is_captcha": bool(state.get("isCaptcha")),
        "title": str(state.get("title") or ""),
        "user_agent": str(state.get("userAgent") or "").strip() or DEFAULT_HEADERS["User-Agent"],
        "language": str(state.get("language") or "").strip() or "en-US",
        "timezone": str(state.get("timezone") or "").strip() or "America/Los_Angeles",
        "screen_width": int(state.get("screenWidth") or 1920),
        "screen_height": int(state.get("screenHeight") or 1080),
        "device_id": device_id,
        "url": str(state.get("url") or getattr(page, "url", "") or ""),
    }


async def _wait_for_tiktok_collector_ready(
    page: Any,
    context: Any,
    *,
    timeout_seconds: float = 15.0,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Wait until TikTok's webmssdk patches window.fetch and issues a >=144-char msToken."""
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    delay = 0.35
    last_state: dict[str, Any] = {
        "ready": False,
        "ms_token_len": 0,
        "ms_token_ok": False,
        "sdk_patched": False,
        "has_ttwid": False,
        "is_captcha": False,
        "title": "",
        "user_agent": DEFAULT_HEADERS["User-Agent"],
        "language": "en-US",
        "timezone": "America/Los_Angeles",
        "screen_width": 1920,
        "screen_height": 1080,
        "device_id": "",
        "url": str(getattr(page, "url", "") or ""),
    }
    while True:
        if cancel_event and cancel_event.is_set():
            return last_state
        blocked = _check_tiktok_url_block(str(getattr(page, "url", "") or ""))
        if blocked is not None:
            raise blocked
        state = await _probe_collector_page_state(page, context)
        last_state = state
        blocked = _check_tiktok_url_block(state.get("url", ""))
        if blocked is not None:
            raise blocked
        title_low = state.get("title", "").lower()
        if state.get("is_captcha") or any(k in title_low for k in ("captcha", "verify to continue", "security verification")):
            raise _TikTokPageBlocked(
                "TikTok 弹出滑块/图形验证码，请在比特浏览器采集窗口中手动完成验证或更换更干净的代理节点后重试。",
                reason="captcha",
            )
        if any(k in title_low for k in ("access denied", "403 forbidden", "account banned", "account suspended")):
            raise _TikTokPageBlocked(
                "TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。",
                reason="page_blocked",
            )
        if state["ready"]:
            return state
        rem = deadline - time.monotonic()
        if rem <= 0:
            return last_state
        await asyncio.sleep(min(delay, rem))
        delay = min(0.8, delay * 1.35)


async def _safe_close_page(page: Any) -> None:
    close_fn = getattr(page, "close", None)
    if callable(close_fn):
        try:
            await asyncio.wait_for(close_fn(), timeout=2)
        except Exception:
            pass


def _summarize_cdp_failure_short(cdp_diag: Mapping[str, Any] | None) -> str:
    """Return a concise single-line reason why BitBrowser CDP did not resolve an item."""
    if not cdp_diag:
        return "未返回有效数据"
    status = cdp_diag.get("http_status")
    raw = str(cdp_diag.get("error") or cdp_diag.get("warm_error") or "").strip()
    low = raw.lower()
    if "err_http_response_code_failure" in low:
        return f"HTTP {status} 拒绝/错误" if status else "返回 HTTP 错误码 (ERR_HTTP_RESPONSE_CODE_FAILURE)"
    if status and int(status) >= 400:
        return f"HTTP {int(status)}"
    if "超时" in raw or "timeout" in low or "timed_out" in low:
        return "页面加载超时"
    if "验证码" in raw or "captcha" in low:
        return "触发滑块验证码"
    if "登录" in raw or "/login" in low:
        return "窗口代理触发强制登录"
    if raw:
        first_line = raw.splitlines()[0].strip()
        return first_line[:90] + ("…" if len(first_line) > 90 else "")
    return "未返回有效数据"


def _format_http_fallback_error(
    http_error: str,
    cdp_diag: Mapping[str, Any] | None,
    *,
    norm_proxy: str = "",
    collector_label: str = "",
) -> str:
    """Clarify that BitBrowser already ran and fell back to HTTP, stripping misleading 'keep BitBrowser running' hints."""
    cdp_short = _summarize_cdp_failure_short(cdp_diag)
    win_tag = f"比特浏览器[{collector_label}]" if collector_label else "比特浏览器采集窗口"
    fb_tag = f"全局代理({mask_proxy_url(norm_proxy)})" if norm_proxy else "直连 HTTP"
    cleaned_err = str(http_error or "无法获取 secUid").strip()
    cleaned_err = cleaned_err.replace(
        "（请更换更干净的代理节点、保持比特浏览器采集窗口运行，或在设置中配置 Cookie）",
        "（建议打开采集窗口检查节点、更换更干净代理或在窗口内登 1 个小号）",
    )
    cleaned_err = cleaned_err.replace(
        "（请保持比特浏览器运行以自动借用访客会话，或在设置中配置代理/Cookie）",
        "（建议打开采集窗口检查节点、配置可用代理或在窗口内登 1 个小号）",
    )
    cleaned_err = cleaned_err.replace(
        "（可能触发 TikTok 风控，建议保持比特浏览器运行或配置代理/Cookie）",
        "（可能触发 TikTok 风控，建议打开采集窗口检查节点或配置 Cookie）",
    )
    return f"{win_tag}失败（{cdp_short}）→ 已回退{fb_tag}仍失败：{cleaned_err}"


async def _detach_heavy_resource_blocker(page: Any) -> None:
    if not getattr(page, "_t2y_resource_blocker_attached", False):
        return
    unroute_fn = getattr(page, "unroute", None)
    if callable(unroute_fn):
        try:
            await unroute_fn("**/*")
        except Exception:
            pass
    try:
        setattr(page, "_t2y_resource_blocker_attached", False)
    except Exception:
        pass


async def _goto_tiktok_with_diagnostics(
    page: Any,
    url: str,
    *,
    timeout_ms: int = 20000,
    capture_username: str = "",
) -> dict[str, Any]:
    """Navigate to a TikTok URL while capturing main-document HTTP status and optional user detail JSON."""
    doc_status: int | None = None
    captured_user: dict[str, Any] = {}
    target_path = urlparse(url).path.rstrip("/") or "/"

    async def _on_resp(resp: Any) -> None:
        nonlocal doc_status
        try:
            rurl = str(getattr(resp, "url", "") or "")
            status = _coerce_int(getattr(resp, "status", None))
            req = getattr(resp, "request", None)
            rtype = str(getattr(req, "resource_type", "") or "").lower() if req is not None else ""
            if status is not None and _is_tiktok_hostname(rurl):
                rpath = urlparse(rurl).path.rstrip("/") or "/"
                if rtype == "document" or (doc_status is None and rpath == target_path):
                    doc_status = status
            if capture_username and "/api/user/detail/" in rurl and not captured_user:
                data = await resp.json()
                if isinstance(data, Mapping):
                    out = classify_tiktok_outcome(payload=data, proxy_used=True)
                    if out["category"] == "business_error":
                        captured_user["error"] = out["message"]
                        captured_user["_business_error"] = True
                    else:
                        parsed = _parse_user_detail_payload(data, capture_username)
                        if parsed:
                            captured_user.update(parsed)
        except Exception:
            pass

    on_fn = getattr(page, "on", None)
    rm_fn = getattr(page, "remove_listener", None)
    attached = False
    if callable(on_fn):
        try:
            on_fn("response", _on_resp)
            attached = True
        except Exception:
            attached = False
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if resp is not None:
            st = _coerce_int(getattr(resp, "status", None))
            if st is not None:
                doc_status = st
        return {"ok": True, "status": doc_status, "error": "", "url": url, "captured_user": captured_user}
    except Exception as exc:
        return {
            "ok": False,
            "status": doc_status,
            "error": str(exc),
            "url": url,
            "captured_user": captured_user,
        }
    finally:
        if attached and callable(rm_fn):
            try:
                rm_fn("response", _on_resp)
            except Exception:
                pass


def _raise_navigation_failure(nav_res: Mapping[str, Any], *, primary_note: str = "") -> None:
    status = _coerce_int(nav_res.get("status"))
    err = str(nav_res.get("error") or "").strip()
    url = str(nav_res.get("url") or "https://www.tiktok.com/")
    prefix = f"{primary_note}；" if primary_note else ""
    if status in _RISK_HTTP_STATUSES:
        raise _TikTokPageBlocked(
            f"{prefix}比特浏览器采集窗口访问 {url} 被 TikTok 拒绝 (HTTP {status})，可能是窗口代理 IP 触发风控或无头模式被拦截。",
            reason=f"http_{status}",
        )
    if status == 407:
        raise RuntimeError(
            f"{prefix}比特浏览器窗口代理认证失败 (HTTP 407)，请检查该窗口配置的代理账号与密码。"
        )
    if status in _NETWORK_HTTP_STATUSES:
        raise RuntimeError(
            f"{prefix}比特浏览器窗口代理或 TikTok 网关异常 (HTTP {status})，请检查该窗口代理节点。"
        )
    if "err_http_response_code_failure" in err.lower():
        code_hint = f"HTTP {status}" if status else "常见为 HTTP 403/429 风控拒绝或代理返回 407/5xx"
        raise _TikTokPageBlocked(
            f"{prefix}比特浏览器采集窗口访问 {url} 返回错误状态码 (ERR_HTTP_RESPONSE_CODE_FAILURE，{code_hint})。",
            reason=f"http_{status}" if status else "http_error_code",
        )
    if status is not None and status >= 400:
        raise RuntimeError(f"{prefix}比特浏览器采集窗口访问 {url} 返回 HTTP {status}")
    raise RuntimeError(f"{prefix}{err or f'访问 {url} 失败'}")


async def _acquire_warm_collector_tab(
    context: Any,
    cdp_ws_endpoint: str,
    *,
    ready_timeout: float = 15.0,
    nav_timeout_ms: int = 20000,
    cancel_event: threading.Event | None = None,
    landing_url: str = "https://www.tiktok.com/",
    fallback_url: str = "",
    capture_username: str = "",
    wait_for_sdk_when_captured: bool = True,
) -> tuple[Any, dict[str, Any]]:
    """Reuse or open one persistent tagged TikTok collector tab inside the Chromium context."""
    async with _hold_warm_tab_lock(cdp_ws_endpoint, cancel_event=cancel_event):
        existing_pages = list(getattr(context, "pages", None) or [])
        for candidate in existing_pages:
            if cancel_event and cancel_event.is_set():
                return None, {}
            is_closed_fn = getattr(candidate, "is_closed", None)
            if callable(is_closed_fn):
                try:
                    if is_closed_fn():
                        continue
                except Exception:
                    continue
            cand_url = str(getattr(candidate, "url", "") or "")
            if not _is_tiktok_hostname(cand_url):
                continue
            eval_fn = getattr(candidate, "evaluate", None)
            if not callable(eval_fn):
                continue
            try:
                is_tagged = bool(
                    await asyncio.wait_for(
                        eval_fn("() => Boolean(window.__t2yCollectorTab)"),
                        timeout=3.0,
                    )
                )
            except Exception:
                continue
            if not is_tagged:
                continue
            if _check_tiktok_url_block(cand_url) is not None:
                await _safe_close_page(candidate)
                continue
            try:
                state = await asyncio.wait_for(
                    _probe_collector_page_state(candidate, context),
                    timeout=5.0,
                )
            except Exception:
                await _safe_close_page(candidate)
                continue
            if state.get("is_captcha") or _check_tiktok_url_block(state.get("url", "")) is not None:
                await _safe_close_page(candidate)
                continue
            if state.get("sdk_patched"):
                if not state.get("ms_token_ok"):
                    try:
                        state = await _wait_for_tiktok_collector_ready(
                            candidate,
                            context,
                            timeout_seconds=min(4.0, float(ready_timeout)),
                            cancel_event=cancel_event,
                        )
                    except _TikTokPageBlocked:
                        await _safe_close_page(candidate)
                        raise
                await _silence_page_media(candidate)
                state["reused"] = True
                return candidate, state
            await _safe_close_page(candidate)

        if cancel_event and cancel_event.is_set():
            return None, {}

        page = await context.new_page()
        try:
            await _attach_heavy_resource_blocker(page)
            await _attach_media_mute_init_script(page)
            target_url = str(landing_url or "https://www.tiktok.com/").strip() or "https://www.tiktok.com/"
            alt_url = str(fallback_url or "").strip()
            primary_note = ""

            nav_res = await _goto_tiktok_with_diagnostics(
                page,
                target_url,
                timeout_ms=nav_timeout_ms,
                capture_username=capture_username,
            )
            is_http_code_err = (not nav_res["ok"]) and (
                "err_http_response_code_failure" in str(nav_res.get("error") or "").lower()
            )
            # Retry once without CDP Fetch route interception in case BitBrowser/Chromium rejects it on main doc.
            if (
                is_http_code_err
                and getattr(page, "_t2y_resource_blocker_attached", False)
                and callable(getattr(page, "unroute", None))
                and not (cancel_event and cancel_event.is_set())
            ):
                await _detach_heavy_resource_blocker(page)
                retry_res = await _goto_tiktok_with_diagnostics(
                    page,
                    target_url,
                    timeout_ms=nav_timeout_ms,
                    capture_username=capture_username,
                )
                if retry_res["ok"]:
                    nav_res = retry_res
                elif retry_res.get("status") is not None:
                    nav_res = retry_res

            # If homepage returned an HTTP error code and a profile fallback URL is provided, try it directly.
            if (
                not nav_res["ok"]
                and alt_url
                and alt_url != target_url
                and not (cancel_event and cancel_event.is_set())
                and (
                    "err_http_response_code_failure" in str(nav_res.get("error") or "").lower()
                    or _coerce_int(nav_res.get("status")) in _RISK_HTTP_STATUSES
                )
            ):
                st0 = _coerce_int(nav_res.get("status"))
                primary_note = (
                    f"首页 {target_url} 返回 HTTP {st0}"
                    if st0 is not None
                    else f"首页 {target_url} 返回 ERR_HTTP_RESPONSE_CODE_FAILURE"
                )
                nav_res = await _goto_tiktok_with_diagnostics(
                    page,
                    alt_url,
                    timeout_ms=nav_timeout_ms,
                    capture_username=capture_username,
                )
                if nav_res["ok"]:
                    nav_res["used_fallback_url"] = alt_url

            if not nav_res["ok"]:
                _raise_navigation_failure(nav_res, primary_note=primary_note)

            doc_status = _coerce_int(nav_res.get("status"))
            if doc_status is not None and doc_status in _RISK_HTTP_STATUSES:
                if alt_url and alt_url != nav_res.get("url") and not (cancel_event and cancel_event.is_set()):
                    primary_note = f"首页 {target_url} 返回 HTTP {doc_status}"
                    alt_res = await _goto_tiktok_with_diagnostics(
                        page,
                        alt_url,
                        timeout_ms=nav_timeout_ms,
                        capture_username=capture_username,
                    )
                    if not alt_res["ok"]:
                        _raise_navigation_failure(alt_res, primary_note=primary_note)
                    alt_status = _coerce_int(alt_res.get("status"))
                    if alt_status is not None and alt_status in _RISK_HTTP_STATUSES:
                        _raise_navigation_failure(alt_res, primary_note=primary_note)
                    nav_res = alt_res
                    nav_res["used_fallback_url"] = alt_url
                    doc_status = alt_status
                else:
                    _raise_navigation_failure(nav_res, primary_note=primary_note)

            if cancel_event and cancel_event.is_set():
                await _safe_close_page(page)
                return None, {}
            blocked = _check_tiktok_url_block(str(getattr(page, "url", "") or ""))
            if blocked is not None:
                raise blocked
            await _silence_page_media(page)
            eval_fn = getattr(page, "evaluate", None)
            if callable(eval_fn):
                try:
                    await eval_fn("() => { window.__t2yCollectorTab = true; }")
                except Exception:
                    pass

            # Extract user directly from landing profile page when capture_username was requested.
            landing_user: dict[str, Any] = dict(nav_res.get("captured_user") or {})
            if capture_username and not landing_user:
                content_fn = getattr(page, "content", None)
                if callable(content_fn):
                    try:
                        raw_html = await asyncio.wait_for(content_fn(), timeout=4.0)
                        if _TIKTOK_BLOCKED_HEADING.search(raw_html or ""):
                            raise _TikTokPageBlocked(
                                "TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。",
                                reason="page_blocked",
                            )
                        if _is_captcha_html(raw_html or ""):
                            raise _TikTokPageBlocked(
                                "TikTok 弹出滑块/图形验证码，请在比特浏览器采集窗口中手动完成验证或更换更干净的代理节点后重试。",
                                reason="captcha",
                            )
                        parsed_html = _parse_user_from_html(raw_html or "", structured_only=True)
                        if parsed_html and parsed_html.get("sec_uid"):
                            landing_user = parsed_html
                    except _TikTokBusinessError as biz_exc:
                        landing_user = {"error": str(biz_exc), "_business_error": True}
                    except _TikTokPageBlocked:
                        raise
                    except Exception:
                        pass

            if landing_user and not wait_for_sdk_when_captured:
                state = await _probe_collector_page_state(page, context)
            else:
                state = await _wait_for_tiktok_collector_ready(
                    page,
                    context,
                    timeout_seconds=ready_timeout,
                    cancel_event=cancel_event,
                )
            if cancel_event and cancel_event.is_set():
                await _safe_close_page(page)
                return None, {}
            state["reused"] = False
            state["http_status"] = doc_status
            state["landing_url"] = str(nav_res.get("url") or target_url)
            if primary_note:
                state["primary_note"] = primary_note
            if landing_user:
                state["landing_user"] = landing_user
            return page, state
        except Exception:
            await _safe_close_page(page)
            raise


def _build_page_base_params(meta: Mapping[str, Any]) -> dict[str, str]:
    browser_lang = str(meta.get("language") or "en-US").strip() or "en-US"
    lang_primary = browser_lang.split("-", 1)[0].split("_", 1)[0].lower() or "en"
    region = "US"
    if "-" in browser_lang:
        reg_part = browser_lang.split("-", 1)[1].split("-", 1)[0].upper()
        if len(reg_part) == 2 and reg_part.isalpha():
            region = reg_part
    params = build_base_params(
        user_agent=str(meta.get("user_agent") or DEFAULT_HEADERS["User-Agent"]),
        device_id=str(meta.get("device_id") or ""),
        region=region,
        language=lang_primary,
        browser_language=browser_lang,
        timezone=str(meta.get("timezone") or "America/Los_Angeles"),
    )
    sw = int(meta.get("screen_width") or 1920)
    sh = int(meta.get("screen_height") or 1080)
    if sw > 0:
        params["screen_width"] = str(sw)
    if sh > 0:
        params["screen_height"] = str(sh)
    return params


async def _in_page_tiktok_fetch_json(
    page: Any,
    path: str,
    params: Mapping[str, Any],
    *,
    timeout_ms: int = 10000,
) -> tuple[dict[str, Any], Any, dict[str, str]]:
    """Invoke same-origin window.fetch inside the warm tab so genuine webmssdk signs the request."""
    query = encode_browser_query((str(k), str(v)) for k, v in params.items())
    full_url = f"https://www.tiktok.com{path}?{query}" if query else f"https://www.tiktok.com{path}"
    try:
        raw = await asyncio.wait_for(
            page.evaluate(_IN_PAGE_FETCH_JS, {"url": full_url, "timeoutMs": int(timeout_ms)}),
            timeout=max(2.0, float(timeout_ms) / 1000.0 + 3.0),
        )
    except TimeoutError:
        return (
            {"ok": False, "status": 0, "url": full_url, "aborted": True, "error": "timeout"},
            None,
            {"category": "network_error", "reason": "timeout", "message": "TikTok 页内接口请求超时"},
        )
    if not isinstance(raw, Mapping):
        return {}, None, {"category": "unknown", "reason": "invalid_eval_result", "message": "页内请求返回格式异常"}
    res = dict(raw)
    if res.get("aborted"):
        return res, None, {"category": "network_error", "reason": "timeout", "message": "TikTok 页内接口请求超时"}
    if res.get("error") and not res.get("status"):
        return res, None, {"category": "network_error", "reason": "fetch_error", "message": str(res["error"])}
    text = str(res.get("text") or "")
    payload: Any = None
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except Exception:
            payload = None
    headers = {"tt_orcas_res": str(res.get("tt_orcas_res") or "")} if res.get("tt_orcas_res") else {}
    outcome = classify_tiktok_outcome(
        status_code=int(res.get("status") or 0) or None,
        headers=headers,
        payload=payload,
        body_text=text,
        final_url=str(res.get("url") or ""),
        proxy_used=True,
    )
    if outcome.get("reason") == "login_redirect":
        outcome = {
            **outcome,
            "message": "比特浏览器采集窗口自身代理 IP 触发 TikTok 强制登录跳转（请点「打开采集窗口」更换更干净节点，或在该窗口登录 1 个 TikTok 小号）",
        }
    return res, payload, outcome


def _parse_user_detail_payload(data: Mapping[str, Any], fallback_username: str) -> dict[str, Any] | None:
    ui = data.get("userInfo") or {}
    if not isinstance(ui, Mapping):
        return None
    u = ui.get("user") or {}
    st = ui.get("stats") or {}
    if not isinstance(u, Mapping):
        return None
    sec_uid = str(u.get("secUid") or "").strip()
    if not sec_uid:
        return None
    return {
        "sec_uid": sec_uid,
        "username": str(u.get("uniqueId") or fallback_username),
        "display_name": str(u.get("nickname") or ""),
        "avatar_url": str(u.get("avatarThumb") or u.get("avatarMedium") or ""),
        "video_count": int((st.get("videoCount") if isinstance(st, Mapping) else 0) or 0),
    }


def _parse_post_item_record(
    item: Mapping[str, Any],
    *,
    fallback_username: str = "",
    sec_uid: str = "",
) -> dict[str, Any] | None:
    vid = str(item.get("id") or "").strip()
    if not vid:
        return None
    _cache_item_stream_urls(dict(item))
    author_info = item.get("author") or {}
    author_uname = str(author_info.get("uniqueId") or fallback_username or "") if isinstance(author_info, Mapping) else str(fallback_username or "")
    video_info = item.get("video") or {}
    stats = item.get("stats") or {}
    return {
        "video_id": vid,
        "sec_uid": sec_uid,
        "author_username": author_uname,
        "title": str(item.get("desc") or f"TikTok Video {vid}").strip(),
        "description": str(item.get("desc") or "").strip(),
        "duration": float((video_info.get("duration") if isinstance(video_info, Mapping) else 0) or 0),
        "width": int((video_info.get("width") if isinstance(video_info, Mapping) else 0) or 0),
        "height": int((video_info.get("height") if isinstance(video_info, Mapping) else 0) or 0),
        "create_time": int(item.get("createTime") or 0),
        "play_count": int((stats.get("playCount") if isinstance(stats, Mapping) else 0) or 0),
        "digg_count": int((stats.get("diggCount") if isinstance(stats, Mapping) else 0) or 0),
        "cover_url": str(
            ((video_info.get("originCover") or video_info.get("cover")) if isinstance(video_info, Mapping) else "") or ""
        ),
        "video_url": f"https://www.tiktok.com/@{author_uname or 'user'}/video/{vid}",
    }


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
                blocked = _check_tiktok_url_block(str(getattr(page, "url", "") or ""))
                if blocked is not None:
                    raise blocked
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
                        raise _TikTokPageBlocked(
                            "TikTok 页面访问受限或账号已封禁，请在比特浏览器中检查。",
                            reason="page_blocked",
                        )
                    if _is_captcha_html(html):
                        raise _TikTokPageBlocked(
                            "TikTok 弹出滑块/图形验证码，请在比特浏览器采集窗口中手动完成验证或更换更干净的代理节点后重试。",
                            reason="captcha",
                        )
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
        if structured_only and status_code in _BUSINESS_STATUS_CODES:
            if status_code == 10222:
                raise _TikTokBusinessError(
                    "该 TikTok 账号为私密账号，无法免登录采集 (statusCode=10222)",
                    status_code=10222,
                )
            raise _TikTokBusinessError(
                f"账号不存在或已被封禁 (statusCode={status_code})",
                status_code=int(status_code),
            )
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
    raw_proxy = (norm_proxy or "").strip()
    if raw_proxy:
        candidates = [raw_proxy]
        try:
            normalized = normalize_proxy_url(raw_proxy)
            if normalized and normalized not in candidates:
                candidates.append(normalized)
        except TikTokProxyError:
            pass
        for cand in candidates:
            masked = mask_proxy_url(cand)
            if masked and masked != cand:
                out = out.replace(cand, masked)
            ytdlp_proxy = proxy_for_ytdlp(cand)
            if ytdlp_proxy and ytdlp_proxy != cand:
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

    if isinstance(exc, (httpx.TimeoutException, TimeoutError, ssl.SSLError)):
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
    deadline = time.monotonic() + timeout
    site_cookie = _site_cookie_header(cookie)

    try:
        if client is not None:
            resp = _get_tiktok_site(client, url, headers, site_cookie, deadline=deadline)
        else:
            client_kwargs = _build_httpx_client_kwargs(
                proxy_url=proxy_url,
                timeout=timeout,
                headers=headers,
                follow_redirects=False,
            )
            with httpx.Client(**client_kwargs) as own_client:
                own_client._cookies = _StatelessNoOpCookies()
                resp = _get_tiktok_site(own_client, url, headers, site_cookie, deadline=deadline)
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
    diagnostics: dict[str, Any] | None = None,
    defer_risk_errors: bool = False,
) -> dict[str, dict[str, Any]]:
    """Resolve TikTok user metadata inside BitBrowser CDP (warm in-page fetch first, full-page fallback)."""
    if not usernames or not cdp_ws_endpoint or (cancel_event and cancel_event.is_set()):
        return {}

    from playwright.async_api import async_playwright

    resolved: dict[str, dict[str, Any]] = {}
    risk_deferred: dict[str, dict[str, Any]] = {}
    hard_blocked_error = ""
    warm_network_failures = 0
    warm_risk_failures = 0
    page_timeout_count = 0

    def _has_any_success() -> bool:
        return any(bool(v.get("sec_uid")) for v in resolved.values())

    def _record(uname: str, data: dict[str, Any], *, is_risk: bool = False) -> None:
        if is_risk and defer_risk_errors:
            risk_deferred[uname] = data
            return
        resolved[uname] = data
        if on_item_done:
            on_item_done(uname, data)

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_ws_endpoint, timeout=20000)
        try:
            context = browser.contexts[0] if browser.contexts else await browser.new_context()

            # Primary Scheme A+ fast path: persistent warm single tab + in-page window.fetch JSON API.
            # On cold start, land directly on the first target profile URL so a 1-item batch finishes
            # in a single navigation without detouring through the heavy For You homepage.
            if _context_supports_warm_collector(context):
                first_uname = usernames[0]
                try:
                    warm_page, warm_meta = await _acquire_warm_collector_tab(
                        context,
                        cdp_ws_endpoint,
                        ready_timeout=10.0 if len(usernames) == 1 else 15.0,
                        nav_timeout_ms=20000,
                        cancel_event=cancel_event,
                        landing_url=f"https://www.tiktok.com/@{first_uname}",
                        capture_username=first_uname,
                        wait_for_sdk_when_captured=(len(usernames) > 1),
                    )
                    if diagnostics is not None and warm_meta:
                        diagnostics["ms_token_len"] = warm_meta.get("ms_token_len", 0)
                        diagnostics["ms_token_ok"] = bool(warm_meta.get("ms_token_ok"))
                        diagnostics["sdk_patched"] = bool(warm_meta.get("sdk_patched"))
                        diagnostics["tab_reused"] = bool(warm_meta.get("reused"))
                        if warm_meta.get("http_status") is not None:
                            diagnostics["http_status"] = warm_meta.get("http_status")

                    landing_user = warm_meta.get("landing_user") if isinstance(warm_meta, Mapping) else None
                    if isinstance(landing_user, Mapping) and (
                        landing_user.get("sec_uid") or landing_user.get("error")
                    ):
                        clean_user = {k: v for k, v in landing_user.items() if not str(k).startswith("_")}
                        _record(first_uname, clean_user)
                        if diagnostics is not None and clean_user.get("sec_uid"):
                            diagnostics["landing_hits"] = int(diagnostics.get("landing_hits", 0)) + 1

                    to_fetch = [u for u in usernames if u not in resolved]
                    if to_fetch and warm_page is not None and not (cancel_event and cancel_event.is_set()):
                        base_params = _build_page_base_params(warm_meta)
                        fetch_sem = asyncio.Semaphore(max(1, min(int(concurrency), 3, len(to_fetch))))

                        async def _fetch_one(uname: str) -> None:
                            nonlocal warm_network_failures, warm_risk_failures
                            if cancel_event and cancel_event.is_set():
                                return
                            async with fetch_sem:
                                if cancel_event and cancel_event.is_set():
                                    return
                                try:
                                    req_params = {**base_params, "secUid": "", "uniqueId": uname}
                                    _, payload, outcome = await _in_page_tiktok_fetch_json(
                                        warm_page,
                                        "/api/user/detail/",
                                        req_params,
                                        timeout_ms=10000,
                                    )
                                except Exception:
                                    warm_network_failures += 1
                                    return

                                cat = outcome.get("category", "unknown")
                                reason = outcome.get("reason", "")
                                if cat == "ok" and isinstance(payload, Mapping):
                                    parsed = _parse_user_detail_payload(payload, uname)
                                    if parsed:
                                        _record(uname, parsed)
                                        if diagnostics is not None:
                                            diagnostics["in_page_hits"] = int(diagnostics.get("in_page_hits", 0)) + 1
                                    return
                                if cat == "business_error":
                                    _record(uname, {"error": outcome.get("message") or "账号不存在或已被封禁"})
                                    return
                                if cat == "risk_control":
                                    # Soft gate (tt_orcas_res / status_-1) falls back to full-page navigation.
                                    if reason in ("tt_orcas_res", "status_-1"):
                                        return
                                    warm_risk_failures += 1
                                    if diagnostics is not None:
                                        diagnostics["outcome"] = "risk_control"
                                        diagnostics["reason"] = reason
                                        diagnostics["error"] = outcome.get("message") or "TikTok 触发风控"
                                    _record(
                                        uname,
                                        {"error": outcome.get("message") or "TikTok 触发风控"},
                                        is_risk=True,
                                    )
                                    return
                                if cat == "network_error":
                                    warm_network_failures += 1

                        await asyncio.gather(*(_fetch_one(u) for u in to_fetch))
                except _TikTokPageBlocked as exc:
                    hard_blocked_error = str(exc)
                    if diagnostics is not None:
                        diagnostics["outcome"] = "risk_control"
                        diagnostics["reason"] = getattr(exc, "reason", "") or "page_blocked"
                        diagnostics["error"] = hard_blocked_error
                    for uname in usernames:
                        if uname not in resolved:
                            _record(uname, {"error": hard_blocked_error}, is_risk=True)
                except Exception as exc:
                    warm_network_failures += 1
                    if diagnostics is not None and "outcome" not in diagnostics:
                        diagnostics["warm_error"] = str(exc)

            # Fallback full-page navigation for any soft misses (or minimal mock BrowserContexts)
            remaining = [
                u for u in usernames
                if u not in resolved
                and u not in risk_deferred
                and not hard_blocked_error
                and not (defer_risk_errors and warm_risk_failures > 0 and not _has_any_success())
            ]
            if remaining and not (cancel_event and cancel_event.is_set()):
                page_blocked_count = 0

                async def _resolve_one(uname: str) -> None:
                    nonlocal page_blocked_count, page_timeout_count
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
                            if not isinstance(data, Mapping):
                                return
                            outcome = classify_tiktok_outcome(payload=data, proxy_used=True)
                            if outcome["category"] == "business_error":
                                user["error"] = outcome["message"]
                                signal.set()
                                return
                            parsed = _parse_user_detail_payload(data, username)
                            if parsed:
                                user.update(parsed)
                                signal.set()
                        except Exception:
                            pass

                    page.on("response", _on_resp)
                    try:
                        await _attach_heavy_resource_blocker(page)
                        await _attach_media_mute_init_script(page)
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
                            _record(uname, parsed)
                    except _TikTokBusinessError as exc:
                        _record(uname, {"error": str(exc)})
                    except _TikTokPageBlocked as exc:
                        page_blocked_count += 1
                        if diagnostics is not None:
                            diagnostics["outcome"] = "risk_control"
                            diagnostics["reason"] = getattr(exc, "reason", "") or "page_blocked"
                            diagnostics["error"] = str(exc)
                        _record(uname, {"error": str(exc)}, is_risk=True)
                    except TimeoutError:
                        page_timeout_count += 1
                    except Exception:
                        # Soft miss (closed target / cancel / no secUid): leave for HTTP fallback.
                        pass
                    finally:
                        try:
                            page.remove_listener("response", _on_resp)
                        except Exception:
                            pass
                        await _safe_close_page(page)

                if len(remaining) > 1 and int(concurrency) > 1:
                    sem = asyncio.Semaphore(max(1, min(int(concurrency), 4, len(remaining))))

                    async def _bounded_resolve(uname: str) -> None:
                        if cancel_event and cancel_event.is_set():
                            return
                        async with sem:
                            if cancel_event and cancel_event.is_set():
                                return
                            await _resolve_one(uname)

                    await asyncio.gather(*(_bounded_resolve(u) for u in remaining))
                else:
                    for uname in remaining:
                        if cancel_event and cancel_event.is_set():
                            break
                        await _resolve_one(uname)

                if (
                    diagnostics is not None
                    and "outcome" not in diagnostics
                    and not _has_any_success()
                    and (page_timeout_count > 0 or warm_network_failures > 0)
                ):
                    diagnostics["outcome"] = "network_error"
                    diagnostics["error"] = "比特浏览器加载 TikTok 页面超时"
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    # If at least one user succeeded in this batch, caller will NOT fail over to another window,
    # so flush any deferred risk errors instead of dropping them into slow HTTP fallback.
    if risk_deferred and _has_any_success():
        for uname, data in risk_deferred.items():
            if uname not in resolved:
                resolved[uname] = data
                if on_item_done:
                    on_item_done(uname, data)

    if diagnostics is not None and "outcome" not in diagnostics:
        if _has_any_success():
            diagnostics["outcome"] = "ok"
        elif warm_risk_failures > 0 or risk_deferred:
            diagnostics["outcome"] = "risk_control"
        elif warm_network_failures > 0 or page_timeout_count > 0:
            diagnostics["outcome"] = "network_error"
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
    cookie = _site_cookie_header(cookie)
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
    @contextmanager
    def _borrow_client():
        if client is not None:
            yield client
            return
        client_kwargs = _build_httpx_client_kwargs(
            proxy_url=norm_proxy,
            timeout=max(0.5, _remaining()),
            headers=headers,
            follow_redirects=False,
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
                    resp = _get_tiktok_site(
                        active_client,
                        f"https://www.tiktok.com/@{username}",
                        headers, cookie, deadline=deadline,
                    )
                    if resp.status_code == 404:
                        return _failed_sec_uid_result(raw_input, username, "账号不存在 (HTTP 404)")
                    resp.raise_for_status()
                    html = resp.text or ""
                    parsed = _parse_user_from_html(html)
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
                        last_error = _login_redirect_message(bool(norm_proxy))
                    elif _is_captcha_html(html):
                        last_error = "TikTok 弹出滑块/图形验证码，请在比特浏览器采集窗口中手动完成验证或更换更干净的代理节点后重试。"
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
            options = {"proxy_url": norm_proxy, "cookie": cookie, "socket_timeout": min(rem, 8.0)}
            if cancel_event is None:
                parsed = _extract_sec_uid_via_ytdlp(username, **options)
            else:
                parsed = _run_ytdlp_cancellable(_extract_sec_uid_via_ytdlp, cancel_event, rem, username, **options)
            if parsed:
                return _success_sec_uid_result(raw_input, username, parsed)
        except Cancelled:
            return _failed_sec_uid_result(raw_input, username, "已取消")
        except Exception as exc:
            if not last_error:
                last_error = f"请求失败: {_sanitize_exc_text(str(exc), norm_proxy)}"

    return _failed_sec_uid_result(raw_input, username, last_error or "无法获取 secUid")


def _extract_sec_uid_via_ytdlp(
    username: str, *, proxy_url: str, cookie: str, socket_timeout: float,
) -> dict[str, Any] | None:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "logger": _YtdlpLogger(),
        "extract_flat": True,
        "playlistend": 3,
        "socket_timeout": socket_timeout,
        "retries": 0,
        "extractor_retries": 0,
    }
    if proxy_url:
        options["proxy"] = proxy_for_ytdlp(proxy_url)
    with _scoped_ytdlp(options, cookie) as ydl:
        info = ydl.extract_info(f"https://www.tiktok.com/@{username}", download=False)
        if isinstance(info, dict) and (sec := info.get("uploader_id") or info.get("channel_id")):
            entries = info.get("entries") or ()
            entry_count = len(entries) if isinstance(entries, (list, tuple)) else sum(
                1 for _ in itertools.islice(entries, 1000)
            )
            return {
                "username": info.get("uploader") or username, "video_count": entry_count,
                "sec_uid": str(sec), "display_name": str(info.get("title") or info.get("uploader") or ""),
            }
    return None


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
    cdp_diagnostics: dict[str, Any] | None = None,
    defer_fallback_on_cdp_failure: bool = False,
    collector_label: str = "",
    on_fallback_start: Callable[[str], None] | None = None,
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
    diag: dict[str, Any] = cdp_diagnostics if cdp_diagnostics is not None else {}
    if cdp_ws_endpoint:
        pending_usernames = list(
            dict.fromkeys(normalized[i] for i in range(len(cleaned)) if results[i] is None)
        )
        if pending_usernames:
            try:
                sig = inspect.signature(_resolve_sec_uids_via_cdp)
                if "on_item_done" in sig.parameters:
                    cdp_kwargs: dict[str, Any] = {
                        "concurrency": concurrency,
                        "cancel_event": cancel_event,
                        "on_item_done": _apply_cdp_result,
                    }
                    if "diagnostics" in sig.parameters:
                        cdp_kwargs["diagnostics"] = diag
                    if "defer_risk_errors" in sig.parameters:
                        cdp_kwargs["defer_risk_errors"] = defer_fallback_on_cdp_failure
                    cdp_map = await _await_tiktok_operation(
                        _resolve_sec_uids_via_cdp(pending_usernames, cdp_ws_endpoint, **cdp_kwargs),
                        cancel_event,
                    )
                else:
                    cdp_map = await _await_tiktok_operation(
                        _resolve_sec_uids_via_cdp(pending_usernames, cdp_ws_endpoint), cancel_event,
                    )
            except Cancelled:
                cdp_map = {}
            except Exception as exc:
                diag.setdefault("outcome", "network_error")
                diag.setdefault("error", sanitize_proxy_text(str(exc), norm_proxy))
                cdp_map = {}
            for uname, parsed in (cdp_map or {}).items():
                if parsed:
                    _apply_cdp_result(uname, parsed)

    if (
        defer_fallback_on_cdp_failure
        and not (cancel_event and cancel_event.is_set())
        and diag.get("outcome") in ("risk_control", "network_error")
        and not any(r is not None and r.get("status") == "success" for r in results)
    ):
        # Preserve already-terminal items (e.g. invalid input or 10202 business_error) by index
        # so the caller can skip re-querying them during window failover.
        diag["terminal_indices"] = [i for i, r in enumerate(results) if r is not None]
        return [
            r if r is not None else _failed_sec_uid_result(cleaned[i], normalized[i], str(diag.get("error") or "采集窗口触发风控或超时"))
            for i, r in enumerate(results)
        ]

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
        cdp_attempted = bool(cdp_ws_endpoint)
        if cdp_attempted and on_fallback_start is not None:
            try:
                on_fallback_start(_summarize_cdp_failure_short(diag))
            except Exception:
                pass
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
                        if (
                            cdp_attempted
                            and res.get("status") == "failed"
                            and res.get("error")
                            and res.get("error") != "已取消"
                        ):
                            res = dict(res)
                            res["error"] = _format_http_fallback_error(
                                str(res["error"]),
                                diag,
                                norm_proxy=norm_proxy,
                                collector_label=collector_label,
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

        if cancel_event is None:
            pool_out = await asyncio.to_thread(_run_pool)
        else:
            pool_out = await run_cancellable_thread(cancel_event, _run_pool)
        for idx, val in pool_out.items():
            results[idx] = val

    return [r for r in results if r is not None]


# ============================================================
# 3. Creator Video List Fetching
# ============================================================

def _is_deterministic_ytdlp_error(exc: BaseException) -> bool:
    """Return True when retrying yt-dlp immediately cannot succeed."""
    if isinstance(exc, TikTokProxyError):
        return True
    low = str(exc or "").lower()
    markers = (
        "unable to extract secondary user id",
        "account is private",
        "does not have any videos posted",
        "not found",
        "http error 404",
        "http error 410",
        "http error 451",
        "login required",
        "log into an account",
        "socksio",
        "unsupported url",
        "unsupported proxy",
        "不支持的代理协议",
    )
    return any(m in low for m in markers)


class _YtdlpLogger:
    def debug(self, message: str) -> None:
        pass

    info = warning = error = debug


def _ytdlp_child(sender: Any, extract: Callable[..., Any], args: tuple, kwargs: dict, proxy_url: str) -> None:
    with sender:
        try:
            result = extract(*args, **kwargs)
        except Exception as exc:
            sender.send((False, sanitize_proxy_text(str(exc), proxy_url)))
        else:
            sender.send((True, result))


def _run_ytdlp_cancellable(
    extract: Callable[..., Any], event: threading.Event, timeout: float, /, *args, **kwargs,
) -> Any:
    """Stop the blocking yt-dlp transport before returning to the operation that owns it."""
    _check_download_cancelled(event)
    deadline = time.monotonic() + timeout
    ctx = multiprocessing.get_context("spawn")
    reader, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(
        target=_ytdlp_child, args=(sender, extract, args, kwargs, kwargs.get("proxy_url", "")), daemon=True,
    )
    with reader, sender:
        process.start()
        try:
            sender.close()
            while True:
                _check_download_cancelled(event)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TikTokServiceError("yt-dlp 提取超时")
                if reader.poll(min(0.1, remaining)):
                    try:
                        ok, result = reader.recv()
                    except EOFError as exc:
                        raise TikTokServiceError("yt-dlp 提取进程提前退出") from exc
                    _check_download_cancelled(event)
                    if ok:
                        return result
                    raise TikTokServiceError(result)
        finally:
            if process.is_alive():
                process.kill()
            process.join()
            process.close()


def _extract_via_ytdlp(
    username: str,
    sec_uid: str,
    count: int,
    proxy_url: str = "",
    cookie: str = "",
    *,
    stop_before_time: int | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    if cancel_event is not None:
        return _run_ytdlp_cancellable(
            _extract_via_ytdlp, cancel_event, 45.0, username, sec_uid, count,
            proxy_url=proxy_url, cookie=cookie, stop_before_time=stop_before_time,
        )
    clean_sec_uid = (sec_uid or "").strip()
    clean_username = (username or "").strip().lstrip("@")
    # Verified against installed yt_dlp.extractor.tiktok.TikTokUserIE._real_extract:
    # tiktokuser:<sec_uid> skips _download_webpage completely when sec_uid matches MS4wLjABAAAA[\w-]{64}.
    if clean_sec_uid and _YTDLP_SEC_UID_RE.fullmatch(clean_sec_uid):
        target_url = f"tiktokuser:{clean_sec_uid}"
    elif clean_username:
        target_url = f"https://www.tiktok.com/@{clean_username}"
    else:
        target_url = f"https://www.tiktok.com/user/{clean_sec_uid}"
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "logger": _YtdlpLogger(),
        "extract_flat": True,
        "playlistend": count if stop_before_time is None else min(count, 35),
        "socket_timeout": 25,
        "extractor_retries": 1,
    }
    norm_proxy = normalize_proxy_url(proxy_url) if (proxy_url and proxy_url.strip()) else ""
    if norm_proxy:
        validate_proxy_runtime(norm_proxy)
        ydl_opts["proxy"] = proxy_for_ytdlp(norm_proxy)
    ydl_opts["http_headers"] = dict(DEFAULT_HEADERS)

    with _scoped_ytdlp(ydl_opts, cookie) as ydl:
        info = ydl.extract_info(target_url, download=False)
        if not isinstance(info, dict) or info.get("entries") is None:
            raise TikTokServiceError("yt-dlp 未返回有效的作品列表")
        entries = info["entries"]
        videos: list[dict[str, Any]] = []
        invalid = False
        for entry in entries:
            if not isinstance(entry, dict):
                invalid = True
                continue
            vid = str(entry.get("id") or "").strip()
            if not vid:
                invalid = True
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
        # The extractor's generator can end on a malformed upstream envelope and
        # its timestamp-based cursor can omit other videos in the same second.
        if not videos:
            raise TikTokServiceError("yt-dlp 返回空列表，无法确认 TikTok 是否确实没有作品")
        return CreatorVideoResults(
            videos,
            complete=stop_before_time is None and not invalid,
            reason="yt-dlp 无法确认连续分页及结束位置",
        )


class CreatorVideoResults(list[dict[str, Any]]):
    """List-compatible collection result carrying coverage of the unfiltered source."""

    def __init__(
        self,
        videos: list[dict[str, Any]],
        *,
        raw_videos: list[dict[str, Any]] | None = None,
        complete: bool = False,
        exhausted: bool = False,
        reached_boundary: bool = False,
        reason: str = "",
    ):
        super().__init__(videos)
        self.raw_videos = list(videos if raw_videos is None else raw_videos)
        self.complete = complete
        self.exhausted = exhausted
        self.reached_boundary = reached_boundary
        self.reason = reason


_MAX_CREATOR_PAGES = 32
_SIGNED_SCAN_SECONDS = 50.0
_WARM_SCAN_SECONDS = 45.0


class _CreatorScan:
    def __init__(self, username: str, sec_uid: str, count: int, stop_before_time: int | None):
        self.username = username
        self.sec_uid = sec_uid
        self.count = count
        self.stop_before_time = stop_before_time
        self.videos: list[dict[str, Any]] = []
        self.seen_ids: set[str] = set()
        self.seen_cursors = {"0"}
        self.cursor = "0"
        self.exhausted = False
        self.reached_boundary = False
        self.reason = ""
        self.last_non_pinned_timestamp: int | None = None

    @property
    def filled(self) -> bool:
        return len(self.videos) >= self.count

    @property
    def finished(self) -> bool:
        return bool(self.reason or self.exhausted or self.reached_boundary or self.filled)

    def fail(self, reason: str) -> None:
        if not self.reason and not (self.exhausted or self.reached_boundary):
            self.reason = reason

    def consume(self, data: Mapping[str, Any], *, require_cursor: bool = True) -> None:
        if self.finished:
            return
        status = _coerce_int(data.get("statusCode", data.get("status_code")))
        has_more = data.get("hasMore")
        if type(has_more) not in (bool, int) or has_more not in (0, 1):
            self.fail("TikTok 分页缺少有效的 hasMore 字段")
            return
        items = data.get("itemList")
        if items is None and status == 0 and not has_more:
            items = []
        if not isinstance(items, list):
            self.fail("TikTok 分页缺少有效的 itemList 字段")
            return
        if status not in (None, 0):
            self.fail(f"TikTok 分页失败 (statusCode={status})")
            return

        pinned_ids = data.get("pinnedItemIds")
        pinned = {str(vid) for vid in pinned_ids} if isinstance(pinned_ids, list) else set()
        page_start = len(self.videos)
        last_timestamp = None
        for item in items:
            if isinstance(item, Mapping):
                try:
                    record = _parse_post_item_record(item, fallback_username=self.username, sec_uid=self.sec_uid)
                except (AttributeError, TypeError, ValueError, OverflowError):
                    record = None
            else:
                record = None
            if record is None:
                self.fail("TikTok 分页包含无法识别的作品")
                continue
            vid = record["video_id"]
            if vid in self.seen_ids:
                continue
            self.seen_ids.add(vid)
            self.videos.append(record)
            if self.stop_before_time is not None:
                timestamp = record["create_time"]
                if timestamp <= 0:
                    self.fail("TikTok 作品创建时间缺失，无法确认已补齐")
                elif vid not in pinned and not item.get("isPinnedItem") and not item.get("isPinned"):
                    # A chronological watermark is only provable through monotonically
                    # older unpinned records; equal timestamps can contain distinct IDs.
                    if self.last_non_pinned_timestamp is not None and timestamp > self.last_non_pinned_timestamp:
                        self.fail("TikTok 分页时间顺序异常，无法确认已补齐")
                    self.last_non_pinned_timestamp = timestamp
                    last_timestamp = timestamp

        if self.reason:
            return
        if not has_more:
            self.exhausted = True
            return
        if len(self.videos) == page_start:
            self.fail("TikTok 分页没有返回新的作品")
            return
        if require_cursor:
            next_cursor = str(data.get("cursor") or "")
            if not next_cursor or next_cursor in self.seen_cursors:
                self.fail("TikTok 分页游标缺失或重复")
                return
            self.seen_cursors.add(next_cursor)
            self.cursor = next_cursor
        if self.stop_before_time is not None and last_timestamp is not None:
            self.reached_boundary = last_timestamp < self.stop_before_time

    def result(self) -> CreatorVideoResults:
        complete = not self.reason and (
            self.exhausted or self.reached_boundary or (self.stop_before_time is None and self.filled)
        )
        return CreatorVideoResults(
            self.videos if self.stop_before_time is not None else self.videos[:self.count],
            complete=complete,
            exhausted=self.exhausted,
            reached_boundary=self.reached_boundary,
            reason=self.reason or ("" if complete else "TikTok 分页预算用尽，尚未补齐作品"),
        )


def _extract_via_web_api(
    username: str,
    sec_uid: str,
    count: int,
    proxy_url: str = "",
    cookie: str = "",
    *,
    user_agent: str = "",
    device_id: str = "",
    stop_before_time: int | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Fetch creator post list via DTK pure-Python signed ``/api/post/item_list/``."""
    if not sec_uid:
        raise TikTokServiceError("签名分页缺少博主 secUid")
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
    site_cookie = _site_cookie_header(cookie)
    norm_proxy = normalize_proxy_url(proxy_url) if (proxy_url and proxy_url.strip()) else ""
    if norm_proxy:
        validate_proxy_runtime(norm_proxy)
    client_kwargs = _build_httpx_client_kwargs(
        proxy_url=norm_proxy,
        timeout=20.0,
        headers=headers,
        follow_redirects=False,
    )

    scan = _CreatorScan(username, sec_uid, count, stop_before_time)
    base_p = build_base_params(user_agent=ua, device_id=dev_id)

    async def request_pages() -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SIGNED_SCAN_SECONDS
        async with httpx.AsyncClient(**client_kwargs) as client:
            if hasattr(client, "_cookies"):
                client._cookies = _StatelessNoOpCookies()
            async with asyncio.timeout_at(deadline):
                for seq in range(1, _MAX_CREATOR_PAGES + 1):
                    if scan.finished:
                        return
                    batch = min(35, count - len(scan.videos))
                    params = {
                        **base_p,
                        "secUid": sec_uid,
                        "cursor": scan.cursor,
                        "count": str(batch),
                        "coverFormat": "2",
                        "needPinnedItemIds": "true",
                        "locate_item_id": "",
                        "post_item_list_request_type": "0",
                    }
                    signed_query = sign_tiktok_web_query(params, ua, ms_token=ms_token, sequence=seq)
                    response = await _get_tiktok_site_async(
                        client, f"https://www.tiktok.com/api/post/item_list/?{signed_query}",
                        headers, site_cookie, deadline=deadline,
                    )
                    raw_text = response.text or ""
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    outcome = classify_tiktok_outcome(
                        status_code=response.status_code, headers=response.headers, payload=payload,
                        body_text=raw_text, final_url=str(response.url or ""), proxy_used=bool(norm_proxy),
                    )
                    if outcome["category"] == "business_error" and not scan.videos:
                        raise _TikTokBusinessError(outcome["message"])
                    if outcome["category"] != "ok" or not isinstance(payload, Mapping):
                        scan.fail(outcome.get("message") or "TikTok 签名分页未返回有效数据")
                        return
                    scan.consume(payload)
                    if not scan.finished and seq < _MAX_CREATOR_PAGES:
                        await asyncio.sleep(random.uniform(0.4, 0.9))

    try:
        asyncio.run(_await_tiktok_operation(request_pages(), cancel_event))
    except _TikTokBusinessError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        scan.fail("TikTok 签名分页超时")
    except (httpx.HTTPError, TikTokServiceError) as exc:
        scan.fail(sanitize_proxy_text(str(exc), norm_proxy))
    result = scan.result()
    if not result.complete and not result:
        raise TikTokServiceError(result.reason)
    return result


def shorts_eligibility_error(
    video: Mapping[str, Any], *, max_duration: float, vertical_only: bool, verify_upload: bool = False,
) -> str | None:
    """Treat unknown metadata as ineligible whenever that property is required."""
    if verify_upload:
        max_duration = min(max_duration, 180.0) if max_duration > 0 else 180.0
    if max_duration > 0:
        try:
            duration = float(video.get("duration") or 0)
        except (TypeError, ValueError, OverflowError):
            duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            return "视频时长未知，无法确认是否符合 Shorts 发布要求"
        if duration > max_duration:
            return f"视频时长超过 Shorts 上限 {max_duration:g} 秒"
    if vertical_only or verify_upload:
        width = _coerce_int(video.get("width")) or 0
        height = _coerce_int(video.get("height")) or 0
        if width <= 0 or height <= 0:
            return "视频尺寸未知，无法确认是否符合 Shorts 发布要求"
        aspect = video.get("display_aspect_ratio", width / height) if verify_upload else width / height
        if not isinstance(aspect, (float, int)) or not math.isfinite(aspect) or aspect <= 0:
            return "视频显示比例未知，无法确认是否符合 Shorts 发布要求"
        if vertical_only and aspect >= 1:
            return "仅允许竖屏视频（高度必须大于宽度）"
        if aspect > 1:
            return "Shorts 发布要求竖屏或方形视频"
    return None


def filter_shorts_videos(
    videos: list[dict[str, Any]],
    *,
    max_duration: float = 180.0,
    vertical_only: bool = False,
) -> list[dict[str, Any]]:
    return [
        video for video in videos
        if shorts_eligibility_error(video, max_duration=max_duration, vertical_only=vertical_only) is None
    ]


async def _extract_via_playwright_cdp_page(
    context: Any,
    username: str,
    sec_uid: str,
    count: int,
    *,
    ready_timeout: float = 25.0,
    stop_before_time: int | None = None,
) -> list[dict[str, Any]]:
    """Fallback full-page navigation & response capture inside BitBrowser CDP."""
    target_url = f"https://www.tiktok.com/@{username}" if username else f"https://www.tiktok.com/user/{sec_uid}"
    captured_signal = asyncio.Event()
    scan = _CreatorScan(username, sec_uid, count, stop_before_time)
    matched_responses = 0

    page = await context.new_page()
    try:
        async def _on_response(resp: Any) -> None:
            nonlocal matched_responses
            url = str(resp.url or "")
            if scan.finished or not _is_tiktok_site_url(url) or urlsplit(url).path != "/api/post/item_list/":
                return
            query = parse_qs(urlsplit(url).query)
            response_sec_uid = query.get("secUid", [""])[0]
            if sec_uid and (response_sec_uid or stop_before_time is not None) and response_sec_uid != sec_uid:
                return
            response_cursor = query.get("cursor", [""])[0]
            if stop_before_time is not None and not response_cursor:
                scan.fail("TikTok 页面采集响应缺少分页游标，无法确认已补齐")
                captured_signal.set()
                return
            if response_cursor and response_cursor != scan.cursor:
                return
            try:
                data = await resp.json()
                outcome = classify_tiktok_outcome(
                    status_code=getattr(resp, "status", 200), payload=data, final_url=url,
                    headers=getattr(resp, "headers", {}), proxy_used=True,
                )
                if outcome["category"] != "ok" or not isinstance(data, Mapping):
                    scan.fail(outcome.get("message") or "TikTok 页面分页响应无效")
                elif not response_cursor or response_cursor == scan.cursor:
                    matched_responses += 1
                    scan.consume(data, require_cursor=bool(response_cursor))
            except Exception:
                scan.fail("TikTok 页面分页响应无效")
            finally:
                captured_signal.set()

        page.on("response", _on_response)
        await _attach_heavy_resource_blocker(page)
        await _attach_media_mute_init_script(page)
        await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        await _wait_for_tiktok_page_ready(page, captured_signal, timeout_seconds=ready_timeout)
        try:
            for _ in range(min(_MAX_CREATOR_PAGES, count // 15 + 3)):
                if scan.finished or matched_responses >= _MAX_CREATOR_PAGES:
                    break
                await page.mouse.wheel(0, 2400)
                await asyncio.sleep(1.5)
        except Exception:
            scan.fail("TikTok 页面滚动时中断")
        result = scan.result()
        if not result.complete and not result:
            raise TikTokServiceError(scan.reason or "TikTok 页面未返回有效的作品列表")
        return result
    finally:
        await _safe_close_page(page)


async def _extract_via_warm_in_page_fetch(
    context: Any,
    cdp_ws_endpoint: str,
    username: str,
    sec_uid: str,
    count: int,
    *,
    stop_before_time: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Fetch creator videos via same-origin window.fetch on the persistent warm collector tab.

    Returns ``(handled, videos)``. When ``handled`` is False, callers should fall back to
    full-page navigation. Explicit business/risk blocks raise ``_TikTokBusinessError`` /
    ``_TikTokPageBlocked``.
    """
    clean_u = (username or "").strip().lstrip("@")
    warm_page, warm_meta = await _acquire_warm_collector_tab(
        context,
        cdp_ws_endpoint,
        ready_timeout=15.0,
        nav_timeout_ms=20000,
        landing_url="https://www.tiktok.com/",
        fallback_url=f"https://www.tiktok.com/@{clean_u}" if clean_u else "",
    )
    if warm_page is None:
        return False, []

    base_params = _build_page_base_params(warm_meta)
    resolved_sec_uid = (sec_uid or "").strip()
    resolved_username = (username or "").strip().lstrip("@")

    if not resolved_sec_uid and resolved_username:
        _, detail_payload, detail_outcome = await _in_page_tiktok_fetch_json(
            warm_page,
            "/api/user/detail/",
            {**base_params, "secUid": "", "uniqueId": resolved_username},
            timeout_ms=10000,
        )
        cat = detail_outcome.get("category", "unknown")
        reason = detail_outcome.get("reason", "")
        if cat == "business_error":
            raise _TikTokBusinessError(detail_outcome.get("message") or "账号不存在或已被封禁")
        if cat == "risk_control" and reason not in ("tt_orcas_res", "status_-1"):
            raise _TikTokPageBlocked(
                detail_outcome.get("message") or "TikTok 触发风控或登录验证",
                reason=reason,
            )
        if cat == "ok" and isinstance(detail_payload, Mapping):
            parsed = _parse_user_detail_payload(detail_payload, resolved_username)
            if parsed and parsed.get("sec_uid"):
                resolved_sec_uid = parsed["sec_uid"]
                resolved_username = parsed.get("username") or resolved_username
        if not resolved_sec_uid:
            return False, []

    if not resolved_sec_uid:
        return False, []

    scan = _CreatorScan(resolved_username, resolved_sec_uid, count, stop_before_time)
    try:
        async with asyncio.timeout(_WARM_SCAN_SECONDS):
            for page_idx in range(_MAX_CREATOR_PAGES):
                if scan.finished:
                    break
                params = {
                    **base_params,
                    "secUid": resolved_sec_uid,
                    "cursor": scan.cursor,
                    "count": str(min(35, count - len(scan.videos))),
                    "coverFormat": "2",
                    "needPinnedItemIds": "true",
                    "locate_item_id": "",
                    "post_item_list_request_type": "0",
                }
                _, payload, outcome = await _in_page_tiktok_fetch_json(
                    warm_page, "/api/post/item_list/", params, timeout_ms=12000,
                )
                cat = outcome.get("category", "unknown")
                reason = outcome.get("reason", "")
                if not scan.videos:
                    if cat == "business_error":
                        raise _TikTokBusinessError(outcome.get("message") or "账号不存在或已被封禁")
                    if cat == "risk_control" and reason not in ("tt_orcas_res", "status_-1"):
                        raise _TikTokPageBlocked(
                            outcome.get("message") or "TikTok 触发风控或登录验证", reason=reason,
                        )
                if cat != "ok" or not isinstance(payload, Mapping):
                    scan.fail(outcome.get("message") or "TikTok 页内分页响应无效")
                    break
                scan.consume(payload)
                if not scan.finished and page_idx + 1 < _MAX_CREATOR_PAGES:
                    await asyncio.sleep(random.uniform(0.25, 0.55))
    except TimeoutError:
        scan.fail("TikTok 页内分页超时")
    except (_TikTokBusinessError, _TikTokPageBlocked):
        raise
    except Exception:
        scan.fail("TikTok 页内分页中断")
    result = scan.result()
    return bool(result or result.complete), result


def _extract_via_playwright_cdp(
    username: str,
    sec_uid: str,
    count: int,
    cdp_ws_endpoint: str,
    *,
    stop_before_time: int | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Fetch creator videos inside BitBrowser CDP (warm in-page fetch first, full-page fallback)."""
    if not cdp_ws_endpoint:
        return []

    async def _run() -> list[dict[str, Any]]:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_ws_endpoint, timeout=20000)
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                if _context_supports_warm_collector(context):
                    try:
                        handled, items = await _extract_via_warm_in_page_fetch(
                            context, cdp_ws_endpoint, username, sec_uid, count, stop_before_time=stop_before_time,
                        )
                        if handled:
                            return items
                    except (_TikTokPageBlocked, _TikTokBusinessError):
                        raise
                    except Exception:
                        # Soft failure during warm in-page fetch; fall through to full-page navigation.
                        pass
                return await _extract_via_playwright_cdp_page(
                    context, username, sec_uid, count, ready_timeout=25.0, stop_before_time=stop_before_time,
                )
            finally:
                try:
                    await asyncio.wait_for(browser.close(), timeout=2)
                except Exception:
                    pass

    return asyncio.run(_await_tiktok_operation(_run(), cancel_event))


def _dedupe_error_messages(errors: list[str], proxy_url: str = "") -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for err in errors:
        clean = sanitize_proxy_text(str(err or "").strip(), proxy_url)
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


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
    stop_before_time: int | None = None,
    cancel_event: threading.Event | None = None,
) -> CreatorVideoResults:
    """Fetch creator videos before applying the Shorts eligibility filters."""
    errors: list[str] = []
    best_partial: CreatorVideoResults | None = None
    legacy_empty = False
    scan_kwargs = {} if stop_before_time is None else {"stop_before_time": stop_before_time}
    if cancel_event is not None:
        scan_kwargs["cancel_event"] = cancel_event
    channels: list[tuple[str, Callable[[], list[dict[str, Any]]]]] = []

    if cdp_ws_endpoint:
        channels.append(("playwright_cdp", lambda: _extract_via_playwright_cdp(
            username, sec_uid, count, cdp_ws_endpoint, **scan_kwargs,
        )))

    def web_api() -> list[dict[str, Any]]:
        return _extract_via_web_api(
            username, sec_uid, count, proxy_url=proxy_url, cookie=cookie,
            user_agent=user_agent, device_id=device_id, **scan_kwargs,
        )

    prefer_web_api = bool(sec_uid and (_site_cookie_header(cookie) or stop_before_time is not None))
    if prefer_web_api:
        channels.append(("web_api", web_api))
    channels.append(("yt-dlp", lambda: _extract_via_ytdlp(
        username, sec_uid, count, proxy_url=proxy_url, cookie=cookie, **scan_kwargs,
    )))
    if sec_uid and not prefer_web_api:
        channels.append(("web_api", web_api))

    for source, collect in channels:
        for attempt in range(2 if source == "yt-dlp" else 1):
            _check_download_cancelled(cancel_event)
            try:
                videos = collect()
                _check_download_cancelled(cancel_event)
            except Cancelled:
                raise
            except (_TikTokPageBlocked, _TikTokBusinessError):
                if best_partial is None:
                    raise
                break
            except Exception as exc:
                errors.append(f"{source}: {sanitize_proxy_text(str(exc), proxy_url)}")
                if source != "yt-dlp" or _is_deterministic_ytdlp_error(exc):
                    break
                if attempt == 0:
                    delay = random.uniform(0.5, 1.2)
                    if cancel_event is None:
                        time.sleep(delay)
                    elif cancel_event.wait(delay):
                        _check_download_cancelled(cancel_event)
                continue

            if not isinstance(videos, CreatorVideoResults):
                # Existing integrations may inject extractors returning plain lists.
                if videos:
                    return CreatorVideoResults(videos, complete=True, exhausted=True)
                legacy_empty = True
                break
            if videos.complete:
                if videos or best_partial is None:
                    return videos
                errors.append(f"{source}: 空结果与其他通道已观测作品冲突")
                break
            errors.append(f"{source}: {videos.reason}")
            if videos and (best_partial is None or len(videos) > len(best_partial)):
                best_partial = videos
            break

    if best_partial is not None:
        best_partial.reason = " ; ".join(_dedupe_error_messages(errors, proxy_url))
        return best_partial
    if legacy_empty and not errors:
        return CreatorVideoResults([], complete=True, exhausted=True)
    raise TikTokServiceError("获取博主作品列表失败: " + " ; ".join(_dedupe_error_messages(errors, proxy_url)))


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
    stop_before_time: int | None = None,
    cancel_event: threading.Event | None = None,
) -> CreatorVideoResults:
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
        stop_before_time=stop_before_time,
        **({"cancel_event": cancel_event} if cancel_event is not None else {}),
    )
    filtered = filter_shorts_videos(videos, max_duration=max_duration, vertical_only=vertical_only)
    if not isinstance(videos, CreatorVideoResults):
        return CreatorVideoResults(filtered, raw_videos=videos, complete=True, exhausted=True)
    return CreatorVideoResults(
        filtered, raw_videos=videos.raw_videos, complete=videos.complete, exhausted=videos.exhausted,
        reached_boundary=videos.reached_boundary, reason=videos.reason,
    )


# ============================================================
# 4. Watermark-Free Single Video Download + FFprobe Integrity Check
# ============================================================

def _check_download_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event and cancel_event.is_set():
        raise Cancelled("TikTok 操作已取消")


async def _await_tiktok_operation(work: Any, event: threading.Event | None) -> Any:
    return await wait_with_cancel_event(work, event, lambda: _check_download_cancelled(event))


def _valid_media_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in ("http", "https") and bool(parts.hostname)
            and parts.username is None and parts.password is None
            and not any(ord(ch) <= 32 or ch == "\\" for ch in url)
        )
    except ValueError:
        return False


async def _stream_media_to_file(
    url: str,
    path: Path,
    *,
    proxy_url: str,
    cancel_event: threading.Event | None,
    progress_cb: Callable[[float, str], None] | None = None,
    user_agent: str = "",
    deadline: float | None = None,
) -> None:
    """Stream one candidate with a dedicated cookie-free HTTP client."""
    headers = {**DEFAULT_HEADERS, "Accept": "*/*", "Accept-Encoding": "identity"}
    if user_agent and all(32 <= ord(ch) < 127 for ch in user_agent):
        headers["User-Agent"] = user_agent
    client_kwargs = _build_httpx_client_kwargs(
        proxy_url=proxy_url, timeout=30.0, headers=headers, follow_redirects=False,
    )

    async def transfer() -> None:
        nonlocal url
        limit = time.monotonic() + 90.0
        if deadline is not None:
            limit = min(deadline, limit)
        async with asyncio.timeout(limit - time.monotonic()), httpx.AsyncClient(**client_kwargs) as client:
            client._cookies = _StatelessNoOpCookies()
            for _ in range(9):
                if not _valid_media_url(url):
                    raise MediaError("无效的视频流地址。")
                async with client.stream("GET", url, follow_redirects=False) as response:
                    if response.status_code in _REDIRECT_CODES:
                        location = response.headers.get("location")
                        if not location:
                            raise MediaError("视频流重定向缺少目标地址。")
                        url = urljoin(url, location)
                        continue
                    response.raise_for_status()
                    if response.status_code not in (200, 206):
                        raise MediaError("视频流返回了无效的 HTTP 状态。")
                    content_type = response.headers.get("content-type", "").lower()
                    if "html" in content_type or content_type.startswith("text/"):
                        raise MediaError("视频流返回了网页或文本。")
                    if response.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
                        raise MediaError("视频流返回了意外的压缩编码。")
                    raw_length = response.headers.get("content-length", "")
                    expected = int(raw_length) if raw_length.isdigit() else 0
                    if expected > MAX_BYTES:
                        raise MediaError("下载体积超过 256 MiB 上限。")
                    received = 0
                    with path.open("wb") as file:
                        async for chunk in response.aiter_raw():
                            _check_download_cancelled(cancel_event)
                            received += len(chunk)
                            if received > MAX_BYTES:
                                raise MediaError("下载体积超过 256 MiB 上限。")
                            file.write(chunk)
                            if progress_cb and expected:
                                pct = 10.0 + (received / expected) * 80.0
                                progress_cb(round(min(90.0, pct), 1), f"下载中 {received // 1024} KB")
                    if received < 16 * 1024 or not _is_full_http_body(response.status_code, response.headers, received):
                        raise MediaError(f"视频流下载不完整（已接收 {received} 字节，预期 {expected} 字节）。")
                    return
            raise MediaError("视频流重定向次数过多。")

    await _await_tiktok_operation(transfer(), cancel_event)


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
    proxy_url: str = "",
    custom_ffmpeg_path: str = "",
    ffprobe_exe: str | None = None,
    verified_meta_out: dict[str, Any] | None = None,
) -> str:
    """Download watermark-free MP4 using BitBrowser CDP (cached stream, single video page, or profile intercept)."""
    if not cdp_ws_endpoint:
        return ""

    cancel_event = cancel_event or threading.Event()
    author = normalize_tiktok_username(video_url)
    deadline = time.monotonic() + 120.0

    def remaining_seconds() -> float:
        _check_download_cancelled(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("TikTok 浏览器下载通道超时")
        return remaining

    async def _run() -> str:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_ws_endpoint, timeout=min(20000, remaining_seconds() * 1000))
            try:
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                tried_urls: set[str] = set()

                async def _try_urls(urls: list[str]) -> bool:
                    for u in urls:
                        remaining_seconds()
                        if u in tried_urls:
                            continue
                        if len(tried_urls) >= 12:
                            break
                        tried_urls.add(u)
                        try:
                            await _stream_media_to_file(
                                u, tmp_path, proxy_url=proxy_url, cancel_event=cancel_event, deadline=deadline,
                            )
                            meta = await run_cancellable_thread(
                                cancel_event,
                                verify_video_integrity, tmp_path, ffprobe_exe=ffprobe_exe,
                                custom_ffmpeg_path=custom_ffmpeg_path, cancel_event=cancel_event, deadline=deadline,
                            )
                            if verified_meta_out is not None:
                                verified_meta_out.update(meta)
                        except (Cancelled, MissingFFprobe):
                            tmp_path.unlink(missing_ok=True)
                            raise
                        except Exception:
                            tmp_path.unlink(missing_ok=True)
                            continue
                        return True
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
                        if not _is_tiktok_site_url(u) or urlsplit(u).path not in (
                            "/api/post/item_list/", "/api/item/detail/",
                        ):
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
                    await _attach_heavy_resource_blocker(page)
                    await _attach_media_mute_init_script(page)

                    async def _goto_with_blocker_fallback(target_url: str) -> None:
                        try:
                            await page.goto(
                                target_url, wait_until="domcontentloaded", timeout=min(30000, remaining_seconds() * 1000),
                            )
                        except Exception as exc:
                            if (
                                "err_http_response_code_failure" in str(exc).lower()
                                and getattr(page, "_t2y_resource_blocker_attached", False)
                                and callable(getattr(page, "unroute", None))
                                and not (cancel_event and cancel_event.is_set())
                            ):
                                await _detach_heavy_resource_blocker(page)
                                await page.goto(
                                    target_url, wait_until="domcontentloaded", timeout=min(30000, remaining_seconds() * 1000),
                                )
                            else:
                                raise
                        await _silence_page_media(page)

                    # 2a) Direct single-video URL (works even for older backlog videos far down the profile!)
                    if _is_tiktok_credential_url(video_url) and "/video/" in video_url:
                        try:
                            await _goto_with_blocker_fallback(video_url)
                            html = await _wait_for_tiktok_page_ready(
                                page, captured_signal, timeout_seconds=min(15.0, remaining_seconds()),
                                cancel_event=cancel_event,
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
                        await _goto_with_blocker_fallback(probe_url)
                        await _wait_for_tiktok_page_ready(
                            page, captured_signal, timeout_seconds=min(25.0, remaining_seconds()),
                            cancel_event=cancel_event,
                        )
                        for step in range(20):
                            if found_urls:
                                break
                            remaining_seconds()
                            if step in (3, 6, 9, 12, 15, 18):
                                try:
                                    await page.mouse.wheel(0, 2800)
                                except Exception:
                                    pass
                            await asyncio.sleep(0.75)
                finally:
                    await _safe_close_page(page)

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
                    await asyncio.wait_for(browser.close(), timeout=2)
                except Exception:
                    pass

    return asyncio.run(_await_tiktok_operation(_run(), cancel_event))


def has_verified_local_download(
    downloads_dir: Path,
    tiktok_video_id: str,
    *,
    custom_ffmpeg_path: str = "",
    cancel_event: threading.Event | None = None,
) -> bool:
    """Return True if a ffprobe-verified local MP4 cache already exists for tiktok_video_id."""
    target_path = expected_download_path(downloads_dir, tiktok_video_id)
    with hold_media_lease(target_path):
        _check_download_cancelled(cancel_event)
        if not target_path.is_file():
            return False
        try:
            if target_path.stat().st_size < 16 * 1024:
                return False
            verify_video_integrity(target_path, custom_ffmpeg_path=custom_ffmpeg_path, cancel_event=cancel_event)
            return True
        except Cancelled:
            raise
        except Exception:
            return False


def _extract_tiktok_playback(
    video_url: str, *, proxy_url: str, cookie: str, cdp_cookies: list[dict[str, Any]],
) -> dict[str, Any]:
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "logger": _YtdlpLogger(),
        "socket_timeout": 30,
        "http_headers": dict(DEFAULT_HEADERS),
    }
    if proxy_url:
        normalized_proxy = normalize_proxy_url(proxy_url)
        validate_proxy_runtime(normalized_proxy)
        ydl_opts["proxy"] = proxy_for_ytdlp(normalized_proxy)
    with _scoped_ytdlp(ydl_opts, cookie, cdp_cookies) as ydl:
        info = ydl.extract_info(video_url, download=False)
    if not isinstance(info, dict):
        raise MediaError("无法解析 TikTok 视频信息。")
    return playback_format(info.get("formats") or [])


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
    _check_download_cancelled(cancel_event)
    ffprobe_exe = require_ffprobe(custom_ffmpeg_path)
    downloads_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", tiktok_video_id or "video")
    target_path = expected_download_path(downloads_dir, tiktok_video_id)
    video_lock = _get_video_download_lock(safe_id)

    with _hold_download_lock(video_lock, cancel_event), hold_media_lease(target_path):
        tmp_path = downloads_dir / f"tt_{safe_id}.{os.getpid()}_{uuid.uuid4().hex[:8]}.downloading.mp4"

        # 0) Reuse already-downloaded, ffprobe-verified local MP4 so retries never hammer TikTok or re-download >50MB files
        if target_path.is_file():
            try:
                if target_path.stat().st_size >= 16 * 1024:
                    meta = verify_video_integrity(
                        target_path, ffprobe_exe=ffprobe_exe,
                        custom_ffmpeg_path=custom_ffmpeg_path, cancel_event=cancel_event,
                    )
                    if progress_cb:
                        progress_cb(100.0, "复用本地已下载无水印视频")
                    return {
                        "file_path": str(target_path),
                        "format_id": "local_cache",
                        "meta": meta,
                    }
            except Cancelled:
                raise
            except Exception:
                pass

        if video_url.startswith("http://"):
            parsed_url = urlsplit(video_url)
            video_url = parsed_url._replace(scheme="https", netloc=parsed_url.netloc.removesuffix(":80")).geturl()
        if not _is_tiktok_credential_url(video_url):
            raise MediaError("无效的 TikTok 视频地址。")

        if progress_cb:
            progress_cb(5.0, "正在解析无水印视频流...")

        chosen_format_id = ""
        cdp_cookies: list[dict[str, Any]] = []
        meta: dict[str, Any] = {}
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
                        proxy_url=proxy_url,
                        custom_ffmpeg_path=custom_ffmpeg_path,
                        ffprobe_exe=ffprobe_exe,
                        verified_meta_out=meta,
                    )
                except _TikTokPageBlocked as exc:
                    raise MediaError(str(exc)) from exc
                except MediaError:
                    raise
                except Exception:
                    chosen_format_id = ""

            # Fallback: yt-dlp playback_format() (with live BitBrowser or configured cookies!)
            if not chosen_format_id:
                _check_download_cancelled(cancel_event)
                playback_options = {"proxy_url": proxy_url, "cookie": cookie, "cdp_cookies": cdp_cookies}
                try:
                    if cancel_event is None:
                        chosen = _extract_tiktok_playback(video_url, **playback_options)
                    else:
                        chosen = _run_ytdlp_cancellable(
                            _extract_tiktok_playback, cancel_event, 45.0, video_url, **playback_options,
                        )
                except Cancelled:
                    raise
                except Exception as exc:
                    msg = str(exc)
                    if "requiring login" in msg.lower() or "login" in msg.lower():
                        raise MediaError(
                            f"TikTok 要求登录或触发风控（视频 {tiktok_video_id}），"
                            "请在比特浏览器中登录 TikTok 或在「系统设置」填写 Cookie / 更换代理后重试。"
                        ) from exc
                    raise

                chosen_format_id = str(chosen.get("format_id") or "")
                asyncio.run(_stream_media_to_file(
                    chosen["url"], tmp_path, proxy_url=proxy_url, cancel_event=cancel_event,
                    progress_cb=progress_cb, user_agent=_header_value_ci(chosen.get("http_headers"), "User-Agent"),
                ))

            if not meta:
                if progress_cb:
                    progress_cb(95.0, "正在执行 ffprobe 完整性校验...")
                meta = verify_video_integrity(
                    tmp_path, ffprobe_exe=ffprobe_exe,
                    custom_ffmpeg_path=custom_ffmpeg_path, cancel_event=cancel_event,
                )
            _check_download_cancelled(cancel_event)
            tmp_path.replace(target_path)
        finally:
            tmp_path.unlink(missing_ok=True)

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
    results: dict[str, Any] = {
        "ok": False, "proxy_url": "", "checks": {}, "category": "configuration_error", "status_code": None,
    }
    status_categories = {407: "proxy_authentication", 403: "risk_control", 429: "rate_limited"}
    messages = {
        "ok": "代理连通性正常",
        "proxy_authentication": "代理服务器要求有效的认证信息",
        "risk_control": "目标站点拒绝访问（HTTP 403），请检查出口或目标站点限制",
        "rate_limited": "目标站点限制请求频率（HTTP 429），请稍后再试",
        "network_error": "无法连接到目标站点，请检查网络或代理",
        "http_error": "目标站点返回非成功 HTTP 状态",
        "mixed": "部分或全部目标连接异常，请查看各站点检测结果",
    }
    norm_proxy = ""
    try:
        norm_proxy = normalize_proxy_url(proxy_url)
        if norm_proxy:
            results["proxy_url"] = mask_proxy_url(norm_proxy)
        client_kwargs = _build_httpx_client_kwargs(
            proxy_url=norm_proxy,
            timeout=10.0,
            headers=DEFAULT_HEADERS,
        )
    except TikTokProxyError as exc:
        results["message"] = sanitize_proxy_text(str(exc), proxy_url)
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
                error = None
                try:
                    async with asyncio.timeout(10):
                        response = await client.get(url)
                    status = response.status_code
                    category = "ok" if 200 <= status < 300 else status_categories.get(status, "http_error")
                except Exception as exc:
                    # HTTPS proxies usually report CONNECT's 407 as an exception.
                    proxy_auth = isinstance(exc, httpx.ProxyError) and bool(re.search(r"\b407\b", str(exc)))
                    status = 407 if proxy_auth else None
                    category = "proxy_authentication" if proxy_auth else "network_error"
                    error = _sanitize_exc_text(str(exc), norm_proxy) or messages[category]
                check = {
                    "ok": category == "ok", "category": category, "status_code": status,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }
                if error is not None:
                    check["error"] = error
                results["checks"][name] = check
        checks = list(results["checks"].values())
        failing = [check for check in checks if not check["ok"]]
        categories = {check["category"] for check in failing}
        codes = {check["status_code"] for check in (failing or checks)}
        category = "ok" if not categories else next(iter(categories)) if len(categories) == 1 else "mixed"
        results.update(
            ok=not failing, category=category, status_code=next(iter(codes)) if len(codes) == 1 else None,
            message=messages[category],
        )
    except Exception as exc:
        results["category"] = "network_error"
        results["message"] = f"代理配置无效或连接失败: {_sanitize_exc_text(str(exc), norm_proxy)}"
    return results


async def _probe_tiktok_http_guest_access(
    *,
    proxy_url: str = "",
    cookie: str = "",
    sample_username: str = "tiktok",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Probe whether direct/proxy HTTP can reach a TikTok profile without login wall or TLS timeout."""
    t0 = time.monotonic()
    norm_proxy = ""
    try:
        norm_proxy = normalize_proxy_url(proxy_url) if (proxy_url and proxy_url.strip()) else ""
        if norm_proxy:
            validate_proxy_runtime(norm_proxy)
    except TikTokProxyError as exc:
        return {
            "ok": False,
            "mode_used": "proxy" if (proxy_url and proxy_url.strip()) else "direct",
            "category": "network_error",
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "browser_id": "",
            "proxy_display": mask_proxy_url(proxy_url) if (proxy_url and proxy_url.strip()) else "直连",
            "ms_token_len": 0,
            "ms_token_ok": False,
            "sdk_patched": False,
            "has_ttwid": False,
            "sample_username": sample_username,
            "sample_sec_uid_found": False,
            "message": str(exc),
            "advice": "请检查代理 URL 协议与格式（支持 http://、https://、socks5://、socks5h://）及依赖是否完整。",
        }

    proxy_display = mask_proxy_url(norm_proxy) if norm_proxy else "直连"
    mode_used = "proxy" if norm_proxy else "direct"
    headers = dict(DEFAULT_HEADERS)
    site_cookie = _site_cookie_header(cookie)
    client_kwargs = _build_httpx_client_kwargs(
        proxy_url=norm_proxy,
        timeout=timeout,
        headers=headers,
        follow_redirects=False,
    )
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            if hasattr(client, "_cookies"):
                client._cookies = _StatelessNoOpCookies()
            resp = await _get_tiktok_site_async(
                client, f"https://www.tiktok.com/@{sample_username}", headers, site_cookie,
                deadline=asyncio.get_running_loop().time() + timeout,
            )
            ms = int((time.monotonic() - t0) * 1000)
            html = resp.text or ""
            outcome = classify_tiktok_outcome(
                status_code=resp.status_code,
                headers=resp.headers,
                body_text=html,
                final_url=str(resp.url or ""),
                proxy_used=bool(norm_proxy),
            )
            try:
                parsed = _parse_user_from_html(html, structured_only=True) if resp.status_code == 200 else None
            except _TikTokBusinessError as biz_exc:
                return {
                    "ok": False,
                    "mode_used": mode_used,
                    "category": "business_error",
                    "latency_ms": ms,
                    "browser_id": "",
                    "proxy_display": proxy_display,
                    "ms_token_len": 0,
                    "ms_token_ok": False,
                    "sdk_patched": False,
                    "has_ttwid": False,
                    "sample_username": sample_username,
                    "sample_sec_uid_found": False,
                    "message": str(biz_exc),
                    "advice": f"测试账号 @{sample_username} 不可访问，可换一个公开账号重试。",
                }
            found_sec = bool(parsed and parsed.get("sec_uid"))
            if found_sec and outcome["category"] != "risk_control":
                return {
                    "ok": True,
                    "mode_used": mode_used,
                    "category": "ok",
                    "latency_ms": ms,
                    "browser_id": "",
                    "proxy_display": proxy_display,
                    "ms_token_len": 0,
                    "ms_token_ok": False,
                    "sdk_patched": False,
                    "has_ttwid": False,
                    "sample_username": sample_username,
                    "sample_sec_uid_found": True,
                    "message": f"当前{'代理' if norm_proxy else '直连'}可正常免登录访问 TikTok（耗时 {ms}ms）",
                    "advice": "如需更高稳定性，建议同时保持比特浏览器运行并指定 1 个采集专用窗口。",
                }
            cat = outcome["category"]
            if cat == "risk_control":
                advice = (
                    "建议更换更干净的海外代理节点，或改用比特浏览器采集窗口（必要时在该窗口过一次滑块或登录 1 个小号）。"
                    if norm_proxy
                    else "建议配置可用海外代理，或保持比特浏览器运行以借用窗口访客会话。"
                )
            elif cat == "business_error":
                advice = f"测试账号 @{sample_username} 不可访问，可换一个公开账号重试。"
            else:
                cat = "risk_control" if resp.status_code == 200 else (cat or "unknown")
                advice = "页面未返回完整公开数据（可能触发静默风控），建议开启比特浏览器采集窗口或更换节点。"
            msg = outcome["message"] or f"未能从 @{sample_username} 页面提取 secUid (HTTP {resp.status_code})"
            return {
                "ok": False,
                "mode_used": mode_used,
                "category": cat,
                "latency_ms": ms,
                "browser_id": "",
                "proxy_display": proxy_display,
                "ms_token_len": 0,
                "ms_token_ok": False,
                "sdk_patched": False,
                "has_ttwid": False,
                "sample_username": sample_username,
                "sample_sec_uid_found": False,
                "message": sanitize_proxy_text(msg, norm_proxy),
                "advice": advice,
            }
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        msg, _ = _classify_transport_error(exc, norm_proxy)
        return {
            "ok": False,
            "mode_used": mode_used,
            "category": "network_error",
            "latency_ms": ms,
            "browser_id": "",
            "proxy_display": proxy_display,
            "ms_token_len": 0,
            "ms_token_ok": False,
            "sdk_patched": False,
            "has_ttwid": False,
            "sample_username": sample_username,
            "sample_sec_uid_found": False,
            "message": sanitize_proxy_text(msg, norm_proxy),
            "advice": "请检查代理客户端是否运行、端口是否正确，或尝试切换 socks5h:// / http:// 节点。",
        }


async def test_tiktok_collector_access(
    *,
    mode: str = "auto",
    browser_adapter: Any | None = None,
    browser_id: str = "",
    candidate_profile_ids: list[str] | None = None,
    proxy_url: str = "",
    cookie: str = "",
    sample_username: str = "tiktok",
    ready_timeout: float = 15.0,
) -> dict[str, Any]:
    """One-click readiness check for BitBrowser warm-collector session and/or HTTP proxy."""
    clean_mode = str(mode or "auto").strip().lower()
    if clean_mode not in ("auto", "bitbrowser", "proxy"):
        clean_mode = "auto"
    raw_sample = normalize_tiktok_username(sample_username)
    clean_sample = raw_sample if (raw_sample and re.fullmatch(r"[\w.-]+", raw_sample)) else "tiktok"
    preferred_bid = str(browser_id or "").strip()
    masked_proxy = mask_proxy_url(proxy_url) if (proxy_url and proxy_url.strip()) else "直连"

    if clean_mode == "proxy":
        return await _probe_tiktok_http_guest_access(
            proxy_url=proxy_url,
            cookie=cookie,
            sample_username=clean_sample,
        )

    t0 = time.monotonic()
    bit_error = ""
    selected_bid = ""
    bit_reachable = False
    if browser_adapter is not None:
        if hasattr(browser_adapter, "is_api_reachable"):
            try:
                bit_reachable = await browser_adapter.is_api_reachable(timeout=2.5)
            except Exception as exc:
                bit_error = sanitize_proxy_text(str(exc), proxy_url)
                bit_reachable = False
        else:
            bit_reachable = True

    if not bit_reachable:
        if clean_mode == "bitbrowser":
            return {
                "ok": False,
                "mode_used": "bitbrowser",
                "category": "network_error",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "browser_id": preferred_bid,
                "proxy_display": masked_proxy,
                "ms_token_len": 0,
                "ms_token_ok": False,
                "sdk_patched": False,
                "has_ttwid": False,
                "sample_username": clean_sample,
                "sample_sec_uid_found": False,
                "message": bit_error or "比特浏览器本地 API 不可达，请确认客户端已打开并登录",
                "advice": "请启动比特浏览器客户端（最小化到托盘即可），并核对系统设置中的 Host/端口（默认 127.0.0.1:54345）。",
            }
        http_res = await _probe_tiktok_http_guest_access(
            proxy_url=proxy_url,
            cookie=cookie,
            sample_username=clean_sample,
        )
        http_res["message"] = f"比特浏览器未运行，已回退检测{http_res['proxy_display']}：{http_res['message']}"
        return http_res

    def _on_err(msg: str) -> None:
        nonlocal bit_error
        bit_error = sanitize_proxy_text(msg, proxy_url)

    def _on_sel(bid: str) -> None:
        nonlocal selected_bid
        selected_bid = bid

    async with open_bitbrowser_cdp_session(
        browser_adapter,
        candidate_profile_ids=candidate_profile_ids,
        preferred_browser_id=preferred_bid,
        on_selected=_on_sel,
        on_error=_on_err,
        startup_timeout=15.0,
    ) as cdp_ws:
        if not cdp_ws:
            return {
                "ok": False,
                "mode_used": "bitbrowser",
                "category": "network_error",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "browser_id": selected_bid or preferred_bid,
                "proxy_display": "比特浏览器窗口代理",
                "ms_token_len": 0,
                "ms_token_ok": False,
                "sdk_patched": False,
                "has_ttwid": False,
                "sample_username": clean_sample,
                "sample_sec_uid_found": False,
                "message": bit_error or "未能启动或连接到可用的比特浏览器采集窗口",
                "advice": "请确认比特浏览器中至少有 1 个有效窗口环境；若指定了专用窗口，请确认该窗口未被删除。",
            }

        from playwright.async_api import async_playwright

        warm_meta: dict[str, Any] = {}
        payload: Any = None
        outcome: dict[str, str] = {"category": "unknown", "reason": "", "message": ""}
        landing_parsed: dict[str, Any] | None = None
        try:
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(cdp_ws, timeout=20000)
                try:
                    context = browser.contexts[0] if browser.contexts else await browser.new_context()
                    warm_page, warm_meta = await _acquire_warm_collector_tab(
                        context,
                        cdp_ws,
                        ready_timeout=ready_timeout,
                        nav_timeout_ms=20000,
                        landing_url="https://www.tiktok.com/",
                        fallback_url=f"https://www.tiktok.com/@{clean_sample}",
                        capture_username=clean_sample,
                    )
                    if warm_page is None:
                        raise RuntimeError("无法创建 TikTok 常驻采集标签页")
                    raw_landing_user = warm_meta.get("landing_user") if isinstance(warm_meta, Mapping) else None
                    if isinstance(raw_landing_user, Mapping) and raw_landing_user.get("sec_uid"):
                        landing_parsed = dict(raw_landing_user)
                    base_params = _build_page_base_params(warm_meta)
                    _, payload, outcome = await _in_page_tiktok_fetch_json(
                        warm_page,
                        "/api/user/detail/",
                        {**base_params, "secUid": "", "uniqueId": clean_sample},
                        timeout_ms=10000,
                    )
                finally:
                    try:
                        await browser.close()
                    except Exception:
                        pass
        except _TikTokPageBlocked as exc:
            ms = int((time.monotonic() - t0) * 1000)
            reason = getattr(exc, "reason", "") or "page_blocked"
            if reason == "captcha":
                advice = "请点击「打开采集窗口」完成一次滑块验证，或更换更干净的海外代理节点。"
            elif reason.startswith("http_"):
                advice = (
                    "该比特浏览器窗口绑定的代理 IP 被 TikTok 直接拒绝（或无头模式被拦截）。"
                    "建议点「打开采集窗口」肉眼测试能否打开 tiktok.com，或尝试更换该窗口的代理节点 / 关闭无头静默运行 / 登录 1 个 TikTok 小号。"
                )
            else:
                advice = "当前窗口代理 IP 被 TikTok 强制跳转登录页，建议更换更干净的代理节点，或点击「打开采集窗口」登录 1 个 TikTok 小号（全局共用）。"
            return {
                "ok": False,
                "mode_used": "bitbrowser",
                "category": "risk_control",
                "latency_ms": ms,
                "browser_id": selected_bid or preferred_bid,
                "proxy_display": "比特浏览器窗口代理",
                "ms_token_len": int(warm_meta.get("ms_token_len") or 0),
                "ms_token_ok": bool(warm_meta.get("ms_token_ok")),
                "sdk_patched": bool(warm_meta.get("sdk_patched")),
                "has_ttwid": bool(warm_meta.get("has_ttwid")),
                "sample_username": clean_sample,
                "sample_sec_uid_found": False,
                "message": sanitize_proxy_text(str(exc), proxy_url),
                "advice": advice,
            }
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": False,
                "mode_used": "bitbrowser",
                "category": "network_error",
                "latency_ms": ms,
                "browser_id": selected_bid or preferred_bid,
                "proxy_display": "比特浏览器窗口代理",
                "ms_token_len": int(warm_meta.get("ms_token_len") or 0),
                "ms_token_ok": bool(warm_meta.get("ms_token_ok")),
                "sdk_patched": bool(warm_meta.get("sdk_patched")),
                "has_ttwid": bool(warm_meta.get("has_ttwid")),
                "sample_username": clean_sample,
                "sample_sec_uid_found": False,
                "message": f"比特浏览器采集探测失败: {sanitize_proxy_text(str(exc), proxy_url)}",
                "advice": "请点击「打开采集窗口」检查该窗口绑定的代理节点是否连通、是否支持访问 TikTok。",
            }

        ms = int((time.monotonic() - t0) * 1000)
        ms_len = int(warm_meta.get("ms_token_len") or 0)
        ms_ok = bool(warm_meta.get("ms_token_ok"))
        sdk_patched = bool(warm_meta.get("sdk_patched"))
        has_ttwid = bool(warm_meta.get("has_ttwid"))
        primary_note = str(warm_meta.get("primary_note") or "").strip()
        parsed = _parse_user_detail_payload(payload, clean_sample) if isinstance(payload, Mapping) else None
        in_page_ok = bool(outcome.get("category") == "ok" and parsed and parsed.get("sec_uid"))
        found_sec = in_page_ok or bool(landing_parsed and landing_parsed.get("sec_uid"))
        if found_sec:
            token_note = f"msToken={ms_len}位" if ms_len else "msToken=未检出"
            clear_collector_profile_cooldown(selected_bid or preferred_bid)
            note_prefix = f"{primary_note}，但直开主页 " if primary_note else ""
            via_note = "页内 API" if in_page_ok else "主页首屏"
            return {
                "ok": True,
                "mode_used": "bitbrowser",
                "category": "ok",
                "latency_ms": ms,
                "browser_id": selected_bid or preferred_bid,
                "proxy_display": "比特浏览器窗口代理",
                "ms_token_len": ms_len,
                "ms_token_ok": ms_ok,
                "sdk_patched": sdk_patched,
                "has_ttwid": has_ttwid,
                "sample_username": clean_sample,
                "sample_sec_uid_found": True,
                "message": f"{note_prefix}比特浏览器采集通道就绪（{via_note}成功解析 @{clean_sample}，{token_note}，耗时 {ms}ms）",
                "advice": "当前窗口可直接用于全局免登录批量解析与定时轮询。"
                if (ms_ok and in_page_ok and not primary_note)
                else "主页入口可用，冷启动会自动直开目标主页；若大批量解析偶发空响应可重试或更换更干净节点。",
            }

        cat = outcome.get("category") or "unknown"
        if cat == "ok" and not found_sec:
            cat = "risk_control"
        msg = outcome.get("message") or "页内接口未返回 secUid"
        if not sdk_patched:
            advice = "页面签名脚本 (webmssdk) 尚未就绪，可能是节点加载过慢，请更换更快的代理节点后重试。"
        elif not ms_ok:
            advice = f"msToken 仅 {ms_len} 位（有效访客令牌通常 ≥{MIN_TIKTOK_MSTOKEN_LENGTH} 位），请稍后重试或更换更干净的代理节点。"
        elif cat == "risk_control":
            advice = "建议更换更干净的海外代理节点，或在该采集窗口中手动过一次滑块 / 登录 1 个 TikTok 小号（全局共用）。"
        else:
            advice = "请打开该采集窗口确认能否正常浏览 https://www.tiktok.com/。"
        return {
            "ok": False,
            "mode_used": "bitbrowser",
            "category": cat,
            "latency_ms": ms,
            "browser_id": selected_bid or preferred_bid,
            "proxy_display": "比特浏览器窗口代理",
            "ms_token_len": ms_len,
            "ms_token_ok": ms_ok,
            "sdk_patched": sdk_patched,
            "has_ttwid": has_ttwid,
            "sample_username": clean_sample,
            "sample_sec_uid_found": False,
            "message": sanitize_proxy_text(msg, proxy_url),
            "advice": advice,
        }
