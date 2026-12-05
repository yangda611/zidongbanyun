"""Tests for TikTok watermark-free stream selection, username normalization, HTML parsing, and Shorts filter."""

from __future__ import annotations

import json

import pytest

from backend.services.dedup_engine import MediaError
from backend.services.tiktok_service import (
    MAX_BYTES,
    _parse_user_from_html,
    filter_shorts_videos,
    normalize_tiktok_username,
    playback_format,
)


def test_playback_format_filters_watermark_and_prefers_1080p_h264_play():
    formats = [
        {
            "format_id": "download_addr-0",
            "format_note": "watermarked",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "h264",
            "width": 1080,
            "height": 1920,
            "tbr": 5000,
            "url": "https://cdn.tiktok.com/watermarked.mp4",
        },
        {
            "format_id": "bytevc1_1080p",
            "format_note": "playback",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "hevc",
            "width": 1080,
            "height": 1920,
            "tbr": 3200,
            "url": "https://cdn.tiktok.com/hevc.mp4",
        },
        {
            "format_id": "play_addr_h264_1080p",
            "format_note": "playback",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "avc1.64002a",
            "width": 1080,
            "height": 1920,
            "tbr": 2800,
            "url": "https://cdn.tiktok.com/best_h264.mp4",
        },
        {
            "format_id": "play_oversize",
            "format_note": "playback",
            "ext": "mp4",
            "acodec": "aac",
            "vcodec": "avc1",
            "width": 1080,
            "height": 1920,
            "filesize": MAX_BYTES + 1024,
            "url": "https://cdn.tiktok.com/too_big.mp4",
        },
    ]
    chosen = playback_format(formats)
    assert chosen["format_id"] == "play_addr_h264_1080p"


def test_playback_format_raises_when_no_eligible_stream():
    with pytest.raises(MediaError):
        playback_format(
            [
                {
                    "format_id": "download",
                    "format_note": "watermark",
                    "ext": "mp4",
                    "acodec": "aac",
                    "vcodec": "h264",
                    "url": "https://cdn.tiktok.com/w.mp4",
                }
            ]
        )


def test_normalize_tiktok_username():
    assert normalize_tiktok_username("gossip.hot94") == "gossip.hot94"
    assert normalize_tiktok_username("@gossip.hot94") == "gossip.hot94"
    assert normalize_tiktok_username("https://www.tiktok.com/@gossip.hot94?lang=en") == "gossip.hot94"
    assert normalize_tiktok_username("tiktok.com/@creator_01/") == "creator_01"
    assert normalize_tiktok_username("   ") == ""


def test_parse_user_from_universal_rehydration_html():
    blob = {
        "__DEFAULT_SCOPE__": {
            "webapp.user-detail": {
                "userInfo": {
                    "user": {
                        "secUid": "MS4wLjABAAAA_TEST_SEC_UID_123",
                        "uniqueId": "gossip.hot94",
                        "nickname": "Gossip Hot",
                        "avatarThumb": "https://p16.tiktokcdn.com/avatar.jpeg",
                    },
                    "stats": {"videoCount": 142},
                }
            }
        }
    }
    html = f'<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob)}</script></html>'
    parsed = _parse_user_from_html(html)
    assert parsed is not None
    assert parsed["sec_uid"] == "MS4wLjABAAAA_TEST_SEC_UID_123"
    assert parsed["username"] == "gossip.hot94"
    assert parsed["video_count"] == 142


def test_filter_shorts_videos():
    items = [
        {"video_id": "1", "duration": 45, "width": 1080, "height": 1920},
        {"video_id": "2", "duration": 210, "width": 1080, "height": 1920},
        {"video_id": "3", "duration": 30, "width": 1920, "height": 1080},
    ]
    res_default = filter_shorts_videos(items, max_duration=180, vertical_only=False)
    assert [v["video_id"] for v in res_default] == ["1", "3"]

    res_vert = filter_shorts_videos(items, max_duration=60, vertical_only=True)
    assert [v["video_id"] for v in res_vert] == ["1"]
