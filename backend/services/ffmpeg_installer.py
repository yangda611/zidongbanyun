"""One-click portable FFmpeg & FFprobe installer for Windows beginners."""

from __future__ import annotations

import os
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

FFMPEG_WINDOWS_URLS = [
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
]


class FFmpegInstallError(Exception):
    pass


_INSTALL_LOCK = threading.Lock()


def extract_ffmpeg_from_zip(zip_path: Path, target_bin_dir: Path) -> dict[str, str]:
    """Extract both ffmpeg.exe and ffprobe.exe to temp files first, verify both exist, then replace as a pair."""
    target_bin_dir.mkdir(parents=True, exist_ok=True)
    staged: dict[str, tuple[Path, Path]] = {}

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                fname = Path(member.filename).name.lower()
                if fname in ("ffmpeg.exe", "ffprobe.exe") and fname not in staged:
                    dest = target_bin_dir / fname
                    tmp_dest = target_bin_dir / f".{fname}.{os.getpid()}.tmp"
                    with zf.open(member, "r") as src, tmp_dest.open("wb") as dst:
                        while True:
                            chunk = src.read(256 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                    if tmp_dest.stat().st_size == 0:
                        raise FFmpegInstallError(f"压缩包中的 {fname} 为空文件。")
                    staged[fname] = (tmp_dest, dest)

        if "ffmpeg.exe" not in staged or "ffprobe.exe" not in staged:
            raise FFmpegInstallError("压缩包中未同时找到 ffmpeg.exe 和 ffprobe.exe。")

        extracted: dict[str, str] = {}
        for fname in ("ffmpeg.exe", "ffprobe.exe"):
            tmp_dest, dest = staged[fname]
            os.replace(tmp_dest, dest)
            extracted[fname.removesuffix(".exe")] = str(dest)
        return extracted
    except FFmpegInstallError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise FFmpegInstallError(f"FFmpeg 压缩包损坏或解压失败: {exc}") from exc
    finally:
        for tmp_dest, _ in staged.values():
            tmp_dest.unlink(missing_ok=True)


def install_portable_ffmpeg(
    target_bin_dir: Path,
    *,
    proxy_url: str = "",
    urls: list[str] | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
) -> dict[str, Any]:
    """Download Windows FFmpeg essentials archive and install ffmpeg.exe + ffprobe.exe into target_bin_dir."""
    if not _INSTALL_LOCK.acquire(blocking=False):
        raise FFmpegInstallError("FFmpeg 正在下载安装中，请稍候不要重复点击。")

    try:
        candidate_urls = urls or list(FFMPEG_WINDOWS_URLS)
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(25.0, read=180.0),
            "follow_redirects": True,
            "headers": {"User-Agent": "zidongbanyun-ffmpeg-installer/1.0"},
        }
        if proxy_url and proxy_url.strip():
            client_kwargs["proxy"] = proxy_url.strip()

        last_err = ""
        extracted: dict[str, str] | None = None
        with tempfile.TemporaryDirectory(prefix="zdb_ffmpeg_") as tmp_dir:
            zip_path = Path(tmp_dir) / "ffmpeg.zip"

            for idx, url in enumerate(candidate_urls, start=1):
                if progress_cb:
                    progress_cb(2.0, f"正在连接 FFmpeg 下载源 ({idx}/{len(candidate_urls)})...")
                try:
                    with httpx.Client(**client_kwargs) as client:
                        with client.stream("GET", url) as resp:
                            resp.raise_for_status()
                            total = int(resp.headers.get("content-length") or 0)
                            content_encoding = (resp.headers.get("content-encoding") or "").strip().lower()
                            done = 0
                            with zip_path.open("wb") as fh:
                                for chunk in resp.iter_bytes(chunk_size=256 * 1024):
                                    if not chunk:
                                        continue
                                    fh.write(chunk)
                                    done += len(chunk)
                                    if progress_cb and total > 0:
                                        pct = 5.0 + (done / total) * 78.0
                                        mb_done = done / (1024 * 1024)
                                        mb_tot = total / (1024 * 1024)
                                        progress_cb(
                                            round(min(83.0, pct), 1),
                                            f"正在下载 FFmpeg ({mb_done:.1f} / {mb_tot:.1f} MB)...",
                                        )
                            if total > 0 and not content_encoding and done != total:
                                raise FFmpegInstallError(f"下载不完整 ({done}/{total} bytes)")

                    if progress_cb:
                        progress_cb(88.0, "下载完成，正在校验并解压 ffmpeg.exe 与 ffprobe.exe...")
                    extracted = extract_ffmpeg_from_zip(zip_path, target_bin_dir)
                    break
                except Exception as exc:
                    last_err = f"{url}: {exc}"
                    zip_path.unlink(missing_ok=True)
                    extracted = None

            if not extracted:
                raise FFmpegInstallError(
                    f"自动下载或解压 FFmpeg 失败（建议先配置好全局代理后重试）: {last_err}"
                )

            if progress_cb:
                progress_cb(100.0, "FFmpeg & FFprobe 安装完成！")

            return {
                "ok": True,
                "bin_dir": str(target_bin_dir),
                "ffmpeg_path": extracted["ffmpeg"],
                "ffprobe_path": extracted["ffprobe"],
            }
    finally:
        _INSTALL_LOCK.release()
