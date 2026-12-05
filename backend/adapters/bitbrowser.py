"""BitBrowser (比特浏览器) local HTTP API adapter."""

from __future__ import annotations

from typing import Any

import httpx

from backend.adapters.browser_base import (
    BrowserAdapter,
    BrowserAdapterError,
    BrowserProfileInfo,
    BrowserSessionInfo,
)


class BitBrowserAdapter(BrowserAdapter):
    """Adapter for BitBrowser local API (default http://127.0.0.1:54345)."""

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
        base_args = list(args or [])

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
            attempts: list[tuple[list[str], bool]] = (
                [(base_args, True)]
                if has_headless_flag
                else [
                    (["--headless=new", *base_args], True),
                    (["--headless", *base_args], True),
                    (base_args, False),
                ]
            )
            data: dict[str, Any] | None = None
            last_exc: Exception | None = None
            for launch_args, ignore_urls in attempts:
                try:
                    data = await _call_open(launch_args, ignore_urls)
                    break
                except BrowserAdapterError as exc:
                    last_exc = exc
                    continue
            if data is None:
                assert last_exc is not None
                raise last_exc
        else:
            data = await _call_open(base_args, False)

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
        )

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
        try:
            await self._post("/browser/close", {"id": browser_id})
            return True
        except BrowserAdapterError:
            return False

    async def list_alive_profile_ids(self) -> list[str]:
        try:
            data = await self._post("/browser/pids/all", {}, timeout=10.0)
            body = data.get("data") or {}
            if isinstance(body, dict):
                return [str(k) for k in body.keys() if k]
            return []
        except BrowserAdapterError:
            return []
