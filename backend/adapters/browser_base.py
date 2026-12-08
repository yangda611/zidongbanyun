"""Abstract fingerprint browser adapter interface (extensible to BitBrowser / AdsPower / Hubstudio)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class BrowserAdapterError(Exception):
    """Raised when communicating with or launching a fingerprint browser fails."""


class BrowserProfileBusyError(BrowserAdapterError):
    """An automated operation is using this browser profile."""


@dataclass
class BrowserProfileInfo:
    browser_id: str
    name: str
    group_name: str = ""
    remark: str = ""
    proxy_info: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "browser_id": self.browser_id,
            "name": self.name,
            "group_name": self.group_name,
            "remark": self.remark,
            "proxy_info": self.proxy_info,
        }


@dataclass
class BrowserSessionInfo:
    browser_id: str
    ws_endpoint: str
    http_endpoint: str = ""
    pid: int | None = None
    driver: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class BrowserAdapter(ABC):
    """Unified fingerprint browser control interface."""

    @abstractmethod
    async def test_connection(self) -> dict[str, Any]:
        """Test connectivity to the local fingerprint browser API."""

    @abstractmethod
    async def list_profiles(self, page: int = 0, page_size: int = 100) -> list[BrowserProfileInfo]:
        """Fetch all browser profiles from the fingerprint browser."""

    @abstractmethod
    async def open_profile(
        self,
        browser_id: str,
        args: list[str] | None = None,
        *,
        headless: bool | None = None,
    ) -> BrowserSessionInfo:
        """Start a browser profile and return its CDP WebSocket endpoint."""

    @abstractmethod
    async def close_profile(self, browser_id: str) -> bool:
        """Close a running browser profile."""

    async def list_alive_profile_ids(self) -> list[str]:
        """Return currently running/open browser profile IDs (optional capability)."""
        return []
