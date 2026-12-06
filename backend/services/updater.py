"""v2rayN-style GitHub Releases update checker & safe Windows self-updater (preserves data/ and tools/)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

from backend.config import get_app_root
from backend.version import APP_VERSION, DEFAULT_UPDATE_REPO, RELEASE_ASSET_PREFIX

GITHUB_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": f"T2Y-Updater/{APP_VERSION}",
}

PRESERVED_TOP_LEVEL_NAMES = frozenset({"data", "tools"})
_VALID_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class UpdaterError(Exception):
    """Raised when checking, downloading, verifying, or staging an update fails."""


def normalize_repo(repo: str | None) -> str:
    cleaned = (repo or "").strip().strip("/")
    if cleaned.startswith(("https://github.com/", "http://github.com/")):
        cleaned = cleaned.split("github.com/", 1)[1].strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    if not cleaned:
        return DEFAULT_UPDATE_REPO
    if not _VALID_REPO_RE.match(cleaned):
        raise UpdaterError(f"无效的 GitHub 仓库格式: {repo}（应为 owner/repo）")
    return cleaned


def parse_version(raw: str | None) -> tuple[int, ...]:
    """Parse 'v1.2.3-beta' / '1.2.3' into comparable numeric tuple (1, 2, 3)."""
    text = (raw or "").strip()
    if text.lower().startswith("v"):
        text = text[1:]
    core = re.split(r"[-+]", text, maxsplit=1)[0]
    parts = [int(p) for p in re.findall(r"\d+", core)]
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    lv = list(parse_version(latest))
    cv = list(parse_version(current))
    width = max(len(lv), len(cv))
    lv.extend([0] * (width - len(lv)))
    cv.extend([0] * (width - len(cv)))
    return tuple(lv) > tuple(cv)


def _select_release_assets(assets: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Pick the best Windows zip asset and optional SHA256SUMS.txt asset."""
    zip_candidates: list[tuple[int, dict[str, Any]]] = []
    sha_asset: dict[str, Any] | None = None

    for item in assets or []:
        name = str(item.get("name") or "")
        low = name.lower()
        if not item.get("browser_download_url"):
            continue
        if low in ("sha256sums.txt", "checksums.txt") or low.endswith(".sha256"):
            sha_asset = item
            continue
        if not low.endswith(".zip"):
            continue
        score = 0
        if low.startswith(RELEASE_ASSET_PREFIX.lower()):
            score += 100
        if "win" in low or "windows" in low:
            score += 50
        if "x64" in low or "amd64" in low:
            score += 20
        zip_candidates.append((score, item))

    zip_candidates.sort(key=lambda x: x[0], reverse=True)
    return (zip_candidates[0][1] if zip_candidates else None), sha_asset


def can_self_update() -> bool:
    """Self-update replaces packaged zidongbanyun.exe + _internal/ on Windows."""
    return os.name == "nt" and bool(getattr(sys, "frozen", False))


def _client_kwargs(proxy_url: str = "", timeout: float = 15.0) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": dict(GITHUB_API_HEADERS),
    }
    if proxy_url and proxy_url.strip():
        kwargs["proxy"] = proxy_url.strip()
    return kwargs


async def check_for_update(
    repo: str | None = None,
    *,
    proxy_url: str = "",
    current_version: str = APP_VERSION,
) -> dict[str, Any]:
    """Query GitHub Releases latest endpoint and compare against current_version."""
    norm_repo = normalize_repo(repo)
    api_url = f"https://api.github.com/repos/{norm_repo}/releases/latest"

    try:
        async with httpx.AsyncClient(**_client_kwargs(proxy_url, timeout=15.0)) as client:
            resp = await client.get(api_url)
    except Exception as exc:
        raise UpdaterError(f"连接 GitHub 检查更新失败（可检查网络或全局代理）: {exc}") from exc

    if resp.status_code == 404:
        return {
            "ok": True,
            "repo": norm_repo,
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_name": "",
            "release_notes": "",
            "release_url": f"https://github.com/{norm_repo}/releases",
            "published_at": "",
            "asset_name": "",
            "asset_size": 0,
            "download_url": "",
            "sha256_url": "",
            "can_self_update": can_self_update(),
            "message": "仓库暂未发布任何正式 Release 版本",
        }
    if resp.status_code == 403 and "rate limit" in resp.text.lower():
        raise UpdaterError("GitHub API 请求频率受限，请稍后再试或切换代理。")
    if resp.status_code >= 400:
        raise UpdaterError(f"GitHub 检查更新返回 HTTP {resp.status_code}")

    data = resp.json()
    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV") or current_version
    zip_asset, sha_asset = _select_release_assets(data.get("assets") or [])
    has_upd = bool(tag) and is_newer_version(latest_ver, current_version)

    return {
        "ok": True,
        "repo": norm_repo,
        "current_version": current_version,
        "latest_version": latest_ver,
        "has_update": has_upd,
        "release_name": str(data.get("name") or tag),
        "release_notes": str(data.get("body") or "").strip(),
        "release_url": str(data.get("html_url") or f"https://github.com/{norm_repo}/releases"),
        "published_at": str(data.get("published_at") or ""),
        "asset_name": str((zip_asset or {}).get("name") or ""),
        "asset_size": int((zip_asset or {}).get("size") or 0),
        "download_url": str((zip_asset or {}).get("browser_download_url") or ""),
        "sha256_url": str((sha_asset or {}).get("browser_download_url") or ""),
        "can_self_update": can_self_update(),
        "message": f"发现新版本 v{latest_ver}" if has_upd else f"当前已是最新版本 v{current_version}",
    }


def parse_expected_sha256(sums_text: str, asset_name: str) -> str:
    """Parse SHA-256 hex digest for asset_name from SHA256SUMS.txt."""
    target = asset_name.strip().lower()
    for line in (sums_text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            fname = parts[-1].lstrip("*").strip().lower()
            if fname == target or Path(fname).name == target:
                return parts[0].lower()
    # Single-hash file fallback
    only = (sums_text or "").strip().split()
    if len(only) == 1 and re.fullmatch(r"[0-9a-fA-F]{64}", only[0]):
        return only[0].lower()
    return ""


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Extract release zip safely (preventing Zip-Slip) and locate the folder containing zidongbanyun.exe."""
    if dest_dir.exists():
        shutil.rmtree(dest_dir, ignore_errors=True)
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (resolved_dest / member.filename).resolve()
            if not member_path.is_relative_to(resolved_dest):
                raise UpdaterError(f"更新包包含非法路径: {member.filename}")
        zf.extractall(resolved_dest)

    # Locate the directory containing zidongbanyun.exe (either root or one nested folder like zidongbanyun/)
    if (resolved_dest / "zidongbanyun.exe").is_file():
        return resolved_dest
    for child in resolved_dest.iterdir():
        if child.is_dir() and (child / "zidongbanyun.exe").is_file():
            return child
    raise UpdaterError("更新包结构异常：未找到 zidongbanyun.exe")


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def generate_apply_script(
    script_path: Path,
    *,
    pid: int,
    app_dir: Path,
    staged_dir: Path,
    exe_name: str = "zidongbanyun.exe",
    cleanup_dir: Path | None = None,
) -> Path:
    """Generate a detached PowerShell 5.1 updater script that swaps EXE + _internal while preserving data/ and tools/."""
    app_dir_s = str(app_dir.resolve())
    staged_dir_s = str(staged_dir.resolve())
    exe_path_s = str((app_dir / exe_name).resolve())
    cleanup_s = str(cleanup_dir.resolve()) if cleanup_dir else ""
    log_path_s = str((app_dir / "data" / "logs" / "updater.log").resolve())

    script = f"""$ErrorActionPreference = 'Stop'
$TargetPid = {int(pid)}
$AppDir = {_ps_quote(app_dir_s)}
$StagedDir = {_ps_quote(staged_dir_s)}
$ExePath = {_ps_quote(exe_path_s)}
$CleanupDir = {_ps_quote(cleanup_s)}
$LogPath = {_ps_quote(log_path_s)}
$Preserved = @('data', 'tools')

function Write-UpdateLog($msg) {{
    try {{
        $dir = Split-Path -Parent $LogPath
        if ($dir -and -not (Test-Path $dir)) {{ New-Item -ItemType Directory -Force -Path $dir | Out-Null }}
        $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
        Add-Content -Path $LogPath -Value "[$ts] $msg" -Encoding UTF8
    }} catch {{}}
}}

Write-UpdateLog "Updater started (waiting for PID $TargetPid to exit)..."

# Wait up to 35 seconds for the running app process to exit cleanly
for ($i = 0; $i -lt 70; $i++) {{
    $proc = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
    if (-not $proc) {{ break }}
    Start-Sleep -Milliseconds 500
}}
Start-Sleep -Milliseconds 600

$BackupDir = Join-Path $AppDir '_update_rollback_bak'
if (Test-Path $BackupDir) {{ Remove-Item -Recurse -Force $BackupDir -ErrorAction SilentlyContinue }}
New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null

try {{
    # Backup existing non-preserved items (never touch data/ or tools/)
    Get-ChildItem -Path $AppDir -Force | ForEach-Object {{
        if ($Preserved -contains $_.Name.ToLower()) {{ return }}
        if ($_.Name -eq '_update_rollback_bak') {{ return }}
        Move-Item -Path $_.FullName -Destination (Join-Path $BackupDir $_.Name) -Force
    }}

    # Move new staged items into AppDir (skipping any accidental data/ or tools/ in package)
    Get-ChildItem -Path $StagedDir -Force | ForEach-Object {{
        if ($Preserved -contains $_.Name.ToLower()) {{ return }}
        Copy-Item -Path $_.FullName -Destination (Join-Path $AppDir $_.Name) -Recurse -Force
    }}

    Write-UpdateLog "Update files applied successfully; cleaning rollback backup."
    Remove-Item -Recurse -Force $BackupDir -ErrorAction SilentlyContinue
}} catch {{
    Write-UpdateLog "Update failed: $($_.Exception.Message). Rolling back..."
    try {{
        Get-ChildItem -Path $AppDir -Force | ForEach-Object {{
            if ($Preserved -contains $_.Name.ToLower()) {{ return }}
            if ($_.Name -eq '_update_rollback_bak') {{ return }}
            Remove-Item -Recurse -Force $_.FullName -ErrorAction SilentlyContinue
        }}
        Get-ChildItem -Path $BackupDir -Force | ForEach-Object {{
            Move-Item -Path $_.FullName -Destination (Join-Path $AppDir $_.Name) -Force
        }}
        Remove-Item -Recurse -Force $BackupDir -ErrorAction SilentlyContinue
        Write-UpdateLog "Rollback completed."
    }} catch {{
        Write-UpdateLog "Rollback error: $($_.Exception.Message)"
    }}
}}

if ($CleanupDir -and (Test-Path $CleanupDir)) {{
    Remove-Item -Recurse -Force $CleanupDir -ErrorAction SilentlyContinue
}}

if (Test-Path $ExePath) {{
    Write-UpdateLog "Relaunching $ExePath ..."
    Start-Process -FilePath $ExePath -WorkingDirectory $AppDir
}}
"""
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script, encoding="utf-8-sig")
    return script_path


async def download_and_apply_update(
    *,
    download_url: str,
    asset_name: str = "",
    sha256_url: str = "",
    temp_dir: Path,
    proxy_url: str = "",
    progress_cb: Callable[[str, float, str], None] | None = None,
    shutdown_cb: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Download, verify, extract, spawn detached Windows updater script, and trigger graceful restart."""
    if not download_url or not download_url.startswith(("https://", "http://")):
        raise UpdaterError("Release 中未找到可下载的 Windows 更新压缩包。")
    if not can_self_update():
        raise UpdaterError("当前为源码开发运行模式，仅打包后的桌面版支持自动替换重启；请前往 GitHub Release 页面查看。")

    work_dir = temp_dir / "update_staging"
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    zip_path = work_dir / (asset_name or "T2Y-update.zip")
    extract_dir = work_dir / "extracted"

    def _emit(stage: str, pct: float, msg: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, msg)

    _emit("downloading", 2.0, "正在连接 GitHub 下载更新包...")

    # Optional SHA-256 sums fetch
    expected_sha256 = ""
    if sha256_url:
        try:
            async with httpx.AsyncClient(**_client_kwargs(proxy_url, timeout=15.0)) as client:
                r_sha = await client.get(sha256_url)
                if r_sha.status_code == 200:
                    expected_sha256 = parse_expected_sha256(r_sha.text, asset_name or zip_path.name)
        except Exception:
            expected_sha256 = ""

    # Stream download zip
    try:
        async with httpx.AsyncClient(**_client_kwargs(proxy_url, timeout=300.0)) as client:
            async with client.stream("GET", download_url) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length") or 0)
                downloaded = 0
                last_pct = 0.0
                with zip_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            pct = round(min(84.0, 2.0 + (downloaded / total) * 82.0), 1)
                            if pct - last_pct >= 1.5 or downloaded == total:
                                last_pct = pct
                                _emit(
                                    "downloading",
                                    pct,
                                    f"正在下载更新包 {downloaded / 1024 / 1024:.1f} / {total / 1024 / 1024:.1f} MB",
                                )
    except Exception as exc:
        raise UpdaterError(f"下载更新包失败（请检查网络或代理设置）: {exc}") from exc

    if expected_sha256:
        _emit("verifying", 88.0, "正在校验更新包 SHA-256 完整性...")
        actual_sha = compute_sha256(zip_path)
        if actual_sha != expected_sha256:
            raise UpdaterError(f"更新包校验失败（SHA-256 不匹配），已中止更新以保护本地程序。")

    _emit("extracting", 92.0, "正在解压更新包（将完整保留 data/ 与 tools/）...")
    staged_root = safe_extract_zip(zip_path, extract_dir)

    app_dir = get_app_root()
    script_path = temp_dir / "apply_update.ps1"
    generate_apply_script(
        script_path,
        pid=os.getpid(),
        app_dir=app_dir,
        staged_dir=staged_root,
        exe_name=Path(sys.executable).name if getattr(sys, "frozen", False) else "zidongbanyun.exe",
        cleanup_dir=work_dir,
    )

    _emit("restarting", 100.0, "更新包就绪，正在关闭并重启新版 T2Y...")

    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
        ],
        close_fds=True,
        creationflags=creationflags,
    )

    if shutdown_cb is not None:
        import threading

        threading.Timer(0.8, shutdown_cb).start()

    return {"ok": True, "restarting": True, "message": "更新已就绪，应用即将重启"}
