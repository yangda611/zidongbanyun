import io
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import app as app_module
from backend import main as desktop_main
from backend.app import InstanceAuthState, create_app
from backend.version import APP_VERSION


def test_non_ascii_bearer_remains_unauthorized(tmp_path):
    app = create_app(data_dir=tmp_path, require_auth=True)
    token = app.state.auth.session_token.encode("ascii")
    with TestClient(app) as client:
        for value in (b"Bearer invalid-\xe9", b"Bearer " + token + b"\xa0", b"\xa0Bearer " + token):
            headers = [(b"authorization", value)]
            assert client.get("/api/settings", headers=headers).status_code == 401
            assert "data_dir" not in client.get("/api/health", headers=headers).json()
            assert client.post("/api/health/ui-ready", headers=headers, json={"version": APP_VERSION}).status_code == 401

        headers = {"Authorization": "Bearer " + token.decode("ascii")}
        assert client.get("/api/settings", headers=headers).status_code == 200
        assert client.post("/api/health/ui-ready", headers=headers, json={"version": APP_VERSION}).status_code == 200


def test_non_ascii_pair_code_preserves_one_time_boot_code(tmp_path):
    app = create_app(data_dir=tmp_path, require_auth=True)
    auth = app.state.auth
    boot_code = auth.issue_boot_code()
    with TestClient(app) as client:
        for value in ("中文🙂", auth.pair_code + "\u00a0", "\u2003" + boot_code):
            response = client.post("/api/auth/pair", json={"code": value})
            assert response.status_code == 401
            assert "token" not in response.json()

        response = client.post("/api/auth/pair", json={"code": " " + boot_code + "\t"})
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert client.post("/api/auth/pair", json={"code": boot_code}).status_code == 401
        assert client.post("/api/auth/pair", json={"code": auth.pair_code}).status_code == 200


def test_auth_checks_reject_non_string_credentials():
    auth = InstanceAuthState(require_auth=True)
    boot_code = auth.issue_boot_code()
    ws_ticket = auth.issue_ws_ticket()
    for value in (True, 123, [boot_code], {"code": boot_code}, boot_code.encode("ascii"), ws_ticket.encode("ascii")):
        assert not auth.is_bearer_valid(value)
        assert not auth.is_token_valid(value)
        assert not auth.verify_pair_code(value)
        assert not auth.consume_boot_code(value)
        assert not auth.consume_ws_ticket(value)
    assert auth.verify_pair_code(boot_code)
    assert auth.consume_ws_ticket(ws_ticket)


def test_malformed_pair_requests_return_400_and_preserve_bootstrap(tmp_path):
    app = create_app(data_dir=tmp_path, require_auth=True)
    boot_code = app.state.auth.issue_boot_code()
    with TestClient(app) as client:
        invalid_bodies = ({}, [], {"code": None}, {"code": 123}, {"code": True}, {"code": [boot_code]})
        for body in invalid_bodies:
            response = client.post("/api/auth/pair", json=body)
            assert response.status_code == 400
            assert response.json() == {"detail": "配对请求格式无效"}

        response = client.post(
            "/api/auth/pair", content=b'{"code":', headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json() == {"detail": "配对请求格式无效"}
        assert client.post("/api/auth/pair", json={"code": boot_code}).status_code == 200
        assert client.post("/api/auth/pair", json={"code": boot_code}).status_code == 401


def test_pair_openapi_and_other_route_validation(tmp_path):
    app = create_app(data_dir=tmp_path, require_auth=True)
    with TestClient(app) as client:
        schema = client.get("/openapi.json").json()
        pair = schema["paths"]["/api/auth/pair"]["post"]
        body_ref = pair["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        pair_body = schema["components"]["schemas"][body_ref.rsplit("/", 1)[-1]]
        assert pair_body["required"] == ["code"]
        assert pair_body["properties"]["code"]["type"] == "string"
        assert {"400", "401"} <= pair["responses"].keys()
        assert "422" not in pair["responses"]

        headers = {"Authorization": f"Bearer {app.state.auth.session_token}"}
        response = client.post("/api/health/ui-ready", headers=headers, json={"version": 123})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "version"]


def test_browser_bootstrap_expires_after_one_minute(tmp_path, monkeypatch):
    app = create_app(data_dir=tmp_path, require_auth=True)
    auth = app.state.auth
    opened = []
    now = 100.0

    def open_browser(url):
        opened.append(url)
        return True

    def browser_boot_code():
        desktop_main._open_browser_with_boot_code("http://127.0.0.1:18765", auth)
        return parse_qs(urlsplit(opened[-1]).query)["boot"][0]

    monkeypatch.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(desktop_main.webbrowser, "open", open_browser)
    with TestClient(app) as client:
        expiring_code = browser_boot_code()
        now += 1
        live_code = browser_boot_code()
        now += 59

        response = client.post("/api/auth/pair", json={"code": expiring_code})
        assert response.status_code == 401
        assert "token" not in response.json()
        assert client.post("/api/auth/pair", json={"code": live_code}).status_code == 200
        assert client.post("/api/auth/pair", json={"code": live_code}).status_code == 401
        assert client.post("/api/auth/pair", json={"code": auth.pair_code}).status_code == 200


def test_rejected_websocket_handshakes_leave_valid_ticket_usable(tmp_path):
    app = create_app(data_dir=tmp_path, require_auth=True)
    auth = app.state.auth
    headers = {"Authorization": f"Bearer {auth.session_token}"}
    with TestClient(app) as client:
        ticket_response = client.post("/api/auth/ws-ticket", headers=headers)
        assert ticket_response.status_code == 200
        ticket = ticket_response.json()["ticket"]
        socket_url = "/ws/events?" + urlencode({"ticket": ticket})
        invalid_query = "/ws/events?" + urlencode({"ticket": ticket + "\u00a0"})

        rejected = (
            (invalid_query, {}),
            (socket_url, {"headers": {"Origin": "https://denied.invalid"}}),
            ("/ws/events", {"headers": {"authorization": b"Bearer invalid-\xe9"}}),
        )
        for path, options in rejected:
            with pytest.raises(WebSocketDisconnect) as closed:
                with client.websocket_connect(path, **options):
                    pytest.fail("Invalid authentication was accepted")
            assert closed.value.code == 1008

        with client.websocket_connect(socket_url) as websocket:
            assert websocket.receive_json()["type"] == "init"
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(socket_url):
                pytest.fail("A consumed ticket was accepted")
        assert closed.value.code == 1008


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    app = create_app(data_dir=tmp_path, require_auth=True)
    cleanup_calls = []
    configs = []

    def config(*args, **kwargs):
        configs.append(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(desktop_main, "validate_startup_data_dir", lambda: tmp_path)
    monkeypatch.setattr(desktop_main, "create_app", lambda **kwargs: app)
    monkeypatch.setattr(desktop_main, "_wait_server_ready", lambda *args, **kwargs: True)
    monkeypatch.setattr(desktop_main, "kill_all_active_ffmpeg", lambda: cleanup_calls.append(True))
    monkeypatch.setattr(desktop_main.uvicorn, "Config", config)
    monkeypatch.setattr(
        desktop_main.uvicorn, "Server", lambda config: SimpleNamespace(run=lambda: None, should_exit=False),
    )
    return app, cleanup_calls, configs


def test_fallback_uses_browser_bootstrap_without_credentials_in_runtime_log(tmp_path, monkeypatch, launcher):
    app, cleanup_calls, configs = launcher
    native_urls = []
    browser_urls = []

    def fail_native_window(*, url, **kwargs):
        native_urls.append(url)
        raise RuntimeError(f"synthetic PyWebView error at {url}")

    def open_browser(url):
        browser_urls.append(url)
        return True

    monkeypatch.setattr(sys, "argv", ["zidongbanyun", "--port", "18765"])
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(create_window=fail_native_window))
    monkeypatch.setattr(desktop_main, "_prompt_browser_fallback", lambda *args, **kwargs: True)
    monkeypatch.setattr(desktop_main, "_start_system_tray", lambda *args, **kwargs: None)
    monkeypatch.setattr(desktop_main.webbrowser, "open", open_browser)
    with monkeypatch.context() as windowed:
        windowed.setattr(sys, "stdout", None)
        windowed.setattr(sys, "stderr", None)
        try:
            desktop_main.main()
        finally:
            sys.stderr.close()

    native_code = parse_qs(urlsplit(native_urls[0]).query)["boot"][0]
    browser_code = parse_qs(urlsplit(browser_urls[0]).query)["boot"][0]
    auth = app.state.auth
    log = (tmp_path / "logs" / "desktop_runtime.log").read_text(encoding="utf-8")
    assert "synthetic PyWebView error" in log
    assert "http://127.0.0.1:18765" in log
    assert all(value not in log for value in (auth.pair_code, auth.session_token, native_code, browser_code))
    assert configs[0]["access_log"] is False
    assert configs[0]["log_level"] == "warning"
    assert cleanup_calls == [True]

    with TestClient(app) as client:
        assert client.post("/api/auth/pair", json={"code": native_code}).status_code == 401
        assert client.post("/api/auth/pair", json={"code": browser_code}).status_code == 200
        assert client.post("/api/auth/pair", json={"code": browser_code}).status_code == 401


@pytest.mark.parametrize("interactive", [True, False])
def test_web_only_delivers_pairing_through_terminal_or_tray(monkeypatch, launcher, interactive):
    app, cleanup_calls, _ = launcher
    stdout = io.StringIO()
    stderr = io.StringIO()
    opened = []
    tray_callbacks = []

    def start_tray(*args, open_browser_cb, **kwargs):
        tray_callbacks.append(open_browser_cb)
        return SimpleNamespace(stop=lambda: None)

    def open_browser(url):
        opened.append(url)
        return True

    monkeypatch.setattr(sys, "argv", ["zidongbanyun", "--web-only", "--port", "18765"])
    monkeypatch.setattr(desktop_main, "_start_system_tray", start_tray)
    monkeypatch.setattr(desktop_main.webbrowser, "open", open_browser)
    with monkeypatch.context() as console:
        console.setattr(stdout, "isatty", lambda: interactive)
        console.setattr(sys, "stdout", stdout)
        console.setattr(sys, "stderr", stderr)
        desktop_main.main()

    assert cleanup_calls == [True]
    auth = app.state.auth
    assert "http://127.0.0.1:18765" in stdout.getvalue()
    assert "?boot=" not in stdout.getvalue()
    assert (auth.pair_code in stdout.getvalue()) is interactive
    assert auth.pair_code not in stderr.getvalue()
    assert opened == []
    if interactive:
        assert tray_callbacks == []
    else:
        assert len(tray_callbacks) == 1
        tray_callbacks[0]()
        assert len(opened) == 1
        code = parse_qs(urlsplit(opened[0]).query)["boot"][0]
        assert auth.consume_boot_code(code)


def test_web_only_runs_global_ffmpeg_cleanup_after_server_error(monkeypatch, launcher):
    _, cleanup_calls, _ = launcher

    def fail_server():
        assert cleanup_calls == []
        raise RuntimeError("synthetic server error")

    monkeypatch.setattr(sys, "argv", ["zidongbanyun", "--web-only", "--port", "18765"])
    monkeypatch.setattr(desktop_main, "_start_system_tray", lambda *args, **kwargs: None)
    monkeypatch.setattr(desktop_main.uvicorn, "Server", lambda config: SimpleNamespace(run=fail_server))
    with pytest.raises(RuntimeError, match="synthetic server error"):
        desktop_main.main()
    assert cleanup_calls == [True]


def test_failed_browser_open_revokes_bootstrap_without_logging_it(monkeypatch, capsys):
    auth = InstanceAuthState(require_auth=True)
    attempted = []

    def fail_browser(url):
        attempted.append(url)
        raise RuntimeError(url)

    monkeypatch.setattr(desktop_main.webbrowser, "open", fail_browser)
    desktop_main._open_browser_with_boot_code("http://127.0.0.1:18765", auth)
    code = parse_qs(urlsplit(attempted[0]).query)["boot"][0]
    output = capsys.readouterr()
    assert code not in output.out and code not in output.err
    assert not auth.consume_boot_code(code)
