"""Desktop application entry point: launches embedded FastAPI server + PyWebView native window."""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time

import uvicorn

from backend.app import create_app
from backend.services.dedup_engine import kill_all_active_ffmpeg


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


def main() -> None:
    parser = argparse.ArgumentParser(description="zidongbanyun — TikTok → YouTube Shorts 自动搬运桌面应用")
    parser.add_argument("--web-only", action="store_true", help="仅启动本地 Web 服务，不弹出桌面窗口")
    parser.add_argument("--port", type=int, default=0, help="指定监听端口（默认自动选择可用端口）")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机地址")
    args = parser.parse_args()

    port = args.port if args.port > 0 else _find_free_port()
    app = create_app()

    if args.web_only:
        uvicorn.run(app, host=args.host, port=port, log_level="info")
        return

    config = uvicorn.Config(app, host=args.host, port=port, log_level="warning")
    server = uvicorn.Server(config)

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if not _wait_server_ready(args.host, port):
        print("后端服务启动失败，请检查端口占用或日志。", file=sys.stderr)
        sys.exit(1)

    url = f"http://{args.host}:{port}"
    try:
        import webview

        webview.create_window(
            title="zidongbanyun · TikTok → YouTube Shorts 自动搬运系统",
            url=url,
            width=1380,
            height=880,
            min_size=(1100, 720),
            text_select=True,
        )
        webview.start(debug=False)
    except Exception as exc:
        print(f"PyWebView 桌面窗体启动失败（回退到浏览器访问 {url}）: {exc}", file=sys.stderr)
        try:
            server_thread.join()
        except KeyboardInterrupt:
            pass
    finally:
        server.should_exit = True
        kill_all_active_ffmpeg()


if __name__ == "__main__":
    main()
