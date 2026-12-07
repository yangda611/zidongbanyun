"""Real-time structured log bus with file persistence and WebSocket broadcast."""

from __future__ import annotations

import asyncio
import os
import re
import threading
from collections import deque
from datetime import date, datetime
from pathlib import Path
from typing import Any

DEFAULT_LOG_RETENTION_DAYS = 7
DEFAULT_MAX_LOG_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MB total across data/logs/*.log
DEFAULT_MAX_ACTIVE_LOG_BYTES = 20 * 1024 * 1024  # 20 MB cap for today's active log file
_DAILY_LOG_RE = re.compile(r"^zidongbanyun_(\d{4}-\d{2}-\d{2})\.log$")
_SIZE_CHECK_EVERY_WRITES = 200


class LogBus:
    """Thread-safe structured log collector and live event broadcaster."""

    def __init__(
        self,
        logs_dir: Path,
        max_memory: int = 2000,
        *,
        retention_days: int = DEFAULT_LOG_RETENTION_DAYS,
        max_total_bytes: int = DEFAULT_MAX_LOG_TOTAL_BYTES,
        max_active_file_bytes: int = DEFAULT_MAX_ACTIVE_LOG_BYTES,
    ):
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._entries: deque[dict[str, Any]] = deque(maxlen=max_memory)
        self._lock = threading.RLock()
        self._seq = 0
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()
        self._retention_days = max(0, min(365, int(retention_days)))
        self._max_total_bytes = max(0, int(max_total_bytes))
        self._max_active_file_bytes = max(0, int(max_active_file_bytes))
        self._last_auto_prune_day = ""
        self._writes_since_size_check = 0

    def configure_retention(
        self,
        *,
        retention_days: int | None = None,
        max_total_bytes: int | None = None,
        max_active_file_bytes: int | None = None,
    ) -> None:
        with self._lock:
            if retention_days is not None:
                self._retention_days = max(0, min(365, int(retention_days)))
            if max_total_bytes is not None:
                self._max_total_bytes = max(0, int(max_total_bytes))
            if max_active_file_bytes is not None:
                self._max_active_file_bytes = max(0, int(max_active_file_bytes))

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
        today_str = now.strftime("%Y-%m-%d")
        if self._last_auto_prune_day and self._last_auto_prune_day != today_str:
            self.prune_old_logs(now=now)
        log_file = self.logs_dir / f"zidongbanyun_{today_str}.log"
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
            return
        self._writes_since_size_check += 1
        if self._max_active_file_bytes > 0 and self._writes_since_size_check >= _SIZE_CHECK_EVERY_WRITES:
            self._writes_since_size_check = 0
            try:
                if log_file.stat().st_size > self._max_active_file_bytes:
                    self.prune_old_logs(now=now)
            except OSError:
                pass

    def prune_old_logs(
        self,
        *,
        retention_days: int | None = None,
        max_total_bytes: int | None = None,
        max_active_file_bytes: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Remove expired log files, trim an oversized active log, and enforce total directory size cap."""
        ref_now = now or datetime.now()
        today_str = ref_now.strftime("%Y-%m-%d")
        active_name = f"zidongbanyun_{today_str}.log"
        removed_files = 0
        freed_bytes = 0
        truncated_active = False

        with self._lock:
            days = self._retention_days if retention_days is None else max(0, min(365, int(retention_days)))
            total_cap = self._max_total_bytes if max_total_bytes is None else max(0, int(max_total_bytes))
            active_cap = (
                self._max_active_file_bytes
                if max_active_file_bytes is None
                else max(0, int(max_active_file_bytes))
            )
            self._last_auto_prune_day = today_str
            if not self.logs_dir.is_dir():
                return {
                    "removed_files": 0,
                    "freed_bytes": 0,
                    "freed_mb": 0.0,
                    "truncated_active": False,
                }

            cutoff_ts = ref_now.timestamp() - days * 86400
            remaining_non_active: list[tuple[float, str, Path, int]] = []
            active_path = self.logs_dir / active_name
            active_size = 0

            try:
                candidates = list(self.logs_dir.iterdir())
            except OSError:
                candidates = []

            for p in candidates:
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    if p.suffix.lower() != ".log":
                        continue
                    st = p.stat()
                except OSError:
                    continue

                if p.name == active_name:
                    active_size = st.st_size
                    continue

                expired = False
                if days == 0:
                    expired = True
                else:
                    match = _DAILY_LOG_RE.match(p.name)
                    if match:
                        try:
                            file_day = date.fromisoformat(match.group(1))
                            if (ref_now.date() - file_day).days >= days:
                                expired = True
                        except ValueError:
                            pass
                    if not expired and st.st_mtime < cutoff_ts:
                        expired = True

                if expired:
                    try:
                        p.unlink()
                        removed_files += 1
                        freed_bytes += st.st_size
                    except OSError:
                        remaining_non_active.append((st.st_mtime, p.name, p, st.st_size))
                else:
                    remaining_non_active.append((st.st_mtime, p.name, p, st.st_size))

            # Trim today's active log file if it exceeds single-file cap (keep newest half at line boundary)
            if active_cap > 0 and active_size > active_cap and active_path.is_file() and not active_path.is_symlink():
                keep_bytes = max(1024, active_cap // 2)
                tmp_path = active_path.with_suffix(".log.trim_tmp")
                try:
                    with active_path.open("rb") as fh:
                        fh.seek(max(0, active_size - keep_bytes))
                        tail = fh.read()
                    nl_idx = tail.find(b"\n")
                    if nl_idx != -1:
                        tail = tail[nl_idx + 1 :]
                    else:
                        tail = tail.decode("utf-8", errors="ignore").encode("utf-8")
                    marker = (
                        f"[{ref_now.strftime('%Y-%m-%d %H:%M:%S')}] [INFO] "
                        f"单日日志文件超过上限，已自动裁剪早期记录\n"
                    ).encode("utf-8")
                    new_content = marker + tail
                    tmp_path.write_bytes(new_content)
                    os.replace(tmp_path, active_path)
                    new_size = len(new_content)
                    freed_bytes += max(0, active_size - new_size)
                    active_size = new_size
                    truncated_active = True
                except OSError:
                    pass
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass

            # Enforce total size cap across all .log files by removing oldest non-active files first
            if total_cap > 0 and remaining_non_active:
                total_size = active_size + sum(item[3] for item in remaining_non_active)
                if total_size > total_cap:
                    remaining_non_active.sort(key=lambda item: (item[0], item[1]))
                    for _mtime, _name, p, sz in remaining_non_active:
                        if total_size <= total_cap:
                            break
                        try:
                            p.unlink()
                            removed_files += 1
                            freed_bytes += sz
                            total_size -= sz
                        except OSError:
                            continue

        return {
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
            "truncated_active": truncated_active,
        }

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
