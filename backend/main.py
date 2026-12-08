"""Desktop application entry point: launches embedded FastAPI server + PyWebView native window."""

from __future__ import annotations

import argparse
import io
import multiprocessing
import os
from pathlib import Path
import socket
import sys
import threading
import time
from typing import Any
import webbrowser

import uvicorn

from backend.app import InstanceAuthState, create_app
from backend.config import get_bundle_root, get_data_dir, validate_startup_data_dir
from backend.services.dedup_engine import kill_all_active_ffmpeg
from backend.services.updater import UpdaterError, get_install_dir, lock_installation, prepare_update_startup


def _ensure_stdio_for_windowed_mode(data_dir: Path | None = None) -> None:
    """In PyInstaller --windowed builds, sys.stdout/sys.stderr are None on Windows.

    Redirect them to a safe fallback stream (startup log or devnull) so Uvicorn,
    third-party libraries, and print() never raise AttributeError on .isatty()/.write().
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        logs_dir = (data_dir or get_data_dir()) / "logs"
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


def _wait_server_ready(
    host: str,
    port: int,
    timeout: float = 15.0,
    *,
    server: Any = None,
    server_thread: threading.Thread | None = None,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server_thread is not None and not server_thread.is_alive():
            return False
        if server is not None and not getattr(server, "started", False):
            time.sleep(0.1)
            continue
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


def _start_system_tray(window, app, *, shutdown_server=None, open_browser_cb=None):
    """Start optional Windows system tray icon with Show / Open Data / Quit menu."""
    if os.name != "nt":
        return None
    try:
        import pystray

        state = {"force_quit": False, "notified": False}
        tray_holder = {"icon": None}

        def _show_window(_icon=None, _item=None):
            if window is not None:
                try:
                    window.show()
                    window.restore()
                except Exception:
                    pass
            elif open_browser_cb is not None:
                try:
                    open_browser_cb()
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
            if window is not None:
                try:
                    window.destroy()
                except Exception:
                    pass
            if shutdown_server is not None:
                try:
                    shutdown_server()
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

        primary_label = "显示主窗口" if window is not None else "在浏览器中打开控制台"
        menu = pystray.Menu(
            pystray.MenuItem(primary_label, _show_window, default=True),
            pystray.MenuItem("打开数据目录 (data/)", _open_data),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("完全退出程序", _quit_app),
        )
        icon = pystray.Icon("T2Y", _load_tray_image(), "T2Y · 自动搬运控制台", menu)
        tray_holder["icon"] = icon
        if window is not None:
            window.events.closing += _on_closing
        app.state.request_shutdown = _quit_app
        threading.Thread(target=icon.run, daemon=True, name="system_tray").start()
        return icon
    except Exception:
        return None


def _acquire_instance_lock(data_dir):
    """Acquire an OS-enforced non-blocking single-instance lock scoped to data_dir without mutating on contention."""
    lock_path = data_dir / ".instance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        fh = os.fdopen(fd, "r+b")
    except Exception:
        os.close(fd)
        raise
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n".encode("ascii"))
        fh.flush()
        return fh
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None


def _release_instance_lock(fh) -> None:
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


def _notify_already_running() -> None:
    msg = "T2Y 已在当前数据目录运行中（可检查系统右下角托盘图标），请勿重复启动。"
    print(msg, file=sys.stderr)
    if os.name == "nt" and getattr(sys, "frozen", False):
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, msg, "T2Y", 0x40)  # type: ignore[attr-defined]
        except Exception:
            pass


def _notify_startup_error(message: str) -> None:
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    if os.name == "nt" and getattr(sys, "frozen", False):
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "T2Y 启动失败", 0x10)  # type: ignore[attr-defined]
        except Exception:
            pass


def _prompt_browser_fallback(exc: Exception, *, is_updater_relaunch: bool = False) -> bool:
    """Ask the user before opening the system browser if PyWebView fails; never silently fall back."""
    if is_updater_relaunch or os.name != "nt" or not getattr(sys, "frozen", False):
        return False
    low = str(exc).lower()
    if "python.runtime" in low or "0x80131515" in low or "clr" in low:
        hint = (
            "原因：Windows 安全策略阻止加载下载解压后的 .NET 组件。\n"
            "建议：确认主程序同目录下存在 zidongbanyun.exe.config，"
            "或右键压缩包 →「属性」→ 勾选「解除锁定」后重新解压。"
        )
    elif "webview2" in low or "edgechromium" in low:
        hint = "原因：未检测到 Microsoft Edge WebView2 运行时。\n建议：安装 Edge WebView2 Runtime 后重新打开。"
    else:
        hint = "详情请查看 data\\logs\\desktop_runtime.log。"
    msg = (
        f"T2Y 原生桌面窗口启动失败：\n{exc}\n\n{hint}\n\n"
        "是否临时改用系统浏览器打开控制台？\n"
        "（点击「否」将直接退出，不会在后台残留进程）"
    )
    try:
        import ctypes

        # MB_YESNO (0x04) | MB_ICONWARNING (0x30) | MB_DEFBUTTON2 (0x100)
        ret = ctypes.windll.user32.MessageBoxW(0, msg, "T2Y · 桌面窗口启动失败", 0x134)  # type: ignore[attr-defined]
        return int(ret) == 6  # IDYES
    except Exception:
        return False


def _open_browser_with_boot_code(base_url: str, auth: InstanceAuthState) -> None:
    code = auth.issue_boot_code()
    try:
        if webbrowser.open(f"{base_url}/?boot={code}"):
            return
    except Exception:
        pass
    auth.consume_boot_code(code)
    print("未能打开系统浏览器。", file=sys.stderr)


def _allowed_local_hosts_and_origins(host: str, port: int) -> tuple[tuple[str, ...], tuple[str, ...]]:
    cleaned = (host or "127.0.0.1").strip()
    if cleaned in ("127.0.0.1", "localhost"):
        hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
    elif ":" in cleaned and not cleaned.startswith("["):
        hosts = (f"[{cleaned}]:{port}",)
    else:
        hosts = (f"{cleaned}:{port}",)
    origins = tuple(f"http://{h}" for h in hosts)
    return hosts, origins


def main() -> None:
    parser = argparse.ArgumentParser(description="zidongbanyun — TikTok → YouTube Shorts 自动搬运桌面应用")
    parser.add_argument("--web-only", action="store_true", help="仅启动本地 Web 服务，不弹出桌面窗口")
    parser.add_argument("--port", type=int, default=0, help="指定监听端口（默认自动选择可用端口）")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机地址")
    args = parser.parse_args()

    try:
        data_dir = validate_startup_data_dir()
    except OSError as exc:
        _notify_startup_error(str(exc))
        sys.exit(1)
    _ensure_stdio_for_windowed_mode(data_dir)

    install_mutex = None
    lock_fh = None
    try:
        update_boot = None
        if os.name == "nt" and getattr(sys, "frozen", False):
            if os.environ.get("T2Y_UPDATE_READY_FILE"):
                # v1.0.9's old helper has no durable transaction or scheduler intent to inherit.
                print("旧版更新助手不支持安全接管。请退出后手动升级程序文件，保留 data/ 与 tools/。", file=sys.stderr)
                sys.exit(1)
            app_dir = get_install_dir()
            install_mutex = lock_installation(app_dir)
            if not install_mutex.acquired:
                _notify_already_running()
                sys.exit(2)
            update_boot, recovering = prepare_update_startup(app_dir, get_bundle_root(), data_dir)
            if recovering:
                print("正在使用独立更新助手恢复旧版程序。", file=sys.stderr)
                return
        try:
            lock_fh = _acquire_instance_lock(data_dir)
        except OSError as exc:
            raise OSError(
                f"无法在便携数据目录 {data_dir} 建立实例锁。请将程序移至可写目录，"
                "或将 ZIDONGBANYUN_HOME 设置为可写目录。"
            ) from exc
        if lock_fh is None:
            _notify_already_running()
            sys.exit(2)

        port = args.port if args.port > 0 else _find_free_port()
        allowed_hosts, allowed_origins = _allowed_local_hosts_and_origins(args.host, port)
        app = create_app(
            data_dir=data_dir,
            require_auth=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            update_boot=update_boot,
        )
        app.state.update_launch_args = tuple(
            (["--web-only"] if args.web_only else []) + ["--port", str(port), "--host", args.host]
        )
        log_cfg = _uvicorn_log_config()
        host_fmt = f"[{args.host}]" if ":" in args.host and not args.host.startswith("[") else args.host
        base_url = f"http://{host_fmt}:{port}"

        config = uvicorn.Config(
            app,
            host=args.host,
            port=port,
            # HTTP access and WebSocket handshake messages include credential-bearing query strings.
            log_level="warning",
            access_log=False,
            log_config=log_cfg,
            timeout_graceful_shutdown=5,
        )
        server = uvicorn.Server(config)

        if args.web_only:
            def _stop_web_server() -> None:
                server.should_exit = True

            app.state.request_shutdown = _stop_web_server
            print(f"T2Y Web 控制台地址: {base_url}", flush=True)
            terminal = next(
                (stream for stream in (sys.stdout, sys.stderr) if stream is not None and stream.isatty()),
                None,
            )
            if terminal is not None:
                print(f"手动配对码: {app.state.auth.pair_code}", file=terminal, flush=True)
            tray = None
            is_update_relaunch = update_boot is not None and update_boot.relaunched
            if is_update_relaunch or terminal is None:
                def _open_web_console() -> None:
                    if _wait_server_ready(args.host, port, server=server):
                        _open_browser_with_boot_code(base_url, app.state.auth)

                tray = _start_system_tray(
                    None, app, shutdown_server=_stop_web_server, open_browser_cb=_open_web_console,
                )
                if is_update_relaunch:
                    threading.Thread(target=_open_web_console, daemon=True).start()
                elif tray is None:
                    print("请从交互式终端启动以获取配对码。", file=sys.stderr)
                else:
                    print("请从系统托盘打开控制台。", flush=True)
            try:
                server.run()
            finally:
                try:
                    if tray is not None:
                        tray.stop()
                finally:
                    kill_all_active_ffmpeg()
            return

        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()

        if not _wait_server_ready(args.host, port, server=server, server_thread=server_thread):
            print("后端服务启动失败，请检查端口占用或 data/logs/desktop_runtime.log。", file=sys.stderr)
            sys.exit(1)

        boot_code = app.state.auth.issue_boot_code()
        launch_url = f"{base_url}/?boot={boot_code}"
        shutdown_server = lambda: setattr(server, "should_exit", True)
        tray_lock = threading.Lock()
        tray_holder: dict[str, Any] = {"icon": None}
        gui_aborted = threading.Event()
        exit_code = 0

        try:
            import webview

            window = webview.create_window(
                title="T2Y · 自动搬运控制台",
                url=launch_url,
                width=1380,
                height=880,
                min_size=(1024, 720),
                text_select=True,
            )
            def _request_window_shutdown() -> None:
                try:
                    window.destroy()
                except Exception:
                    pass
                shutdown_server()

            app.state.request_shutdown = _request_window_shutdown

            def _on_gui_ready() -> None:
                # Wait until the native window is actually shown before spawning the tray icon.
                wait_deadline = time.monotonic() + 22.0
                while not gui_aborted.is_set() and time.monotonic() < wait_deadline:
                    if window.events.shown.wait(timeout=0.2):
                        break
                if gui_aborted.is_set() or not window.events.shown.is_set():
                    return
                with tray_lock:
                    if gui_aborted.is_set():
                        return
                    tray_holder["icon"] = _start_system_tray(window, app, shutdown_server=shutdown_server)

            webview.start(func=_on_gui_ready, debug=False)
        except Exception as exc:
            gui_aborted.set()
            with tray_lock:
                old_tray = tray_holder["icon"]
                tray_holder["icon"] = None
            if old_tray is not None:
                try:
                    old_tray.stop()
                except Exception:
                    pass
            app.state.auth.consume_boot_code(boot_code)
            error = str(exc).replace(boot_code, "[已隐藏]")
            print(f"PyWebView 桌面窗体启动失败: {error}", file=sys.stderr)
            if _prompt_browser_fallback(RuntimeError(error), is_updater_relaunch=bool(update_boot and update_boot.relaunched)):
                def _open_fallback_browser() -> None:
                    _open_browser_with_boot_code(base_url, app.state.auth)

                app.state.request_shutdown = shutdown_server
                print(
                    f"用户已选择临时使用系统浏览器访问 {base_url}。",
                    file=sys.stderr,
                )
                with tray_lock:
                    tray_holder["icon"] = _start_system_tray(
                        None,
                        app,
                        shutdown_server=shutdown_server,
                        open_browser_cb=_open_fallback_browser,
                    )
                _open_fallback_browser()
                try:
                    server_thread.join()
                except KeyboardInterrupt:
                    pass
            else:
                exit_code = 1
        finally:
            gui_aborted.set()
            with tray_lock:
                active_tray = tray_holder["icon"]
                tray_holder["icon"] = None
            if active_tray is not None:
                try:
                    active_tray.stop()
                except Exception:
                    pass
            server.should_exit = True
            has_submitting = getattr(app.state.ctx.scheduler, "has_submitting_tasks", lambda: False)
            join_timeout = 55.0 if has_submitting() else 10.0
            server_thread.join(timeout=join_timeout)
            kill_all_active_ffmpeg()
        if exit_code:
            sys.exit(exit_code)
    except (OSError, UpdaterError) as exc:
        # Release both locks before a native dialog can block an active recovery helper.
        _release_instance_lock(lock_fh)
        lock_fh = None
        if install_mutex is not None:
            install_mutex.close()
            install_mutex = None
        _notify_startup_error(str(exc))
        sys.exit(1)
    finally:
        _release_instance_lock(lock_fh)
        if install_mutex is not None:
            install_mutex.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
