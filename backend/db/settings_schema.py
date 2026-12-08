"""Validation and portable backup rules shared by settings and config import."""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from backend.config import DEFAULT_SETTINGS


_BOUNDS = {
    "bitbrowser_port": (1, 65535),
    "shorts_max_duration": (0, 86400),
    "poll_interval_minutes": (0, 1440),
    "poll_jitter_minutes": (0, 1440),
    "max_concurrent_browsers": (0, 10),
    "max_retries": (0, 10),
    "cache_retention_days": (0, 3650),
    "log_retention_days": (0, 365),
    "publish_options.schedule_delay_minutes": (15, 43200),
    "dedup_options.pip.opacity": (1, 5),
    "dedup_options.frame_drop.interval": (20, 120),
    "dedup_options.watermark.opacity": (5, 60),
    "dedup_options.watermark.size": (16, 64),
    "dedup_options.sweep.interval": (2, 10),
    "dedup_options.sweep.intensity": (10, 80),
    "dedup_options.transitions.interval": (2, 15),
    "dedup_options.transitions.duration": (0.08, 0.28),
    "dedup_options.sharpen.strength": (5, 50),
}
_CHOICES = {
    "theme": {"light", "dark"},
    "publish_options.visibility": {"public", "unlisted", "private", "schedule"},
    "publish_options.comments_mode": {"allow_all", "hold_inappropriate", "hold_all", "disable"},
    "dedup_options.watermark.direction": {"tl_br", "tr_bl", "drift"},
}
EXECUTABLE_FIELDS = {"ffmpeg_path", "ffprobe_path", "yt_dlp_path", "ytdlp_path"}
_MASK = re.compile(r"(?:\*{3,}|\.{3,}|[•●]{3,}|…|\[(?:redacted|masked)\]|<(?:redacted|masked)>)", re.I)


def is_redacted(value: Any) -> bool:
    return isinstance(value, str) and (
        value.strip().lower() in {"redacted", "masked"} or bool(_MASK.search(value))
    )


def proxy_is_portable(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if not value:
        return True
    try:
        parts = urlsplit(value if "://" in value else f"//{value}")
        return bool(
            parts.hostname and parts.port and parts.username is None and parts.password is None
            and parts.path in ("", "/") and not parts.query and not parts.fragment
            and not any(ch.isspace() for ch in value)
        )
    except ValueError:
        return False


def proxy_is_redacted(value: Any) -> bool:
    if is_redacted(value):
        return True
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value if "://" in value else f"//{value}")
        return is_redacted(unquote(parts.username or "")) or is_redacted(unquote(parts.password or ""))
    except ValueError:
        return False


def _validate_fields(patch: dict[str, Any], defaults: dict[str, Any], prefix: str = "") -> None:
    if not isinstance(patch, dict):
        raise ValueError(f"{prefix or 'settings'} 必须为对象")
    for key, value in patch.items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in defaults:
            raise ValueError(f"不支持的配置字段 {path}")
        default = defaults[key]
        if isinstance(default, dict):
            _validate_fields(value, default, path)
            continue
        if path == "publish_options.sensitive_words":
            if not isinstance(value, list) or any(
                not isinstance(rule, dict) or set(rule) - {"find", "replace"}
                or not isinstance(rule.get("find"), str) or not isinstance(rule.get("replace", ""), str)
                for rule in value
            ):
                raise ValueError(f"{path} 必须为查找/替换规则数组")
            continue
        if path == "publish_options.tags":
            if not isinstance(value, list) or any(not isinstance(tag, str) for tag in value):
                raise ValueError(f"{path} 必须为字符串数组")
            continue
        expected = type(default)
        if expected is float or path == "shorts_max_duration":
            valid_type = type(value) in (int, float) and (type(value) is int or math.isfinite(value))
        else:
            valid_type = type(value) is expected
        if not valid_type:
            raise ValueError(f"配置字段 {path} 类型无效")
        if path in _BOUNDS:
            low, high = _BOUNDS[path]
            if not low <= value <= high:
                raise ValueError(f"配置字段 {path} 必须在 {low} 至 {high} 之间")
        if path in _CHOICES and value not in _CHOICES[path]:
            raise ValueError(f"配置字段 {path} 的值无效")


def validate_settings_patch(patch: dict[str, Any]) -> None:
    _validate_fields(patch, DEFAULT_SETTINGS)


def validate_profile_options(profile: dict[str, Any]) -> None:
    for key in ("dedup_options", "publish_options"):
        if profile.get(key) is not None:
            _validate_fields(profile[key], DEFAULT_SETTINGS[key], key)
    for key in ("publish_window_start", "publish_window_end"):
        if key in profile and not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", profile[key]):
            raise ValueError(f"配置字段 {key} 必须为有效的 24 小时时间")
