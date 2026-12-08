"""BitBrowser (比特浏览器) local HTTP API adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx

from backend.adapters.browser_base import (
    BrowserAdapter,
    BrowserAdapterError,
    BrowserProfileBusyError,
    BrowserProfileInfo,
    BrowserSessionInfo,
)


RECENT_PROFILE_CLOSE_SECONDS = 12.0


@dataclass
class _ProfileLifecycle:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    close_requested_at: float | None = None
    session: BrowserSessionInfo | None = None
    is_headless: bool = False
    created_here: bool = False
    keep_open: bool = False
    leases: int = 0
    pending_leases: int = 0
    operations: set[asyncio.Task[Any]] = field(default_factory=set)


class BitBrowserAdapter(BrowserAdapter):
    """Adapter for BitBrowser local API (default http://127.0.0.1:54345)."""

    # Scheduler and API requests construct separate adapters on the same event loop.
    _profile_lifecycles: WeakKeyDictionary[
        asyncio.AbstractEventLoop, dict[tuple[str, str], _ProfileLifecycle]
    ] = WeakKeyDictionary()

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 54345,
        timeout: float = 30.0,
        default_headless: bool = False,
    ):
        self.host = host.strip() or "127.0.0.1"
        self.port = int(port)
        self.timeout = timeout
        self.default_headless = bool(default_headless)

    @property
    def base_url(self) -> str:
        host = self.host
        if host.startswith(("http://", "https://")):
            return f"{host.rstrip('/')}:{self.port}" if ":" not in host.split("://", 1)[1] else host.rstrip("/")
        return f"http://{host}:{self.port}"

    async def _post(
        self, path: str, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        req_timeout = self.timeout if timeout is None else timeout
        try:
            async with httpx.AsyncClient(timeout=req_timeout, trust_env=False) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
        except httpx.ConnectError as exc:
            raise BrowserAdapterError(
                f"无法连接比特浏览器本地 API ({self.base_url})，请确认比特浏览器客户端已启动。"
            ) from exc
        except httpx.TimeoutException as exc:
            raise BrowserAdapterError(f"连接比特浏览器 API 超时 ({url})。") from exc
        except httpx.HTTPStatusError as exc:
            raise BrowserAdapterError(
                f"比特浏览器 API 返回 HTTP {exc.response.status_code}: {exc.response.text[:200]}"
            ) from exc
        except Exception as exc:
            raise BrowserAdapterError(f"比特浏览器 API 请求异常: {exc}") from exc

        if not isinstance(data, dict):
            raise BrowserAdapterError("比特浏览器 API 返回格式异常。")
        if data.get("success") is False:
            msg = data.get("msg") or data.get("message") or "未知错误"
            raise BrowserAdapterError(f"比特浏览器接口报错: {msg}")
        return data

    async def test_connection(self) -> dict[str, Any]:
        try:
            data = await self._post("/browser/list", {"page": 0, "pageSize": 1})
            total = (data.get("data") or {}).get("totalNum", 0)
            return {"ok": True, "base_url": self.base_url, "total_profiles": total, "message": "连接成功"}
        except BrowserAdapterError as exc:
            return {"ok": False, "base_url": self.base_url, "total_profiles": 0, "message": str(exc)}

    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
        profiles: list[BrowserProfileInfo] = []
        current_page = page
        while True:
            data = await self._post("/browser/list", {"page": current_page, "pageSize": page_size})
            body = data.get("data") or {}
            items = body.get("list") or []
            for item in items:
                bid = str(item.get("id") or "").strip()
                if not bid:
                    continue
                proxy_parts = []
                proxy_type = item.get("proxyType") or item.get("proxyMethod") or ""
                proxy_host = item.get("host") or ""
                proxy_port = item.get("port") or ""
                if proxy_host:
                    proxy_parts.append(f"{proxy_type}://{proxy_host}:{proxy_port}" if proxy_type else f"{proxy_host}:{proxy_port}")
                profiles.append(
                    BrowserProfileInfo(
                        browser_id=bid,
                        name=str(item.get("name") or f"窗口-{item.get('seq', bid[:6])}"),
                        group_name=str(item.get("groupName") or item.get("groupId") or ""),
                        remark=str(item.get("remark") or ""),
                        proxy_info=" ".join(proxy_parts),
                        raw=item,
                    )
                )
            total_num = int(body.get("totalNum") or len(profiles))
            if not items or len(profiles) >= total_num or len(items) < page_size:
                break
            current_page += 1
        return profiles

    async def open_profile(
        self,
        browser_id: str,
        args: list[str] | None = None,
        *,
        headless: bool | None = None,
    ) -> BrowserSessionInfo:
        use_headless = self.default_headless if headless is None else bool(headless)
        lifecycle = self._profile_lifecycle(browser_id)
        if not use_headless:
            self._require_idle_profile(lifecycle)
        async with lifecycle.lock:
            if not use_headless:
                self._require_idle_profile(lifecycle)
            session = await self._open_locked(browser_id, lifecycle, args, headless=use_headless)
            if not use_headless:
                lifecycle.keep_open = True
            return session

    @staticmethod
    def _require_idle_profile(lifecycle: _ProfileLifecycle) -> None:
        if lifecycle.leases or lifecycle.pending_leases:
            raise BrowserProfileBusyError("比特浏览器窗口正在执行上传、采集或检测，任务结束后可手动打开。")

    @staticmethod
    def _track_operation(lifecycle: _ProfileLifecycle, task: asyncio.Task[Any]) -> None:
        lifecycle.operations.add(task)
        task.add_done_callback(lifecycle.operations.discard)

    async def acquire_profile(
        self, browser_id: str, *, headless: bool | None = None,
    ) -> BrowserSessionInfo:
        """Hold a reference to the browser until release_profile is called."""
        lifecycle = self._profile_lifecycle(browser_id)
        use_headless = self.default_headless if headless is None else bool(headless)
        abandoned = False
        lifecycle.pending_leases += 1

        async def acquire() -> BrowserSessionInfo:
            try:
                async with lifecycle.lock:
                    if abandoned:
                        raise asyncio.CancelledError
                    session = await self._open_locked(browser_id, lifecycle, None, headless=use_headless)
                    if abandoned:
                        raise asyncio.CancelledError
                    lifecycle.leases += 1
                    return session
            finally:
                lifecycle.pending_leases -= 1
                if abandoned:
                    async with lifecycle.lock:
                        await self._close_unused_locked(browser_id, lifecycle)

        task = asyncio.create_task(acquire())
        self._track_operation(lifecycle, task)
        try:
            # The local API may open a profile after its requesting coroutine is cancelled.
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            abandoned = True
            if task.done() and not task.cancelled() and task.exception() is None:
                await self.release_profile(browser_id)
            elif not task.done():
                task.add_done_callback(self._consume_abandoned_operation)
            raise

    @staticmethod
    def _consume_abandoned_operation(task: asyncio.Task[Any]) -> None:
        if not task.cancelled():
            task.exception()

    async def release_profile(self, browser_id: str, *, keep_open: bool = False) -> None:
        """Release one reference and close an application-created session when unused."""
        lifecycle = self._profile_lifecycle(browser_id)

        async def release() -> None:
            async with lifecycle.lock:
                if not lifecycle.leases:
                    return
                lifecycle.leases -= 1
                lifecycle.keep_open |= keep_open
                await self._close_unused_locked(browser_id, lifecycle)

        task = asyncio.create_task(release())
        self._track_operation(lifecycle, task)
        await asyncio.shield(task)

    async def _close_unused_locked(self, browser_id: str, lifecycle: _ProfileLifecycle) -> None:
        if lifecycle.leases or lifecycle.pending_leases or lifecycle.keep_open or not lifecycle.created_here:
            return
        await self._close_created_locked(browser_id, lifecycle)

    async def _open_locked(
        self, browser_id: str, lifecycle: _ProfileLifecycle, args: list[str] | None, *, headless: bool,
    ) -> BrowserSessionInfo:
        if lifecycle.session is not None:
            if lifecycle.leases:
                return lifecycle.session
            if await self._is_session_alive(browser_id, lifecycle.session):
                if not args and (headless or not lifecycle.is_headless or not lifecycle.created_here):
                    return lifecycle.session
                if lifecycle.created_here and lifecycle.is_headless and not headless:
                    if not await self._close_created_locked(browser_id, lifecycle):
                        raise BrowserAdapterError("无法关闭空闲的比特浏览器无头窗口，请在比特浏览器中关闭后重试。")
                else:
                    return lifecycle.session
            else:
                self._clear_session(lifecycle)

        close_requested_at = self._recent_close_time(lifecycle)
        known_closed = False
        if close_requested_at is not None:
            known_closed = await self._wait_for_profile_shutdown(browser_id, close_requested_at)
        lifecycle.close_requested_at = None
        created_here = known_closed or await self._is_profile_known_closed(browser_id)
        try:
            session, actual_headless = await self._open_profile(browser_id, args, headless=headless)
        except (BrowserAdapterError, asyncio.CancelledError):
            if created_here:
                await self._close_locked(browser_id, lifecycle)
            raise
        lifecycle.session = session
        lifecycle.is_headless = actual_headless
        lifecycle.created_here = created_here
        return session

    async def _is_profile_known_closed(self, browser_id: str) -> bool:
        pids = await self._profile_pids()
        return pids is not None and browser_id not in pids

    async def _profile_pids(self) -> dict[str, Any] | None:
        try:
            body = await self._post("/browser/pids/all", {}, timeout=2.0)
        except BrowserAdapterError:
            return None
        pids = body.get("data")
        return pids if isinstance(pids, dict) else None

    async def _is_session_alive(self, browser_id: str, session: BrowserSessionInfo) -> bool:
        """Fast check whether a cached CDP session is still running (avoids calling /browser/open)."""
        http_addr = (session.http_endpoint or "").strip()
        if http_addr:
            url = http_addr if http_addr.startswith("http") else f"http://{http_addr}"
            try:
                async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
                    resp = await client.get(f"{url.rstrip('/')}/json/version")
                    advertised_url = resp.json().get("webSocketDebuggerUrl") if resp.status_code == 200 else None
                    if advertised_url:
                        return urlsplit(advertised_url).path == urlsplit(session.ws_endpoint).path
            except Exception:
                pass
        pids = await self._profile_pids()
        if pids is None or browser_id not in pids:
            return False
        return session.pid is None or self._pid_matches(pids[browser_id], session.pid)

    @staticmethod
    def _pid_matches(reported: Any, expected: int) -> bool:
        pid = reported.get("pid") if isinstance(reported, dict) else reported
        return str(pid) == str(expected)

    def _profile_lifecycle(self, browser_id: str) -> _ProfileLifecycle:
        states = self._profile_lifecycles.setdefault(asyncio.get_running_loop(), {})
        return states.setdefault((self.base_url, browser_id), _ProfileLifecycle())

    @staticmethod
    def _recent_close_time(lifecycle: _ProfileLifecycle) -> float | None:
        closed_at = lifecycle.close_requested_at
        if closed_at is not None and asyncio.get_running_loop().time() - closed_at <= RECENT_PROFILE_CLOSE_SECONDS:
            return closed_at
        return None

    async def _wait_for_profile_shutdown(self, browser_id: str, close_requested_at: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 6.0
        while True:
            try:
                data = await self._post("/browser/pids/all", {}, timeout=1.0)
                pids = data.get("data") or {}
                if not isinstance(pids, dict):
                    break
                if browser_id not in pids:
                    # The PID can disappear slightly before the profile data finishes flushing.
                    await asyncio.sleep(0.25)
                    return True
            except BrowserAdapterError:
                # Older API versions may not support querying PIDs.
                break
            if loop.time() >= deadline:
                raise BrowserAdapterError(f"比特浏览器窗口 {browser_id} 仍在关闭，请稍后重新启动。")
            await asyncio.sleep(0.25)
        await asyncio.sleep(max(0.0, close_requested_at + 1.0 - loop.time()))
        return False

    async def _open_profile(
        self, browser_id: str, args: list[str] | None, *, headless: bool | None
    ) -> tuple[BrowserSessionInfo, bool]:
        use_headless = self.default_headless if headless is None else bool(headless)
        base_args = list(args or [])
        actual_headless = False

        async def _call_open(launch_args: list[str], ignore_default_urls: bool) -> dict[str, Any]:
            payload: dict[str, Any] = {
                "id": browser_id,
                "loadExtensions": False,
                "extractIp": False,
                "queue": True,
            }
            if ignore_default_urls:
                payload["ignoreDefaultUrls"] = True
            if launch_args:
                payload["args"] = launch_args
            return await self._post("/browser/open", payload, timeout=max(self.timeout, 60.0))

        if use_headless:
            has_headless_flag = any(str(a).startswith("--headless") for a in base_args)
            has_mute_flag = any(str(a).strip() == "--mute-audio" for a in base_args)
            muted_args = base_args if has_mute_flag else ["--mute-audio", *base_args]
            explicit_headless_args = base_args if has_mute_flag else [*base_args, "--mute-audio"]
            attempts: list[tuple[list[str], bool, bool]] = (
                [(explicit_headless_args, True, True)]
                if has_headless_flag
                else [
                    (["--headless=new", *muted_args], True, True),
                    (["--headless", *muted_args], True, True),
                    (base_args, False, False),
                ]
            )
            data: dict[str, Any] | None = None
            last_exc: Exception | None = None
            for launch_args, ignore_urls, attempt_is_headless in attempts:
                try:
                    data = await _call_open(launch_args, ignore_urls)
                    actual_headless = attempt_is_headless
                    break
                except BrowserAdapterError as exc:
                    last_exc = exc
                    msg = str(exc)
                    # Do not retry alternate launch flags on quota/permission/not-found errors
                    if any(k in msg for k in ("上限", "limit", "不存在", "未找到", "无法连接")):
                        raise
                    continue
            if data is None:
                assert last_exc is not None
                raise last_exc
        else:
            data = await _call_open(base_args, False)
            actual_headless = any(str(a).startswith("--headless") for a in base_args)

        body = data.get("data") or {}
        ws = str(body.get("ws") or "").strip()
        http_addr = str(body.get("http") or "").strip()
        if not ws and http_addr:
            # Resolve CDP WebSocket URL from http debug endpoint if ws wasn't directly returned
            ws = await self._resolve_ws_from_http(http_addr)
        if not ws:
            raise BrowserAdapterError(f"比特浏览器窗口 {browser_id} 启动成功但未返回 CDP 调试地址 (ws/http)。")
        return BrowserSessionInfo(
            browser_id=browser_id,
            ws_endpoint=ws,
            http_endpoint=http_addr,
            pid=body.get("pid"),
            driver=str(body.get("driver") or ""),
            raw=body,
        ), actual_headless

    async def _resolve_ws_from_http(self, http_addr: str) -> str:
        url = http_addr if http_addr.startswith("http") else f"http://{http_addr}"
        try:
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                resp = await client.get(f"{url.rstrip('/')}/json/version")
                resp.raise_for_status()
                return str(resp.json().get("webSocketDebuggerUrl") or "")
        except Exception as exc:
            raise BrowserAdapterError(f"无法从调试端口 {http_addr} 获取 CDP WebSocket URL: {exc}") from exc

    async def close_profile(self, browser_id: str) -> bool:
        lifecycle = self._profile_lifecycle(browser_id)
        async with lifecycle.lock:
            if lifecycle.leases or lifecycle.pending_leases:
                return False
            return await self._close_locked(browser_id, lifecycle)

    @staticmethod
    def _clear_session(lifecycle: _ProfileLifecycle) -> None:
        lifecycle.session = None
        lifecycle.is_headless = False
        lifecycle.created_here = False
        lifecycle.keep_open = False

    async def _close_locked(self, browser_id: str, lifecycle: _ProfileLifecycle) -> bool:
        try:
            await self._post("/browser/close", {"id": browser_id})
        except BrowserAdapterError:
            return False
        self._clear_session(lifecycle)
        lifecycle.close_requested_at = asyncio.get_running_loop().time()
        return True

    async def _close_created_locked(self, browser_id: str, lifecycle: _ProfileLifecycle) -> bool:
        session = lifecycle.session
        if session is not None and session.pid is not None:
            pids = await self._profile_pids()
            if pids is None:
                return False
            if browser_id not in pids or not self._pid_matches(pids[browser_id], session.pid):
                self._clear_session(lifecycle)
                return True
        return await self._close_locked(browser_id, lifecycle)

    def is_profile_headless(self, browser_id: str) -> bool:
        """Return whether the currently tracked session for browser_id actually launched headless."""
        try:
            states = self._profile_lifecycles.get(asyncio.get_running_loop(), {})
        except RuntimeError:
            return False
        lifecycle = states.get((self.base_url, browser_id))
        if lifecycle is None or lifecycle.session is None:
            return False
        return bool(lifecycle.is_headless)

    @classmethod
    async def close_all_managed_headless_sessions(cls) -> None:
        """Close all warm headless BitBrowser sessions started by this app (called on shutdown)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        states = dict(cls._profile_lifecycles.get(loop) or {})
        operations = [task for lifecycle in states.values() for task in lifecycle.operations]
        if operations:
            await asyncio.gather(*operations, return_exceptions=True)
        for (base_url, browser_id), lifecycle in states.items():
            if lifecycle.session is not None and lifecycle.is_headless and lifecycle.created_here:
                try:
                    parsed = urlsplit(base_url if "://" in base_url else f"http://{base_url}")
                    host = parsed.hostname or "127.0.0.1"
                    if ":" in host and not host.startswith("["):
                        host = f"[{host}]"
                    scheme = parsed.scheme or "http"
                    port = parsed.port or (443 if scheme == "https" else 54345)
                    host_arg = f"{scheme}://{host}" if scheme == "https" else host
                    adapter = cls(host=host_arg, port=port, timeout=5.0)
                    async with lifecycle.lock:
                        if not lifecycle.leases and not lifecycle.pending_leases:
                            await adapter._close_created_locked(browser_id, lifecycle)
                except Exception:
                    pass

    async def is_api_reachable(self, timeout: float = 2.0) -> bool:
        """Fast-check whether the BitBrowser local HTTP API is reachable."""
        try:
            await self._post("/browser/pids/all", {}, timeout=timeout)
            return True
        except BrowserAdapterError:
            return False

    async def list_alive_profile_ids(self) -> list[str]:
        try:
            data = await self._post("/browser/pids/all", {}, timeout=10.0)
            body = data.get("data") or {}
            if isinstance(body, dict):
                states = self._profile_lifecycles.get(asyncio.get_running_loop(), {})
                closing = {
                    browser_id for (endpoint, browser_id), lifecycle in states.items()
                    if endpoint == self.base_url and self._recent_close_time(lifecycle) is not None
                }
                return [str(key) for key in body if key and str(key) not in closing]
            return []
        except BrowserAdapterError:
            return []
