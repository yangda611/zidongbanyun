"""
参考实现：提取自本地 quzimu 项目（quzimu/dedup.py + quzimu/media.py 核心片段）。
仅供云端开发实现 backend/services/dedup_engine.py 及 yt-dlp 无水印选流策略时直接参考复用。
"""

import copy
import json
import math
import os
import random
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


MAX_BYTES = 256 * 1024**2
MAX_PIXELS = 2_211_840


class MediaError(Exception):
    pass


class Cancelled(MediaError):
    pass


# ============================================================
# 1. yt-dlp TikTok 无水印格式筛选参考（来自 quzimu/media.py）
# ============================================================

def playback_format(formats):
    candidates = []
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

    def rank(item):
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
# 2. NVENC 硬件加速自动探测与回退（来自 quzimu/media.py）
# ============================================================

_NVENC_LOCK = threading.Lock()
_NVENC_AVAILABLE = None


def nvenc_available(ffmpeg_exe):
    global _NVENC_AVAILABLE
    if os.getenv("DEDUP_NVENC", "1").strip().lower() in ("0", "false", "no"):
        return False
    with _NVENC_LOCK:
        if _NVENC_AVAILABLE is not None:
            return _NVENC_AVAILABLE
        if not ffmpeg_exe:
            _NVENC_AVAILABLE = False
            return False
        try:
            res = subprocess.run(
                [
                    ffmpeg_exe, "-v", "error", "-nostdin",
                    "-f", "lavfi", "-i", "color=c=black:s=256x256:r=30:d=0.1",
                    "-frames:v", "1", "-c:v", "h264_nvenc", "-preset", "p4",
                    "-pix_fmt", "yuv420p", "-f", "null", "-",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            _NVENC_AVAILABLE = res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _NVENC_AVAILABLE = False
        return _NVENC_AVAILABLE


def h264_encode_args(ffmpeg_exe, width, height, *, crf=20, preset="fast", allow_nvenc=True):
    if allow_nvenc and width >= 256 and height >= 256 and nvenc_available(ffmpeg_exe):
        return [
            "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr",
            "-cq", str(crf + 1), "-b:v", "0", "-pix_fmt", "yuv420p",
        ]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]


# ============================================================
# 3. 6 阶段 FFmpeg 去重引擎核心实现（来自 quzimu/dedup.py）
# ============================================================

DEFAULT_DEDUP_OPTIONS = {
    "pip": {"enabled": True, "opacity": 2, "preset": "auto"},
    "frame_drop": {"enabled": True, "interval": 45},
    "watermark": {"enabled": False, "text": "", "opacity": 20, "size": 28, "direction": "tl_br"},
    "sweep": {"enabled": False, "interval": 4.0, "intensity": 30},
    "transitions": {"enabled": True, "interval": 5.0, "duration": 0.12},
    "sharpen": {"enabled": True, "strength": 20},
    "mirror": {"enabled": False},
}


def normalize_dedup_options(raw=None):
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


def _write_frames_mp4(ffmpeg_exe, frames, fps, out_path):
    h, w = frames[0].shape[:2]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.mp4")
    cmd = [
        ffmpeg_exe, "-y", "-v", "error", "-f", "rawvideo", "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps}",
        "-i", "-", "-c:v", "libx264", "-preset", "fast", "-crf", "22",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        for frame in frames:
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        stderr = proc.stderr.read()
        if proc.wait(timeout=60) != 0:
            raise MediaError(f"Failed to generate built-in asset: {stderr.decode(errors='ignore')[:160]}")
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)


def generate_scenic_loop(ffmpeg_exe, kind, out_path):
    """合成无缝循环风景画中画素材：meadow_sky / ocean_sunset / alpine_mist。"""
    w, h, fps, total = 480, 270, 24, 72
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    xn = xx / w
    yn = yy / h
    frames = []
    for idx in range(total):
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
    _write_frames_mp4(ffmpeg_exe, frames, fps, out_path)


def generate_sweep_loop(ffmpeg_exe, interval, out_path):
    """合成纯黑底斜向柔和扫光循环视频。"""
    w, h, fps = 240, 240, 24
    total = max(24, int(round(interval * fps)))
    sweep_frames = max(16, int(round(min(1.4, interval * 0.45) * fps)))
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    diag = (xx / w) * 0.85 + (yy / h) * 0.65
    frames = []
    for idx in range(total):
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
    _write_frames_mp4(ffmpeg_exe, frames, fps, out_path)


def render_watermark_png(text, font_size, opacity_percent, out_path):
    """使用 Pillow 渲染带阴影的透明 PNG 水印（兼容 Windows 中文字体）。"""
    font_candidates = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    font_path = next((p for p in font_candidates if os.path.isfile(p)), None)
    font = None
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
    tw = max(8, bbox[2] - bbox[0])
    th = max(8, bbox[3] - bbox[1])
    pad = max(10, font_size // 3)
    img = Image.new("RGBA", (tw + pad * 2, th + pad * 2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    alpha = max(12, min(255, int(round(255 * (opacity_percent / 100.0)))))
    shadow_alpha = max(8, int(round(alpha * 0.55)))
    x0 = pad - bbox[0]
    y0 = pad - bbox[1]
    draw.text((x0 + 2, y0 + 2), text, font=font, fill=(0, 0, 0, shadow_alpha))
    draw.text((x0, y0), text, font=font, fill=(255, 255, 255, alpha))
    img.save(out_path, format="PNG")
    return out_path


def build_dedup_filter_graph(meta, opts, pip_idx=None, sweep_idx=None, wm_idx=None):
    """
    根据视频元数据与标准化后的 opts 构建完整的 FFmpeg -filter_complex 滤镜链。
    返回 (filter_graph_str, final_v_label, final_a_label, eff_duration, applied_list)。
    """
    out_w = meta["width"] - (meta["width"] % 2)
    out_h = meta["height"] - (meta["height"] % 2)
    duration = meta["duration"]
    fps = meta["fps"]
    has_audio = meta["audio"]

    filters = []
    applied = []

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
    a_cur = "0:a" if has_audio else None
    eff_duration = duration

    # Stage 2: frame_drop + atempo sync
    if opts["frame_drop"]["enabled"]:
        total_frames = max(1, int(round(fps * duration)))
        interval = opts["frame_drop"]["interval"]
        eff_interval = interval if total_frames >= interval else (max(15, total_frames // 2) if total_frames >= 24 else 0)
        if eff_interval > 1:
            dropped = total_frames // eff_interval
            kept = max(1, total_frames - dropped)
            if dropped > 0 and kept < total_frames:
                filters.append(f"[{v_cur}]select='mod(n+1,{eff_interval})',setpts=N/({fps:.6f}*TB),fps={fps:.6f}[v_fd]")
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
        n_segs = 2 if eff_duration < seg_interval * 1.35 else min(12, max(2, int(math.ceil(eff_duration / seg_interval))))
        seg_len = eff_duration / n_segs
        if seg_len > fade_dur * 2.5 and n_segs >= 2:
            filters.append(f"[{v_cur}]split={n_segs}" + "".join(f"[vs{i}]" for i in range(n_segs)))
            if has_audio:
                filters.append(f"[{a_cur}]asplit={n_segs}" + "".join(f"[as{i}]" for i in range(n_segs)))
            for i in range(n_segs):
                start_t = i * seg_len
                end_t = eff_duration if i == n_segs - 1 else (i + 1) * seg_len
                filters.append(f"[vs{i}]trim=start={start_t:.4f}:end={end_t:.4f},setpts=PTS-STARTPTS,fps={fps:.6f}[vt{i}]")
                if has_audio:
                    filters.append(f"[as{i}]atrim=start={start_t:.4f}:end={end_t:.4f},asetpts=PTS-STARTPTS[at{i}]")
            prev_v = "vt0"
            prev_a = "at0" if has_audio else None
            running_dur = seg_len
            for i in range(1, n_segs):
                offset = max(0.05, running_dur - fade_dur)
                next_v = f"vx{i}"
                filters.append(f"[{prev_v}][vt{i}]xfade=transition=fade:duration={fade_dur:.4f}:offset={offset:.4f}[{next_v}]")
                prev_v = next_v
                if has_audio:
                    next_a = f"ax{i}"
                    filters.append(f"[{prev_a}][at{i}]acrossfade=d={fade_dur:.4f}:c1=tri:c2=tri[{next_a}]")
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
