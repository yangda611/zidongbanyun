"""6-stage FFmpeg video deduplication engine directly adapted from docs/reference_dedup.py.

Features:
- Stage 1: Even-dimension geometry + optional hflip mirror + sharpen/eq micro-adjust
- Stage 2: Precision frame drop + millisecond-accurate atempo audio/video sync
- Stage 3: Segmented dissolve transitions (xfade + acrossfade)
- Stage 4: Ultra-low opacity procedural/custom scenic PIP overlay
- Stage 5: Optional diagonal soft light sweep (screen blend)
- Stage 6: Optional moving Chinese-compatible text watermark (Pillow RGBA PNG)
- Metadata stripping (-map_metadata -1), +faststart, AAC 128k
- NVENC hardware acceleration auto-detection + seamless fallback to libx264
- Real-time progress reporting via FFmpeg -progress pipe:1
- Windows Job Object / POSIX process group lifecycle cleanup (no zombie ffmpeg processes)
- Output ffprobe + decode integrity validation
"""

from __future__ import annotations

import copy
import json
import math
import os
import random
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from backend.config import DEFAULT_DEDUP_OPTIONS, find_ffmpeg_binary

SCENIC_PRESETS = ("meadow_sky", "ocean_sunset", "alpine_mist")


class MediaError(Exception):
    """Raised when FFmpeg / FFprobe processing or validation fails."""


class Cancelled(MediaError):
    """Raised when a dedup job is cancelled by user or shutdown."""


class MissingFFprobe(MediaError):
    """The source video cannot be verified without the local ffprobe tool."""


def require_ffprobe(custom_ffmpeg_path: str = "") -> str:
    exe = find_ffmpeg_binary("ffprobe", custom_ffmpeg_path)
    if not exe:
        raise MissingFFprobe(
            "未找到 ffprobe，无法校验源视频。请在「系统设置」一键安装 FFmpeg，"
            "或配置包含 ffprobe 的 FFmpeg 目录。"
        )
    return exe


def _check_deadline(deadline: float, cancel_event: threading.Event | None) -> None:
    if cancel_event and cancel_event.is_set():
        raise Cancelled("去重任务已取消")
    if time.monotonic() >= deadline:
        raise MediaError("FFmpeg 去重处理超时")


# ============================================================
# Process lifecycle tracker (Windows Job Object + POSIX PGID)
# ============================================================

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: dict[subprocess.Popen[Any], tuple[str, int | str | None]] = {}
_MEDIA_OWNER: ContextVar[tuple[str, int | str | None]] = ContextVar("media_owner", default=("standalone", None))
_MEDIA_CANCEL: ContextVar[threading.Event | None] = ContextVar("media_cancel", default=None)


@contextmanager
def media_process_scope(scope: str, owner: int | str, cancel_event: threading.Event | None = None):
    owner_token = _MEDIA_OWNER.set((scope, owner))
    cancel_token = _MEDIA_CANCEL.set(cancel_event)
    try:
        yield
    finally:
        _MEDIA_CANCEL.reset(cancel_token)
        _MEDIA_OWNER.reset(owner_token)


def _create_windows_job_object() -> Any:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JobObjectExtendedLimitInformation = 9
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject(
            wintypes.HANDLE(job), JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        )
        return job
    except Exception:
        return None


def _assign_to_windows_job(job: Any, proc: subprocess.Popen[Any]) -> None:
    if os.name != "nt" or not job:
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = wintypes.HANDLE(int(proc._handle))  # type: ignore[attr-defined]
        kernel32.AssignProcessToJobObject(wintypes.HANDLE(job), handle)
    except Exception:
        pass


def _close_windows_job(job: Any) -> None:
    if os.name != "nt" or not job:
        return
    try:
        import ctypes
        from ctypes import wintypes

        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job))  # type: ignore[attr-defined]
    except Exception:
        pass


def terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def kill_all_active_ffmpeg(*, scope: str | None = None) -> None:
    with _ACTIVE_PROCS_LOCK:
        procs = [proc for proc, owner in _ACTIVE_PROCS.items() if scope is None or owner[0] == scope]
    for p in procs:
        terminate_process_tree(p)


@contextmanager
def _managed_popen(cmd: list[str], **kwargs: Any):
    popen_kwargs = dict(kwargs)
    if os.name == "nt":
        popen_kwargs.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        popen_kwargs.setdefault("start_new_session", True)
    with _ACTIVE_PROCS_LOCK:
        _check_deadline(math.inf, _MEDIA_CANCEL.get())
        job = _create_windows_job_object()
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except BaseException:
            _close_windows_job(job)
            raise
        _assign_to_windows_job(job, proc)
        _ACTIVE_PROCS[proc] = _MEDIA_OWNER.get()
    try:
        yield proc
    finally:
        terminate_process_tree(proc)
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.pop(proc, None)
        _close_windows_job(job)


# ============================================================
# NVENC auto-detection & encoder selection
# ============================================================

_NVENC_LOCK = threading.Lock()
_NVENC_AVAILABLE: bool | None = None


def reset_nvenc_cache() -> None:
    global _NVENC_AVAILABLE
    with _NVENC_LOCK:
        _NVENC_AVAILABLE = None


def nvenc_available(ffmpeg_exe: str | None, *, cancel_event: threading.Event | None = None) -> bool:
    global _NVENC_AVAILABLE
    if not ffmpeg_exe or os.getenv("DEDUP_NVENC", "1").strip().lower() in ("0", "false", "no"):
        return False
    cancel_event = cancel_event or _MEDIA_CANCEL.get()
    while not _NVENC_LOCK.acquire(timeout=0.1):
        _check_deadline(math.inf, cancel_event)
    try:
        _check_deadline(math.inf, cancel_event)
        if _NVENC_AVAILABLE is not None:
            return _NVENC_AVAILABLE
        try:
            rc, _, _ = _capture_media_process(
                [
                    ffmpeg_exe, "-v", "error", "-nostdin",
                    "-f", "lavfi", "-i", "color=c=black:s=256x256:r=30:d=0.1",
                    "-frames:v", "1", "-c:v", "h264_nvenc", "-preset", "p4",
                    "-pix_fmt", "yuv420p", "-f", "null", "-",
                ],
                timeout=10, cancel_event=cancel_event,
            )
            _check_deadline(math.inf, cancel_event)
            _NVENC_AVAILABLE = rc == 0
        except Cancelled:
            raise
        except (MediaError, OSError, subprocess.SubprocessError):
            _NVENC_AVAILABLE = False
        return _NVENC_AVAILABLE
    finally:
        _NVENC_LOCK.release()


def h264_encode_args(
    ffmpeg_exe: str | None,
    width: int,
    height: int,
    *,
    crf: int = 20,
    preset: str = "fast",
    allow_nvenc: bool = True,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    nvenc_options = {"cancel_event": cancel_event} if cancel_event is not None else {}
    if allow_nvenc and width >= 256 and height >= 256 and nvenc_available(ffmpeg_exe, **nvenc_options):
        return [
            "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr",
            "-cq", str(crf + 1), "-b:v", "0", "-pix_fmt", "yuv420p",
        ]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]


# ============================================================
# Option normalization
# ============================================================

def normalize_dedup_options(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    opts = copy.deepcopy(DEFAULT_DEDUP_OPTIONS)
    if not isinstance(raw, dict):
        return opts
    if isinstance(raw.get("pip"), dict):
        p = raw["pip"]
        opts["pip"]["enabled"] = bool(p.get("enabled", True))
        opts["pip"]["opacity"] = max(1, min(5, int(round(float(p.get("opacity", 2))))))
        preset = str(p.get("preset", "auto") or "auto").strip()
        opts["pip"]["preset"] = preset[:64] if preset else "auto"
    if isinstance(raw.get("frame_drop"), dict):
        f = raw["frame_drop"]
        opts["frame_drop"]["enabled"] = bool(f.get("enabled", True))
        opts["frame_drop"]["interval"] = max(20, min(120, int(round(float(f.get("interval", 45))))))
    if isinstance(raw.get("watermark"), dict):
        w = raw["watermark"]
        opts["watermark"]["enabled"] = bool(w.get("enabled", False))
        opts["watermark"]["text"] = str(w.get("text", "") or "").strip()[:40]
        opts["watermark"]["opacity"] = max(5, min(60, int(round(float(w.get("opacity", 20))))))
        opts["watermark"]["size"] = max(16, min(64, int(round(float(w.get("size", 28))))))
        direction = str(w.get("direction", "tl_br") or "tl_br")
        opts["watermark"]["direction"] = direction if direction in ("tl_br", "tr_bl", "drift") else "tl_br"
    if isinstance(raw.get("sweep"), dict):
        s = raw["sweep"]
        opts["sweep"]["enabled"] = bool(s.get("enabled", False))
        opts["sweep"]["interval"] = round(max(2.0, min(10.0, float(s.get("interval", 4.0)))), 1)
        opts["sweep"]["intensity"] = max(10, min(80, int(round(float(s.get("intensity", 30))))))
    if isinstance(raw.get("transitions"), dict):
        t = raw["transitions"]
        opts["transitions"]["enabled"] = bool(t.get("enabled", True))
        opts["transitions"]["interval"] = round(max(2.0, min(15.0, float(t.get("interval", 5.0)))), 1)
        opts["transitions"]["duration"] = round(max(0.08, min(0.28, float(t.get("duration", 0.12)))), 2)
    if isinstance(raw.get("sharpen"), dict):
        sh = raw["sharpen"]
        opts["sharpen"]["enabled"] = bool(sh.get("enabled", True))
        opts["sharpen"]["strength"] = max(5, min(50, int(round(float(sh.get("strength", 20))))))
    if isinstance(raw.get("mirror"), dict):
        opts["mirror"]["enabled"] = bool(raw["mirror"].get("enabled", False))
    return opts


# ============================================================
# Procedural asset synthesis (PIP scenic loops, sweep loop, watermark PNG)
# ============================================================

def _write_frames_mp4(
    ffmpeg_exe: str,
    frames: list[np.ndarray],
    fps: int,
    out_path: Path,
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    h, w = frames[0].shape[:2]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.mp4")
    cmd = [
        ffmpeg_exe, "-y", "-v", "error", "-f", "rawvideo", "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps}",
        "-i", "-", "-c:v", "libx264", "-preset", "fast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp),
    ]
    end = min(deadline if deadline is not None else math.inf, time.monotonic() + 60.0)
    try:
        _check_deadline(end, cancel_event)
        with _managed_popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        ) as proc:
            assert proc.stdin is not None
            assert proc.stderr is not None
            stdin, stderr = proc.stdin, proc.stderr
            error_tail = bytearray()
            pipe_errors: list[Exception] = []
            stop_writing = threading.Event()

            def write_frames() -> None:
                try:
                    with stdin:
                        for frame in frames:
                            if stop_writing.is_set():
                                break
                            stdin.write(frame.tobytes())
                except OSError as exc:
                    pipe_errors.append(exc)

            def drain_errors() -> None:
                try:
                    with stderr:
                        while chunk := stderr.read1(16 * 1024):
                            error_tail.extend(chunk)
                            del error_tail[:-4096]
                except OSError as exc:
                    pipe_errors.append(exc)

            readers = [
                threading.Thread(target=drain_errors, daemon=True),
                threading.Thread(target=write_frames, daemon=True),
            ]
            for worker in readers:
                worker.start()
            try:
                while proc.poll() is None or any(worker.is_alive() for worker in readers):
                    _check_deadline(end, cancel_event)
                    time.sleep(0.05)
                _check_deadline(end, cancel_event)
            finally:
                stop_writing.set()
                terminate_process_tree(proc)
                proc.wait(timeout=5)
                for worker in readers:
                    worker.join(timeout=5)

            if proc.returncode or pipe_errors:
                error = error_tail.decode(errors="replace").strip()
                raise MediaError(
                    "生成内置视频素材失败: "
                    f"{error[-320:] or (str(pipe_errors[0]) if pipe_errors else proc.returncode)}"
                )
            os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)


def generate_scenic_loop(
    ffmpeg_exe: str, kind: str, out_path: Path, *,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> Path:
    """Synthesize seamless 480x270 24fps 72-frame scenic PIP loop (meadow_sky / ocean_sunset / alpine_mist)."""
    w, h, fps, total = 480, 270, 24, 72
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    xn = xx / w
    yn = yy / h
    frames: list[np.ndarray] = []
    for idx in range(total):
        _check_deadline(deadline if deadline is not None else math.inf, cancel_event)
        phase = 2.0 * math.pi * idx / total
        img = np.zeros((h, w, 3), dtype=np.float32)
        if kind == "meadow_sky":
            sky_t = np.clip(yn / 0.56, 0.0, 1.0)
            b = 225 - 45 * sky_t
            g = 155 + 65 * sky_t
            r = 85 + 125 * sky_t
            cloud = (
                np.sin(xn * 7.5 + phase) * 0.5
                + np.cos(xn * 13.0 - phase * 2.0 + yn * 8.0) * 0.35
                + np.sin((xn + yn) * 18.0 + phase) * 0.15
            )
            cloud_mask = np.clip((cloud - 0.15) * 1.4, 0.0, 1.0) * np.clip(1.0 - (yn / 0.52) ** 2, 0.0, 1.0)
            b = b * (1 - cloud_mask * 0.7) + 252 * cloud_mask * 0.7
            g = g * (1 - cloud_mask * 0.7) + 250 * cloud_mask * 0.7
            r = r * (1 - cloud_mask * 0.7) + 248 * cloud_mask * 0.7
            img[:, :, 0], img[:, :, 1], img[:, :, 2] = b, g, r
            mountain_y = 0.48 + 0.06 * np.sin(xn * 6.2 + phase * 0.25) + 0.03 * np.cos(xn * 15.0)
            m_mask = yn >= mountain_y
            img[:, :, 0] = np.where(m_mask, 118 + 20 * yn, img[:, :, 0])
            img[:, :, 1] = np.where(m_mask, 132 + 30 * yn, img[:, :, 1])
            img[:, :, 2] = np.where(m_mask, 102 + 20 * yn, img[:, :, 2])
            hill_y = 0.58 + 0.05 * np.sin(xn * 5.0 - 0.7 + phase * 0.5) + 0.02 * np.sin(xn * 11.0 + phase)
            h_mask = yn >= hill_y
            hill_shade = 0.75 + 0.25 * np.sin(xn * 9.0 + yn * 12.0 + phase)
            img[:, :, 0] = np.where(h_mask, 48 * hill_shade, img[:, :, 0])
            img[:, :, 1] = np.where(h_mask, 150 * hill_shade, img[:, :, 1])
            img[:, :, 2] = np.where(h_mask, 82 * hill_shade, img[:, :, 2])
        elif kind == "ocean_sunset":
            sky_t = np.clip(yn / 0.55, 0.0, 1.0)
            img[:, :, 0] = 95 + 45 * (1 - sky_t)
            img[:, :, 1] = 125 + 85 * sky_t
            img[:, :, 2] = 190 + 55 * sky_t
            sun_d = np.hypot((xn - 0.52) * 1.4, yn - 0.42)
            glow = np.exp(-sun_d * 6.0)
            img[:, :, 0] += 40 * glow
            img[:, :, 1] += 70 * glow
            img[:, :, 2] += 85 * glow
            sea = yn >= 0.54
            wave = 0.5 + 0.5 * np.sin(xn * 22.0 + phase * 2.0 + yn * 35.0)
            shimmer = np.exp(-np.abs(xn - 0.52) * 5.5) * wave
            img[:, :, 0] = np.where(sea, 115 + 35 * wave + 60 * shimmer, img[:, :, 0])
            img[:, :, 1] = np.where(sea, 95 + 40 * wave + 110 * shimmer, img[:, :, 1])
            img[:, :, 2] = np.where(sea, 75 + 30 * wave + 140 * shimmer, img[:, :, 2])
        else:
            sky_t = np.clip(yn / 0.58, 0.0, 1.0)
            img[:, :, 0] = 210 - 20 * sky_t
            img[:, :, 1] = 225 - 10 * sky_t
            img[:, :, 2] = 205 - 15 * sky_t
            mist = 0.5 + 0.5 * np.sin(xn * 8.0 + phase + np.cos(yn * 10.0))
            ridge1 = 0.46 + 0.07 * np.sin(xn * 8.0 + 1.1) + 0.03 * np.cos(xn * 19.0)
            ridge2 = 0.62 + 0.05 * np.cos(xn * 6.0 - phase * 0.5)
            r1 = yn >= ridge1
            r2 = yn >= ridge2
            img[:, :, 0] = np.where(r1, 130 + 35 * mist, img[:, :, 0])
            img[:, :, 1] = np.where(r1, 155 + 30 * mist, img[:, :, 1])
            img[:, :, 2] = np.where(r1, 125 + 25 * mist, img[:, :, 2])
            img[:, :, 0] = np.where(r2, 55 + 25 * mist, img[:, :, 0])
            img[:, :, 1] = np.where(r2, 118 + 30 * mist, img[:, :, 1])
            img[:, :, 2] = np.where(r2, 65 + 20 * mist, img[:, :, 2])
        frames.append(np.clip(img, 0, 255).astype(np.uint8))
    _write_frames_mp4(ffmpeg_exe, frames, fps, out_path, deadline=deadline, cancel_event=cancel_event)
    return out_path


def generate_sweep_loop(
    ffmpeg_exe: str, interval: float, out_path: Path, *,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> Path:
    """Synthesize pure-black diagonal soft light beam loop video."""
    w, h, fps = 240, 240, 24
    total = max(24, int(round(interval * fps)))
    sweep_frames = max(16, int(round(min(1.4, interval * 0.45) * fps)))
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    diag = (xx / w) * 0.85 + (yy / h) * 0.65
    frames: list[np.ndarray] = []
    for idx in range(total):
        _check_deadline(deadline if deadline is not None else math.inf, cancel_event)
        if idx < sweep_frames:
            pos = -0.35 + (idx / max(1, sweep_frames - 1)) * 2.2
            dist = np.abs(diag - pos)
            beam = np.exp(-((dist / 0.14) ** 2))
            halo = 0.32 * np.exp(-((dist / 0.32) ** 2))
            edge_fade = math.sin(math.pi * idx / max(1, sweep_frames - 1))
            val = np.clip((beam + halo) * edge_fade * 255.0, 0, 255).astype(np.uint8)
            frame = np.stack([val, val, val], axis=-1)
        else:
            frame = np.zeros((h, w, 3), dtype=np.uint8)
        frames.append(frame)
    _write_frames_mp4(ffmpeg_exe, frames, fps, out_path, deadline=deadline, cancel_event=cancel_event)
    return out_path


def render_watermark_png(text: str, font_size: int, opacity_percent: int, out_path: Path) -> Path:
    """Render anti-aliased semi-transparent PNG watermark with drop shadow (Chinese-compatible)."""
    font_candidates = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    font_path = next((p for p in font_candidates if os.path.isfile(p)), None)
    font: Any = None
    if font_path:
        try:
            font = ImageFont.truetype(font_path, font_size)
        except OSError:
            font = None
    if font is None:
        font = ImageFont.load_default()
    dummy = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    draw = ImageDraw.Draw(dummy)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = max(8, int(bbox[2] - bbox[0]))
    th = max(8, int(bbox[3] - bbox[1]))
    pad = max(10, font_size // 3)
    img = Image.new("RGBA", (tw + pad * 2, th + pad * 2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    alpha = max(12, min(255, int(round(255 * (opacity_percent / 100.0)))))
    shadow_alpha = max(8, int(round(alpha * 0.55)))
    x0 = pad - bbox[0]
    y0 = pad - bbox[1]
    draw.text((x0 + 2, y0 + 2), text, font=font, fill=(0, 0, 0, shadow_alpha))
    draw.text((x0, y0), text, font=font, fill=(255, 255, 255, alpha))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


_ASSET_LOCK = threading.Lock()


@contextmanager
def _lock_assets(deadline: float | None, cancel_event: threading.Event | None):
    end = deadline if deadline is not None else math.inf
    while not _ASSET_LOCK.acquire(timeout=0.1):
        _check_deadline(end, cancel_event)
    try:
        _check_deadline(end, cancel_event)
        yield
    finally:
        _ASSET_LOCK.release()


def ensure_scenic_asset(
    ffmpeg_exe: str, assets_dir: Path, preset: str = "auto", *,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> Path:
    pip_dir = assets_dir / "pip"
    custom_dir = assets_dir / "pip_custom"
    pip_dir.mkdir(parents=True, exist_ok=True)

    # Check custom user MP4 files if preset matches filename or if auto picks from combined pool
    custom_files = sorted(custom_dir.glob("*.mp4")) if custom_dir.is_dir() else []
    if preset and preset != "auto":
        for cf in custom_files:
            if cf.stem == preset or cf.name == preset:
                return cf

    with _lock_assets(deadline, cancel_event):
        for kind in SCENIC_PRESETS:
            target = pip_dir / f"{kind}.mp4"
            if not target.is_file() or target.stat().st_size < 1024:
                generate_scenic_loop(ffmpeg_exe, kind, target, deadline=deadline, cancel_event=cancel_event)

    if preset in SCENIC_PRESETS:
        return pip_dir / f"{preset}.mp4"

    pool = [pip_dir / f"{k}.mp4" for k in SCENIC_PRESETS] + custom_files
    return random.choice(pool)


def ensure_sweep_asset(
    ffmpeg_exe: str, assets_dir: Path, interval: float, *,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> Path:
    sweep_dir = assets_dir / "sweep"
    sweep_dir.mkdir(parents=True, exist_ok=True)
    tag = int(round(interval * 10))
    target = sweep_dir / f"sweep_{tag}.mp4"
    with _lock_assets(deadline, cancel_event):
        if not target.is_file() or target.stat().st_size < 512:
            generate_sweep_loop(ffmpeg_exe, interval, target, deadline=deadline, cancel_event=cancel_event)
    return target


# ============================================================
# 6-Stage Filter Graph Builder (verbatim algorithm from reference_dedup.py)
# ============================================================

def build_dedup_filter_graph(
    meta: dict[str, Any],
    opts: dict[str, Any],
    pip_idx: int | None = None,
    sweep_idx: int | None = None,
    wm_idx: int | None = None,
) -> tuple[str, str, str | None, float, list[str]]:
    """Build complete FFmpeg -filter_complex graph for all 6 stages."""
    out_w = int(meta["width"]) - (int(meta["width"]) % 2)
    out_h = int(meta["height"]) - (int(meta["height"]) % 2)
    duration = float(meta["duration"])
    fps = float(meta["fps"])
    has_audio = bool(meta["audio"])

    filters: list[str] = []
    applied: list[str] = []

    # Stage 1: geometry + mirror + sharpen
    base_chain = [f"scale={out_w}:{out_h}", "setsar=1", "format=yuv420p"]
    if opts["mirror"]["enabled"]:
        base_chain.append("hflip")
        applied.append("镜像")
    if opts["sharpen"]["enabled"]:
        s = opts["sharpen"]["strength"]
        luma = round(0.25 + (s / 50.0) * 1.15, 3)
        contrast = round(1.0 + s * 0.0015, 4)
        sat = round(1.0 + s * 0.002, 4)
        base_chain.append(f"unsharp=5:5:{luma}:5:5:0.0")
        base_chain.append(f"eq=contrast={contrast}:saturation={sat}")
        applied.append(f"清晰({s})")
    filters.append(f"[0:v]{','.join(base_chain)}[v_base]")
    v_cur = "v_base"
    a_cur: str | None = "0:a" if has_audio else None
    eff_duration = duration

    # Stage 2: frame_drop + atempo sync
    if opts["frame_drop"]["enabled"]:
        total_frames = max(1, int(round(fps * duration)))
        interval = opts["frame_drop"]["interval"]
        eff_interval = (
            interval
            if total_frames >= interval
            else (max(15, total_frames // 2) if total_frames >= 24 else 0)
        )
        if eff_interval > 1:
            dropped = total_frames // eff_interval
            kept = max(1, total_frames - dropped)
            if dropped > 0 and kept < total_frames:
                filters.append(
                    f"[{v_cur}]select='mod(n+1,{eff_interval})',setpts=N/({fps:.6f}*TB),fps={fps:.6f}[v_fd]"
                )
                v_cur = "v_fd"
                if has_audio:
                    tempo = max(0.5, min(2.0, total_frames / kept))
                    filters.append(f"[{a_cur}]atempo={tempo:.6f}[a_fd]")
                    a_cur = "a_fd"
                eff_duration = duration * (kept / total_frames)
                applied.append("抽帧")

    # Stage 3: segmented dissolve transitions
    if opts["transitions"]["enabled"] and eff_duration >= 1.4:
        seg_interval = opts["transitions"]["interval"]
        fade_dur = min(opts["transitions"]["duration"], eff_duration * 0.15)
        n_segs = (
            2
            if eff_duration < seg_interval * 1.35
            else min(12, max(2, int(math.ceil(eff_duration / seg_interval))))
        )
        seg_len = eff_duration / n_segs
        if seg_len > fade_dur * 2.5 and n_segs >= 2:
            filters.append(f"[{v_cur}]split={n_segs}" + "".join(f"[vs{i}]" for i in range(n_segs)))
            if has_audio:
                filters.append(f"[{a_cur}]asplit={n_segs}" + "".join(f"[as{i}]" for i in range(n_segs)))
            for i in range(n_segs):
                start_t = i * seg_len
                end_t = eff_duration if i == n_segs - 1 else (i + 1) * seg_len
                filters.append(
                    f"[vs{i}]trim=start={start_t:.4f}:end={end_t:.4f},setpts=PTS-STARTPTS,fps={fps:.6f}[vt{i}]"
                )
                if has_audio:
                    filters.append(
                        f"[as{i}]atrim=start={start_t:.4f}:end={end_t:.4f},asetpts=PTS-STARTPTS[at{i}]"
                    )
            prev_v = "vt0"
            prev_a = "at0" if has_audio else None
            running_dur = seg_len
            for i in range(1, n_segs):
                offset = max(0.05, running_dur - fade_dur)
                next_v = f"vx{i}"
                filters.append(
                    f"[{prev_v}][vt{i}]xfade=transition=fade:duration={fade_dur:.4f}:offset={offset:.4f}[{next_v}]"
                )
                prev_v = next_v
                if has_audio:
                    next_a = f"ax{i}"
                    filters.append(
                        f"[{prev_a}][at{i}]acrossfade=d={fade_dur:.4f}:c1=tri:c2=tri[{next_a}]"
                    )
                    prev_a = next_a
                seg_actual = (eff_duration - i * seg_len) if i == n_segs - 1 else seg_len
                running_dur = offset + seg_actual
            v_cur = prev_v
            if has_audio:
                a_cur = prev_a
            eff_duration = max(0.5, running_dur)
            applied.append("叠化转场")

    # Stage 4: ultra-low opacity scenic PIP
    if pip_idx is not None:
        alpha = opts["pip"]["opacity"] / 100.0
        filters.append(
            f"[{pip_idx}:v]fps={fps:.6f},scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
            f"crop={out_w}:{out_h},setsar=1,format=rgba,colorchannelmixer=aa={alpha:.4f}[pip_ov]"
        )
        filters.append(f"[{v_cur}][pip_ov]overlay=0:0:shortest=1:format=auto,format=yuv420p[v_pip]")
        v_cur = "v_pip"
        applied.append(f"画中画({opts['pip']['opacity']}%)")

    # Stage 5: diagonal light sweep
    if sweep_idx is not None:
        sw_alpha = opts["sweep"]["intensity"] / 100.0
        filters.append(f"[{v_cur}]fps={fps:.6f},settb=1/90000,setpts=PTS-STARTPTS,format=yuv420p[v_sw_in]")
        filters.append(
            f"[{sweep_idx}:v]fps={fps:.6f},scale={out_w}:{out_h},setsar=1,settb=1/90000,"
            f"setpts=PTS-STARTPTS,format=yuv420p[sw_ov]"
        )
        filters.append(f"[v_sw_in][sw_ov]blend=all_mode=screen:all_opacity={sw_alpha:.3f}:shortest=1[v_sw]")
        v_cur = "v_sw"
        applied.append("扫光")

    # Stage 6: moving watermark
    if wm_idx is not None:
        dur_safe = max(0.5, eff_duration)
        direction = opts["watermark"]["direction"]
        if direction == "tr_bl":
            pos_expr = f"x='W*0.96-w-(W*0.92-w)*min(1,t/{dur_safe:.3f})':y='H*0.05+(H*0.88-h)*min(1,t/{dur_safe:.3f})'"
        elif direction == "drift":
            pos_expr = "x='W*0.08+(W*0.84-w)*(0.5+0.46*sin(t*0.65))':y='H*0.08+(H*0.84-h)*(0.5+0.44*cos(t*0.47))'"
        else:
            pos_expr = f"x='W*0.04+(W*0.92-w)*min(1,t/{dur_safe:.3f})':y='H*0.05+(H*0.88-h)*min(1,t/{dur_safe:.3f})'"
        filters.append(f"[{v_cur}][{wm_idx}:v]overlay={pos_expr}:shortest=1:format=auto,format=yuv420p[v_wm]")
        v_cur = "v_wm"
        applied.append("移动水印")

    return ";".join(filters), v_cur, a_cur, eff_duration, applied


# ============================================================
# FFprobe & Media Verification
# ============================================================

def _parse_fps(rate_str: str) -> float:
    if not rate_str or rate_str == "0/0":
        return 30.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            v = float(num) / d if d else 30.0
            return v if 1.0 <= v <= 120.0 else 30.0
        except ValueError:
            return 30.0
    try:
        v = float(rate_str)
        return v if 1.0 <= v <= 120.0 else 30.0
    except ValueError:
        return 30.0


def _display_aspect_ratio(stream: dict[str, Any], width: int, height: int) -> float:
    numerator, _, denominator = str(stream.get("sample_aspect_ratio") or "").partition(":")
    if numerator.isdecimal() and denominator.isdecimal() and int(numerator) and int(denominator):
        width *= int(numerator)
        height *= int(denominator)
    rotation = next(
        (item["rotation"] for item in stream.get("side_data_list") or [] if "rotation" in item),
        (stream.get("tags") or {}).get("rotate", 0),
    )
    try:
        angle = float(rotation) % 180
    except (ValueError, TypeError):
        angle = 0
    if angle == 90:
        return height / width
    if angle and math.isfinite(angle):
        sin, cos = abs(math.sin(math.radians(angle))), abs(math.cos(math.radians(angle)))
        return (width * cos + height * sin) / (width * sin + height * cos)
    return width / height


def _capture_media_process(
    cmd: list[str], *,
    timeout: float,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[int, bytes, bytes]:
    end = min(deadline if deadline is not None else math.inf, time.monotonic() + timeout)
    _check_deadline(end, cancel_event)
    with _managed_popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as proc:
        try:
            while True:
                _check_deadline(end, cancel_event)
                try:
                    stdout, stderr = proc.communicate(timeout=min(0.15, max(0.01, end - time.monotonic())))
                except subprocess.TimeoutExpired:
                    continue
                _check_deadline(end, cancel_event)
                return proc.returncode, stdout, stderr
        finally:
            if proc.poll() is None:
                terminate_process_tree(proc)
                proc.wait(timeout=5)


def probe_video(
    video_path: Path, ffprobe_exe: str | None = None, custom_ffmpeg_path: str = "", *,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    exe = ffprobe_exe or require_ffprobe(custom_ffmpeg_path)
    if not Path(video_path).is_file():
        raise MediaError(f"视频文件不存在: {video_path}")
    cmd = [
        exe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(video_path),
    ]
    rc, stdout, stderr = _capture_media_process(cmd, timeout=30, deadline=deadline, cancel_event=cancel_event)
    if rc:
        raise MediaError(f"ffprobe 检测失败: {stderr.decode(errors='ignore')[:200]}")
    info = json.loads(stdout.decode("utf-8", errors="ignore") or "{}")
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    v_stream = next(
        (s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")),
        None,
    )
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v_stream:
        raise MediaError("视频文件不包含有效视频流。")

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise MediaError("无法读取视频分辨率。")

    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    if not math.isfinite(duration) or duration <= 0:
        raise MediaError("视频时长无效。")

    fps = _parse_fps(str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "30/1"))
    v_dur = float(v_stream.get("duration") or duration)
    a_dur = float(a_stream.get("duration") or duration) if a_stream else 0.0
    tags = fmt.get("tags") or {}

    return {
        "width": width,
        "height": height,
        "display_aspect_ratio": _display_aspect_ratio(v_stream, width, height),
        "duration": duration,
        "video_duration": v_dur,
        "audio_duration": a_dur,
        "fps": fps,
        "audio": a_stream is not None,
        "vcodec": v_stream.get("codec_name", ""),
        "acodec": a_stream.get("codec_name", "") if a_stream else "",
        "size": Path(video_path).stat().st_size,
        "tags": tags,
    }


def _run_ffmpeg_decode_probe(
    ff: str, args: list[str], *, timeout: float = 30.0,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> tuple[bool, int, str]:
    rc, stdout, stderr = _capture_media_process(
        [ff, "-v", "error", "-xerror", "-nostdin", *args, "-progress", "pipe:1", "-f", "null", "-"],
        timeout=timeout, deadline=deadline, cancel_event=cancel_event,
    )
    stdout_txt = stdout.decode("utf-8", errors="ignore")
    frames = 0
    for line in stdout_txt.splitlines():
        if line.startswith("frame="):
            val = line.split("=", 1)[1].strip()
            if val.isdigit():
                frames = max(frames, int(val))
    err_txt = stderr.decode("utf-8", errors="ignore").strip()
    return rc == 0, frames, err_txt


def verify_video_integrity(
    video_path: Path,
    ffmpeg_exe: str | None = None,
    ffprobe_exe: str | None = None,
    custom_ffmpeg_path: str = "",
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run ffprobe metadata check + strict head & tail FFmpeg decode verification (-xerror + decoded frames)."""
    meta = probe_video(
        video_path, ffprobe_exe=ffprobe_exe, custom_ffmpeg_path=custom_ffmpeg_path,
        deadline=deadline, cancel_event=cancel_event,
    )
    ff = ffmpeg_exe or find_ffmpeg_binary("ffmpeg", custom_ffmpeg_path)
    if ff:
        dur = float(meta.get("duration") or 0.0)
        if dur <= 2.0:
            ok, frames, err = _run_ffmpeg_decode_probe(
                ff, ["-i", str(video_path), "-map", "0:v:0"],
                deadline=deadline, cancel_event=cancel_event,
            )
            if not ok or frames <= 0:
                raise MediaError(f"视频解码校验失败: {err[:200] or '未解出有效视频帧'}")
        else:
            ok_h, frames_h, err_h = _run_ffmpeg_decode_probe(
                ff, ["-i", str(video_path), "-t", "1", "-map", "0:v:0"],
                deadline=deadline, cancel_event=cancel_event,
            )
            if not ok_h or frames_h <= 0:
                raise MediaError(f"视频头部解码校验失败: {err_h[:200] or '未解出有效视频帧'}")
            ok_t, frames_t, err_t = _run_ffmpeg_decode_probe(
                ff, ["-sseof", "-1", "-i", str(video_path), "-t", "1", "-map", "0:v:0"],
                deadline=deadline, cancel_event=cancel_event,
            )
            if not ok_t or frames_t <= 0:
                # If seeking near EOF failed or produced no frame (e.g. truncated tail), fail clearly
                raise MediaError(f"视频尾部解码校验失败（文件可能截断或损坏）: {err_t[:200] or '尾部未解出有效视频帧'}")
    return meta


# ============================================================
# Main Dedup Execution Pipeline
# ============================================================

def run_dedup(
    input_path: Path,
    output_path: Path,
    options: dict[str, Any] | None = None,
    *,
    assets_dir: Path,
    custom_ffmpeg_path: str = "",
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    allow_nvenc: bool = True,
) -> dict[str, Any]:
    """Execute 6-stage FFmpeg deduplication pipeline with NVENC auto-fallback and integrity check."""
    ffmpeg_exe = find_ffmpeg_binary("ffmpeg", custom_ffmpeg_path)
    ffprobe_exe = require_ffprobe(custom_ffmpeg_path)
    if not ffmpeg_exe:
        raise MediaError("未检测到 FFmpeg/FFprobe，请在系统设置中配置路径或放入 tools/ffmpeg/bin/。")

    opts = normalize_dedup_options(options)
    job_started = time.monotonic()
    meta = probe_video(input_path, ffprobe_exe=ffprobe_exe, cancel_event=cancel_event)
    max_seconds = max(300.0, min(1800.0, meta["duration"] * 20.0))
    deadline = job_started + max_seconds
    out_w = meta["width"] - (meta["width"] % 2)
    out_h = meta["height"] - (meta["height"] % 2)

    input_args: list[str] = ["-i", str(input_path)]
    next_idx = 1
    pip_idx: int | None = None
    sweep_idx: int | None = None
    wm_idx: int | None = None

    tmp_dir = Path(tempfile.mkdtemp(prefix="zidongbanyun_dedup_"))
    try:
        if opts["pip"]["enabled"]:
            pip_asset = ensure_scenic_asset(
                ffmpeg_exe, assets_dir, opts["pip"]["preset"], deadline=deadline, cancel_event=cancel_event,
            )
            input_args.extend(["-stream_loop", "-1", "-i", str(pip_asset)])
            pip_idx = next_idx
            next_idx += 1

        if opts["sweep"]["enabled"]:
            sweep_asset = ensure_sweep_asset(
                ffmpeg_exe, assets_dir, opts["sweep"]["interval"], deadline=deadline, cancel_event=cancel_event,
            )
            input_args.extend(["-stream_loop", "-1", "-i", str(sweep_asset)])
            sweep_idx = next_idx
            next_idx += 1

        if opts["watermark"]["enabled"] and opts["watermark"]["text"]:
            scale_ratio = max(0.5, min(out_w, out_h) / 720.0)
            scaled_size = max(14, int(round(opts["watermark"]["size"] * scale_ratio)))
            wm_path = render_watermark_png(
                opts["watermark"]["text"],
                scaled_size,
                opts["watermark"]["opacity"],
                tmp_dir / "watermark.png",
            )
            input_args.extend(["-loop", "1", "-i", str(wm_path)])
            wm_idx = next_idx
            next_idx += 1

        filter_graph, v_label, a_label, eff_duration, applied = build_dedup_filter_graph(
            meta, opts, pip_idx=pip_idx, sweep_idx=sweep_idx, wm_idx=wm_idx
        )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = output_path.with_suffix(".dedup_tmp.mp4")

        def _execute(use_nvenc: bool) -> None:
            _check_deadline(deadline, cancel_event)
            enc_args = h264_encode_args(
                ffmpeg_exe, out_w, out_h, crf=20, preset="fast", allow_nvenc=use_nvenc,
                cancel_event=cancel_event,
            )
            cmd: list[str] = [
                ffmpeg_exe, "-y", "-nostdin", "-v", "error",
                *input_args,
                "-filter_complex", filter_graph,
                "-map", f"[{v_label}]",
            ]
            if a_label:
                if ":" in a_label:
                    cmd.extend(["-map", a_label])
                else:
                    cmd.extend(["-map", f"[{a_label}]"])
                cmd.extend(["-c:a", "aac", "-b:a", "128k"])
            else:
                cmd.append("-an")

            cmd.extend([
                *enc_args,
                "-map_metadata", "-1",
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                str(tmp_out),
            ])

            stderr_lines: list[str] = []
            with _managed_popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="ignore",
            ) as proc:
                assert proc.stdout is not None
                assert proc.stderr is not None

                def _drain_stderr() -> None:
                    for line in proc.stderr:  # type: ignore[union-attr]
                        stderr_lines.append(line.strip())

                def _drain_stdout() -> None:
                    for raw_line in proc.stdout:  # type: ignore[union-attr]
                        if cancel_event and cancel_event.is_set():
                            break
                        line = raw_line.strip()
                        if line.startswith("out_time_us="):
                            val_str = line.split("=", 1)[1].strip()
                            try:
                                us = int(val_str)
                                cur_sec = us / 1_000_000.0
                                pct = min(99.0, max(0.0, (cur_sec / max(0.1, eff_duration)) * 100.0))
                                if progress_cb:
                                    progress_cb(round(pct, 1), f"去重处理中 ({', '.join(applied) or '基础重编码'})")
                            except ValueError:
                                pass

                t_err = threading.Thread(target=_drain_stderr, daemon=True)
                t_out = threading.Thread(target=_drain_stdout, daemon=True)
                t_err.start()
                t_out.start()

                while proc.poll() is None:
                    if cancel_event and cancel_event.is_set():
                        terminate_process_tree(proc)
                        raise Cancelled("去重任务已取消")
                    if time.monotonic() >= deadline:
                        terminate_process_tree(proc)
                        raise MediaError(f"FFmpeg 去重处理超时（超过 {int(max_seconds)} 秒）")
                    time.sleep(0.15)

                rc = proc.wait(timeout=5)
                t_out.join(timeout=5)
                t_err.join(timeout=5)
                if cancel_event and cancel_event.is_set():
                    raise Cancelled("去重任务已取消")
                if rc != 0:
                    err_msg = " | ".join(stderr_lines[-5:]) or f"FFmpeg exited with code {rc}"
                    raise MediaError(err_msg)

        used_encoder = "h264_nvenc" if (allow_nvenc and out_w >= 256 and out_h >= 256 and nvenc_available(ffmpeg_exe)) else "libx264"
        try:
            try:
                _execute(use_nvenc=(used_encoder == "h264_nvenc"))
            except Cancelled:
                raise
            except MediaError:
                if used_encoder == "h264_nvenc":
                    # Runtime automatic fallback to libx264
                    tmp_out.unlink(missing_ok=True)
                    used_encoder = "libx264"
                    _execute(use_nvenc=False)
                else:
                    raise

            out_meta = verify_video_integrity(
                tmp_out, ffmpeg_exe=ffmpeg_exe, ffprobe_exe=ffprobe_exe,
                deadline=deadline, cancel_event=cancel_event,
            )
            os.replace(tmp_out, output_path)
        finally:
            tmp_out.unlink(missing_ok=True)
        if progress_cb:
            progress_cb(100.0, "去重完成")

        return {
            "output_path": str(output_path),
            "encoder": used_encoder,
            "applied_stages": applied,
            "input_meta": meta,
            "output_meta": out_meta,
            "expected_duration": round(eff_duration, 3),
        }
    finally:
        for p in tmp_dir.glob("*"):
            p.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
