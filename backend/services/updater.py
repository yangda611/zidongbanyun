"""v2rayN-style GitHub Releases update checker & safe Windows onedir self-updater."""

from __future__ import annotations

import asyncio
import ctypes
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
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import httpx

from backend.services._update_helper import APPLY_UPDATE_SCRIPT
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
TRANSACTION_DIRECTORY = "_update_transaction"
UPDATE_BOOT_TOKEN_ENV = "T2Y_UPDATE_TRANSACTION_TOKEN"
_VERSION_PATTERN = r"[0-9]+\.[0-9]+(?:\.[0-9]+)*(?:[-+][A-Za-z0-9][A-Za-z0-9.-]*)?"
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
    with open(_win_long_path(file_path), "rb") as fh:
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


class _FrontendEntryParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[str] = []
        self.resources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "script" and attr.get("src"):
            self.scripts.append(str(attr["src"]))
        elif tag == "link" and attr.get("href"):
            rel = str(attr.get("rel") or "").lower().split()
            if {"stylesheet", "modulepreload", "preload", "icon", "manifest"}.intersection(rel):
                self.resources.append(str(attr["href"]))
        elif tag in {"img", "source", "audio", "video"} and attr.get("src"):
            self.resources.append(str(attr["src"]))


def _has_pe_header(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as fh:
        header = fh.read(64)
        if len(header) < 64 or header[:2] != b"MZ":
            return False
        offset = int.from_bytes(header[60:64], "little")
        if offset < 64 or offset + 4 > path.stat().st_size:
            return False
        fh.seek(offset)
        return fh.read(4) == b"PE\0\0"


def _has_valid_library_zip(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return bool(archive.namelist()) and archive.testzip() is None
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


def validate_staged_release(root: Path, *, exe_name: str = "zidongbanyun.exe") -> Path:
    """Validate the runtime, executable config and bundled Vite index with its local assets."""
    internal = root / "_internal"
    if not _has_pe_header(root / exe_name) or not internal.is_dir():
        raise UpdaterError(f"更新包结构不完整：必须包含有效的 {exe_name} 和 _internal/ 目录")
    if not _has_valid_library_zip(internal / "base_library.zip") or not any(
        _has_pe_header(candidate) for candidate in internal.glob("python3*.dll")
    ):
        raise UpdaterError("更新包 _internal/ 缺少有效的 PyInstaller Python 运行时")
    config_path = root / f"{exe_name}.config"
    try:
        config = ElementTree.parse(config_path).getroot()
    except (OSError, ElementTree.ParseError) as exc:
        raise UpdaterError(f"更新包缺少有效的 {exe_name}.config") from exc
    runtime = config.find("./runtime/loadFromRemoteSources")
    if config.tag != "configuration" or runtime is None or runtime.get("enabled") != "true":
        raise UpdaterError(f"更新包 {exe_name}.config 缺少加载运行时组件所需的配置")

    dist = (internal / "frontend" / "dist").resolve()
    index = dist / "index.html"
    if not index.is_file() or not (dist / "assets").is_dir():
        raise UpdaterError("更新包缺少 _internal/frontend/dist/index.html 或 assets/，无法打开控制台")
    parser = _FrontendEntryParser()
    try:
        parser.feed(index.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError) as exc:
        raise UpdaterError("更新包前端入口无法读取") from exc
    if not parser.scripts:
        raise UpdaterError("更新包前端入口没有可执行的本地脚本")
    for reference in (*parser.scripts, *parser.resources):
        url = urlsplit(reference)
        relative = unquote(url.path).lstrip("/")
        asset = (dist / relative).resolve()
        if (
            url.scheme or url.netloc or not relative or not asset.is_relative_to(dist)
            or not asset.is_file() or asset.stat().st_size == 0
        ):
            raise UpdaterError(f"更新包前端入口引用的资源无效或缺失: {reference}")
    return index


def safe_extract_zip(zip_path: Path, dest_dir: Path, *, exe_name: str = "zidongbanyun.exe") -> Path:
    """Extract release zip safely (guarding Zip-Slip, symlinks & Windows MAX_PATH) and verify onedir manifest."""
    try:
        if dest_dir.exists():
            shutil.rmtree(_win_long_path(dest_dir), ignore_errors=True)
        os.makedirs(_win_long_path(dest_dir), exist_ok=True)
        resolved_dest = dest_dir.resolve()

        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.infolist()
            extracted_files: set[str] = set()
            for member in members:
                if _is_zip_symlink(member):
                    raise UpdaterError(f"更新包包含非法符号链接: {member.filename}")
                parts = member.filename.replace("\\", "/").rstrip("/").split("/")
                if any(
                    not part or part in {".", ".."} or ":" in part or part != part.rstrip(" .")
                    or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I)
                    for part in parts
                ):
                    raise UpdaterError(f"更新包包含非法路径: {member.filename}")
                member_path = (resolved_dest / member.filename).resolve()
                if not member_path.is_relative_to(resolved_dest):
                    raise UpdaterError(f"更新包包含非法路径: {member.filename}")
                if not member.is_dir():
                    member_key = "/".join(parts).casefold()
                    if member_key in extracted_files:
                        raise UpdaterError(f"更新包包含重复路径: {member.filename}")
                    extracted_files.add(member_key)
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
        if (cand / exe_name).exists():
            validate_staged_release(cand, exe_name=exe_name)
            return cand
    raise UpdaterError(f"更新包结构不完整：必须同时包含有效的 {exe_name} 与非空 _internal/ 目录")


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:12]}.tmp")
    long_tmp = _win_long_path(tmp)
    long_path = _win_long_path(path)
    try:
        with open(long_tmp, "x", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(long_tmp, long_path)
    finally:
        try:
            os.unlink(long_tmp)
        except FileNotFoundError:
            pass


def _read_json(path: Path) -> dict[str, Any]:
    try:
        with open(_win_long_path(path), "r", encoding="utf-8-sig") as fh:
            result = json.load(fh)
    except (OSError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _install_mutex_names(app_dir: Path) -> tuple[str, str]:
    identity = hashlib.sha256(str(app_dir.resolve()).lower().encode("utf-8")).hexdigest()[:24]
    return f"Local\\T2Y_Updater_{identity}", f"Local\\T2Y_Install_{identity}"


def _validate_launch_args(values: tuple[str, ...] | list[str]) -> list[str]:
    result: list[str] = []
    args = iter(values)
    for arg in args:
        if arg == "--web-only":
            result.append(arg)
            continue
        value = next(args, "")
        if arg == "--port" and re.fullmatch(r"[0-9]{1,5}", value) and int(value) <= 65535:
            result.extend((arg, value))
        elif arg == "--host" and value in ("127.0.0.1", "localhost", "::1"):
            result.extend((arg, value))
        else:
            raise UpdaterError("更新重启只支持保存本机回环地址、端口和 --web-only 启动选项。")
    return result


def _probe_writable(directory: Path) -> None:
    os.makedirs(_win_long_path(directory), exist_ok=True)
    probe = directory / f".wt-{uuid.uuid4().hex[:8]}"
    try:
        _atomic_json(probe, {"writable": True})
    finally:
        try:
            os.unlink(_win_long_path(probe))
        except FileNotFoundError:
            pass


def _stage_file_records(staged: Path, names: list[str]) -> list[dict[str, Any]]:
    records = []
    for name in names:
        entry = staged / name
        files = entry.rglob("*") if entry.is_dir() else (entry,)
        for path in files:
            if path.is_symlink():
                raise UpdaterError(f"更新暂存中包含符号链接: {path}")
            if path.is_file():
                records.append({
                    "path": path.relative_to(staged).as_posix(),
                    "size": path.stat().st_size,
                    "sha256": compute_sha256(path),
                })
    return records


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
    expected_version: str = "",
    previous_version: str = APP_VERSION,
    scheduler_running: bool = False,
    launch_args: tuple[str, ...] | list[str] = (),
    data_dir: Path | None = None,
    transaction_dir: Path | None = None,
    portable_home: str = "",
) -> Path:
    """Persist the takeover description outside of anything that can be replaced."""
    app = app_dir.resolve()
    staged = staged_dir.resolve()
    transaction = (transaction_dir or script_path.with_suffix(".transaction")).resolve()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.exe", exe_name, re.I):
        raise UpdaterError("无效的程序文件名")
    raw_names = manifest_names if manifest_names is not None else ("_internal", f"{exe_name}.config", exe_name)
    names = list(dict.fromkeys(name for name in raw_names if name.lower() not in PRESERVED_TOP_LEVEL_NAMES))
    if not names or any(
        not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
        or name.lower() in {".", "..", TRANSACTION_DIRECTORY}
        for name in names
    ):
        raise UpdaterError("无效的更新程序清单")
    interval_ms = max(0, int(round(health_check_seconds * 1000)))
    if expected_version and not re.fullmatch(_VERSION_PATTERN, expected_version):
        raise UpdaterError("计划启动的发布版本格式无效")
    if expected_version and not interval_ms:
        raise UpdaterError("发布更新必须等待实际的控制台版本确认")
    staged_records = _stage_file_records(staged, names)
    index_sha = ""
    if expected_version:
        index_sha = compute_sha256(validate_staged_release(staged, exe_name=exe_name))
    mutex_name, app_mutex_name = _install_mutex_names(app)
    token = uuid.uuid4().hex
    config_data = {
        "protocol": 1,
        "token": token,
        "target_pid": int(pid),
        "app_dir": str(app),
        "transaction_dir": str(transaction),
        "data_dir": str((data_dir or (app / "data")).resolve()),
        "staged_dir": str(staged),
        "exe_name": exe_name,
        "cleanup_dir": str(cleanup_dir.resolve()) if cleanup_dir else "",
        "log_path": str((log_path or (app / "data" / "logs" / "updater.log")).resolve()),
        "ready_path": str(script_path.with_suffix(".ready").resolve()),
        "app_ready_path": str(script_path.with_suffix(".app_ready").resolve()),
        "manifest": [{"name": name, "original_present": (app / name).exists()} for name in names],
        "staged_files": staged_records,
        "frontend_index_sha256": index_sha,
        "mutex_name": mutex_name,
        "app_mutex_name": app_mutex_name,
        "wait_timeout_seconds": max(1, int(wait_timeout_seconds)),
        "health_check_ms": interval_ms,
        "expected_version": expected_version,
        "previous_version": previous_version,
        "scheduler_running": scheduler_running,
        "launch_args": _validate_launch_args(launch_args),
        "portable_home": portable_home,
    }

    _probe_writable(transaction / "backup")
    os.makedirs(_win_long_path(script_path.parent), exist_ok=True)
    with open(_win_long_path(script_path), "w", encoding="utf-8-sig") as fh:
        fh.write(APPLY_UPDATE_SCRIPT)
        fh.flush()
        os.fsync(fh.fileno())
    _atomic_json(script_path.with_suffix(".config.backup.json"), config_data)
    _atomic_json(script_path.with_suffix(".config.json"), config_data)
    _atomic_json(transaction / "phase.json", {"token": token, "phase": "prepared"})
    return script_path


class InstallationMutex:
    """Windows kernel lock interoperable with the standalone recovery helper."""

    def __init__(self, name: str):
        from ctypes import wintypes

        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self._kernel.CreateMutexW.restype = wintypes.HANDLE
        self._kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._kernel.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._handle = self._kernel.CreateMutexW(None, False, name)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        result = self._kernel.WaitForSingleObject(self._handle, 0)
        self.acquired = result in {0, 0x80}
        if result not in {0, 0x80, 0x102}:
            self._kernel.CloseHandle(self._handle)
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self.acquired:
            self._kernel.ReleaseMutex(self._handle)
        self._kernel.CloseHandle(self._handle)


def lock_installation(app_dir: Path) -> InstallationMutex:
    return InstallationMutex(_install_mutex_names(app_dir)[1])


def _active_helper(app_dir: Path) -> bool:
    lock = InstallationMutex(_install_mutex_names(app_dir)[0])
    try:
        return not lock.acquired
    finally:
        lock.close()


@dataclass(frozen=True)
class UpdateBootSession:
    transaction: Path
    config: dict[str, Any]
    relaunched: bool = False

    @property
    def token(self) -> str:
        return self.config["token"]

    @property
    def phase(self) -> str:
        journal = _read_json(self.transaction / "phase.json")
        for terminal, version_key in (("committed", "expected_version"), ("rolled_back", "previous_version")):
            receipts = (_read_json(self.transaction / f"{terminal}.json"), journal)
            if any(
                receipt.get("token") == self.token
                and receipt.get("phase") == terminal
                and receipt.get("version") == self.config.get(version_key)
                for receipt in receipts
            ):
                return terminal
        if journal.get("token") == self.token and journal.get("phase") in {"prepared", "swapping", "awaiting_ui", "rolling_back"}:
            return journal["phase"]
        return "damaged"

    @property
    def awaiting_scheduler(self) -> bool:
        receipt = _read_json(self.transaction / "scheduler_restored.json")
        return receipt.get("token") != self.token or receipt.get("phase") != self.phase

    @property
    def expected_version(self) -> str:
        key = "previous_version" if self.phase == "rolled_back" else "expected_version"
        return self.config[key]

    @property
    def scheduler_was_running(self) -> bool:
        return self.config["scheduler_running"] is True

    def confirm_ui(self, version: str) -> None:
        if version != self.expected_version:
            raise UpdaterError("前端版本与更新事务预期版本不一致")
        phase = self.phase
        if phase == "awaiting_ui" and self.relaunched:
            _atomic_json(
                self.transaction / "apply_update.app_ready",
                {"token": self.token, "pid": os.getpid(), "version": version},
            )
        elif phase not in {"committed", "rolled_back"}:
            raise UpdaterError("更新事务正在恢复，请重新打开应用后再试")

    def mark_scheduler_restored(self) -> None:
        phase = self.phase
        if phase not in {"committed", "rolled_back"}:
            raise UpdaterError("更新事务尚未完成")
        _atomic_json(self.transaction / "scheduler_restored.json", {"token": self.token, "phase": phase})


def _load_boot_session(app_dir: Path, *, presented_token: str = "") -> UpdateBootSession | None:
    transaction = app_dir.resolve() / TRANSACTION_DIRECTORY
    if not transaction.exists():
        return None
    for name in ("apply_update.config.json", "apply_update.config.backup.json"):
        config = _read_json(transaction / name)
        token = config.get("token")
        if (
            config.get("protocol") == 1
            and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token)
            and config.get("app_dir") == str(app_dir.resolve())
            and config.get("transaction_dir") == str(transaction)
            and isinstance(config.get("expected_version"), str)
            and isinstance(config.get("previous_version"), str)
            and isinstance(config.get("scheduler_running"), bool)
        ):
            return UpdateBootSession(transaction, config, relaunched=bool(presented_token and token == presented_token))
    # Power loss before publishing the immutable description could not have changed the installation.
    if not (transaction / "phase.json").exists() and not any((transaction / "backup").glob("*")):
        return None
    raise UpdaterError(f"无法读取更新恢复记录。请运行 {transaction / 'recover-update.cmd'}，或保留备份并手动修复。")


def prepare_update_startup(app_dir: Path, bundle_root: Path, data_dir: Path) -> tuple[UpdateBootSession | None, bool]:
    """Return (UI handshake session, recovery helper launched) after taking the installation lock."""
    supplied = os.environ.pop(UPDATE_BOOT_TOKEN_ENV, "")
    boot = _load_boot_session(app_dir, presented_token=supplied)
    if boot is None:
        return None, False
    helper_active = _active_helper(app_dir)
    phase = boot.phase
    if not boot.relaunched and helper_active:
        raise UpdaterError("更新助手仍在恢复或验证安装，请等待它打开应用。")
    if phase == "awaiting_ui" and boot.relaunched and helper_active:
        if APP_VERSION != boot.expected_version:
            raise UpdaterError("新版程序版本与发布记录不符，更新助手将恢复旧版。")
        index = bundle_root / "frontend" / "dist" / "index.html"
        if compute_sha256(index) != boot.config.get("frontend_index_sha256"):
            raise UpdaterError("新版前端入口与已核验的发布内容不一致，更新助手将恢复旧版。")
    elif phase not in {"committed", "rolled_back"}:
        script = boot.transaction / "apply_update.ps1"
        if not script.is_file():
            raise UpdaterError(f"缺少独立恢复助手 {script}，请从回滚备份手动恢复程序文件。")
        spawn_updater_helper(script, script.with_suffix(".config.json"), recover=True, wait_pid=os.getpid())
        return None, True
    if not boot.awaiting_scheduler:
        return None, False
    if str(data_dir.resolve()) != boot.config.get("data_dir"):
        raise UpdaterError("恢复需要使用升级前相同的 ZIDONGBANYUN_HOME 数据目录。")
    if APP_VERSION != boot.expected_version:
        raise UpdaterError("恢复程序版本与更新事务记录不符，请使用对应的程序文件。")
    return boot, False


def _windows_powershell_exe() -> str:
    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        cand = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if cand.is_file():
            return str(cand)
    return "powershell.exe"


def spawn_updater_helper(
    script_path: Path, config_path: Path, *, recover: bool = False, wait_pid: int = 0,
) -> subprocess.Popen[Any]:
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
    args = [
            _windows_powershell_exe(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-ConfigPath",
            str(config_path),
    ]
    if recover:
        args.extend(("-Recover", "-WaitPid", str(wait_pid)))
    return subprocess.Popen(
        args,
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
    launch_args: tuple[str, ...] | list[str] = (),
    scheduler_running_cb: Callable[[], bool] | None = None,
    prepare_handoff_cb: Callable[[], Awaitable[bool]] | None = None,
    abort_handoff_cb: Callable[[bool], Awaitable[None]] | None = None,
    data_dir: Path | None = None,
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
    transaction_dir: Path | None = None
    helper_proc = None
    restore_scheduler: bool | None = None
    try:
        def _emit(stage: str, pct: float, msg: str) -> None:
            if progress_cb:
                progress_cb(stage, pct, msg)

        # Always resolve latest release server-side when not pre-validated by trusted caller
        expected_version = ""
        if not download_url or not sha256_url:
            _emit("checking", 1.0, f"正在核验官方仓库 {norm_repo} 最新 Release...")
            latest = await check_for_update(norm_repo, proxy_url=proxy_url, current_version=current_version)
            if not latest.get("has_update"):
                raise UpdaterError(f"当前已是最新版本 v{current_version}")
            download_url = str(latest.get("download_url") or "")
            asset_name = str(latest.get("asset_name") or "")
            sha256_url = str(latest.get("sha256_url") or "")
            expected_version = str(latest.get("latest_version") or "")

        valid_dl_url = validate_trusted_github_url(download_url, label="更新包下载地址", repo=norm_repo)
        valid_sha_url = validate_trusted_github_url(sha256_url, label="SHA-256 校验文件地址", repo=norm_repo)
        if not expected_version:
            tag = re.search(rf"/download/[vV]?({_VERSION_PATTERN})/", urlsplit(valid_dl_url).path)
            expected_version = tag.group(1) if tag else ""
        if not re.fullmatch(_VERSION_PATTERN, expected_version) or not is_newer_version(expected_version, current_version):
            raise UpdaterError("无法确认更新包对应的预期新版本，已中止接管。")
        safe_launch_args = _validate_launch_args(launch_args)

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
        updater_log = (log_dir / "updater.log") if log_dir else (install_dir / "data" / "logs" / "updater.log")
        try:
            if _active_helper(install_dir):
                raise UpdaterError("当前安装仍有一个更新助手在运行，请稍后重试。")
            existing = _load_boot_session(install_dir)
            if existing and (existing.phase not in {"committed", "rolled_back"} or existing.awaiting_scheduler):
                raise UpdaterError("安装尚有未完成的更新恢复，请先完成启动与 UI 确认。")
            destination = install_dir / TRANSACTION_DIRECTORY
            if destination.exists():
                shutil.rmtree(_win_long_path(destination))
            destination.mkdir()
            transaction_dir = destination
            staged = transaction_dir / "new"
            staged.mkdir()
            manifest = ("_internal", f"{exe_name}.config", exe_name)
            for name in manifest:
                source = staged_root / name
                target = staged / name
                if source.is_dir():
                    shutil.copytree(_win_long_path(source), _win_long_path(target))
                else:
                    shutil.copy2(_win_long_path(source), _win_long_path(target))
            script_path = transaction_dir / "apply_update.ps1"
            config_path = script_path.with_suffix(".config.json")
            recover_cmd = transaction_dir / "recover-update.cmd"
            with recover_cmd.open("w", encoding="ascii", newline="\r\n") as fh:
                fh.write(
                    '@echo off\n"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
                    '-NoProfile -ExecutionPolicy Bypass -File "%~dp0apply_update.ps1" -Recover\n'
                    'if errorlevel 1 pause\n'
                )
                fh.flush()
                os.fsync(fh.fileno())

            # Freeze the current engine under the app's request gate before recording its intent.
            if prepare_handoff_cb is not None:
                restore_scheduler = await prepare_handoff_cb()
            else:
                restore_scheduler = bool(scheduler_running_cb and scheduler_running_cb())
            generate_apply_script(
                script_path,
                pid=os.getpid(),
                app_dir=install_dir,
                staged_dir=staged,
                exe_name=exe_name,
                log_path=updater_log,
                manifest_names=manifest,
                health_check_seconds=120,
                expected_version=expected_version,
                previous_version=current_version,
                launch_args=safe_launch_args,
                scheduler_running=restore_scheduler,
                data_dir=data_dir,
                transaction_dir=transaction_dir,
                portable_home=(
                    str(Path(os.environ["ZIDONGBANYUN_HOME"].strip()).resolve())
                    if os.environ.get("ZIDONGBANYUN_HOME", "").strip() else ""
                ),
            )
            helper_proc = spawn_updater_helper(script_path, config_path)
            ready_file = script_path.with_suffix(".ready")
            token = _read_json(config_path)["token"]
            helper_ready = False
            for _ in range(450):
                rc = helper_proc.poll()
                if rc is not None:
                    if rc == 2:
                        raise UpdaterError("另一个更新助手实例正在接管当前安装目录，请勿重复更新。")
                    raise UpdaterError(f"更新助手未能完成接管即退出 (code={rc})")
                ready_receipt = _read_json(ready_file)
                if ready_receipt.get("token") == token and ready_receipt.get("pid") == helper_proc.pid:
                    helper_ready = True
                    break
                await asyncio.sleep(0.2)
            if not helper_ready:
                raise UpdaterError("等待更新助手确认接管超时，已中止更新（本地程序未退出或被修改）。")
        except UpdaterError:
            raise
        except OSError as exc:
            raise UpdaterError(f"启动更新助手失败: {exc}") from exc

        _emit("restarting", 100.0, "更新助手已就绪，正在优雅关闭并重启新版 T2Y...")
        threading.Timer(0.8, shutdown_cb).start()
        handoff_spawned = True
        return {"ok": True, "restarting": True, "message": "更新已就绪，应用即将重启"}
    finally:
        if work_dir and work_dir.exists():
            shutil.rmtree(_win_long_path(work_dir), ignore_errors=True)
        if not handoff_spawned:
            try:
                if helper_proc is not None and helper_proc.poll() is None:
                    helper_proc.kill()
                    helper_proc.wait(timeout=5)
                if transaction_dir is not None:
                    shutil.rmtree(_win_long_path(transaction_dir), ignore_errors=True)
            finally:
                with _UPDATE_LOCK:
                    _UPDATE_HANDOFF_ACTIVE = False
                if restore_scheduler is not None and abort_handoff_cb is not None:
                    await abort_handoff_cb(restore_scheduler)
