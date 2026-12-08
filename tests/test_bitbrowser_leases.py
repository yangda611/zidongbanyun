from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from backend.adapters.bitbrowser import BitBrowserAdapter
from backend.adapters.browser_base import BrowserAdapterError
from backend.api.routes_profiles import router
from backend.api.state import get_ctx


class BitBrowserAPI:
    def __init__(self):
        self.started = asyncio.Event()
        self.continue_open = asyncio.Event()
        self.pids: dict[str, int] = {}
        self.open_calls = []
        self.close_calls = []
        self.missing_debug_endpoint = False
        self.pids_available = True

    async def post(self, path, payload):
        if path == "/browser/pids/all":
            if not self.pids_available:
                raise BrowserAdapterError("pids API unavailable")
            return {"data": self.pids.copy()}
        browser_id = payload["id"]
        if path == "/browser/open":
            self.open_calls.append(payload)
            self.started.set()
            await self.continue_open.wait()
            pid = self.pids.setdefault(browser_id, 100 + len(self.open_calls))
            if self.missing_debug_endpoint:
                return {"data": {"pid": pid}}
            return {"data": {"ws": f"ws://localhost/devtools/browser/{pid}", "pid": pid}}
        assert path == "/browser/close"
        self.close_calls.append(browser_id)
        self.pids.pop(browser_id, None)
        return {"data": {}}


@pytest.fixture
def service(monkeypatch):
    api = BitBrowserAPI()

    async def post(self, path, payload, **_):
        return await api.post(path, payload)

    monkeypatch.setattr(BitBrowserAdapter, "_post", post)
    return api


def test_upload_and_collection_share_leases_and_block_manual_profile_open(service):
    async def exercise():
        upload = BitBrowserAdapter(default_headless=True)
        collection = BitBrowserAdapter(default_headless=True)
        manual = BitBrowserAdapter()
        ctx = SimpleNamespace(
            db=SimpleNamespace(get_profile=lambda profile_id: {"browser_id": "shared", "name": "Shared"}),
            get_browser_adapter=lambda: manual,
            log_bus=Mock(),
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_ctx] = lambda: ctx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = asyncio.create_task(upload.acquire_profile("shared"))
            await service.started.wait()
            second = asyncio.create_task(collection.acquire_profile("shared"))
            while_starting = await client.post("/api/profiles/42/open")
            assert while_starting.status_code == 409
            assert "任务结束后可手动打开" in while_starting.json()["detail"]
            assert service.close_calls == []
            service.continue_open.set()
            upload_session, collection_session = await asyncio.gather(first, second)
            assert upload_session is collection_session
            assert len(service.open_calls) == 1
            await upload.release_profile("shared")
            while_collecting = await client.post("/api/profiles/42/open")
            assert while_collecting.status_code == 409
            assert service.close_calls == []
            await collection.release_profile("shared")
            assert service.close_calls == ["shared"]

            idle = await client.post("/api/profiles/42/open")
            assert idle.status_code == 200
            assert idle.json()["ok"] is True
            assert "args" not in service.open_calls[-1]
            await upload.acquire_profile("shared")
            await upload.release_profile("shared")
            assert service.close_calls == ["shared"]

    asyncio.run(exercise())


@pytest.mark.parametrize("known_pid", [True, False])
def test_release_preserves_preexisting_or_ownership_unknown_profile(service, known_pid):
    async def exercise():
        service.pids["external"] = 456
        service.pids_available = known_pid
        service.continue_open.set()
        adapter = BitBrowserAdapter(default_headless=True)
        session = await adapter.acquire_profile("external")
        await adapter.release_profile("external")
        await BitBrowserAdapter.close_all_managed_headless_sessions()
        assert session.pid == 456
        assert service.pids["external"] == 456
        assert service.close_calls == []

    asyncio.run(exercise())


def test_owned_lease_never_closes_a_replaced_pid(service):
    async def exercise():
        service.continue_open.set()
        adapter = BitBrowserAdapter(default_headless=True)
        first = await adapter.acquire_profile("shared")
        service.pids["shared"] = first.pid + 1
        await adapter.release_profile("shared")
        assert service.close_calls == []
        assert service.pids["shared"] != first.pid

    asyncio.run(exercise())


def test_failed_cdp_start_closes_newly_opened_profile(service):
    async def exercise():
        service.continue_open.set()
        service.missing_debug_endpoint = True
        adapter = BitBrowserAdapter(default_headless=True)
        with pytest.raises(BrowserAdapterError, match="CDP"):
            await adapter.acquire_profile("failed")
        assert service.close_calls == ["failed"]
        assert service.pids == {}

    asyncio.run(exercise())


def test_cancelled_acquisition_cleans_up_late_start_without_blocking_caller(service):
    async def exercise():
        adapter = BitBrowserAdapter(default_headless=True)
        acquiring = asyncio.create_task(adapter.acquire_profile("cancelled"))
        await service.started.wait()
        acquiring.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(acquiring, timeout=0.25)
        assert service.close_calls == []
        service.continue_open.set()
        await BitBrowserAdapter.close_all_managed_headless_sessions()
        assert service.close_calls == ["cancelled"]
        assert service.pids == {}

    asyncio.run(exercise())


def test_cancelled_first_borrower_passes_starting_session_to_waiting_borrower(service):
    async def exercise():
        upload = BitBrowserAdapter(default_headless=True)
        collection = BitBrowserAdapter(default_headless=True)
        first = asyncio.create_task(upload.acquire_profile("shared"))
        await service.started.wait()
        second = asyncio.create_task(collection.acquire_profile("shared"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        service.continue_open.set()

        session = await second
        assert session.pid == 101
        assert len(service.open_calls) == 1
        assert service.close_calls == []

        await collection.release_profile("shared")
        assert service.close_calls == ["shared"]

    asyncio.run(exercise())
