"""Real-time structured log bus with file persistence and WebSocket broadcast."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any


class LogBus:
    """Thread-safe structured log collector and live event broadcaster."""

    def __init__(self, logs_dir: Path, max_memory: int = 2000):
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._entries: deque[dict[str, Any]] = deque(maxlen=max_memory)
        self._lock = threading.RLock()
        self._seq = 0
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def emit(
        self,
        level: str,
        message: str,
        *,
        browser_id: str = "",
        profile_name: str = "",
        task_id: int | None = None,
        module: str = "system",
    ) -> dict[str, Any]:
        lvl = level.upper()
        if lvl not in ("INFO", "SUCCESS", "WARN", "ERROR"):
            lvl = "INFO"
        now = datetime.now()
        with self._lock:
            entry = {
                "id": self._next_id(),
                "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
                "level": lvl,
                "module": module,
                "browser_id": browser_id,
                "profile_name": profile_name,
                "task_id": task_id,
                "message": message,
            }
            self._entries.append(entry)
            self._append_to_file(now, entry)
            subscribers = list(self._subscribers)

        self._broadcast({"type": "log", "data": entry}, subscribers)
        return entry

    def info(self, message: str, **kwargs: Any) -> dict[str, Any]:
        return self.emit("INFO", message, **kwargs)

    def success(self, message: str, **kwargs: Any) -> dict[str, Any]:
        return self.emit("SUCCESS", message, **kwargs)

    def warn(self, message: str, **kwargs: Any) -> dict[str, Any]:
        return self.emit("WARN", message, **kwargs)

    def error(self, message: str, **kwargs: Any) -> dict[str, Any]:
        return self.emit("ERROR", message, **kwargs)

    def broadcast_event(self, event_type: str, data: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        self._broadcast({"type": event_type, "data": data}, subscribers)

    @staticmethod
    def _broadcast(
        payload: dict[str, Any],
        subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]],
    ) -> None:
        for loop, queue in subscribers:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(_put_nowait_drop_oldest, queue, payload)
            except RuntimeError:
                pass

    def _append_to_file(self, now: datetime, entry: dict[str, Any]) -> None:
        log_file = self.logs_dir / f"zidongbanyun_{now.strftime('%Y-%m-%d')}.log"
        prefix = f"[{entry['timestamp']}] [{entry['level']}]"
        if entry["profile_name"]:
            prefix += f" [{entry['profile_name']}]"
        elif entry["browser_id"]:
            prefix += f" [{entry['browser_id']}]"
        line = f"{prefix} {entry['message']}\n"
        try:
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add((loop, queue))
        return queue

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard((loop, queue))

    def list_logs(
        self,
        *,
        level: str | None = None,
        browser_id: str | None = None,
        keyword: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._entries)
        if level and level.upper() != "ALL":
            lvl = level.upper()
            items = [e for e in items if e["level"] == lvl]
        if browser_id:
            items = [e for e in items if e["browser_id"] == browser_id]
        if keyword:
            kw = keyword.lower()
            items = [
                e
                for e in items
                if kw in e["message"].lower()
                or kw in e["profile_name"].lower()
                or kw in e["browser_id"].lower()
            ]
        return items[-limit:]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def export_text(self) -> str:
        with self._lock:
            lines = []
            for e in self._entries:
                tag = e["profile_name"] or e["browser_id"] or e["module"]
                lines.append(f"[{e['timestamp']}] [{e['level']}] [{tag}] {e['message']}")
            return "\n".join(lines) + ("\n" if lines else "")


def _put_nowait_drop_oldest(queue: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass
