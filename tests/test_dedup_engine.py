"""Tests for 6-stage FFmpeg deduplication engine (options, filter graph, NVENC fallback, real FFmpeg E2E)."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import numpy as np

from backend.config import DEFAULT_DEDUP_OPTIONS, find_ffmpeg_binary
from backend.services.dedup_engine import (
    build_dedup_filter_graph,
    h264_encode_args,
    normalize_dedup_options,
    probe_video,
    run_dedup,
)


def test_write_frames_drains_stderr_while_feeding_stdin(monkeypatch, tmp_path):
    from backend.services import dedup_engine as dedup

    popen = dedup._managed_popen
    script = (
        "import pathlib,sys; "
        "sys.stderr.buffer.write(b'x' * 1000000); "
        "data=sys.stdin.buffer.read(); pathlib.Path(sys.argv[1]).write_bytes(data)"
    )
    monkeypatch.setattr(
        dedup, "_managed_popen",
        lambda cmd, **kwargs: popen([sys.executable, "-c", script, cmd[-1]], **kwargs),
    )
    path = tmp_path / "asset.mp4"
    frames = [np.zeros((512, 512, 3), dtype=np.uint8)]
    dedup._write_frames_mp4("mock", frames, 24, path, deadline=time.monotonic() + 5)
    assert path.stat().st_size == frames[0].nbytes
    assert [file.name for file in tmp_path.iterdir()] == ["asset.mp4"]


@pytest.mark.parametrize("cancel", [False, True], ids=["deadline", "cancel"])
def test_write_frames_stops_child_blocking_on_stdin(monkeypatch, tmp_path, cancel):
    from backend.services import dedup_engine as dedup

    popen = dedup._managed_popen
    script = (
        "import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_bytes(b'partial'); time.sleep(30)"
    )
    monkeypatch.setattr(
        dedup, "_managed_popen",
        lambda cmd, **kwargs: popen([sys.executable, "-c", script, cmd[-1]], **kwargs),
    )
    event = threading.Event()
    timer = threading.Timer(0.4, event.set)
    if cancel:
        timer.start()
    started = time.monotonic()
    try:
        error = dedup.Cancelled if cancel else dedup.MediaError
        with pytest.raises(error):
            dedup._write_frames_mp4(
                "mock", [np.zeros((512, 512, 3), dtype=np.uint8)], 24,
                tmp_path / "asset.mp4", deadline=started + 1, cancel_event=event,
            )
    finally:
        timer.cancel()
        if cancel:
            timer.join()
    assert time.monotonic() - started < 5
    assert list(tmp_path.iterdir()) == []
    assert not dedup._ACTIVE_PROCS


def test_normalize_dedup_options_defaults_and_clamping():
    defaults = normalize_dedup_options(None)
    assert defaults == DEFAULT_DEDUP_OPTIONS
    assert defaults["pip"]["enabled"] is True
    assert defaults["pip"]["opacity"] == 2
    assert defaults["frame_drop"]["interval"] == 45
    assert defaults["watermark"]["enabled"] is False
    assert defaults["sweep"]["enabled"] is False
    assert defaults["transitions"]["enabled"] is True
    assert defaults["sharpen"]["enabled"] is True
    assert defaults["mirror"]["enabled"] is False

    clamped = normalize_dedup_options(
        {
            "pip": {"enabled": True, "opacity": 99, "preset": "meadow_sky"},
            "frame_drop": {"enabled": True, "interval": 5},
            "watermark": {"enabled": True, "text": "x" * 60, "opacity": 1, "size": 200, "direction": "invalid"},
            "sweep": {"enabled": True, "interval": 1.0, "intensity": 999},
            "transitions": {"enabled": True, "interval": 50.0, "duration": 0.9},
            "sharpen": {"enabled": True, "strength": 999},
            "mirror": {"enabled": True},
        }
    )
    assert clamped["pip"]["opacity"] == 5
    assert clamped["frame_drop"]["interval"] == 20
    assert len(clamped["watermark"]["text"]) == 40
    assert clamped["watermark"]["opacity"] == 5
    assert clamped["watermark"]["size"] == 64
    assert clamped["watermark"]["direction"] == "tl_br"
    assert clamped["sweep"]["interval"] == 2.0
    assert clamped["sweep"]["intensity"] == 80
    assert clamped["transitions"]["interval"] == 15.0
    assert clamped["transitions"]["duration"] == 0.28
    assert clamped["sharpen"]["strength"] == 50
    assert clamped["mirror"]["enabled"] is True


def test_build_dedup_filter_graph_all_six_stages():
    meta = {"width": 721, "height": 1281, "duration": 12.0, "fps": 30.0, "audio": True}
    opts = normalize_dedup_options(
        {
            "mirror": {"enabled": True},
            "sharpen": {"enabled": True, "strength": 25},
            "frame_drop": {"enabled": True, "interval": 45},
            "transitions": {"enabled": True, "interval": 5.0, "duration": 0.12},
            "pip": {"enabled": True, "opacity": 3},
            "sweep": {"enabled": True, "interval": 4.0, "intensity": 35},
            "watermark": {"enabled": True, "text": "测试水印", "direction": "drift"},
        }
    )
    graph, v_lbl, a_lbl, eff_dur, applied = build_dedup_filter_graph(
        meta, opts, pip_idx=1, sweep_idx=2, wm_idx=3
    )
    # Even dimensions enforced (720x1280)
    assert "scale=720:1280" in graph
    assert "hflip" in graph
    assert "unsharp=5:5:" in graph
    assert "select='mod(n+1,45)'" in graph
    assert "atempo=" in graph
    assert "xfade=transition=fade:" in graph
    assert "acrossfade=d=" in graph
    assert "colorchannelmixer=aa=0.0300" in graph
    assert "blend=all_mode=screen:all_opacity=0.350:shortest=1" in graph
    assert "sin(t*0.65)" in graph  # drift expression
    assert v_lbl == "v_wm"
    assert a_lbl is not None and a_lbl.startswith("ax")
    assert eff_dur > 5.0
    assert len(applied) == 7


def test_h264_encode_args_nvenc_fallback(monkeypatch):
    monkeypatch.setenv("DEDUP_NVENC", "0")
    args = h264_encode_args("ffmpeg", 1080, 1920, crf=20, preset="fast", allow_nvenc=True)
    assert args[1] == "libx264"
    assert "-crf" in args


def test_real_ffmpeg_dedup_end_to_end_sync_and_metadata_strip(tmp_path: Path):
    ffmpeg_exe = find_ffmpeg_binary("ffmpeg")
    ffprobe_exe = find_ffmpeg_binary("ffprobe")
    if not ffmpeg_exe or not ffprobe_exe:
        pytest.skip("FFmpeg not available in environment")

    src = tmp_path / "source.mp4"
    # Create a 4-second synthetic 360x640 30fps video with sine audio and custom metadata tags
    subprocess.run(
        [
            ffmpeg_exe, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
            "-metadata", "comment=original_tiktok_fingerprint",
            "-metadata", "artist=tiktok_creator",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src),
        ],
        check=True,
    )

    out = tmp_path / "dedup_out.mp4"
    assets_dir = tmp_path / "assets"
    progress_events: list[float] = []

    opts = normalize_dedup_options(
        {
            "pip": {"enabled": True, "opacity": 2, "preset": "meadow_sky"},
            "frame_drop": {"enabled": True, "interval": 30},
            "transitions": {"enabled": True, "interval": 2.0, "duration": 0.12},
            "sharpen": {"enabled": True, "strength": 20},
            "mirror": {"enabled": True},
            "sweep": {"enabled": True, "interval": 2.0, "intensity": 25},
            "watermark": {"enabled": True, "text": "内部矩阵测试", "opacity": 25, "size": 24, "direction": "tl_br"},
        }
    )

    res = run_dedup(
        src,
        out,
        opts,
        assets_dir=assets_dir,
        progress_cb=lambda pct, _msg: progress_events.append(pct),
    )

    assert out.is_file() and out.stat().st_size > 1000
    assert res["encoder"] in ("libx264", "h264_nvenc")
    assert progress_events and progress_events[-1] == 100.0

    out_meta = probe_video(out, ffprobe_exe=ffprobe_exe)
    assert out_meta["width"] == 360
    assert out_meta["height"] == 640
    assert out_meta["audio"] is True
    # Metadata tags from source must be stripped by -map_metadata -1
    assert "comment" not in out_meta["tags"]
    assert "artist" not in out_meta["tags"]
    # Audio and video durations stay tightly synchronized
    assert abs(out_meta["video_duration"] - out_meta["audio_duration"]) < 0.25
    # Built-in scenic & sweep assets cached properly
    assert (assets_dir / "pip" / "meadow_sky.mp4").is_file()
    assert (assets_dir / "sweep" / "sweep_20.mp4").is_file()
