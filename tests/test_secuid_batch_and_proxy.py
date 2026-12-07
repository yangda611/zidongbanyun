"""Black-box acceptance & regression tests for TikTok batch secUid resolution, proxy hygiene, TLS timeouts, and progressive jobs."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import socket
import ssl
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from fastapi.testclient import TestClient
import httpx
import pytest

from backend.adapters.browser_base import BrowserAdapter, BrowserProfileInfo, BrowserSessionInfo
from backend.app import create_app
from backend.services import tiktok_service


def _make_rehydration_html(
    *,
    sec_uid: str,
    username: str,
    display_name: str,
    video_count: int,
    avatar_url: str = "https://p16.tiktokcdn.com/avatar.jpg",
) -> bytes:
    blob = {
        "__DEFAULT_SCOPE__": {
            "webapp.user-detail": {
                "statusCode": 0,
                "userInfo": {
                    "user": {
                        "secUid": sec_uid,
                        "uniqueId": username,
                        "nickname": display_name,
                        "avatarThumb": avatar_url,
                    },
                    "stats": {"videoCount": video_count},
                },
            }
        }
    }
    return f'<html><body><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(blob)}</script></body></html>'.encode(
        "utf-8"
    )


def _get_free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _start_tls_stall_server(*, accept_http_connect: bool = False):
    """Real TCP socket server that accepts connections (and optional HTTP CONNECT) then stalls TLS ServerHello."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    srv.settimeout(0.2)
    port = int(srv.getsockname()[1])
    stop_event = threading.Event()
    connections_seen: list[str] = []
    held_sockets: list[socket.socket] = []
    lock = threading.Lock()

    def _handle_client(conn: socket.socket) -> None:
        try:
            if accept_http_connect:
                conn.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                with lock:
                    connections_seen.append(buf.decode("latin-1", errors="ignore").splitlines()[0] if buf else "empty")
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                with lock:
                    connections_seen.append("raw_tcp")
            # Intentionally stall before TLS ServerHello until client closes or test ends
            stop_event.wait(30.0)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop() -> None:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with lock:
                held_sockets.append(conn)
            t = threading.Thread(target=_handle_client, args=(conn,), daemon=True)
            t.start()

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        yield port, connections_seen
    finally:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        with lock:
            for c in held_sockets:
                try:
                    c.close()
                except OSError:
                    pass
        thread.join(timeout=2.0)


@contextmanager
def _start_socks5_tls_stall_server():
    """Real TCP SOCKS5 server that completes greeting + CONNECT then stalls before TLS ServerHello."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    srv.settimeout(0.2)
    port = int(srv.getsockname()[1])
    stop_event = threading.Event()
    connections_seen: list[str] = []
    held_sockets: list[socket.socket] = []
    lock = threading.Lock()

    def _recv_exact(conn: socket.socket, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise OSError("unexpected EOF")
            buf += chunk
        return buf

    def _handle_client(conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            # 1. SOCKS5 greeting: VER, NMETHODS, METHODS...
            hdr = _recv_exact(conn, 2)
            _recv_exact(conn, hdr[1])
            conn.sendall(b"\x05\x00")
            # 2. SOCKS5 CONNECT request: VER, CMD, RSV, ATYP, DST.ADDR, DST.PORT
            req_hdr = _recv_exact(conn, 4)
            atyp = req_hdr[3]
            if atyp == 1:
                addr = socket.inet_ntoa(_recv_exact(conn, 4))
            elif atyp == 3:
                alen = _recv_exact(conn, 1)[0]
                addr = _recv_exact(conn, alen).decode("utf-8", errors="replace")
            elif atyp == 4:
                addr = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
            else:
                addr = "unknown"
            dport = int.from_bytes(_recv_exact(conn, 2), "big")
            with lock:
                connections_seen.append(f"{addr}:{dport}")
            # Reply SOCKS5 succeeded (0x00)
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            # Intentionally stall TLS ServerHello
            stop_event.wait(30.0)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _accept_loop() -> None:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with lock:
                held_sockets.append(conn)
            t = threading.Thread(target=_handle_client, args=(conn,), daemon=True)
            t.start()

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        yield port, connections_seen
    finally:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        with lock:
            for c in held_sockets:
                try:
                    c.close()
                except OSError:
                    pass
        thread.join(timeout=2.0)


@contextmanager
def _start_recording_connect_proxy(*, reply_status: bytes = b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n"):
    """Real TCP HTTP CONNECT proxy that records incoming CONNECT lines & headers and replies deterministically."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    srv.settimeout(0.2)
    port = int(srv.getsockname()[1])
    stop_event = threading.Event()
    requests_seen: list[str] = []
    lock = threading.Lock()

    def _serve() -> None:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                with lock:
                    requests_seen.append(buf.decode("latin-1", errors="ignore"))
                conn.sendall(reply_status)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port, requests_seen
    finally:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        thread.join(timeout=2.0)


@contextmanager
def _start_local_tiktok_http_server(
    *,
    accounts: dict[str, dict[str, Any]],
    delay_seconds: float = 0.0,
    set_cookie_for_user: dict[str, str] | None = None,
):
    """Real multi-threaded local HTTP server serving TikTok profile HTML, 404s, and Set-Cookie headers."""
    observed_requests: list[dict[str, Any]] = []
    obs_lock = threading.Lock()
    set_cookie_map = set_cookie_for_user or {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            cookie_hdr = self.headers.get("Cookie", "")
            with obs_lock:
                observed_requests.append({"path": parsed.path, "cookie": cookie_hdr})

            if delay_seconds > 0:
                time.sleep(delay_seconds)

            if parsed.path.startswith("/@"):
                uname = parsed.path[2:].split("/", 1)[0]
                if uname in accounts:
                    meta = accounts[uname]
                    body = _make_rehydration_html(
                        sec_uid=meta["sec_uid"],
                        username=meta.get("username", uname),
                        display_name=meta.get("display_name", uname),
                        video_count=int(meta.get("video_count", 0)),
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    if uname in set_cookie_map:
                        self.send_header("Set-Cookie", set_cookie_map[uname])
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"<html><body>Not Found</body></html>"
                self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = b"{}"
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        yield port, observed_requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _install_local_http_bridge(monkeypatch, local_port: int) -> list[dict[str, Any]]:
    """Route tiktok.com httpx requests over real loopback TCP to local_port while capturing Client kwargs."""
    captured_clients: list[dict[str, Any]] = []
    real_httpx_client = httpx.Client

    class _LoopbackBridgeTransport(httpx.HTTPTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            rewritten = httpx.Request(
                method=request.method,
                url=request.url.copy_with(scheme="http", host="127.0.0.1", port=local_port),
                headers=request.headers,
                stream=request.stream,
                extensions=request.extensions,
            )
            return super().handle_request(rewritten)

    def _bridged_client(*args: Any, **kwargs: Any) -> httpx.Client:
        captured_clients.append(
            {
                "proxy": kwargs.get("proxy"),
                "trust_env": kwargs.get("trust_env"),
                "http2": kwargs.get("http2"),
                "limits": kwargs.get("limits"),
            }
        )
        clean_kwargs = {k: v for k, v in kwargs.items() if k not in ("proxy", "http2")}
        clean_kwargs["transport"] = _LoopbackBridgeTransport()
        return real_httpx_client(*args, **clean_kwargs)

    monkeypatch.setattr(tiktok_service.httpx, "Client", _bridged_client)
    return captured_clients


class _OfflineBrowserAdapter(BrowserAdapter):
    async def test_connection(self) -> dict[str, Any]:
        return {"ok": False, "message": "offline"}

    async def is_api_reachable(self, timeout: float = 2.0) -> bool:
        return False

    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
        return []

    async def open_profile(
        self, browser_id: str, args: list[str] | None = None, *, headless: bool | None = None
    ) -> BrowserSessionInfo:
        raise AssertionError("open_profile should not be called when BitBrowser is offline")

    async def close_profile(self, browser_id: str) -> bool:
        return True


class _SpyActiveBrowserAdapter(BrowserAdapter):
    def __init__(self) -> None:
        self.open_calls: list[str] = []

    async def test_connection(self) -> dict[str, Any]:
        return {"ok": True, "total_profiles": 1}

    async def is_api_reachable(self, timeout: float = 2.0) -> bool:
        return True

    async def list_alive_profile_ids(self) -> list[str]:
        return ["bit_active_1"]

    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
        return [BrowserProfileInfo(browser_id="bit_active_1", name="Active")]

    async def open_profile(
        self, browser_id: str, args: list[str] | None = None, *, headless: bool | None = None
    ) -> BrowserSessionInfo:
        self.open_calls.append(browser_id)
        return BrowserSessionInfo(browser_id=browser_id, ws_endpoint="ws://127.0.0.1:9222/devtools/browser/1")

    async def close_profile(self, browser_id: str) -> bool:
        return True


# ---------------------------------------------------------------------------
# 1. Proxy resolution, normalization, masking & cookie isolation
# ---------------------------------------------------------------------------


def test_blank_temp_proxy_falls_back_to_global_in_batch_and_jobs(tmp_path):
    with _start_recording_connect_proxy() as (global_port, seen_connects):
        app = create_app(
            data_dir=tmp_path,
            browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
        )
        with TestClient(app) as client:
            put_res = client.put(
                "/api/settings",
                json={"proxy_url": f"http://guser:gpass@127.0.0.1:{global_port}"},
            )
            assert put_res.status_code == 200
            assert put_res.json()["settings"]["proxy_url"] == f"http://guser:gpass@127.0.0.1:{global_port}"

            for blank_override in (None, "", "   "):
                before = len(seen_connects)
                batch_resp = client.post(
                    "/api/tiktok/secuid/batch",
                    json={"inputs": ["@alpha"], "proxy_url": blank_override, "concurrency": 1},
                )
                assert batch_resp.status_code == 200
                body = batch_resp.json()
                assert body["total"] == 1
                assert body["success_count"] == 0
                assert len(seen_connects) > before
                assert f"CONNECT www.tiktok.com:443" in seen_connects[-1]

                before_job = len(seen_connects)
                job_resp = client.post(
                    "/api/tiktok/secuid/jobs",
                    json={"inputs": ["@beta"], "proxy_url": blank_override, "concurrency": 1},
                )
                assert job_resp.status_code == 200
                job = job_resp.json()
                assert job["proxy_mode"] == "global"
                assert job["proxy_display"] == f"http://***@127.0.0.1:{global_port}"

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    snap = client.get(f"/api/tiktok/secuid/jobs/{job['job_id']}").json()
                    if snap["status"] == "completed":
                        break
                    time.sleep(0.05)
                assert snap["status"] == "completed"
                assert len(seen_connects) > before_job


def test_explicit_temp_proxy_overrides_global_and_skips_bitbrowser_cdp(tmp_path):
    spy_adapter = _SpyActiveBrowserAdapter()
    with _start_recording_connect_proxy() as (global_port, global_seen), _start_recording_connect_proxy() as (
        temp_port,
        temp_seen,
    ):
        app = create_app(
            data_dir=tmp_path,
            browser_adapter_factory=lambda _s: spy_adapter,
        )
        with TestClient(app) as client:
            client.post("/api/profiles", json={"browser_id": "bit_active_1", "name": "Active"})
            client.put("/api/settings", json={"proxy_url": f"http://127.0.0.1:{global_port}"})

            batch_resp = client.post(
                "/api/tiktok/secuid/batch",
                json={
                    "inputs": ["@override_user"],
                    "proxy_url": f"http://tuser:tpass@127.0.0.1:{temp_port}",
                    "concurrency": 1,
                },
            )
            assert batch_resp.status_code == 200
            assert spy_adapter.open_calls == []
            assert len(global_seen) == 0
            assert len(temp_seen) >= 1

            job_resp = client.post(
                "/api/tiktok/secuid/jobs",
                json={
                    "inputs": ["@override_job"],
                    "proxy_url": f"http://tuser:tpass@127.0.0.1:{temp_port}",
                    "concurrency": 1,
                },
            )
            assert job_resp.status_code == 200
            job = job_resp.json()
            assert job["proxy_mode"] == "override"
            assert job["proxy_display"] == f"http://***@127.0.0.1:{temp_port}"

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                snap = client.get(f"/api/tiktok/secuid/jobs/{job['job_id']}").json()
                if snap["status"] == "completed":
                    break
                time.sleep(0.05)
            assert snap["status"] == "completed"
            assert spy_adapter.open_calls == []
            assert len(global_seen) == 0
            assert len(temp_seen) >= 2


def test_direct_mode_ignores_poisoned_env_proxy_vars(monkeypatch, tmp_path):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")

    accounts = {
        "directuser": {
            "sec_uid": "MS4wLjAB_DIRECT_OK",
            "username": "directuser",
            "display_name": "Direct User",
            "video_count": 12,
        }
    }
    with _start_local_tiktok_http_server(accounts=accounts) as (local_port, observed):
        captured_clients = _install_local_http_bridge(monkeypatch, local_port)
        app = create_app(
            data_dir=tmp_path,
            browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
        )
        with TestClient(app) as client:
            client.put("/api/settings", json={"proxy_url": ""})
            resp = client.post(
                "/api/tiktok/secuid/batch",
                json={"inputs": ["@directuser"], "proxy_url": "   ", "concurrency": 1},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["success_count"] == 1
            assert data["items"][0]["sec_uid"] == "MS4wLjAB_DIRECT_OK"
            assert any(req["path"] == "/@directuser" for req in observed)
            assert captured_clients and all(c["trust_env"] is False and c["proxy"] is None for c in captured_clients)


def test_proxy_validation_allows_socks5_settings_without_socksio_and_fails_fast_on_bad_syntax(monkeypatch, tmp_path):
    real_find_spec = importlib.util.find_spec

    def _hide_socksio(name: str, *args: Any, **kwargs: Any):
        if name == "socksio":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", _hide_socksio)

    app = create_app(
        data_dir=tmp_path,
        browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
    )
    with TestClient(app) as client:
        # 1. Valid socks5:// must persist via PUT /api/settings even if socksio is absent
        ok_socks = client.put(
            "/api/settings",
            json={"proxy_url": "  socks5://user:pass@127.0.0.1:10808  "},
        )
        assert ok_socks.status_code == 200
        assert ok_socks.json()["settings"]["proxy_url"] == "socks5://user:pass@127.0.0.1:10808"

        # 2. Bare host:port normalizes to http://host:port
        ok_bare = client.put("/api/settings", json={"proxy_url": "127.0.0.1:7897"})
        assert ok_bare.status_code == 200
        assert ok_bare.json()["settings"]["proxy_url"] == "http://127.0.0.1:7897"

        # 3. Invalid proxy syntax returns HTTP 400
        for bad_proxy in (
            "ftp://127.0.0.1:21",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:0",
            "http://:7897",
            "http://127.0.0.1:7897 invalid",
        ):
            bad_resp = client.put("/api/settings", json={"proxy_url": bad_proxy})
            assert bad_resp.status_code == 400, f"Expected 400 for {bad_proxy}, got {bad_resp.status_code}"

        # 4. POST /api/settings/test-proxy handles TikTokProxyError cleanly with ok=False
        tp_invalid = client.post("/api/settings/test-proxy", json={"proxy_url": "ftp://127.0.0.1:21"})
        assert tp_invalid.status_code == 200
        assert tp_invalid.json()["ok"] is False
        assert "不支持的代理协议" in tp_invalid.json()["message"]

        tp_no_socksio = client.post(
            "/api/settings/test-proxy",
            json={"proxy_url": "socks5://alice:secret@127.0.0.1:10808"},
        )
        assert tp_no_socksio.status_code == 200
        tp_body = tp_no_socksio.json()
        assert tp_body["ok"] is False
        assert "socksio" in tp_body["message"]
        assert tp_body["proxy_url"] == "socks5://***@127.0.0.1:10808"
        assert "secret" not in json.dumps(tp_body, ensure_ascii=False)

        # 5. /secuid/batch returns failed items; /secuid/jobs rejects immediately with 400
        batch_bad = client.post(
            "/api/tiktok/secuid/batch",
            json={"inputs": ["@u1"], "proxy_url": "socks5://127.0.0.1:10808", "concurrency": 1},
        )
        assert batch_bad.status_code == 200
        assert batch_bad.json()["success_count"] == 0
        assert "socksio" in batch_bad.json()["items"][0]["error"]

        job_bad = client.post(
            "/api/tiktok/secuid/jobs",
            json={"inputs": ["@u1"], "proxy_url": "socks5://127.0.0.1:10808", "concurrency": 1},
        )
        assert job_bad.status_code == 400
        assert "socksio" in job_bad.json()["detail"]


def test_credentialed_proxy_masked_in_jobs_test_proxy_and_logs(tmp_path):
    closed_port = _get_free_closed_port()
    secret_proxy = f"http://myuser:topsecret99@127.0.0.1:{closed_port}"
    app = create_app(
        data_dir=tmp_path,
        browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
    )
    with TestClient(app) as client:
        tp = client.post("/api/settings/test-proxy", json={"proxy_url": secret_proxy})
        assert tp.status_code == 200
        tp_json = tp.json()
        assert tp_json["ok"] is False
        assert tp_json["proxy_url"] == f"http://***@127.0.0.1:{closed_port}"
        tp_dump = json.dumps(tp_json, ensure_ascii=False)
        assert "myuser" not in tp_dump
        assert "topsecret99" not in tp_dump

        job_resp = client.post(
            "/api/tiktok/secuid/jobs",
            json={"inputs": ["@alpha"], "proxy_url": secret_proxy, "concurrency": 1},
        )
        assert job_resp.status_code == 200
        job_id = job_resp.json()["job_id"]

        deadline = time.monotonic() + 5.0
        snap: dict[str, Any] = {}
        while time.monotonic() < deadline:
            snap = client.get(f"/api/tiktok/secuid/jobs/{job_id}").json()
            if snap["status"] == "completed":
                break
            time.sleep(0.05)

        assert snap["status"] == "completed"
        assert snap["proxy_display"] == f"http://***@127.0.0.1:{closed_port}"
        snap_dump = json.dumps(snap, ensure_ascii=False)
        assert "myuser" not in snap_dump
        assert "topsecret99" not in snap_dump
        assert f"***@127.0.0.1:{closed_port}" in snap["items"][0]["error"]

        logs = app.state.ctx.log_bus.list_logs(limit=100)
        logs_dump = json.dumps(logs, ensure_ascii=False)
        assert "myuser" not in logs_dump
        assert "topsecret99" not in logs_dump


@pytest.mark.asyncio
async def test_concurrent_batch_cookie_isolation(monkeypatch):
    accounts = {
        "worker_a": {
            "sec_uid": "MS4wLjAB_A",
            "username": "worker_a",
            "display_name": "Worker A",
            "video_count": 10,
        },
        "worker_b": {
            "sec_uid": "MS4wLjAB_B",
            "username": "worker_b",
            "display_name": "Worker B",
            "video_count": 20,
        },
    }
    with _start_local_tiktok_http_server(
        accounts=accounts,
        set_cookie_for_user={"worker_a": "sessionid=SECRET_COOKIE_FROM_A; Path=/; HttpOnly"},
    ) as (local_port, observed):
        real_httpx_client = httpx.Client

        class _OrderedBridgeTransport(httpx.HTTPTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                if "/@worker_b" in str(request.url):
                    # Ensure worker_a completes first so any shared cookie jar would have extracted Set-Cookie
                    time.sleep(0.25)
                rewritten = httpx.Request(
                    method=request.method,
                    url=request.url.copy_with(scheme="http", host="127.0.0.1", port=local_port),
                    headers=request.headers,
                    stream=request.stream,
                    extensions=request.extensions,
                )
                return super().handle_request(rewritten)

        def _bridged_client(*args: Any, **kwargs: Any) -> httpx.Client:
            clean_kwargs = {k: v for k, v in kwargs.items() if k not in ("proxy", "http2")}
            clean_kwargs["transport"] = _OrderedBridgeTransport()
            return real_httpx_client(*args, **clean_kwargs)

        monkeypatch.setattr(tiktok_service.httpx, "Client", _bridged_client)

        results = await tiktok_service.batch_fetch_sec_uids(
            ["@worker_a", "@worker_b"],
            concurrency=2,
        )
        assert [r["status"] for r in results] == ["success", "success"]
        worker_b_reqs = [req for req in observed if req["path"] == "/@worker_b"]
        assert worker_b_reqs
        for req in worker_b_reqs:
            assert "SECRET_COOKIE_FROM_A" not in req["cookie"]


# ---------------------------------------------------------------------------
# 2. SSL handshake timeout, deadline budget & ConnectTimeout non-cascade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tls_stalling_socket_server_bounds_concurrency_5_without_ytdlp_cascade(monkeypatch):
    ytdlp_calls: list[Any] = []

    class _ForbiddenYoutubeDL:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            ytdlp_calls.append((args, kwargs))

        def __enter__(self):
            raise AssertionError("yt_dlp.YoutubeDL must NOT be called after TLS/ConnectTimeout failure")

        def __exit__(self, *args: Any):
            return False

    monkeypatch.setattr(tiktok_service.yt_dlp, "YoutubeDL", _ForbiddenYoutubeDL)

    # Case A: HTTP proxy tunnel completes CONNECT 200 then stalls TLS ServerHello
    with _start_tls_stall_server(accept_http_connect=True) as (http_proxy_port, seen_http):
        t0 = time.monotonic()
        results_http = await tiktok_service.batch_fetch_sec_uids(
            ["@u1", "@u2", "@u3", "@u4", "@u5"],
            proxy_url=f"http://127.0.0.1:{http_proxy_port}",
            concurrency=5,
        )
        elapsed_http = time.monotonic() - t0

        assert len(results_http) == 5
        assert all(r["status"] == "failed" for r in results_http)
        assert elapsed_http < 15.0
        assert len(seen_http) == 5
        assert ytdlp_calls == []
        for r in results_http:
            assert "TLS 握手" in r["error"]
            assert "https:// 改为 http://" not in r["error"]

    # Case B: https://127.0.0.1 proxy URL stalls on TLS handshake to local proxy port
    with _start_tls_stall_server(accept_http_connect=False) as (https_proxy_port, seen_https):
        t0 = time.monotonic()
        results_https = await tiktok_service.batch_fetch_sec_uids(
            ["@u1", "@u2", "@u3", "@u4", "@u5"],
            proxy_url=f"https://127.0.0.1:{https_proxy_port}",
            concurrency=5,
        )
        elapsed_https = time.monotonic() - t0

        assert len(results_https) == 5
        assert all(r["status"] == "failed" for r in results_https)
        assert elapsed_https < 15.0
        assert len(seen_https) == 5
        assert ytdlp_calls == []
        for r in results_https:
            assert "https:// 改为 http://" in r["error"]

    # Case C: Direct connection ConnectTimeout / SSLError classification distinguishes direct mode
    class _DirectTimeoutTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("_ssl.c:993: The handshake operation timed out", request=request)

    real_client = httpx.Client
    monkeypatch.setattr(
        tiktok_service.httpx,
        "Client",
        lambda *a, **kw: real_client(
            **{k: v for k, v in kw.items() if k not in ("proxy", "http2")},
            transport=_DirectTimeoutTransport(),
        ),
    )
    direct_res = tiktok_service.fetch_sec_uid_single("@direct_stall", proxy_url="", timeout=6.0)
    assert direct_res["status"] == "failed"
    assert "直连" in direct_res["error"]
    assert "TLS 握手超时" in direct_res["error"]
    assert ytdlp_calls == []


@pytest.mark.asyncio
async def test_closed_proxy_port_fails_fast_without_ytdlp(monkeypatch):
    ytdlp_called = {"count": 0}

    class _ForbiddenYoutubeDL:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            ytdlp_called["count"] += 1

        def __enter__(self):
            raise AssertionError("yt_dlp should not run when proxy refuses connection")

        def __exit__(self, *args: Any):
            return False

    monkeypatch.setattr(tiktok_service.yt_dlp, "YoutubeDL", _ForbiddenYoutubeDL)
    closed_port = _get_free_closed_port()

    t0 = time.monotonic()
    results = await tiktok_service.batch_fetch_sec_uids(
        ["@a", "@b", "@c", "@d", "@e"],
        proxy_url=f"http://127.0.0.1:{closed_port}",
        concurrency=5,
    )
    elapsed = time.monotonic() - t0

    assert len(results) == 5
    assert all(r["status"] == "failed" for r in results)
    assert elapsed < 4.0
    assert ytdlp_called["count"] == 0
    assert all("无法连接代理服务器" in r["error"] for r in results)


# ---------------------------------------------------------------------------
# 3. BitBrowser bounded startup, soft-miss fallback & concurrency=5
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hung_bitbrowser_open_profile_is_bounded_and_aborted_on_cancel():
    class _HungOpenAdapter(BrowserAdapter):
        async def test_connection(self) -> dict[str, Any]:
            return {"ok": True}

        async def is_api_reachable(self, timeout: float = 2.0) -> bool:
            return True

        async def list_alive_profile_ids(self) -> list[str]:
            return []

        async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
            return [BrowserProfileInfo(browser_id="hung_1", name="Hung")]

        async def open_profile(
            self, browser_id: str, args: list[str] | None = None, *, headless: bool | None = None
        ) -> BrowserSessionInfo:
            await asyncio.sleep(60.0)
            return BrowserSessionInfo(browser_id=browser_id, ws_endpoint="ws://127.0.0.1:9222/x")

        async def close_profile(self, browser_id: str) -> bool:
            return True

    errors: list[str] = []
    t0 = time.monotonic()
    async with tiktok_service.open_bitbrowser_cdp_session(
        _HungOpenAdapter(),
        candidate_profile_ids=["hung_1"],
        startup_timeout=0.5,
        on_error=errors.append,
    ) as ws_url:
        assert ws_url == ""
    assert time.monotonic() - t0 < 2.0
    assert errors and "启动超时" in errors[0]

    # Also verify cancel_event aborts startup promptly before startup_timeout
    cancel_ev = threading.Event()
    asyncio.get_running_loop().call_later(0.15, cancel_ev.set)
    t1 = time.monotonic()
    async with tiktok_service.open_bitbrowser_cdp_session(
        _HungOpenAdapter(),
        candidate_profile_ids=["hung_1"],
        startup_timeout=10.0,
        cancel_event=cancel_ev,
    ) as ws_url:
        assert ws_url == ""
    assert time.monotonic() - t1 < 1.5


@pytest.mark.asyncio
async def test_duplicate_inputs_fan_out_and_soft_cdp_miss_falls_back_to_http(monkeypatch):
    accounts = {
        "fallback_user": {
            "sec_uid": "MS4wLjAB_HTTP_FALLBACK",
            "username": "fallback_user",
            "display_name": "Fallback User",
            "video_count": 33,
        }
    }
    with _start_local_tiktok_http_server(accounts=accounts) as (local_port, observed):
        _install_local_http_bridge(monkeypatch, local_port)

        async def _fake_cdp(
            usernames: list[str],
            cdp_ws_endpoint: str,
            *,
            concurrency: int = 5,
            cancel_event: threading.Event | None = None,
            on_item_done=None,
        ) -> dict[str, dict[str, Any]]:
            # CDP resolves 'dupuser' once; 'fallback_user' is a soft miss (no failed emission!)
            assert usernames == ["dupuser", "fallback_user"]
            parsed = {
                "sec_uid": "MS4wLjAB_CDP_DUP",
                "username": "dupuser",
                "display_name": "Dup User",
                "avatar_url": "",
                "video_count": 77,
            }
            if on_item_done:
                on_item_done("dupuser", parsed)
            return {"dupuser": parsed}

        monkeypatch.setattr(tiktok_service, "_resolve_sec_uids_via_cdp", _fake_cdp)

        progress_events: list[tuple[int, str]] = []
        results = await tiktok_service.batch_fetch_sec_uids(
            ["@dupuser", "https://www.tiktok.com/@dupuser", "@fallback_user"],
            cdp_ws_endpoint="ws://127.0.0.1:9222/mock",
            concurrency=3,
            on_progress=lambda idx, item: progress_events.append((idx, item["status"])),
        )

        assert len(results) == 3
        assert results[0]["status"] == "success" and results[0]["sec_uid"] == "MS4wLjAB_CDP_DUP"
        assert results[1]["status"] == "success" and results[1]["sec_uid"] == "MS4wLjAB_CDP_DUP"
        assert results[2]["status"] == "success" and results[2]["sec_uid"] == "MS4wLjAB_HTTP_FALLBACK"
        # Soft miss must NOT emit an intermediate "failed" before HTTP fallback succeeds
        assert progress_events == [(0, "success"), (1, "success"), (2, "success")]
        assert [r["path"] for r in observed] == ["/@fallback_user"]


@pytest.mark.asyncio
async def test_concurrency_5_local_mock_server_and_mixed_states(monkeypatch):
    accounts = {
        f"creator_{i}": {
            "sec_uid": f"MS4wLjAB_SEC_{i}",
            "username": f"creator_{i}",
            "display_name": f"Creator {i}",
            "video_count": 100 + i,
        }
        for i in range(1, 6)
    }
    single_latency = 0.35
    with _start_local_tiktok_http_server(accounts=accounts, delay_seconds=single_latency) as (local_port, _):
        _install_local_http_bridge(monkeypatch, local_port)

        t0 = time.monotonic()
        res5 = await tiktok_service.batch_fetch_sec_uids(
            [
                "@creator_1",
                "https://www.tiktok.com/@creator_2",
                "creator_3",
                "https://www.tiktok.com/@creator_4?lang=en",
                "\u200b@creator_5",
            ],
            concurrency=5,
        )
        elapsed = time.monotonic() - t0

        assert len(res5) == 5
        assert all(r["status"] == "success" for r in res5)
        for i, r in enumerate(res5, start=1):
            assert r["sec_uid"] == f"MS4wLjAB_SEC_{i}"
            assert r["username"] == f"creator_{i}"
            assert r["display_name"] == f"Creator {i}"
            assert r["video_count"] == 100 + i
        # Concurrent execution must be far faster than 5 * 0.35s = 1.75s
        assert elapsed < 1.25

        mixed = await tiktok_service.batch_fetch_sec_uids(
            ["@creator_1", "@missing_404_user", "@", "@creator_2"],
            concurrency=4,
        )
        assert [m["status"] for m in mixed] == ["success", "failed", "failed", "success"]
        assert "404" in mixed[1]["error"]
        assert "输入内容无效" in mixed[2]["error"]


# ---------------------------------------------------------------------------
# 4. Progressive job lifecycle, WS events, cancellation & app shutdown
# ---------------------------------------------------------------------------


def test_progressive_job_lifecycle_ws_events_and_incremental_polling(monkeypatch, tmp_path):
    gate_second = threading.Event()
    gate_third = threading.Event()

    def _controlled_fetch(raw_input: str, **kwargs: Any) -> dict[str, Any]:
        uname = tiktok_service.normalize_tiktok_username(raw_input)
        if uname == "acc2":
            gate_second.wait(timeout=5.0)
        elif uname == "acc3":
            gate_third.wait(timeout=5.0)
        return {
            "raw_input": raw_input,
            "username": uname,
            "status": "success",
            "error": "",
            "video_count": 42,
            "sec_uid": f"MS4wLjAB_{uname}",
            "display_name": f"Name {uname}",
            "avatar_url": "",
        }

    monkeypatch.setattr(tiktok_service, "fetch_sec_uid_single", _controlled_fetch)

    app = create_app(
        data_dir=tmp_path,
        browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
    )
    with TestClient(app) as client:
        with client.websocket_connect("/ws/events") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init"

            t0 = time.monotonic()
            create_resp = client.post(
                "/api/tiktok/secuid/jobs",
                json={"inputs": ["@acc1", "@acc2", "@acc3"], "concurrency": 3},
            )
            create_elapsed = time.monotonic() - t0
            assert create_elapsed < 1.0
            assert create_resp.status_code == 200
            initial = create_resp.json()
            job_id = initial["job_id"]
            assert initial["seq"] == 1
            assert initial["status"] == "running"
            assert initial["total"] == 3
            assert all(it["status"] == "pending" for it in initial["items"])

            # Wait until acc1 finishes while acc2 & acc3 are still gated
            mid_snap: dict[str, Any] = {}
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                mid_snap = client.get(f"/api/tiktok/secuid/jobs/{job_id}").json()
                if mid_snap["completed"] >= 1:
                    break
                time.sleep(0.03)

            assert mid_snap["status"] == "running"
            assert 0 < mid_snap["completed"] < mid_snap["total"]
            assert mid_snap["seq"] > initial["seq"]

            gate_second.set()
            gate_third.set()

            final_snap: dict[str, Any] = {}
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                final_snap = client.get(f"/api/tiktok/secuid/jobs/{job_id}").json()
                if final_snap["status"] == "completed":
                    break
                time.sleep(0.03)

            assert final_snap["status"] == "completed"
            assert final_snap["completed"] == 3
            assert final_snap["success_count"] == 3
            assert final_snap["seq"] > mid_snap["seq"]

            ws_events: list[dict[str, Any]] = []
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "secuid_job_progress" and msg["data"]["job_id"] == job_id:
                    ws_events.append(msg["data"])
                    if msg["data"]["status"] == "completed":
                        break
            assert ws_events
            seqs = [e["seq"] for e in ws_events]
            assert seqs == sorted(seqs)
            assert any(0 < e["completed"] < 3 for e in ws_events)
            assert ws_events[-1]["status"] == "completed"


def test_cancel_secuid_job_prevents_late_worker_overwrite(monkeypatch, tmp_path):
    first_done = threading.Event()
    slow_entered = threading.Event()
    slow_count = {"n": 0}
    slow_lock = threading.Lock()
    release_stuck = threading.Event()
    late_returns = threading.Event()

    def _cancellable_fetch(raw_input: str, **kwargs: Any) -> dict[str, Any]:
        uname = tiktok_service.normalize_tiktok_username(raw_input)
        if uname == "fast_one":
            first_done.set()
            return {
                "raw_input": raw_input,
                "username": uname,
                "status": "success",
                "error": "",
                "video_count": 5,
                "sec_uid": "MS4wLjAB_FAST",
                "display_name": "Fast",
                "avatar_url": "",
            }
        with slow_lock:
            slow_count["n"] += 1
            if slow_count["n"] >= 2:
                slow_entered.set()
        # Deliberately ignore cancel_event and wait on external gate to simulate a late worker completion
        release_stuck.wait(timeout=3.0)
        late_returns.set()
        return {
            "raw_input": raw_input,
            "username": uname,
            "status": "success",
            "error": "",
            "video_count": 99,
            "sec_uid": f"MS4wLjAB_LATE_{uname}",
            "display_name": "Late",
            "avatar_url": "",
        }

    monkeypatch.setattr(tiktok_service, "fetch_sec_uid_single", _cancellable_fetch)

    app = create_app(
        data_dir=tmp_path,
        browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
    )
    with TestClient(app) as client:
        job = client.post(
            "/api/tiktok/secuid/jobs",
            json={"inputs": ["@fast_one", "@slow_two", "@slow_three"], "concurrency": 3},
        ).json()
        job_id = job["job_id"]
        assert first_done.wait(timeout=2.0)
        assert slow_entered.wait(timeout=2.0)

        # Wait for fast_one to record into job snapshot
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            snap = client.get(f"/api/tiktok/secuid/jobs/{job_id}").json()
            if snap["success_count"] == 1:
                break
            time.sleep(0.02)

        cancel_resp = client.post(f"/api/tiktok/secuid/jobs/{job_id}/cancel")
        assert cancel_resp.status_code == 200
        cancelled = cancel_resp.json()
        assert cancelled["status"] == "cancelled"
        assert cancelled["items"][0]["status"] == "success"
        assert cancelled["items"][1]["status"] == "cancelled"
        assert cancelled["items"][2]["status"] == "cancelled"

        # Now let stuck worker threads finish and also attempt direct manager mutation
        release_stuck.set()
        assert late_returns.wait(timeout=2.0)
        time.sleep(0.1)

        assert (
            app.state.ctx.secuid_jobs.update_item(
                job_id,
                1,
                {"status": "success", "sec_uid": "MS4wLjAB_OVERWRITE"},
            )
            is None
        )
        assert app.state.ctx.secuid_jobs.complete_job(job_id) is None

        after = client.get(f"/api/tiktok/secuid/jobs/{job_id}").json()
        assert after["status"] == "cancelled"
        assert after["items"][1]["status"] == "cancelled"
        assert after["items"][2]["status"] == "cancelled"


def test_app_shutdown_cleans_up_running_secuid_jobs_without_hanging(monkeypatch, tmp_path):
    worker_started = threading.Event()

    def _long_worker(raw_input: str, *, cancel_event: threading.Event | None = None, **kwargs: Any) -> dict[str, Any]:
        worker_started.set()
        if cancel_event is not None:
            cancel_event.wait(timeout=30.0)
        else:
            time.sleep(30.0)
        return {
            "raw_input": raw_input,
            "username": "hung",
            "status": "failed",
            "error": "已取消",
            "video_count": 0,
            "sec_uid": "",
            "display_name": "",
            "avatar_url": "",
        }

    monkeypatch.setattr(tiktok_service, "fetch_sec_uid_single", _long_worker)

    app = create_app(
        data_dir=tmp_path,
        browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
    )
    t0 = time.monotonic()
    with TestClient(app) as client:
        resp = client.post(
            "/api/tiktok/secuid/jobs",
            json={"inputs": ["@hung1", "@hung2"], "concurrency": 2},
        )
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]
        assert worker_started.wait(timeout=2.0)
    shutdown_elapsed = time.monotonic() - t0

    assert shutdown_elapsed < 3.0
    final_job = app.state.ctx.secuid_jobs.get_job(job_id)
    assert final_job is not None
    assert final_job["status"] == "cancelled"
    assert all(it["status"] == "cancelled" for it in final_job["items"])
    assert len(app.state.ctx.secuid_jobs._tasks) == 0


# ---------------------------------------------------------------------------
# 5. Gate 2 Defect Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrency_5_tls_stall_direct_and_socks5_complete_concurrently(monkeypatch):
    ytdlp_calls: list[Any] = []

    class _ForbiddenYoutubeDL:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            ytdlp_calls.append((args, kwargs))

        def __enter__(self):
            raise AssertionError("yt_dlp.YoutubeDL must NOT be called after TLS stall")

        def __exit__(self, *args: Any):
            return False

    monkeypatch.setattr(tiktok_service.yt_dlp, "YoutubeDL", _ForbiddenYoutubeDL)

    # 1. Direct mode: redirect www.tiktok.com DNS resolution to a real local TLS-stalling socket
    real_getaddrinfo = socket.getaddrinfo
    with _start_tls_stall_server(accept_http_connect=False) as (stall_port, seen_direct):
        def _local_tiktok_dns(host: Any, port: Any, *args: Any, **kwargs: Any):
            if str(host).lower() == "www.tiktok.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", stall_port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", _local_tiktok_dns)
        t0 = time.monotonic()
        direct_results = await tiktok_service.batch_fetch_sec_uids(
            ["@u1", "@u2", "@u3", "@u4", "@u5"],
            proxy_url="",
            concurrency=5,
        )
        direct_elapsed = time.monotonic() - t0
        monkeypatch.setattr(socket, "getaddrinfo", real_getaddrinfo)

        assert len(direct_results) == 5
        assert all(r["status"] == "failed" for r in direct_results)
        assert direct_elapsed < 10.5
        assert len(seen_direct) == 5
        assert ytdlp_calls == []
        for r in direct_results:
            assert "直连" in r["error"]
            assert "TLS 握手超时" in r["error"]

    # 2. socks5:// mode: real SOCKS5 greeting + CONNECT -> TLS ServerHello stall
    with _start_socks5_tls_stall_server() as (socks_port, seen_socks):
        t0 = time.monotonic()
        socks_results = await tiktok_service.batch_fetch_sec_uids(
            ["@u1", "@u2", "@u3", "@u4", "@u5"],
            proxy_url=f"socks5://127.0.0.1:{socks_port}",
            concurrency=5,
        )
        socks_elapsed = time.monotonic() - t0

        assert len(socks_results) == 5
        assert all(r["status"] == "failed" for r in socks_results)
        assert socks_elapsed < 10.5
        assert len(seen_socks) == 5
        assert ytdlp_calls == []
        for r in socks_results:
            assert "TLS 握手超时" in r["error"]


@pytest.mark.asyncio
async def test_open_bitbrowser_cdp_session_cancelled_error_cleans_up_startup_task():
    entered = asyncio.Event()
    cleanup_flags = {"startup_cancelled": False}

    class _BlockingOpenAdapter(BrowserAdapter):
        async def test_connection(self) -> dict[str, Any]:
            return {"ok": True}

        async def is_api_reachable(self, timeout: float = 2.0) -> bool:
            return True

        async def list_alive_profile_ids(self) -> list[str]:
            return []

        async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
            return [BrowserProfileInfo(browser_id="p_cancel", name="Cancel")]

        async def open_profile(
            self, browser_id: str, args: list[str] | None = None, *, headless: bool | None = None
        ) -> BrowserSessionInfo:
            entered.set()
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                cleanup_flags["startup_cancelled"] = True
                raise
            return BrowserSessionInfo(browser_id=browser_id, ws_endpoint="ws://127.0.0.1:9222/x")

        async def close_profile(self, browser_id: str) -> bool:
            return True

    async def _use_cdp() -> None:
        async with tiktok_service.open_bitbrowser_cdp_session(
            _BlockingOpenAdapter(),
            candidate_profile_ids=["p_cancel"],
            startup_timeout=15.0,
        ) as ws:
            raise AssertionError(f"Expected cancellation before yielding {ws!r}")

    task = asyncio.create_task(_use_cdp())
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Yield once to event loop and verify zero orphaned pending tasks remain
    await asyncio.sleep(0)
    assert cleanup_flags["startup_cancelled"] is True
    current = asyncio.current_task()
    orphans = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    assert orphans == []


@pytest.mark.asyncio
async def test_normalize_tiktok_username_bare_external_urls_and_invisible_joiners():
    assert tiktok_service.normalize_tiktok_username("https://www.tiktok.com/") == ""
    assert tiktok_service.normalize_tiktok_username("http://www.tiktok.com") == ""
    assert tiktok_service.normalize_tiktok_username("tiktok.com") == ""
    assert tiktok_service.normalize_tiktok_username("https://example.com/foo") == ""
    assert tiktok_service.normalize_tiktok_username("http://example.com/@someone") == ""
    assert tiktok_service.normalize_tiktok_username("\u2060@user5") == "user5"
    assert tiktok_service.normalize_tiktok_username("\u200c@user6") == "user6"
    assert tiktok_service.normalize_tiktok_username("\u200d@user7") == "user7"
    assert tiktok_service.normalize_tiktok_username("\u200b\ufeff@user8") == "user8"

    results = await tiktok_service.batch_fetch_sec_uids(
        ["https://www.tiktok.com/", "tiktok.com", "https://example.com/foo"],
        concurrency=1,
    )
    assert len(results) == 3
    assert all(r["status"] == "failed" and r["username"] == "" for r in results)
    assert all("输入内容无效" in r["error"] for r in results)


def test_socks5h_and_job_exception_credential_masking(monkeypatch, tmp_path):
    masked_socks5h = tiktok_service.sanitize_proxy_text(
        "Tunnel failed via socks5h://user:secret@127.0.0.1:10808",
        "socks5://user:secret@127.0.0.1:10808",
    )
    assert masked_socks5h == "Tunnel failed via socks5h://***@127.0.0.1:10808"
    assert "user" not in masked_socks5h and "secret" not in masked_socks5h

    masked_arbitrary = tiktok_service.sanitize_proxy_text(
        "Upstream error on http://bob:pw@proxy.local:8080/connect"
    )
    assert masked_arbitrary == "Upstream error on http://***@proxy.local:8080/connect"
    assert "bob" not in masked_arbitrary and "pw" not in masked_arbitrary

    # Verify _run_job exception handler masks both socks5h:// and arbitrary http://bob:pw@ credentials
    from backend.api import routes_tiktok

    async def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError(
            "unexpected crash: socks5h://jobuser:jobsecret@127.0.0.1:10808 and http://bob:pw@other.local:8080"
        )

    monkeypatch.setattr(routes_tiktok, "batch_fetch_sec_uids", _boom)

    app = create_app(
        data_dir=tmp_path,
        browser_adapter_factory=lambda _s: _OfflineBrowserAdapter(),
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/tiktok/secuid/jobs",
            json={
                "inputs": ["@alpha"],
                "proxy_url": "socks5://jobuser:jobsecret@127.0.0.1:10808",
                "concurrency": 1,
            },
        )
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]

        deadline = time.monotonic() + 3.0
        snap: dict[str, Any] = {}
        while time.monotonic() < deadline:
            snap = client.get(f"/api/tiktok/secuid/jobs/{job_id}").json()
            if snap["status"] == "completed":
                break
            time.sleep(0.03)

        assert snap["status"] == "completed"
        snap_dump = json.dumps(snap, ensure_ascii=False)
        for secret in ("jobuser", "jobsecret", "bob", "pw"):
            assert secret not in snap_dump
        assert "socks5h://***@127.0.0.1:10808" in snap["items"][0]["error"]
        assert "http://***@other.local:8080" in snap["items"][0]["error"]

        logs_dump = json.dumps(app.state.ctx.log_bus.list_logs(limit=100), ensure_ascii=False)
        for secret in ("jobuser", "jobsecret", "bob", "pw"):
            assert secret not in logs_dump
        assert "socks5h://***@127.0.0.1:10808" in logs_dump
        assert "http://***@other.local:8080" in logs_dump
