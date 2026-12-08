"""Tests for v2rayN-style GitHub Releases update checker, zip extraction, SHA-256, and safe swap script."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.services import updater
from backend.version import APP_VERSION


def _pe_fixture() -> bytes:
    header = bytearray(96)
    header[:2] = b"MZ"
    header[60:64] = (64).to_bytes(4, "little")
    header[64:68] = b"PE\x00\x00"
    return bytes(header)


def _release_members() -> dict[str, str | bytes]:
    library = io.BytesIO()
    with zipfile.ZipFile(library, "w") as archive:
        archive.writestr("encodings/__init__.pyc", b"pyc")
    return {
        "zidongbanyun.exe": _pe_fixture(),
        "zidongbanyun.exe.config": (
            '<configuration><runtime><loadFromRemoteSources enabled="true"/></runtime></configuration>'
        ),
        "_internal/python312.dll": _pe_fixture(),
        "_internal/base_library.zip": library.getvalue(),
        "_internal/frontend/dist/index.html": (
            '<!doctype html><link rel="stylesheet" href="/assets/main.css">'
            '<script type="module" src="/assets/main.js"></script><div id="root"></div>'
        ),
        "_internal/frontend/dist/assets/main.css": "body { color: black }",
        "_internal/frontend/dist/assets/main.js": "console.log('loaded');",
    }


def test_version_parsing_and_comparison():
    assert updater.parse_version("v1.0.0") == (1, 0, 0)
    assert updater.parse_version("1.2.10") == (1, 2, 10)
    assert updater.parse_version("v2.0") == (2, 0)
    assert updater.is_newer_version("v1.0.1", "1.0.0") is True
    assert updater.is_newer_version("1.1.0", "1.0.9") is True
    assert updater.is_newer_version("v1.0.0", "1.0.0") is False
    assert updater.is_newer_version("0.9.9", "1.0.0") is False


def test_normalize_repo():
    assert updater.normalize_repo("yangda611/zidongbanyun") == "yangda611/zidongbanyun"
    assert updater.normalize_repo("https://github.com/yangda611/zidongbanyun.git") == "yangda611/zidongbanyun"
    with pytest.raises(updater.UpdaterError):
        updater.normalize_repo("invalid repo with spaces")


def test_parse_expected_sha256_and_compute(tmp_path):
    f = tmp_path / "T2Y-windows-x64-v1.0.1.zip"
    f.write_bytes(b"hello-release-zip")
    digest = updater.compute_sha256(f)
    sums = f"{digest}  T2Y-windows-x64-v1.0.1.zip\n"
    assert updater.parse_expected_sha256(sums, "T2Y-windows-x64-v1.0.1.zip") == digest
    assert updater.parse_expected_sha256(digest, "anything.zip") == digest


def test_safe_extract_zip_nested_and_zip_slip(tmp_path):
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        for name, payload in _release_members().items():
            zf.writestr(f"zidongbanyun/{name}", payload)
    staged = updater.safe_extract_zip(good_zip, tmp_path / "out_good")
    assert (staged / "zidongbanyun.exe").read_bytes() == _pe_fixture()
    assert updater.validate_staged_release(staged) == staged / "_internal/frontend/dist/index.html"

    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../../escaped.txt", b"bad")
    with pytest.raises(updater.UpdaterError, match="非法路径"):
        updater.safe_extract_zip(bad_zip, tmp_path / "out_bad")

    incomplete_zip = tmp_path / "no_internal.zip"
    with zipfile.ZipFile(incomplete_zip, "w") as zf:
        zf.writestr("zidongbanyun/zidongbanyun.exe", b"MZ-only-exe")
    with pytest.raises(updater.UpdaterError, match="_internal"):
        updater.safe_extract_zip(incomplete_zip, tmp_path / "out_incomplete")


@pytest.mark.parametrize(
    ("missing", "error"),
    [
        ("zidongbanyun.exe.config", r"\.exe\.config"),
        ("_internal/frontend/dist/index.html", "index.html"),
        ("_internal/frontend/dist/assets/main.js", "main.js"),
        ("_internal/frontend/dist/assets/main.css", "main.css"),
        ("_internal/python312.dll", "PyInstaller"),
    ],
)
def test_release_preflight_requires_real_packaged_runtime_and_frontend(tmp_path, missing, error):
    release = tmp_path / "release.zip"
    with zipfile.ZipFile(release, "w") as archive:
        for name, payload in _release_members().items():
            if name != missing:
                archive.writestr(name, payload)
        if missing.endswith("index.html"):
            archive.writestr("frontend/dist/index.html", "index is in the wrong directory")
    with pytest.raises(updater.UpdaterError, match=error):
        updater.safe_extract_zip(release, tmp_path / "stage")


def test_check_for_update_api_and_404(monkeypatch, tmp_path):
    release_payload = {
        "tag_name": "v1.2.0",
        "name": "T2Y v1.2.0",
        "body": "- 修复大视频上传\n- 自动更新",
        "html_url": "https://github.com/yangda611/zidongbanyun/releases/tag/v1.2.0",
        "published_at": "2026-12-06T12:00:00Z",
        "assets": [
            {
                "name": "T2Y-windows-x64-v1.2.0.zip",
                "size": 95_000_000,
                "browser_download_url": "https://github.com/yangda611/zidongbanyun/releases/download/v1.2.0/T2Y-windows-x64-v1.2.0.zip",
            },
            {
                "name": "SHA256SUMS.txt",
                "size": 120,
                "browser_download_url": "https://github.com/yangda611/zidongbanyun/releases/download/v1.2.0/SHA256SUMS.txt",
            },
        ],
    }

    async def fake_get(self, url, **_kw):
        if "empty-repo" in url:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=release_payload)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    res = asyncio.run(updater.check_for_update("yangda611/zidongbanyun", current_version="1.0.0"))
    assert res["has_update"] is True
    assert res["latest_version"] == "1.2.0"
    assert res["asset_name"] == "T2Y-windows-x64-v1.2.0.zip"
    assert res["sha256_url"].endswith("SHA256SUMS.txt")

    res404 = asyncio.run(updater.check_for_update("yangda611/empty-repo", current_version="1.0.0"))
    assert res404["ok"] is True
    assert res404["has_update"] is False

    from backend.api import routes_settings

    monkeypatch.setattr(updater, "APP_VERSION", "1.0.0")
    monkeypatch.setattr(routes_settings, "APP_VERSION", "1.0.0")
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["ok"] is True
        chk = client.get("/api/settings/update/check")
        assert chk.status_code == 200
        assert chk.json()["has_update"] is True
        assert chk.json()["trusted_repo"] is True


@pytest.mark.skipif(os.name != "nt", reason="PowerShell updater swap script runs on Windows")
def test_apply_script_preserves_data_tools_and_user_files_with_special_path_chars(tmp_path):
    # Include spaces, square brackets (PS wildcard trap), ASCII quote, and Unicode smart quote
    special_root = tmp_path / "T2Y’s app [v1] 'test'"
    app_dir = special_root / "app"
    staged_dir = special_root / "staged"
    (app_dir / "data").mkdir(parents=True)
    (app_dir / "tools" / "ffmpeg").mkdir(parents=True)
    (app_dir / "_internal").mkdir(parents=True)
    (app_dir / "data" / "zidongbanyun.db").write_bytes(b"precious-user-db")
    (app_dir / "tools" / "ffmpeg" / "ffmpeg.exe").write_bytes(b"precious-ffmpeg")
    (app_dir / "user_notes.txt").write_text("do-not-delete-me", encoding="utf-8")
    (app_dir / "_internal" / "old.txt").write_text("old", encoding="utf-8")
    (app_dir / "dummy_app.txt").write_text("v1", encoding="utf-8")

    (staged_dir / "_internal").mkdir(parents=True)
    (staged_dir / "_internal" / "new.txt").write_text("new", encoding="utf-8")
    (staged_dir / "dummy_app.txt").write_text("v2", encoding="utf-8")
    # Even if a broken package accidentally contained data/, updater must NOT overwrite user's data/
    (staged_dir / "data").mkdir(parents=True)
    (staged_dir / "data" / "zidongbanyun.db").write_bytes(b"CORRUPTED")

    script_path = special_root / "apply_update.ps1"
    updater.generate_apply_script(
        script_path,
        pid=99999999,
        app_dir=app_dir,
        staged_dir=staged_dir,
        exe_name="nonexistent_test_launcher.exe",
        cleanup_dir=staged_dir,
        manifest_names=("dummy_app.txt", "_internal"),
        health_check_seconds=0,
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert (app_dir / "dummy_app.txt").read_text(encoding="utf-8") == "v2"
    assert (app_dir / "_internal" / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (app_dir / "_internal" / "old.txt").exists()
    # CRITICAL: data/, tools/, and unrelated user files MUST remain byte-for-byte untouched!
    assert (app_dir / "data" / "zidongbanyun.db").read_bytes() == b"precious-user-db"
    assert (app_dir / "tools" / "ffmpeg" / "ffmpeg.exe").read_bytes() == b"precious-ffmpeg"
    assert (app_dir / "user_notes.txt").read_text(encoding="utf-8") == "do-not-delete-me"


@pytest.mark.skipif(os.name != "nt", reason="PowerShell updater timeout abort runs on Windows")
def test_apply_script_aborts_when_target_pid_still_running(tmp_path):
    app_dir = tmp_path / "app"
    staged_dir = tmp_path / "staged"
    (app_dir / "_internal").mkdir(parents=True)
    (app_dir / "dummy_app.txt").write_text("v1-live", encoding="utf-8")
    (staged_dir / "_internal").mkdir(parents=True)
    (staged_dir / "dummy_app.txt").write_text("v2-new", encoding="utf-8")

    script_path = tmp_path / "apply_live_pid.ps1"
    updater.generate_apply_script(
        script_path,
        pid=os.getpid(),  # Still running!
        app_dir=app_dir,
        staged_dir=staged_dir,
        exe_name="nonexistent_test_launcher.exe",
        manifest_names=("dummy_app.txt", "_internal"),
        wait_timeout_seconds=1,
        health_check_seconds=0,
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
    assert (app_dir / "dummy_app.txt").read_text(encoding="utf-8") == "v1-live"


def test_pyinstaller_spec_has_no_hardcoded_local_paths():
    spec_path = Path(__file__).resolve().parent.parent / "zidongbanyun.spec"
    assert spec_path.is_file()
    content = spec_path.read_text(encoding="utf-8")
    assert "SPECPATH" in content
    import re
    assert not re.search(r"[A-Za-z]:[/\\]", content), "zidongbanyun.spec must not contain hardcoded drive paths"


@pytest.mark.skipif(os.name != "nt", reason="PowerShell updater rollback script runs on Windows")
def test_apply_script_rejects_missing_staging_before_handoff(tmp_path):
    app_dir = tmp_path / "app"
    (app_dir / "data").mkdir(parents=True)
    (app_dir / "_internal").mkdir(parents=True)
    (app_dir / "data" / "zidongbanyun.db").write_bytes(b"precious-db")
    (app_dir / "_internal" / "core.pyd").write_text("v1-core", encoding="utf-8")
    (app_dir / "app_marker.txt").write_text("v1-marker", encoding="utf-8")

    missing_staged = tmp_path / "does_not_exist"
    script_path = tmp_path / "apply_rollback.ps1"
    updater.generate_apply_script(
        script_path,
        pid=99999999,
        app_dir=app_dir,
        staged_dir=missing_staged,
        exe_name="nonexistent_test_launcher.exe",
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "Missing required staged item" in proc.stderr
    assert not script_path.with_suffix(".ready").exists()
    # The assistant has not touched original v1 files or data.
    assert (app_dir / "app_marker.txt").read_text(encoding="utf-8") == "v1-marker"
    assert (app_dir / "_internal" / "core.pyd").read_text(encoding="utf-8") == "v1-core"
    assert (app_dir / "data" / "zidongbanyun.db").read_bytes() == b"precious-db"


def _run_helper(script_path: Path, *args: str):
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path), *args],
        capture_output=True, text=True, timeout=30,
    )


@pytest.mark.skipif(os.name != "nt", reason="Requires the actual Windows recovery assistant")
def test_power_loss_mid_swap_recovers_with_damaged_phase_and_primary_description(tmp_path, monkeypatch):
    app = tmp_path / "app [user's]"
    data = app / "data"
    transaction = app / updater.TRANSACTION_DIRECTORY
    staged = transaction / "new"
    for root, label in ((app, "old"), (staged, "new")):
        (root / "_internal").mkdir(parents=True)
        (root / "_internal" / "core.txt").write_text(label, encoding="utf-8")
        (root / "settings.cfg").write_text(label, encoding="utf-8")
    data.mkdir()
    (data / "keep.db").write_bytes(b"database")
    script = transaction / "apply_update.ps1"
    updater.generate_apply_script(
        script, pid=0, app_dir=app, staged_dir=staged, transaction_dir=transaction,
        exe_name="missing_launcher.exe", manifest_names=("_internal", "settings.cfg"),
        launch_args=("--web-only", "--port", "23456", "--host", "127.0.0.1"), scheduler_running=True,
    )
    source = script.read_text(encoding="utf-8-sig")
    # Stop the actual helper after it installs the first item and before it visits the second.
    line = "                Move-InstallItem $Next $Current"
    script.write_text(source.replace(line, f"{line}\n                exit 91", 1), encoding="utf-8-sig")
    interrupted = _run_helper(script)
    assert interrupted.returncode == 91, interrupted.stderr
    assert (app / "_internal" / "core.txt").read_text() == "new"
    assert (app / "settings.cfg").read_text() == "old"
    assert (transaction / "backup" / "_internal" / "core.txt").read_text() == "old"

    (transaction / "phase.json").write_text('{"token":', encoding="utf-8")
    script.with_suffix(".config.json").write_text("{", encoding="utf-8")
    script.write_text(source, encoding="utf-8-sig")
    client_recovery = []
    monkeypatch.setattr(updater, "spawn_updater_helper", lambda *args, **kwargs: client_recovery.append((args, kwargs)))
    assert updater.prepare_update_startup(app, app / "_internal", data) == (None, True)
    assert client_recovery == [((script, script.with_suffix(".config.json")), {"recover": True, "wait_pid": os.getpid()})]

    recovered = _run_helper(script, "-Recover")
    assert recovered.returncode == 0, recovered.stderr
    assert (app / "_internal" / "core.txt").read_text() == "old"
    assert (app / "settings.cfg").read_text() == "old"
    assert (data / "keep.db").read_bytes() == b"database"
    assert (transaction / "backup" / "_internal" / "core.txt").read_text() == "old"
    boot, recovering = updater.prepare_update_startup(app, app / "_internal", data)
    assert not recovering and boot is not None and boot.phase == "rolled_back"
    assert boot.scheduler_was_running
    assert boot.config["launch_args"] == ["--web-only", "--port", "23456", "--host", "127.0.0.1"]


@pytest.mark.skipif(os.name != "nt", reason="Requires the actual Windows recovery assistant")
def test_failed_new_launch_rolls_back_after_install_swap(tmp_path):
    app = tmp_path / "app"
    staged = tmp_path / "staged"
    for root, label in ((app, "old"), (staged, "new")):
        (root / "_internal").mkdir(parents=True)
        (root / "_internal" / "core.txt").write_text(label, encoding="utf-8")
    (staged / "new_config.txt").write_text("new", encoding="utf-8")
    script = tmp_path / "apply_update.ps1"
    updater.generate_apply_script(
        script, pid=0, app_dir=app, staged_dir=staged, exe_name="missing_launcher.exe",
        manifest_names=("_internal", "new_config.txt"),
    )
    assert _run_helper(script).returncode == 1
    backup = script.with_suffix(".transaction") / "backup"
    assert (app / "_internal" / "core.txt").read_text() == "old"
    assert (backup / "_internal" / "core.txt").read_text() == "old"
    assert not (app / "new_config.txt").exists()
    assert (script.with_suffix(".transaction") / "rolled_back.json").is_file()
    log = app / "data" / "logs" / "updater.log"
    assert "Phase: awaiting_ui" in log.read_text(encoding="utf-8")
    assert "Missing relaunch executable" in log.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="Requires the actual Windows recovery assistant")
def test_helper_does_not_commit_legacy_shown_marker_and_preserves_web_launch_args(tmp_path):
    app = tmp_path / "app"
    transaction = app / updater.TRANSACTION_DIRECTORY
    stage = transaction / "new"
    for relative, contents in _release_members().items():
        path = stage / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents.encode("utf-8") if isinstance(contents, str) else contents)
    (app / "_internal").mkdir()
    (app / "_internal" / "old.pyc").write_bytes(b"old program")
    exe = stage / "zidongbanyun.exe"
    exe.unlink()
    build_probe = tmp_path / "build_probe.ps1"
    build_probe.write_text(
        '''param([string]$Output)
$ErrorActionPreference = 'Stop'
$Source = @"
using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
public class LaunchProbe {
  public static void Main(string[] args) {
    string root = AppDomain.CurrentDomain.BaseDirectory;
    File.WriteAllLines(Path.Combine(root, "test-launch.txt"), new string[] {
      Process.GetCurrentProcess().Id.ToString(),
      String.Join("|", args),
      Environment.GetEnvironmentVariable("T2Y_UPDATE_TRANSACTION_TOKEN")
    });
    for (int i=0; i<150 && !File.Exists(Path.Combine(root, "test-stop")); i++) Thread.Sleep(100);
  }
}
"@
Add-Type -TypeDefinition $Source -OutputAssembly $Output -OutputType WindowsApplication
''',
        encoding="utf-8-sig",
    )
    compiled = _run_helper(build_probe, str(exe))
    assert compiled.returncode == 0, compiled.stderr
    script = transaction / "apply_update.ps1"
    updater.generate_apply_script(
        script, pid=0, app_dir=app, staged_dir=stage, transaction_dir=transaction,
        expected_version="9.8.7", launch_args=("--web-only", "--port", "23456", "--host", "127.0.0.1"),
        health_check_seconds=10,
    )
    config = json.loads(script.with_suffix(".config.json").read_text(encoding="utf-8"))
    helper = updater.spawn_updater_helper(script, script.with_suffix(".config.json"))
    try:
        launch = app / "test-launch.txt"
        deadline = time.monotonic() + 10
        while not launch.exists() and helper.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        launch_pid, flags, token = launch.read_text(encoding="utf-8").splitlines()
        assert flags == "--web-only|--port|23456|--host|127.0.0.1"
        assert token == config["token"]
        backup = transaction / "backup"
        raw_receipt = script.with_suffix(".app_ready")
        raw_receipt.write_text(f"ready:{launch_pid}", encoding="utf-8")
        time.sleep(0.4)
        assert helper.poll() is None
        assert (backup / "_internal" / "old.pyc").exists()
        assert not (transaction / "committed.json").exists()
        updater._atomic_json(raw_receipt, {"token": token, "pid": int(launch_pid), "version": "9.8.7"})
        assert helper.wait(timeout=10) == 0
        assert (transaction / "committed.json").exists()
        assert not backup.exists()
    finally:
        (app / "test-stop").touch()
        if helper.poll() is None:
            helper.kill()
            helper.wait(timeout=5)


@pytest.mark.parametrize("terminal", ["committed", "rolled_back"])
def test_ui_handshake_restores_scheduler_after_database_recovery_and_safe_install(tmp_path, monkeypatch, terminal):
    from backend import app as backend_app

    data = tmp_path / "data"
    transaction = tmp_path / updater.TRANSACTION_DIRECTORY
    transaction.mkdir()
    token = "7" * 32
    config = {"token": token, "previous_version": APP_VERSION, "expected_version": APP_VERSION, "scheduler_running": True}
    updater._atomic_json(transaction / "phase.json", {"token": token, "phase": "awaiting_ui"})
    previous_receipt = {"token": token, "version": APP_VERSION, "phase": terminal}
    if terminal == "rolled_back":
        updater._atomic_json(transaction / "rolled_back.json", previous_receipt)
    boot = updater.UpdateBootSession(transaction, config, relaunched=True)
    frontend = tmp_path / "bundle" / "frontend" / "dist"
    frontend.mkdir(parents=True)
    (frontend / "index.html").write_text('<html><div id="root"></div></html>', encoding="utf-8")
    monkeypatch.setattr(backend_app, "get_bundle_root", lambda: tmp_path / "bundle")
    app = create_app(data_dir=data, update_boot=boot, require_auth=True)
    old_start = app.state.ctx.scheduler.start
    events = []

    async def start_after_recovery():
        assert app.state.db_recovered is True
        assert boot.phase == terminal
        events.append("scheduler started")
        await old_start()

    monkeypatch.setattr(app.state.ctx.scheduler, "start", start_after_recovery)
    with TestClient(app) as client:
        assert not events and not app.state.ctx.scheduler.status_dict()["running"]
        index = client.get("/")
        assert index.headers["cache-control"] == "no-store"
        assert f'data-version="{APP_VERSION}"' in index.text
        assert "/api/health/ui-ready" in client.get("/__t2y_update_ready.js").text
        response = client.post("/api/auth/pair", json={"code": app.state.auth.pair_code})
        headers = {"Authorization": f"Bearer {response.json()['token']}"}
        endpoint = "/api/health/ui-ready"
        assert client.post(endpoint, json={"version": APP_VERSION}).status_code == 401
        assert client.post(endpoint, json={"version": 1.09}, headers=headers).status_code == 422
        assert client.post(endpoint, json={"version": "1.0.0"}, headers=headers).status_code == 409
        assert client.post("/api/tasks/scheduler/start", headers=headers).status_code == 409
        prefs = "/api/settings/ui-prefs"
        assert client.put(prefs, json={"theme": "light"}, headers=headers).json()["ui_prefs"]["theme"] == "light"
        app.state.update_handoff_in_progress = True
        assert client.put(prefs, json={"theme": "dark"}, headers=headers).status_code == 409
        app.state.update_handoff_in_progress = False
        response = client.post(endpoint, json={"version": APP_VERSION}, headers=headers)
        assert response.status_code == 200 and response.json() == {"ok": True, "version": APP_VERSION}
        assert client.post(endpoint, json={"version": APP_VERSION}, headers=headers).json() == response.json()
        if terminal == "committed":
            assert not events
            receipt = json.loads((transaction / "apply_update.app_ready").read_text(encoding="utf-8"))
            assert receipt == {"token": token, "pid": os.getpid(), "version": APP_VERSION}
            updater._atomic_json(transaction / "committed.json", previous_receipt)
        deadline = time.monotonic() + 2
        receipt_file = transaction / "scheduler_restored.json"
        while not receipt_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert events == ["scheduler started"]
        assert not boot.awaiting_scheduler
        assert app.state.ctx.scheduler.status_dict()["running"]


@pytest.mark.skipif(os.name != "nt", reason="Uses system Edge for the built frontend smoke test")
def test_built_frontend_mount_confirms_update_in_a_real_browser(tmp_path):
    import uvicorn
    from playwright.sync_api import sync_playwright

    from backend.config import get_bundle_root

    edge = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe"
    if not edge.is_file() or not (get_bundle_root() / "frontend/dist/index.html").is_file():
        pytest.skip("Requires system Edge and an existing frontend/dist")

    transaction = tmp_path / updater.TRANSACTION_DIRECTORY
    transaction.mkdir()
    token = "b" * 32
    boot = updater.UpdateBootSession(transaction, {
        "token": token, "previous_version": APP_VERSION, "expected_version": APP_VERSION, "scheduler_running": False,
    }, relaunched=True)
    updater._atomic_json(transaction / "phase.json", {"token": token, "phase": "awaiting_ui"})

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        host = f"127.0.0.1:{port}"
        base = f"http://{host}"
        app = create_app(data_dir=tmp_path / "data", update_boot=boot, require_auth=True,
                         allowed_hosts=(host,), allowed_origins=(base,))
        app.state.ctx.db.update_settings({"auto_check_update": False})
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            code = app.state.auth.issue_boot_code()
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=str(edge), headless=True)
                try:
                    page = browser.new_page()
                    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
                    with page.expect_response(lambda response: response.url == base + "/api/health/ui-ready", timeout=12000) as ready:
                        page.goto(f"{base}/?boot={code}")
                    assert page.locator('#root nav [data-tour="nav-dashboard"]').is_visible()
                    assert ready.value.status == 200
                    assert ready.value.json() == {"ok": True, "version": APP_VERSION}
                    assert updater._read_json(transaction / "apply_update.app_ready") == {
                        "token": token, "pid": os.getpid(), "version": APP_VERSION,
                    }
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=5)
        assert not thread.is_alive()


def test_startup_reports_unwritable_portable_home_before_install_or_instance_lock(tmp_path, monkeypatch, capsys):
    from backend import main as desktop_main

    data_home = tmp_path / "file-instead-of-directory"
    data_home.write_text("sentinel", encoding="utf-8")
    monkeypatch.setenv("ZIDONGBANYUN_HOME", str(data_home))
    monkeypatch.setattr(desktop_main.sys, "argv", ["zidongbanyun", "--web-only"])
    monkeypatch.setattr(desktop_main, "_acquire_instance_lock", lambda path: pytest.fail(f"Locked {path} before preflight"))
    with pytest.raises(SystemExit) as stopped:
        desktop_main.main()
    assert stopped.value.code == 1
    assert "ZIDONGBANYUN_HOME" in capsys.readouterr().err
    assert data_home.read_text(encoding="utf-8") == "sentinel"


def test_audit_regressions_prioritize_local_failed_and_bitbrowser_fallback(tmp_path):
    from backend.adapters.bitbrowser import BitBrowserAdapter, BrowserAdapterError

    # 1) Prioritize must reject non-pending tasks with HTTP 409
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        ctx = app.state.ctx
        ctx.db.upsert_profile({"browser_id": "b1", "name": "B1", "enabled": True})
        task = ctx.db.create_publish_task(
            target_browser_id="b1",
            tiktok_video_id="v_prio",
            source_mode="backlog",
            title="Test",
        )
        assert task is not None
        ok_resp = client.post(f"/api/tasks/{task['id']}/prioritize")
        assert ok_resp.status_code == 200
        ctx.db.update_task(task["id"], status="uploading", stage_message="上传中")
        bad_resp = client.post(f"/api/tasks/{task['id']}/prioritize")
        assert bad_resp.status_code == 409
        assert ctx.db.get_task(task["id"])["stage_message"] == "上传中"

        # 2) Failed local folder video must not be infinitely re-enqueued
        local_task = ctx.db.create_publish_task(
            target_browser_id="b1",
            tiktok_video_id="local:abc123",
            source_mode="local",
            title="broken.mp4",
        )
        assert local_task is not None
        ctx.db.mark_task_failed(local_task["id"], error_message="bad file", requeue=False)
        dup_local = ctx.db.create_publish_task(
            target_browser_id="b1",
            tiktok_video_id="local:abc123",
            source_mode="local",
            title="broken.mp4",
        )
        assert dup_local is None

        # 3) Duplicate create_only profile must return HTTP 409
        dup_prof = client.post("/api/profiles?create_only=true", json={"browser_id": "b1", "name": "Dup"})
        assert dup_prof.status_code == 409

        # 4) Disabled profile tasks must not be claimed; monitored_creators excludes disabled profiles
        p2 = ctx.db.upsert_profile({
            "browser_id": "b_disabled",
            "name": "Off",
            "enabled": False,
            "creators": [{"sec_uid": "sec_off", "username": "off_user", "enabled": True}],
        })
        assert p2["enabled"] is False
        assert ctx.db.get_dashboard_stats()["monitored_creators"] == 0
        ctx.db.create_publish_task(
            target_browser_id="b_disabled",
            tiktok_video_id="v_off",
            source_mode="backlog",
            title="Should stay pending",
        )
        assert ctx.db.pick_next_pending_task(set()) is None

        # 5) Reassigning video with active task is skipped & uncertain submission recovers to failed
        ctx.db.upsert_profile({"browser_id": "b2", "name": "B2", "enabled": True})
        ctx.db.upsert_videos(
            [{"video_id": "v_active", "title": "Active"}],
            default_target_browser_id="b1",
            default_selection_status="queued",
        )
        vid_row = ctx.db.list_videos(target_browser_id="b1")["items"][0]
        t_act = ctx.db.create_publish_task(
            video_id=vid_row["id"],
            target_browser_id="b1",
            tiktok_video_id="v_active",
            source_mode="backlog",
            title="Active",
            immediate=False,
        )
        assert t_act is not None
        # Prioritizing auto-backlog task (priority=200) must NOT flip manual_immediate!
        ctx.db.update_task(t_act["id"], priority=200)
        assert ctx.db.pick_next_pending_task(set(), auto_backlog_allowed_fn=lambda *_: False) is None
        upd = ctx.db.batch_update_videos([vid_row["id"]], target_browser_id="b2")
        assert upd["skipped_active"] == 1
        assert upd["updated"] == 0
        # Simulate crash while submission_uncertain=1
        ctx.db.update_task(t_act["id"], status="uploading", submission_uncertain=True)
        ctx.db.recover_interrupted_tasks()
        recovered_row = ctx.db.get_task(t_act["id"])
        assert recovered_row["status"] == "failed"
        assert recovered_row["submission_uncertain"] is True
        assert recovered_row["failed_stage"] == "uploading"

    # 6) BitBrowser headless fallback to visible must record is_headless=False
    async def _check_fallback():
        adapter = BitBrowserAdapter(host="127.0.0.1", port=54345, default_headless=True)
        calls = []

        async def fake_post(path, payload, *, timeout=None):
            calls.append((path, payload))
            if path == "/browser/open":
                if payload.get("args"):
                    raise BrowserAdapterError("unsupported headless flag")
                return {"success": True, "data": {"ws": "ws://127.0.0.1:9222/devtools/browser/1"}}
            return {"success": True, "data": {}}

        adapter._post = fake_post  # type: ignore[method-assign]
        await adapter.open_profile("prof-fallback-test")
        lifecycle = adapter._profile_lifecycle("prof-fallback-test")
        assert lifecycle.is_headless is False
        assert adapter.is_profile_headless("prof-fallback-test") is False

    asyncio.run(_check_fallback())


def test_instance_auth_origin_host_and_ws_ticket(tmp_path):
    from starlette.websockets import WebSocketDisconnect

    app = create_app(
        data_dir=tmp_path,
        require_auth=True,
        allowed_hosts=("testserver",),
        allowed_origins=("http://testserver",),
    )
    with TestClient(app) as client:
        # Health is accessible without auth, exposes auth_required, and does not leak data_dir
        h = client.get("/api/health")
        assert h.status_code == 200
        assert h.json()["auth_required"] is True
        assert "data_dir" not in h.json()

        # Unauthenticated API returns 401
        assert client.get("/api/settings").status_code == 401
        # Forbidden Origin / Host returns 403
        assert client.get("/api/health", headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 403

        # WS without ticket is rejected
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/events"):
                pass

        # One-time boot code exchanges for origin-scoped Bearer token (NO cross-port Set-Cookie!)
        boot = app.state.auth.issue_boot_code()
        r_pair = client.post("/api/auth/pair", json={"code": boot})
        assert r_pair.status_code == 200
        assert "set-cookie" not in {k.lower() for k in r_pair.headers}
        token = r_pair.json()["token"]
        assert token
        # Boot code is single-use
        assert client.post("/api/auth/pair", json={"code": boot}).status_code == 401

        auth_hdr = {"Authorization": f"Bearer {token}"}
        # Authenticated API works & reveals data_dir
        assert client.get("/api/settings", headers=auth_hdr).status_code == 200
        assert "data_dir" in client.get("/api/health", headers=auth_hdr).json()

        # One-time WS ticket works once and cannot be reused
        ticket = client.post("/api/auth/ws-ticket", headers=auth_hdr).json()["ticket"]
        with client.websocket_connect(f"/ws/events?ticket={ticket}") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init"
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/ws/events?ticket={ticket}"):
                pass


def test_second_round_signoff_invariants(tmp_path):
    from backend.db.database import Database, ProfileAlreadyExists
    from backend.services.tiktok_service import hold_media_lease, is_media_leased

    db = Database(tmp_path / "inv.db")
    db.upsert_profile({"browser_id": "a", "name": "A", "enabled": True}, create_only=True)
    with pytest.raises(ProfileAlreadyExists):
        db.upsert_profile({"browser_id": "a", "name": "Dup"}, create_only=True)
    db.upsert_profile({"browser_id": "b", "name": "B", "enabled": True}, create_only=True)

    # Reassigning a published video to another account resets status from published -> unselected
    db.upsert_videos([{"video_id": "v1", "title": "V1"}], default_target_browser_id="a")
    vrow = db.list_videos(target_browser_id="a")["items"][0]
    t1 = db.create_publish_task(video_id=vrow["id"], target_browser_id="a", tiktok_video_id="v1", source_mode="backlog")
    assert t1 is not None
    db.mark_task_published(t1["id"], "https://youtu.be/v1")
    assert db.list_videos(target_browser_id="a")["items"][0]["selection_status"] == "published"
    db.batch_update_videos([vrow["id"]], target_browser_id="b")
    assert db.list_videos(target_browser_id="b")["items"][0]["selection_status"] == "unselected"

    # create_publish_task rejects stale target_browser_id after reassignment
    assert db.create_publish_task(video_id=vrow["id"], target_browser_id="a", tiktok_video_id="v1", source_mode="backlog") is None

    # Atomic begin_task_submission enforces enabled profile + uploading status
    t2 = db.create_publish_task(video_id=vrow["id"], target_browser_id="b", tiktok_video_id="v1", source_mode="backlog")
    assert t2 is not None
    db.update_task(t2["id"], status="uploading")
    prof_b = db.get_profile_by_browser_id("b")
    db.patch_profile(prof_b["id"], {"enabled": False})
    assert db.begin_task_submission(t2["id"], "b") is False
    db.patch_profile(prof_b["id"], {"enabled": True})
    assert db.begin_task_submission(t2["id"], "b") is True
    assert db.get_task(t2["id"])["submission_uncertain"] is True

    # Baseline never rolls back on late concurrent poll
    p_a = db.get_profile_by_browser_id("a")
    db.bind_creators_to_profile(p_a["id"], [{"sec_uid": "sec1", "username": "u1"}])
    cid = db.list_creators()[0]["id"]
    db.commit_realtime_poll_results(
        creator_id=cid, browser_id="a", baseline_video_id="new_vid", baseline_create_time=2000, fresh_videos=[]
    )
    stale_tasks = db.commit_realtime_poll_results(
        creator_id=cid, browser_id="a", baseline_video_id="old_vid", baseline_create_time=1000,
        fresh_videos=[{"video_id": "old_vid", "create_time": 1000, "title": "Old"}],
    )
    assert stale_tasks == []
    assert db.get_creator(cid)["baseline_create_time"] == 2000

    # Media lease refcount guards files used by dry-run
    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"mp4")
    assert is_media_leased(sample) is False
    with hold_media_lease(sample):
        assert is_media_leased(sample) is True
    assert is_media_leased(sample) is False


def test_find_ffmpeg_binary_resolves_sibling_ffprobe(tmp_path):
    from backend.config import find_ffmpeg_binary

    bin_dir = tmp_path / "ff"
    bin_dir.mkdir()
    ff = bin_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    fp = bin_dir / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
    ff.write_bytes(b"ff")
    fp.write_bytes(b"fp")
    assert Path(find_ffmpeg_binary("ffmpeg", str(ff)) or "") == ff
    assert Path(find_ffmpeg_binary("ffprobe", str(ff)) or "") == fp


def test_updater_rejects_untrusted_repo_and_urls(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "can_self_update", lambda: True)
    with pytest.raises(updater.UpdaterError, match="官方内置仓库"):
        asyncio.run(
            updater.download_and_apply_update(
                repo="attacker/evil-repo",
                temp_dir=tmp_path,
                shutdown_cb=lambda: None,
            )
        )
    with pytest.raises(updater.UpdaterError, match="不受信任"):
        updater.validate_trusted_github_url("https://evil.example/mal.zip")
    with pytest.raises(updater.UpdaterError, match="退出通道"):
        asyncio.run(
            updater.download_and_apply_update(
                repo="yangda611/zidongbanyun",
                temp_dir=tmp_path,
                shutdown_cb=None,
            )
        )


def test_llm_rewriter_strict_mode_rejects_empty_http_200(monkeypatch):
    from backend.services.llm_rewriter import LLMRewriteError, rewrite_title_description

    async def fake_post(self, url, **_kw):
        return httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    with pytest.raises(LLMRewriteError):
        asyncio.run(
            rewrite_title_description(
                origin_title="Orig",
                origin_description="Orig",
                author="a",
                llm_config={"enabled": True, "api_key": "sk-test", "base_url": "https://api.example/v1"},
                strict=True,
            )
        )


def test_third_round_signoff_invariants(tmp_path):
    import json

    from backend.db.database import Database, TaskRetryConflict
    from backend.services import tiktok_service, youtube_uploader

    # 1) The server readiness check waits for the Uvicorn lifespan, while the helper
    # uses a separate UI readiness receipt and timeout during a version swap.
    from backend import main as desktop_main
    from types import SimpleNamespace

    assert desktop_main.Path is Path
    assert desktop_main._wait_server_ready(
        "127.0.0.1", 1, timeout=0.05, server=SimpleNamespace(started=False)
    ) is False
    script_path = tmp_path / "apply_r5.ps1"
    updater.generate_apply_script(
        script_path,
        pid=99999999,
        app_dir=tmp_path / "app",
        staged_dir=tmp_path / "staged",
    )
    cfg = json.loads(script_path.with_suffix(".config.json").read_text(encoding="utf-8"))
    assert cfg["app_ready_path"].endswith(".app_ready")
    assert cfg["health_check_ms"] == 30000
    assert "Missing relaunch executable after update copy" in script_path.read_text(encoding="utf-8")

    # 2) #15 concurrent first poll: second caller reading stale empty baseline still enqueues new video
    db = Database(tmp_path / "poll_r5.db")
    db.upsert_profile({
        "browser_id": "win1",
        "name": "Win1",
        "enabled": True,
        "creators": [{"sec_uid": "sec_r5", "username": "u_r5"}],
    })
    creator = db.list_creators()[0]
    init1, tasks1 = db.commit_creator_poll(
        creator_id=creator["id"],
        browser_id="win1",
        videos=[{"video_id": "v100", "create_time": 1000, "title": "old", "video_url": "https://tt/100"}],
    )
    assert init1 is True and tasks1 == []
    init2, tasks2 = db.commit_creator_poll(
        creator_id=creator["id"],
        browser_id="win1",
        videos=[
            {"video_id": "v200", "create_time": 2000, "title": "new", "video_url": "https://tt/200"},
            {"video_id": "v100", "create_time": 1000, "title": "old", "video_url": "https://tt/100"},
        ],
    )
    assert init2 is False and [t["tiktok_video_id"] for t in tasks2] == ["v200"]

    # 3) #11 uncertain task retry requires explicit confirm_uncertain=True in DB transaction
    t = db.create_publish_task(target_browser_id="win1", tiktok_video_id="v_unc", source_mode="backlog")
    db.mark_task_failed(t["id"], error_message="unknown", requeue=False, submission_uncertain=True)
    with pytest.raises(TaskRetryConflict, match="待核实"):
        db.retry_publish_task(t["id"])
    assert db.get_task(t["id"])["submission_uncertain"] is True
    retried = db.retry_publish_task(t["id"], confirm_uncertain=True)
    assert retried["status"] == "pending" and retried["submission_uncertain"] is False

    # 4) #10/#11 ANY post-submit Studio error keeps explicit_studio_error=False (never auto-retries)
    for msg in ("Something went wrong. Please try again.", "Video publishing failed", "Daily upload limit reached"):
        with pytest.raises(youtube_uploader.YouTubeUploadError) as exc_post:
            youtube_uploader._raise_upload_notice_error([msg], post_submit=True, target_vid="abc123")
        assert exc_post.value.explicit_studio_error is False
    # Pre-submit errors stay explicit_studio_error=True
    with pytest.raises(youtube_uploader.YouTubeUploadError) as exc_pre:
        youtube_uploader._raise_upload_notice_error(["Daily upload limit reached"], post_submit=False)
    assert exc_pre.value.explicit_studio_error is True

    # 5) #18 atomic try_unlink_unleased_media honors active leases and preview grace window
    media = tmp_path / "sample_r5.mp4"
    media.write_bytes(b"12345678")
    with tiktok_service.hold_media_lease(media):
        assert tiktok_service.try_unlink_unleased_media(media) == (False, 0)
        assert media.is_file()
    tiktok_service.extend_media_grace(media, seconds=60.0)
    assert tiktok_service.try_unlink_unleased_media(media) == (False, 0)
    tiktok_service._MEDIA_GRACE_UNTIL.clear()
    deleted, sz = tiktok_service.try_unlink_unleased_media(media)
    assert deleted is True and sz == 8 and not media.exists()


def test_dotnet_remote_sources_config_and_instance_lock(tmp_path):
    import xml.etree.ElementTree as ET
    from backend import main as desktop_main

    repo_root = Path(__file__).resolve().parent.parent
    cfg_path = repo_root / "assets" / "zidongbanyun.exe.config"
    assert cfg_path.is_file(), "assets/zidongbanyun.exe.config is required so downloaded ZIPs load pythonnet/WebView2"
    root = ET.fromstring(cfg_path.read_text(encoding="utf-8"))
    node = root.find("./runtime/loadFromRemoteSources")
    assert node is not None and node.attrib.get("enabled") == "true"

    # UPX must stay disabled so .NET assemblies (Python.Runtime.dll / WebView2) are never corrupted
    spec_text = (repo_root / "zidongbanyun.spec").read_text(encoding="utf-8")
    assert "upx=True" not in spec_text

    # Both local build script and GitHub Actions workflow must ship zidongbanyun.exe.config beside the exe
    assert "zidongbanyun.exe.config" in (repo_root / "scripts" / "build.ps1").read_text(encoding="utf-8")
    assert "zidongbanyun.exe.config" in (repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    # Single-instance lock must block a second holder without mutating the lock file content
    lock_dir = tmp_path / "inst"
    h1 = desktop_main._acquire_instance_lock(lock_dir)
    assert h1 is not None
    try:
        h1.seek(0)
        expected_bytes = h1.read()
        assert expected_bytes == f"{os.getpid()}\n".encode("ascii")
        h2 = desktop_main._acquire_instance_lock(lock_dir)
        assert h2 is None
        h1.seek(0)
        assert h1.read() == expected_bytes
    finally:
        desktop_main._release_instance_lock(h1)
    assert (lock_dir / ".instance.lock").read_bytes() == expected_bytes

    # Browser fallback must NEVER run automatically on updater relaunch
    assert desktop_main._prompt_browser_fallback(RuntimeError("boom"), is_updater_relaunch=True) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows powershell.exe spawn regression runs on Windows")
def test_spawn_updater_helper_actually_executes_script_on_windows(tmp_path):
    """Regression: DETACHED_PROCESS | CREATE_NO_WINDOW caused powershell.exe to exit 0 without running."""
    app_dir = tmp_path / "app"
    staged_dir = tmp_path / "staged"
    (app_dir / "_internal").mkdir(parents=True)
    (app_dir / "data").mkdir(parents=True)
    (app_dir / "dummy.txt").write_text("old", encoding="utf-8")
    (app_dir / "data" / "keep.db").write_bytes(b"db-v1")
    (staged_dir / "_internal").mkdir(parents=True)
    (staged_dir / "dummy.txt").write_text("new", encoding="utf-8")
    (staged_dir / "zidongbanyun.exe.config").write_text("<configuration/>", encoding="utf-8")

    script_path = tmp_path / "apply_spawn_test.ps1"
    updater.generate_apply_script(
        script_path,
        pid=99999999,
        app_dir=app_dir,
        staged_dir=staged_dir,
        exe_name="nonexistent_test_launcher.exe",
        cleanup_dir=staged_dir,
        manifest_names=("dummy.txt", "_internal", "zidongbanyun.exe.config"),
        health_check_seconds=0,
    )
    config_path = script_path.with_suffix(".config.json")
    proc = updater.spawn_updater_helper(script_path, config_path)
    rc = proc.wait(timeout=30)
    assert rc == 0
    assert (app_dir / "dummy.txt").read_text(encoding="utf-8") == "new"
    assert (app_dir / "zidongbanyun.exe.config").read_text(encoding="utf-8") == "<configuration/>"
    assert (app_dir / "data" / "keep.db").read_bytes() == b"db-v1"
