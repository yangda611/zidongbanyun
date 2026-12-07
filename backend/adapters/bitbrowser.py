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
        async with lifecycle.lock:
            # Fast path: reuse an already-warm session when compatible (0 extra /browser/open calls!)
            # - Same mode (headless->headless, visible->visible): reuse
            # - Visible already open when background task asks for headless: reuse visible without flipping is_headless!
            # - Headless open when user manually asks for visible: close headless first, then open visible.
            if lifecycle.session is not None and not args:
                if lifecycle.is_headless == use_headless or (not lifecycle.is_headless and use_headless):
                    if await self._is_session_alive(browser_id, lifecycle.session):
                        return lifecycle.session
                    lifecycle.session = None
                    lifecycle.is_headless = False
                elif lifecycle.is_headless and not use_headless:
                    # Switching from background headless to manual visible window: close headless first
                    try:
                        await self._post("/browser/close", {"id": browser_id})
                        lifecycle.close_requested_at = asyncio.get_running_loop().time()
                    except BrowserAdapterError:
                        pass
                    lifecycle.session = None
                    lifecycle.is_headless = False

            close_requested_at = self._recent_close_time(lifecycle)
            if close_requested_at is not None:
                await self._wait_for_profile_shutdown(browser_id, close_requested_at)
            lifecycle.close_requested_at = None
            session, actual_headless = await self._open_profile(browser_id, args, headless=use_headless)
            lifecycle.session = session
            lifecycle.is_headless = actual_headless
            return session

    async def _is_session_alive(self, browser_id: str, session: BrowserSessionInfo) -> bool:
        """Fast check whether a cached CDP session is still running (avoids calling /browser/open)."""
        http_addr = (session.http_endpoint or "").strip()
        if http_addr:
            url = http_addr if http_addr.startswith("http") else f"http://{http_addr}"
            try:
                async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
                    resp = await client.get(f"{url.rstrip('/')}/json/version")
                    if resp.status_code == 200 and resp.json().get("webSocketDebuggerUrl"):
                        return True
            except Exception:
                return False
        try:
            data = await self._post("/browser/pids/all", {}, timeout=2.0)
            pids = data.get("data") or {}
            return isinstance(pids, dict) and browser_id in pids
        except BrowserAdapterError:
            return False

    def _profile_lifecycle(self, browser_id: str) -> _ProfileLifecycle:
        states = self._profile_lifecycles.setdefault(asyncio.get_running_loop(), {})
        return states.setdefault((self.base_url, browser_id), _ProfileLifecycle())

    @staticmethod
    def _recent_close_time(lifecycle: _ProfileLifecycle) -> float | None:
        closed_at = lifecycle.close_requested_at
        if closed_at is not None and asyncio.get_running_loop().time() - closed_at <= RECENT_PROFILE_CLOSE_SECONDS:
            return closed_at
        return None

    async def _wait_for_profile_shutdown(self, browser_id: str, close_requested_at: float) -> None:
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
                    return
            except BrowserAdapterError:
                # Older API versions may not support querying PIDs.
                break
            if loop.time() >= deadline:
                raise BrowserAdapterError(f"比特浏览器窗口 {browser_id} 仍在关闭，请稍后重新启动。")
            await asyncio.sleep(0.25)
        await asyncio.sleep(max(0.0, close_requested_at + 1.0 - loop.time()))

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
            lifecycle.session = None
            lifecycle.is_headless = False
            try:
                await self._post("/browser/close", {"id": browser_id})
                lifecycle.close_requested_at = asyncio.get_running_loop().time()
                return True
            except BrowserAdapterError:
                return False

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
        for (base_url, browser_id), lifecycle in states.items():
            if lifecycle.session is not None and lifecycle.is_headless:
                try:
                    parsed = urlsplit(base_url if "://" in base_url else f"http://{base_url}")
                    host = parsed.hostname or "127.0.0.1"
                    if ":" in host and not host.startswith("["):
                        host = f"[{host}]"
                    scheme = parsed.scheme or "http"
                    port = parsed.port or (443 if scheme == "https" else 54345)
                    host_arg = f"{scheme}://{host}" if scheme == "https" else host
                    adapter = cls(host=host_arg, port=port, timeout=5.0)
                    await adapter.close_profile(browser_id)
                except Exception:
                    lifecycle.session = None
                    lifecycle.is_headless = False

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
