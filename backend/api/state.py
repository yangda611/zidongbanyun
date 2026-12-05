"""Application runtime state holder (DB, LogBus, Scheduler, Directories)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Request

from backend.adapters.browser_base import BrowserAdapter
from backend.db.database import Database
from backend.services.log_bus import LogBus
from backend.services.scheduler import AutomationScheduler


@dataclass
class AppContext:
    db: Database
    log_bus: LogBus
    data_dirs: dict[str, Path]
    scheduler: AutomationScheduler

    def get_browser_adapter(self) -> BrowserAdapter:
        return self.scheduler.get_browser_adapter()


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx
