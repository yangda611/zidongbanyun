"""Tests for v2rayN-style GitHub Releases update checker, zip extraction, SHA-256, and safe swap script."""

from __future__ import annotations

import asyncio
import os
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.services import updater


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
        zf.writestr("zidongbanyun/zidongbanyun.exe", b"MZ-new-exe")
        zf.writestr("zidongbanyun/_internal/core.pyd", b"pyd")
    staged = updater.safe_extract_zip(good_zip, tmp_path / "out_good")
    assert (staged / "zidongbanyun.exe").read_bytes() == b"MZ-new-exe"

    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../../escaped.txt", b"bad")
    with pytest.raises(updater.UpdaterError, match="非法路径"):
        updater.safe_extract_zip(bad_zip, tmp_path / "out_bad")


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

    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["version"] == updater.APP_VERSION
        chk = client.get("/api/settings/update/check")
        assert chk.status_code == 200
        assert chk.json()["has_update"] is True


@pytest.mark.skipif(os.name != "nt", reason="PowerShell updater swap script runs on Windows")
def test_apply_script_preserves_data_and_tools_on_windows(tmp_path):
    app_dir = tmp_path / "app"
    staged_dir = tmp_path / "staged"
    (app_dir / "data").mkdir(parents=True)
    (app_dir / "tools" / "ffmpeg").mkdir(parents=True)
    (app_dir / "_internal").mkdir(parents=True)
    (app_dir / "data" / "zidongbanyun.db").write_bytes(b"precious-user-db")
    (app_dir / "tools" / "ffmpeg" / "ffmpeg.exe").write_bytes(b"precious-ffmpeg")
    (app_dir / "_internal" / "old.txt").write_text("old", encoding="utf-8")
    (app_dir / "dummy_app.txt").write_text("v1", encoding="utf-8")

    (staged_dir / "_internal").mkdir(parents=True)
    (staged_dir / "_internal" / "new.txt").write_text("new", encoding="utf-8")
    (staged_dir / "dummy_app.txt").write_text("v2", encoding="utf-8")
    # Even if a broken package accidentally contained data/, updater must NOT overwrite user's data/
    (staged_dir / "data").mkdir(parents=True)
    (staged_dir / "data" / "zidongbanyun.db").write_bytes(b"CORRUPTED")

    script_path = tmp_path / "apply_update.ps1"
    # Pass a non-existent PID and non-existent ExePath so it swaps immediately without relaunching anything
    updater.generate_apply_script(
        script_path,
        pid=99999999,
        app_dir=app_dir,
        staged_dir=staged_dir,
        exe_name="nonexistent_test_launcher.exe",
        cleanup_dir=staged_dir,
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
    # CRITICAL: data/ and tools/ MUST remain byte-for-byte untouched!
    assert (app_dir / "data" / "zidongbanyun.db").read_bytes() == b"precious-user-db"
    assert (app_dir / "tools" / "ffmpeg" / "ffmpeg.exe").read_bytes() == b"precious-ffmpeg"
