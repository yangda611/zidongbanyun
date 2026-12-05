"""TikTok secUid batch resolution, creator video listing, and watermark-free MP4 download."""

from __future__ import annotations

import asyncio
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
import yt_dlp

from backend.services.dedup_engine import MediaError, verify_video_integrity

MAX_BYTES = 256 * 1024**2
MAX_PIXELS = 2_211_840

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
    if not text:
        return ""
    if "tiktok.com" in text.lower():
        if not text.startswith(("http://", "https://")):
            text = "https://" + text
        parsed = urlparse(text)
        m = re.search(r"/@([^/?#]+)", parsed.path)
        if m:
            return m.group(1).strip().lstrip("@")
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            return parts[0].strip().lstrip("@")
    return text.lstrip("@").split("?", 1)[0].split("/", 1)[0].strip()


def _parse_user_from_html(html: str) -> dict[str, Any] | None:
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


def fetch_sec_uid_single(
    raw_input: str,
    *,
    proxy_url: str = "",
    cookie: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Fetch secUid & profile metadata for a single TikTok username/URL."""
    username = normalize_tiktok_username(raw_input)
    if not username:
        return {
            "raw_input": raw_input,
            "username": "",
            "status": "failed",
            "error": "输入内容无效，无法解析用户名",
            "video_count": 0,
            "sec_uid": "",
            "display_name": "",
            "avatar_url": "",
        }

    headers = dict(DEFAULT_HEADERS)
    if cookie:
        headers["Cookie"] = cookie.strip()

    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": headers,
    }
    if proxy_url:
        client_kwargs["proxy"] = proxy_url.strip()

    last_error = ""
    for attempt in range(2):
        try:
            with httpx.Client(**client_kwargs) as client:
                resp = client.get(f"https://www.tiktok.com/@{username}")
                if resp.status_code == 404:
                    return {
                        "raw_input": raw_input,
                        "username": username,
                        "status": "failed",
                        "error": "账号不存在 (HTTP 404)",
                        "video_count": 0,
                        "sec_uid": "",
                        "display_name": "",
                        "avatar_url": "",
                    }
                resp.raise_for_status()
                parsed = _parse_user_from_html(resp.text)
                if parsed and parsed.get("sec_uid"):
                    return {
                        "raw_input": raw_input,
                        "username": parsed.get("username") or username,
                        "status": "success",
                        "error": "",
                        "video_count": int(parsed.get("video_count") or 0),
                        "sec_uid": parsed["sec_uid"],
                        "display_name": parsed.get("display_name") or "",
                        "avatar_url": parsed.get("avatar_url") or "",
                    }
                last_error = "页面未返回 secUid（可能触发 TikTok 风控，建议检查代理或填写可选 Cookie）"
        except Exception as exc:
            last_error = f"请求失败: {exc}"
        if attempt == 0:
            time.sleep(random.uniform(0.6, 1.4))

    # Fallback via yt-dlp profile metadata probe
    try:
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "playlistend": 3,
            "socket_timeout": timeout,
        }
        if proxy_url:
            ydl_opts["proxy"] = proxy_url.strip()
        if cookie:
            ydl_opts["http_headers"] = {"Cookie": cookie.strip()}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.tiktok.com/@{username}", download=False)
            if isinstance(info, dict):
                sec = info.get("uploader_id") or info.get("channel_id") or ""
                entries = info.get("entries") or []
                if sec:
                    return {
                        "raw_input": raw_input,
                        "username": info.get("uploader") or username,
                        "status": "success",
                        "error": "",
                        "video_count": len(entries),
                        "sec_uid": str(sec),
                        "display_name": str(info.get("title") or info.get("uploader") or ""),
                        "avatar_url": "",
                    }
    except Exception:
        pass

    return {
        "raw_input": raw_input,
        "username": username,
        "status": "failed",
        "error": last_error or "无法获取 secUid",
        "video_count": 0,
        "sec_uid": "",
        "display_name": "",
        "avatar_url": "",
    }


async def batch_fetch_sec_uids(
    inputs: list[str],
    *,
    proxy_url: str = "",
    cookie: str = "",
    concurrency: int = 5,
) -> list[dict[str, Any]]:
    """Concurrently resolve multiple TikTok usernames/URLs into secUids."""
    cleaned = [line.strip() for line in inputs if line and line.strip()]
    if not cleaned:
        return []
    workers = max(1, min(20, int(concurrency)))

    def _run_pool() -> list[dict[str, Any]]:
        results: list[dict[str, Any] | None] = [None] * len(cleaned)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    fetch_sec_uid_single, item, proxy_url=proxy_url, cookie=cookie
                ): idx
                for idx, item in enumerate(cleaned)
            }
            for fut in as_completed(future_map):
                idx = future_map[fut]
                try:
                    results[idx] = fut.result()
                except Exception as exc:
                    results[idx] = {
                        "raw_input": cleaned[idx],
                        "username": normalize_tiktok_username(cleaned[idx]),
                        "status": "failed",
                        "error": str(exc),
                        "video_count": 0,
                        "sec_uid": "",
                        "display_name": "",
                        "avatar_url": "",
                    }
        return [r for r in results if r is not None]

    return await asyncio.to_thread(_run_pool)


# ============================================================
# 3. Creator Video List Fetching (yt-dlp primary + TikTok Web API backup)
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
) -> list[dict[str, Any]]:
    if not sec_uid:
        return []
    headers = dict(DEFAULT_HEADERS)
    if cookie:
        headers["Cookie"] = cookie.strip()
    client_kwargs: dict[str, Any] = {"timeout": 20.0, "headers": headers, "follow_redirects": True}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url.strip()

    videos: list[dict[str, Any]] = []
    cursor = "0"
    with httpx.Client(**client_kwargs) as client:
        while len(videos) < count:
            batch = min(35, count - len(videos))
            params = {
                "aid": "1988",
                "count": str(batch),
                "cursor": cursor,
                "secUid": sec_uid,
            }
            resp = client.get("https://www.tiktok.com/api/post/item_list/", params=params)
            if resp.status_code != 200 or not resp.text.strip():
                break
            data = resp.json()
            items = data.get("itemList") or []
            if not items:
                break
            for item in items:
                vid = str(item.get("id") or "").strip()
                if not vid:
                    continue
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
            cursor = str(data.get("cursor") or "")
            if not cursor:
                break
            time.sleep(random.uniform(0.5, 1.2))
    return videos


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


def fetch_creator_videos(
    *,
    username: str = "",
    sec_uid: str = "",
    count: int = 50,
    proxy_url: str = "",
    cookie: str = "",
    max_duration: float = 180.0,
    vertical_only: bool = False,
) -> list[dict[str, Any]]:
    """Fetch creator videos using yt-dlp primary + TikTok Web API fallback with retry."""
    errors: list[str] = []
    videos: list[dict[str, Any]] = []

    # Primary: yt-dlp
    for attempt in range(2):
        try:
            videos = _extract_via_ytdlp(username, sec_uid, count, proxy_url=proxy_url, cookie=cookie)
            if videos:
                break
        except Exception as exc:
            errors.append(f"yt-dlp: {exc}")
        if attempt == 0:
            time.sleep(random.uniform(0.5, 1.2))

    # Backup: TikTok Web API
    if not videos and sec_uid:
        try:
            videos = _extract_via_web_api(username, sec_uid, count, proxy_url=proxy_url, cookie=cookie)
        except Exception as exc:
            errors.append(f"web_api: {exc}")

    if not videos and errors:
        raise TikTokServiceError("获取博主作品列表失败: " + " ; ".join(errors))

    return filter_shorts_videos(videos, max_duration=max_duration, vertical_only=vertical_only)


# ============================================================
# 4. Watermark-Free Single Video Download + FFprobe Integrity Check
# ============================================================

def download_watermark_free_video(
    video_url: str,
    tiktok_video_id: str,
    downloads_dir: Path,
    *,
    proxy_url: str = "",
    cookie: str = "",
    custom_ffmpeg_path: str = "",
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Resolve watermark-free MP4 stream using playback_format(), download, and verify with ffprobe."""
    downloads_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", tiktok_video_id or "video")
    target_path = downloads_dir / f"tt_{safe_id}.mp4"
    tmp_path = downloads_dir / f"tt_{safe_id}.downloading.mp4"

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "http_headers": dict(DEFAULT_HEADERS),
    }
    if proxy_url:
        ydl_opts["proxy"] = proxy_url.strip()
    if cookie:
        ydl_opts["http_headers"]["Cookie"] = cookie.strip()

    if progress_cb:
        progress_cb(5.0, "正在解析无水印视频流...")

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(video_url, download=False)
        if not isinstance(info, dict):
            raise MediaError("无法解析 TikTok 视频信息。")
        formats = info.get("formats") or []
        chosen = playback_format(formats)
        stream_url = chosen["url"]
        req_headers = dict(DEFAULT_HEADERS)
        req_headers.update(chosen.get("http_headers") or {})
        if cookie and "Cookie" not in req_headers:
            req_headers["Cookie"] = cookie.strip()

    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(30.0, read=120.0),
        "follow_redirects": True,
        "headers": req_headers,
    }
    if proxy_url:
        client_kwargs["proxy"] = proxy_url.strip()

    try:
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

        tmp_path.replace(target_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    if progress_cb:
        progress_cb(95.0, "正在执行 ffprobe 完整性校验...")

    meta = verify_video_integrity(target_path, custom_ffmpeg_path=custom_ffmpeg_path)
    if progress_cb:
        progress_cb(100.0, "无水印下载与校验完成")

    return {
        "file_path": str(target_path),
        "format_id": chosen.get("format_id", ""),
        "meta": meta,
    }


# ============================================================
# 5. Proxy Connectivity Test
# ============================================================

async def test_proxy_connectivity(proxy_url: str = "") -> dict[str, Any]:
    """Test network/proxy connectivity to TikTok & YouTube."""
    client_kwargs: dict[str, Any] = {
        "timeout": 12.0,
        "follow_redirects": True,
        "headers": DEFAULT_HEADERS,
    }
    if proxy_url and proxy_url.strip():
        client_kwargs["proxy"] = proxy_url.strip()

    results: dict[str, Any] = {"ok": False, "proxy_url": proxy_url, "checks": {}}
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
                    results["checks"][name] = {"ok": False, "error": str(exc)}
        results["ok"] = all(c.get("ok") for c in results["checks"].values())
        results["message"] = "代理连通性正常" if results["ok"] else "部分或全部目标不可达，请检查代理配置"
    except Exception as exc:
        results["ok"] = False
        results["message"] = f"代理配置无效或连接失败: {exc}"
    return results
