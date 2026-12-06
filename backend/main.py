"""Desktop application entry point: launches embedded FastAPI server + PyWebView native window."""

from __future__ import annotations

import argparse
import io
import os
import socket
import sys
import threading
import time
import webbrowser

import uvicorn

from backend.app import create_app
from backend.config import get_bundle_root, get_data_dir
from backend.services.dedup_engine import kill_all_active_ffmpeg


def _ensure_stdio_for_windowed_mode() -> None:
    """In PyInstaller --windowed builds, sys.stdout/sys.stderr are None on Windows.

    Redirect them to a safe fallback stream (startup log or devnull) so Uvicorn,
    third-party libraries, and print() never raise AttributeError on .isatty()/.write().
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        logs_dir = get_data_dir() / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_fh = (logs_dir / "desktop_runtime.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fh
        if sys.stderr is None:
            sys.stderr = log_fh
    except OSError:
        devnull = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = devnull
        if sys.stderr is None:
            sys.stderr = devnull


def _uvicorn_log_config() -> dict | None:
    """Disable Uvicorn's default colorized TTY log config in frozen/headless runs."""
    if getattr(sys, "frozen", False):
        return None
    if not isinstance(sys.stdout, io.IOBase) or not getattr(sys.stdout, "isatty", lambda: False)():
        return None
    return uvicorn.config.LOGGING_CONFIG


def _find_free_port(preferred: int = 18765) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return 18765


def _wait_server_ready(host: str, port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.15)
    return False


def _load_tray_image():
    """Load bundled app.ico or synthesize a crisp fallback icon for system tray."""
    from PIL import Image, ImageDraw

    ico_path = get_bundle_root() / "assets" / "app.ico"
    if ico_path.is_file():
        try:
            return Image.open(ico_path).convert("RGBA").resize((64, 64))
        except Exception:
            pass
    img = Image.new("RGBA", (64, 64), (79, 70, 229, 255))
    draw = ImageDraw.Draw(img)
    draw.polygon([(36, 10), (18, 36), (31, 36), (27, 54), (47, 27), (33, 27)], fill=(255, 255, 255, 255))
    return img


def _start_system_tray(window, app):
    """Start optional Windows system tray icon with Show / Open Data / Quit menu."""
    if os.name != "nt":
        return None
    try:
        import pystray

        state = {"force_quit": False, "notified": False}
        tray_holder = {"icon": None}

        def _show_window(_icon=None, _item=None):
            try:
                window.show()
                window.restore()
            except Exception:
                pass

        def _open_data(_icon=None, _item=None):
            try:
                os.startfile(str(app.state.ctx.data_dirs["data"]))  # type: ignore[attr-defined]
            except Exception:
                pass

        def _quit_app(_icon=None, _item=None):
            state["force_quit"] = True
            try:
                if tray_holder["icon"] is not None:
                    tray_holder["icon"].stop()
            except Exception:
                pass
            try:
                window.destroy()
            except Exception:
                pass

        def _on_closing():
            if state["force_quit"]:
                return True
            try:
                minimize = bool(app.state.ctx.db.get_settings().get("minimize_to_tray", True))
            except Exception:
                minimize = True
            if not minimize or tray_holder["icon"] is None:
                return True
            try:
                window.hide()
                if not state["notified"]:
                    state["notified"] = True
                    tray_holder["icon"].notify(
                        "已最小化到右下角托盘，后台自动监控与搬运继续运行。双击托盘图标可恢复窗口。",
                        "T2Y",
                    )
            except Exception:
                return True
            return False

        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", _show_window, default=True),
            pystray.MenuItem("打开数据目录 (data/)", _open_data),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("完全退出程序", _quit_app),
        )
        icon = pystray.Icon("T2Y", _load_tray_image(), "T2Y · 自动搬运控制台", menu)
        tray_holder["icon"] = icon
        window.events.closing += _on_closing
        app.state.request_shutdown = _quit_app
        threading.Thread(target=icon.run, daemon=True, name="system_tray").start()
        return icon
    except Exception:
        return None


def main() -> None:
    _ensure_stdio_for_windowed_mode()

    parser = argparse.ArgumentParser(description="zidongbanyun — TikTok → YouTube Shorts 自动搬运桌面应用")
    parser.add_argument("--web-only", action="store_true", help="仅启动本地 Web 服务，不弹出桌面窗口")
    parser.add_argument("--port", type=int, default=0, help="指定监听端口（默认自动选择可用端口）")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机地址")
    args = parser.parse_args()

    port = args.port if args.port > 0 else _find_free_port()
    app = create_app()
    log_cfg = _uvicorn_log_config()

    if args.web_only:
        uvicorn.run(app, host=args.host, port=port, log_level="info", log_config=log_cfg)
        return

    config = uvicorn.Config(
        app,
        host=args.host,
        port=port,
        log_level="warning",
        log_config=log_cfg,
    )
    server = uvicorn.Server(config)

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if not _wait_server_ready(args.host, port):
        print("后端服务启动失败，请检查端口占用或 data/logs/desktop_runtime.log。", file=sys.stderr)
        sys.exit(1)

    url = f"http://{args.host}:{port}"
    tray_icon = None
    try:
        import webview

        window = webview.create_window(
            title="T2Y · 自动搬运控制台",
            url=url,
            width=1380,
            height=880,
            min_size=(1024, 720),
            text_select=True,
        )
        app.state.request_shutdown = lambda: window.destroy()
        tray_icon = _start_system_tray(window, app)
        webview.start(debug=False)
    except Exception as exc:
        print(f"PyWebView 桌面窗体启动失败（已自动回退到系统浏览器访问 {url}）: {exc}", file=sys.stderr)
        try:
            webbrowser.open(url)
        except Exception:
            pass
        try:
            server_thread.join()
        except KeyboardInterrupt:
            pass
    finally:
        if tray_icon is not None:
            try:
                tray_icon.stop()
            except Exception:
                pass
        server.should_exit = True
        kill_all_active_ffmpeg()


if __name__ == "__main__":
    main()
