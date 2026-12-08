"""Application paths, portable data directory resolution, and default configuration."""

from __future__ import annotations

import copy
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from backend.version import DEFAULT_UPDATE_REPO


def get_app_root() -> Path:
    """Return portable application root directory (supports PyInstaller frozen EXE)."""
    override = os.environ.get("ZIDONGBANYUN_HOME", "").strip()
    if override:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_bundle_root() -> Path:
    """Return directory containing bundled read-only resources (frontend/dist, etc.)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parent.parent


def get_data_dir(app_root: Path | None = None) -> Path:
    root = app_root or get_app_root()
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def validate_startup_data_dir() -> Path:
    """Probe actual create/write/sync/remove access before taking the instance lock."""
    location = os.environ.get("ZIDONGBANYUN_HOME", "").strip() or "当前安装目录"
    try:
        data_dir = get_app_root() / "data"
        location = str(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=data_dir, prefix=".write-test-") as test_file:
            test_file.write(b"T2Y")
            test_file.flush()
            os.fsync(test_file.fileno())
    except (OSError, RuntimeError) as exc:
        raise OSError(
            f"无法写入便携数据目录 {location}。请将程序移至可写目录，"
            "或将 ZIDONGBANYUN_HOME 设置为可写目录。"
        ) from exc
    return data_dir


def ensure_data_subdirs(data_dir: Path | None = None) -> dict[str, Path]:
    base = data_dir or get_data_dir()
    dirs = {
        "data": base,
        "downloads": base / "downloads",
        "processed": base / "processed",
        "logs": base / "logs",
        "error_screenshots": base / "error_screenshots",
        "assets": base / "assets",
        "assets_pip": base / "assets" / "pip",
        "assets_sweep": base / "assets" / "sweep",
        "assets_custom_pip": base / "assets" / "pip_custom",
        "temp": base / "temp",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def find_ffmpeg_binary(name: str = "ffmpeg", custom_path: str = "") -> str | None:
    """Locate ffmpeg or ffprobe executable checking custom path, bundled tools/, and PATH."""
    exe_names = [f"{name}.exe", name] if os.name == "nt" else [name, f"{name}.exe"]
    if custom_path and custom_path.strip():
        p = Path(custom_path.strip())
        if p.is_file():
            # If user supplied ffmpeg.exe and we need ffprobe (or vice versa), resolve sibling binary in p.parent
            if p.stem.lower() == name.lower() or p.name.lower() in {e.lower() for e in exe_names}:
                return str(p)
            for cand_name in exe_names:
                sibling = p.parent / cand_name
                if sibling.is_file():
                    return str(sibling)
        elif p.is_dir():
            for cand_name in exe_names:
                cand = p / cand_name
                if cand.is_file():
                    return str(cand)

    search_dirs = [
        get_app_root() / "tools" / "ffmpeg" / "bin",
        get_app_root() / "tools" / "ffmpeg",
        get_bundle_root() / "tools" / "ffmpeg" / "bin",
        get_bundle_root() / "tools" / "ffmpeg",
    ]
    for directory in search_dirs:
        for exe_name in exe_names:
            candidate = directory / exe_name
            if candidate.is_file():
                return str(candidate)

    return shutil.which(name)


DEFAULT_DEDUP_OPTIONS: dict[str, Any] = {
    "pip": {"enabled": True, "opacity": 2, "preset": "auto"},
    "frame_drop": {"enabled": True, "interval": 45},
    "watermark": {"enabled": False, "text": "", "opacity": 20, "size": 28, "direction": "tl_br"},
    "sweep": {"enabled": False, "interval": 4.0, "intensity": 30},
    "transitions": {"enabled": True, "interval": 5.0, "duration": 0.12},
    "sharpen": {"enabled": True, "strength": 20},
    "mirror": {"enabled": False},
}


DEFAULT_PUBLISH_OPTIONS: dict[str, Any] = {
    "use_original_title": True,
    "visibility": "public",  # public | unlisted | private | schedule
    "schedule_delay_minutes": 60,  # delay from the Studio browser's current time
    "not_made_for_kids": True,
    "strip_mentions": False,
    "append_shorts_tag": False,  # false keeps the original title's existing Shorts tags
    "title_prefix": "",
    "title_suffix": "",
    "sensitive_words": [],  # list of {"find": "...", "replace": "..."}
    "description_template": "{origin_title}",
    "altered_content": False,
    "tags": [],
    "playlist": "",
    "comments_mode": "allow_all",  # allow_all | hold_inappropriate | hold_all | disable
    "category": "",  # Studio category value or exact option label, blank keeps Studio's default
    "language": "",  # Studio video language value or exact option label, blank keeps Studio's default
    "auto_close_window": True,
    "cleanup_temp_files": False,
    "llm_rewrite_enabled": False,
}


DEFAULT_SETTINGS: dict[str, Any] = {
    "bitbrowser_host": "127.0.0.1",
    "bitbrowser_port": 54345,
    "bitbrowser_headless": True,
    "tiktok_collector_browser_id": "",
    "proxy_url": "",
    "tiktok_cookie": "",
    "shorts_max_duration": 180,
    "shorts_vertical_only": False,
    "poll_interval_minutes": 12,
    "poll_jitter_minutes": 3,
    "max_concurrent_browsers": 2,
    "max_retries": 3,
    "ffmpeg_path": "",
    "cache_retention_days": 7,
    "log_retention_days": 7,
    "auto_cleanup_after_upload": False,
    "dedup_enabled": False,  # Default OFF per SPEC (direct original watermark-free upload)
    "dedup_options": copy.deepcopy(DEFAULT_DEDUP_OPTIONS),
    "publish_options": copy.deepcopy(DEFAULT_PUBLISH_OPTIONS),
    "llm": {
        "enabled": False,
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "prompt": (
            "Rewrite the following TikTok video title into an engaging YouTube Shorts title "
            "(under 90 characters) and short description. Return JSON with keys 'title' and 'description'."
        ),
    },
    "theme": "dark",
    "minimize_to_tray": True,
    "auto_start": False,
    "auto_check_update": True,
    "update_repo": DEFAULT_UPDATE_REPO,
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result
