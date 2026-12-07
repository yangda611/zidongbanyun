"""v2rayN-style GitHub Releases update checker & safe Windows onedir self-updater."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from backend.version import (
    APP_VERSION,
    DEFAULT_UPDATE_REPO,
    RELEASE_ASSET_PREFIX,
    TRUSTED_UPDATE_REPOS,
)

GITHUB_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": f"T2Y-Updater/{APP_VERSION}",
}
DOWNLOAD_HEADERS = {
    "Accept": "*/*",
    "User-Agent": f"T2Y-Updater/{APP_VERSION}",
}

TRUSTED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)

# Single source of truth passed into the PowerShell helper via JSON config
PRESERVED_TOP_LEVEL_NAMES = frozenset({"data", "tools"})
PROGRAM_MANIFEST_NAMES = ("zidongbanyun.exe", "_internal")
_VALID_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_UPDATE_LOCK = threading.Lock()
_UPDATE_HANDOFF_ACTIVE = False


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


def is_trusted_update_repo(repo: str | None) -> bool:
    try:
        return normalize_repo(repo).lower() in TRUSTED_UPDATE_REPOS
    except UpdaterError:
        return False


def validate_trusted_github_url(url: str, *, label: str = "下载地址", repo: str | None = None) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise UpdaterError(f"缺少受信任的{label}")
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() != "https" or host not in TRUSTED_DOWNLOAD_HOSTS:
        raise UpdaterError(f"拒绝不受信任的{label}（仅允许官方 HTTPS GitHub Release 链接）")
    if repo and host == "github.com":
        norm = normalize_repo(repo).lower()
        expected_prefix = f"/{norm}/releases/download/"
        if not parts.path.lower().startswith(expected_prefix):
            raise UpdaterError(f"{label}与受信任仓库 {norm} 不匹配")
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
    """Pick the best Windows zip asset and SHA256SUMS.txt asset."""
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


def get_install_dir() -> Path:
    """Always resolve actual frozen EXE install directory (independent of ZIDONGBANYUN_HOME)."""
    return Path(sys.executable).resolve().parent


def can_self_update() -> bool:
    """Only true Windows PyInstaller --onedir builds (sys._MEIPASS == install_dir/_internal) allow in-place update."""
    if os.name != "nt" or not bool(getattr(sys, "frozen", False)):
        return False
    install_dir = get_install_dir()
    expected_internal = (install_dir / "_internal").resolve()
    if not expected_internal.is_dir():
        return False
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return False
    try:
        return Path(meipass).resolve() == expected_internal
    except OSError:
        return False


def _client_kwargs(
    proxy_url: str = "", timeout: float = 15.0, *, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": True,
        "headers": dict(headers or GITHUB_API_HEADERS),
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
    trusted = norm_repo.lower() in TRUSTED_UPDATE_REPOS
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
            "trusted_repo": trusted,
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
            "can_self_update": can_self_update() and trusted,
            "message": "仓库暂未发布任何正式 Release 版本",
        }
    if resp.status_code == 403 and "rate limit" in resp.text.lower():
        raise UpdaterError("GitHub API 请求频率受限，请稍后再试或切换代理。")
    if resp.status_code >= 400:
        raise UpdaterError(f"GitHub 检查更新返回 HTTP {resp.status_code}")

    try:
        data = resp.json()
    except Exception as exc:
        raise UpdaterError(f"GitHub Release 返回格式异常: {exc}") from exc

    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV") or current_version
    zip_asset, sha_asset = _select_release_assets(data.get("assets") or [])
    has_upd = bool(tag) and is_newer_version(latest_ver, current_version)

    return {
        "ok": True,
        "repo": norm_repo,
        "trusted_repo": trusted,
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
        "can_self_update": can_self_update() and trusted,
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


def _is_zip_symlink(member: zipfile.ZipInfo) -> bool:
    mode = (member.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _win_long_path(path: Path) -> str:
    """Return an extended-length Windows path (`\\\\?\\...`) so deep dist-info files never hit MAX_PATH (260)."""
    s = os.path.abspath(str(path))
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s[2:]
    return "\\\\?\\" + s


def safe_extract_zip(zip_path: Path, dest_dir: Path, *, exe_name: str = "zidongbanyun.exe") -> Path:
    """Extract release zip safely (guarding Zip-Slip, symlinks & Windows MAX_PATH) and verify onedir manifest."""
    try:
        if dest_dir.exists():
            shutil.rmtree(_win_long_path(dest_dir), ignore_errors=True)
        os.makedirs(_win_long_path(dest_dir), exist_ok=True)
        resolved_dest = dest_dir.resolve()

        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.infolist()
            for member in members:
                if _is_zip_symlink(member):
                    raise UpdaterError(f"更新包包含非法符号链接: {member.filename}")
                member_path = (resolved_dest / member.filename).resolve()
                if not member_path.is_relative_to(resolved_dest):
                    raise UpdaterError(f"更新包包含非法路径: {member.filename}")
            for member in members:
                member_path = (resolved_dest / member.filename).resolve()
                long_target = _win_long_path(member_path)
                if member.is_dir():
                    os.makedirs(long_target, exist_ok=True)
                else:
                    os.makedirs(_win_long_path(member_path.parent), exist_ok=True)
                    with zf.open(member, "r") as src_fh, open(long_target, "wb") as dst_fh:
                        shutil.copyfileobj(src_fh, dst_fh, length=256 * 1024)
    except UpdaterError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise UpdaterError(f"解压更新包失败（压缩包可能损坏）: {exc}") from exc

    candidates = [resolved_dest, *(c for c in resolved_dest.iterdir() if c.is_dir())]
    for cand in candidates:
        exe_file = cand / exe_name
        internal_dir = cand / "_internal"
        if exe_file.is_file() and exe_file.stat().st_size > 0 and internal_dir.is_dir():
            if any(internal_dir.iterdir()):
                return cand
    raise UpdaterError(f"更新包结构不完整：必须同时包含有效的 {exe_name} 与非空 _internal/ 目录")


def generate_apply_script(
    script_path: Path,
    *,
    pid: int,
    app_dir: Path,
    staged_dir: Path,
    exe_name: str = "zidongbanyun.exe",
    cleanup_dir: Path | None = None,
    log_path: Path | None = None,
    manifest_names: tuple[str, ...] | list[str] | None = None,
    wait_timeout_seconds: int = 60,
    health_check_seconds: float = 30.0,
) -> Path:
    """Generate a detached PowerShell 5.1 updater script reading all paths from UTF-8 JSON config with -LiteralPath.

    Passing all paths via JSON avoids ASCII and Unicode smart-quote parsing issues in PowerShell 5.1.
    Only explicit program manifest entries (exe + _internal) are swapped; data/, tools/, and any
    unrelated user files inside app_dir are never touched.
    """
    resolved_app = app_dir.resolve()
    resolved_staged = staged_dir.resolve()
    resolved_cleanup = cleanup_dir.resolve() if cleanup_dir else None
    resolved_log = (log_path or (resolved_app / "data" / "logs" / "updater.log")).resolve()
    raw_manifest = list(manifest_names) if manifest_names is not None else [exe_name, "_internal"]
    filtered_manifest = [
        name for name in dict.fromkeys(str(n).strip() for n in raw_manifest if str(n).strip())
        if name.lower() not in PRESERVED_TOP_LEVEL_NAMES
    ]
    mutex_hash = hashlib.sha256(str(resolved_app).lower().encode("utf-8")).hexdigest()[:24]

    ready_path = script_path.with_suffix(".ready")
    app_ready_path = script_path.with_suffix(".app_ready")
    config_data = {
        "target_pid": int(pid),
        "app_dir": str(resolved_app),
        "staged_dir": str(resolved_staged),
        "exe_name": exe_name,
        "exe_path": str(resolved_app / exe_name),
        "cleanup_dir": str(resolved_cleanup) if resolved_cleanup else "",
        "log_path": str(resolved_log),
        "ready_path": str(ready_path.resolve()),
        "app_ready_path": str(app_ready_path.resolve()),
        "preserved": sorted(PRESERVED_TOP_LEVEL_NAMES),
        "manifest": filtered_manifest,
        "mutex_name": f"Local\\T2Y_Updater_{mutex_hash}",
        "wait_timeout_seconds": max(1, int(wait_timeout_seconds)),
        "health_check_ms": max(0, int(round(health_check_seconds * 1000))),
    }

    script_path.parent.mkdir(parents=True, exist_ok=True)
    config_path = script_path.with_suffix(".config.json")
    config_path.write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # Zero interpolated path literals inside the PS script itself — eliminates quoting bugs completely.
    script = """param(
    [string]$ConfigPath = ''
)
$ErrorActionPreference = 'Stop'

if (-not $ConfigPath) {
    $ConfigPath = [System.IO.Path]::ChangeExtension($MyInvocation.MyCommand.Path, '.config.json')
}
$Cfg = [System.IO.File]::ReadAllText($ConfigPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json

$TargetPid = [int]$Cfg.target_pid
$AppDir = [string]$Cfg.app_dir
$StagedDir = [string]$Cfg.staged_dir
$ExePath = [string]$Cfg.exe_path
$CleanupDir = [string]$Cfg.cleanup_dir
$LogPath = [string]$Cfg.log_path
$ReadyPath = [string]$Cfg.ready_path
$AppReadyPath = [string]$Cfg.app_ready_path
$Preserved = @($Cfg.preserved | ForEach-Object { ([string]$_).ToLowerInvariant() })
$Manifest = @($Cfg.manifest | ForEach-Object { [string]$_ })
$MutexName = [string]$Cfg.mutex_name
$WaitMaxIter = [Math]::Max(1, [int]$Cfg.wait_timeout_seconds * 2)
$HealthCheckMs = [int]$Cfg.health_check_ms

function Write-UpdateLog([string]$msg) {
    try {
        $dir = Split-Path -Parent $LogPath
        if ($dir -and -not (Test-Path -LiteralPath $dir)) {
            New-Item -ItemType Directory -Force -Path $dir | Out-Null
        }
        $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
        $line = "[$ts] $msg" + [Environment]::NewLine
        [System.IO.File]::AppendAllText($LogPath, $line, [System.Text.Encoding]::UTF8)
    } catch {}
}

function Remove-TreeSafe([string]$Target) {
    if (-not $Target) { return }
    try {
        if (Test-Path -LiteralPath $Target) {
            Remove-Item -LiteralPath $Target -Recurse -Force -ErrorAction Stop
            return
        }
    } catch {}
    try {
        $ext = if ($Target.StartsWith('\\\\?\\')) { $Target } elseif ($Target.StartsWith('\\\\')) { '\\\\?\\UNC\\' + $Target.Substring(2) } else { '\\\\?\\' + $Target }
        if ([System.IO.Directory]::Exists($ext)) {
            [System.IO.Directory]::Delete($ext, $true)
        } elseif ([System.IO.File]::Exists($ext)) {
            [System.IO.File]::SetAttributes($ext, [System.IO.FileAttributes]::Normal)
            [System.IO.File]::Delete($ext)
        }
    } catch {}
}

function Move-ItemWithRetry([string]$Src, [string]$Dst) {
    for ($attempt = 1; $attempt -le 30; $attempt++) {
        try {
            Move-Item -LiteralPath $Src -Destination $Dst -Force
            return
        } catch {
            if ($attempt -eq 30) { throw }
            Start-Sleep -Milliseconds 600
        }
    }
}

$Mutex = $null
$HasMutex = $false
try {
    $Mutex = New-Object System.Threading.Mutex($false, $MutexName)
    $HasMutex = $Mutex.WaitOne(0)
    if (-not $HasMutex) {
        Write-UpdateLog "Another updater instance is already active for $AppDir; exiting."
        exit 2
    }

    if ($ReadyPath) {
        [System.IO.File]::WriteAllText($ReadyPath, "ready:$PID", [System.Text.Encoding]::UTF8)
    }
    Write-UpdateLog "Updater mutex acquired and handshake written (waiting up to $($Cfg.wait_timeout_seconds)s for PID $TargetPid)..."

    $StillRunning = $false
    if ($TargetPid -gt 0) {
        for ($i = 0; $i -lt $WaitMaxIter; $i++) {
            $proc = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
            if (-not $proc) { break }
            Start-Sleep -Milliseconds 500
        }
        if (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue) {
            $StillRunning = $true
        }
    }

    if ($StillRunning) {
        Write-UpdateLog "ABORT: Process PID $TargetPid did not exit within timeout. No files modified."
        exit 1
    }

    Start-Sleep -Milliseconds 600

    # Verify staged directory and required manifest entries before touching AppDir
    if (-not (Test-Path -LiteralPath $StagedDir)) {
        Write-UpdateLog "ABORT: Staged directory does not exist: $StagedDir. No files modified."
        exit 0
    }
    foreach ($name in $Manifest) {
        if ($Preserved -contains $name.ToLowerInvariant()) { continue }
        $stagedItem = Join-Path $StagedDir $name
        if (-not (Test-Path -LiteralPath $stagedItem)) {
            Write-UpdateLog "ABORT: Missing required staged item: $name. No files modified."
            exit 0
        }
    }

    $RunTag = [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $BackupDir = Join-Path $AppDir ("_update_rollback_" + $RunTag)
    New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null

    $BackupDone = $false
    $CopiedNames = New-Object System.Collections.Generic.List[string]
    $SwapSucceeded = $false
    $LaunchedProc = $null

    function Invoke-Rollback([string]$reason) {
        Write-UpdateLog "Rolling back ($reason)..."
        try {
            if ($LaunchedProc) {
                try {
                    $LaunchedProc.Refresh()
                    if (-not $LaunchedProc.HasExited) {
                        Write-UpdateLog "Stopping unready new process PID $($LaunchedProc.Id) before rollback..."
                        Stop-Process -Id $LaunchedProc.Id -Force -ErrorAction SilentlyContinue
                        $LaunchedProc.WaitForExit(5000) | Out-Null
                    }
                } catch {}
            }
            if ($BackupDone) {
                foreach ($cname in $CopiedNames) {
                    if ($Preserved -contains $cname.ToLowerInvariant()) { continue }
                    $t = Join-Path $AppDir $cname
                    Remove-TreeSafe $t
                }
            }
            if (Test-Path -LiteralPath $BackupDir) {
                $bakItems = @(Get-ChildItem -LiteralPath $BackupDir -Force)
                foreach ($bi in $bakItems) {
                    $dest = Join-Path $AppDir $bi.Name
                    Remove-TreeSafe $dest
                    Move-ItemWithRetry $bi.FullName $dest
                }
                Remove-TreeSafe $BackupDir
            }
            Write-UpdateLog "Rollback completed."
        } catch {
            Write-UpdateLog "Rollback error: $($_.Exception.Message)"
        }
    }

    try {
        # Phase 1: Backup ONLY explicit manifest items (never touch data/, tools/, or unrelated user files)
        foreach ($name in $Manifest) {
            if ($Preserved -contains $name.ToLowerInvariant()) { continue }
            $src = Join-Path $AppDir $name
            if (Test-Path -LiteralPath $src) {
                Move-ItemWithRetry $src (Join-Path $BackupDir $name)
            }
        }
        $BackupDone = $true

        # Phase 2: Move (O(1) same-volume rename avoids MAX_PATH) or Copy cross-volume new manifest items into AppDir
        $sameRoot = ([System.IO.Path]::GetPathRoot($StagedDir)).Equals([System.IO.Path]::GetPathRoot($AppDir), [System.StringComparison]::OrdinalIgnoreCase)
        foreach ($name in $Manifest) {
            if ($Preserved -contains $name.ToLowerInvariant()) { continue }
            $src = Join-Path $StagedDir $name
            $dst = Join-Path $AppDir $name
            $CopiedNames.Add($name)
            if ($sameRoot) {
                Move-ItemWithRetry $src $dst
            } else {
                Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
            }
        }

        # Phase 3: Launch & wait for new process backend readiness marker BEFORE deleting rollback backup
        if (-not (Test-Path -LiteralPath $ExePath)) {
            if ($HealthCheckMs -gt 0) {
                throw "Missing relaunch executable after update copy: $ExePath"
            }
        } else {
            if ($AppReadyPath -and (Test-Path -LiteralPath $AppReadyPath)) {
                Remove-Item -LiteralPath $AppReadyPath -Force -ErrorAction SilentlyContinue
            }
            Write-UpdateLog "Relaunching $ExePath ..."
            $prevReadyEnv = [Environment]::GetEnvironmentVariable('T2Y_UPDATE_READY_FILE', 'Process')
            try {
                if ($AppReadyPath -and $HealthCheckMs -gt 0) {
                    [Environment]::SetEnvironmentVariable('T2Y_UPDATE_READY_FILE', $AppReadyPath, 'Process')
                }
                $LaunchedProc = Start-Process -FilePath $ExePath -WorkingDirectory $AppDir -PassThru
            } finally {
                [Environment]::SetEnvironmentVariable('T2Y_UPDATE_READY_FILE', $prevReadyEnv, 'Process')
            }
            if ($HealthCheckMs -gt 0 -and $LaunchedProc) {
                $expectedMarker = "ready:$($LaunchedProc.Id)"
                $sw = [System.Diagnostics.Stopwatch]::StartNew()
                $appReady = $false
                while ($sw.ElapsedMilliseconds -lt $HealthCheckMs) {
                    $LaunchedProc.Refresh()
                    if ($LaunchedProc.HasExited) {
                        throw "New version exited prematurely during startup (code=$($LaunchedProc.ExitCode))"
                    }
                    if ($AppReadyPath -and (Test-Path -LiteralPath $AppReadyPath)) {
                        try {
                            $marker = ([System.IO.File]::ReadAllText($AppReadyPath, [System.Text.Encoding]::UTF8)).Trim()
                            if ($marker -eq $expectedMarker) {
                                $appReady = $true
                                break
                            }
                        } catch {}
                    }
                    Start-Sleep -Milliseconds 250
                }
                if (-not $appReady) {
                    $LaunchedProc.Refresh()
                    if ($LaunchedProc.HasExited) {
                        throw "New version exited prematurely during startup (code=$($LaunchedProc.ExitCode))"
                    }
                    throw "New version did not confirm backend readiness within $($HealthCheckMs)ms"
                }
                Write-UpdateLog "New version PID $($LaunchedProc.Id) confirmed backend readiness in $($sw.ElapsedMilliseconds)ms."
            }
        }

        $SwapSucceeded = $true
        Write-UpdateLog "Update succeeded; cleaning rollback backup."
        Remove-TreeSafe $BackupDir
    } catch {
        Invoke-Rollback $_.Exception.Message
        if ((-not $LaunchedProc -or $LaunchedProc.HasExited) -and (Test-Path -LiteralPath $ExePath)) {
            try {
                Write-UpdateLog "Relaunching rolled-back $ExePath ..."
                Start-Process -FilePath $ExePath -WorkingDirectory $AppDir | Out-Null
            } catch {
                Write-UpdateLog "Failed to relaunch rolled-back exe: $($_.Exception.Message)"
            }
        }
    }

    if ($CleanupDir) {
        Remove-TreeSafe $CleanupDir
    }
    if (Test-Path -LiteralPath $ConfigPath) {
        Remove-Item -LiteralPath $ConfigPath -Force -ErrorAction SilentlyContinue
    }
    if ($ReadyPath -and (Test-Path -LiteralPath $ReadyPath)) {
        Remove-Item -LiteralPath $ReadyPath -Force -ErrorAction SilentlyContinue
    }
    if ($AppReadyPath -and (Test-Path -LiteralPath $AppReadyPath)) {
        Remove-Item -LiteralPath $AppReadyPath -Force -ErrorAction SilentlyContinue
    }
    if ($SwapSucceeded) {
        Write-UpdateLog "Updater finished cleanly."
    }
} finally {
    if ($HasMutex -and $Mutex) {
        try { $Mutex.ReleaseMutex() } catch {}
    }
    if ($Mutex) {
        try { $Mutex.Dispose() } catch {}
    }
}
"""
    script_path.write_text(script, encoding="utf-8-sig")
    return script_path


def _windows_powershell_exe() -> str:
    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        cand = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if cand.is_file():
            return str(cand)
    return "powershell.exe"


def spawn_updater_helper(script_path: Path, config_path: Path) -> subprocess.Popen[Any]:
    """Spawn the hidden detached PowerShell updater script safely on Windows.

    IMPORTANT: Never combine DETACHED_PROCESS with CREATE_NO_WINDOW when launching
    powershell.exe on Windows 10/11 — CreateProcess silently exits powershell.exe with
    exit code 0 without running a single line of the script. Use CREATE_NEW_PROCESS_GROUP
    | CREATE_NO_WINDOW with DEVNULL stdio instead so the helper survives parent exit.
    """
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    return subprocess.Popen(
        [
            _windows_powershell_exe(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-ConfigPath",
            str(config_path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


async def download_and_apply_update(
    *,
    repo: str | None = None,
    download_url: str = "",
    asset_name: str = "",
    sha256_url: str = "",
    temp_dir: Path,
    proxy_url: str = "",
    progress_cb: Callable[[str, float, str], None] | None = None,
    shutdown_cb: Callable[[], None] | None = None,
    log_dir: Path | None = None,
    current_version: str = APP_VERSION,
) -> dict[str, Any]:
    """Download from trusted official GitHub Release, enforce SHA-256, stage uniquely, spawn helper, and restart."""
    global _UPDATE_HANDOFF_ACTIVE

    if not can_self_update():
        raise UpdaterError("仅打包后的 Windows 单目录桌面版（含 _internal/）支持自动更新；请前往 GitHub Release 页面手动下载。")
    if shutdown_cb is None:
        raise UpdaterError("当前运行模式未注册优雅退出通道，已中止自动更新以防文件占用冲突。")

    norm_repo = normalize_repo(repo)
    if norm_repo.lower() not in TRUSTED_UPDATE_REPOS:
        raise UpdaterError(
            f"为防止执行不可信程序，自动热更新仅允许官方内置仓库（{DEFAULT_UPDATE_REPO}）；"
            f"自定义仓库 {norm_repo} 请前往浏览器手动下载。"
        )

    with _UPDATE_LOCK:
        if _UPDATE_HANDOFF_ACTIVE:
            raise UpdaterError("更新正在下载或等待重启交接中，请勿重复点击。")
        _UPDATE_HANDOFF_ACTIVE = True

    handoff_spawned = False
    work_dir: Path | None = None
    try:
        def _emit(stage: str, pct: float, msg: str) -> None:
            if progress_cb:
                progress_cb(stage, pct, msg)

        # Always resolve latest release server-side when not pre-validated by trusted caller
        if not download_url or not sha256_url:
            _emit("checking", 1.0, f"正在核验官方仓库 {norm_repo} 最新 Release...")
            latest = await check_for_update(norm_repo, proxy_url=proxy_url, current_version=current_version)
            if not latest.get("has_update"):
                raise UpdaterError(f"当前已是最新版本 v{current_version}")
            download_url = str(latest.get("download_url") or "")
            asset_name = str(latest.get("asset_name") or "")
            sha256_url = str(latest.get("sha256_url") or "")

        valid_dl_url = validate_trusted_github_url(download_url, label="更新包下载地址", repo=norm_repo)
        valid_sha_url = validate_trusted_github_url(sha256_url, label="SHA-256 校验文件地址", repo=norm_repo)

        run_id = uuid.uuid4().hex[:8]
        work_dir = temp_dir / f"_u_{run_id}"
        work_dir.mkdir(parents=True, exist_ok=True)

        safe_asset_name = Path(asset_name).name if asset_name else ""
        if not safe_asset_name or safe_asset_name in (".", ".."):
            safe_asset_name = "T2Y-update.zip"
        zip_path = work_dir / safe_asset_name
        extract_dir = work_dir / "e"

        _emit("downloading", 2.0, "正在获取 SHA256SUMS.txt 校验摘要...")
        try:
            async with httpx.AsyncClient(
                **_client_kwargs(proxy_url, timeout=20.0, headers=DOWNLOAD_HEADERS)
            ) as client:
                r_sha = await client.get(valid_sha_url)
                r_sha.raise_for_status()
                expected_sha256 = parse_expected_sha256(r_sha.text, safe_asset_name)
        except Exception as exc:
            raise UpdaterError(f"获取 SHA256SUMS.txt 失败，已中止更新以保障安全: {exc}") from exc

        if not expected_sha256:
            raise UpdaterError(f"SHA256SUMS.txt 中未找到 {safe_asset_name} 的有效 SHA-256 摘要，已中止更新。")

        _emit("downloading", 4.0, "正在连接 GitHub 下载更新包...")
        try:
            async with httpx.AsyncClient(
                **_client_kwargs(proxy_url, timeout=300.0, headers=DOWNLOAD_HEADERS)
            ) as client:
                async with client.stream("GET", valid_dl_url) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    content_encoding = (resp.headers.get("content-encoding") or "").strip().lower()
                    downloaded = 0
                    last_pct = 4.0
                    with zip_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=256 * 1024):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                pct = round(min(84.0, 4.0 + (downloaded / total) * 80.0), 1)
                                if pct - last_pct >= 1.5 or downloaded == total:
                                    last_pct = pct
                                    _emit(
                                        "downloading",
                                        pct,
                                        f"正在下载更新包 {downloaded / 1024 / 1024:.1f} / {total / 1024 / 1024:.1f} MB",
                                    )
                    if total > 0 and not content_encoding and downloaded != total:
                        raise UpdaterError(f"更新包下载不完整（{downloaded}/{total} 字节）")
        except UpdaterError:
            raise
        except Exception as exc:
            raise UpdaterError(f"下载更新包失败（请检查网络或代理设置）: {exc}") from exc

        _emit("verifying", 88.0, "正在校验更新包 SHA-256 完整性...")
        try:
            actual_sha = compute_sha256(zip_path)
        except OSError as exc:
            raise UpdaterError(f"读取已下载更新包失败: {exc}") from exc
        if actual_sha != expected_sha256:
            raise UpdaterError("更新包校验失败（SHA-256 不匹配），已中止更新以保护本地程序。")

        exe_name = Path(sys.executable).name if getattr(sys, "frozen", False) else "zidongbanyun.exe"
        _emit("extracting", 92.0, "正在解压并校验更新包清单（仅替换程序文件，完整保留 data/ 与 tools/）...")
        staged_root = safe_extract_zip(zip_path, extract_dir, exe_name=exe_name)

        install_dir = get_install_dir()
        script_path = temp_dir / f"apply_update_{run_id}.ps1"
        config_path = script_path.with_suffix(".config.json")
        updater_log = (log_dir / "updater.log") if log_dir else (install_dir / "data" / "logs" / "updater.log")
        try:
            manifest = [exe_name, "_internal"]
            exe_cfg_name = f"{exe_name}.config"
            if (staged_root / exe_cfg_name).is_file():
                manifest.append(exe_cfg_name)
            generate_apply_script(
                script_path,
                pid=os.getpid(),
                app_dir=install_dir,
                staged_dir=staged_root,
                exe_name=exe_name,
                cleanup_dir=work_dir,
                log_path=updater_log,
                manifest_names=tuple(manifest),
            )
            helper_proc = spawn_updater_helper(script_path, config_path)
            import asyncio as _asyncio

            ready_file = script_path.with_suffix(".ready")
            helper_ready = False
            for _ in range(40):
                if ready_file.is_file():
                    helper_ready = True
                    break
                rc = helper_proc.poll()
                if rc is not None:
                    if rc == 2:
                        raise UpdaterError("另一个更新助手实例正在接管当前安装目录，请勿重复更新。")
                    raise UpdaterError(f"更新助手未能完成接管即退出 (code={rc})")
                await _asyncio.sleep(0.15)
            if not helper_ready:
                try:
                    helper_proc.kill()
                except OSError:
                    pass
                raise UpdaterError("等待更新助手确认接管超时，已中止更新（本地程序未退出或被修改）。")
        except UpdaterError:
            raise
        except OSError as exc:
            raise UpdaterError(f"启动更新助手失败: {exc}") from exc

        handoff_spawned = True
        _emit("restarting", 100.0, "更新助手已就绪，正在优雅关闭并重启新版 T2Y...")
        threading.Timer(0.8, shutdown_cb).start()
        return {"ok": True, "restarting": True, "message": "更新已就绪，应用即将重启"}
    finally:
        if not handoff_spawned:
            if work_dir and work_dir.exists():
                shutil.rmtree(_win_long_path(work_dir), ignore_errors=True)
            with _UPDATE_LOCK:
                _UPDATE_HANDOFF_ACTIVE = False
