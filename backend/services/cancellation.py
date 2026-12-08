"""Wait for cooperative cleanup when crossing between async and blocking code."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


async def _wait_for_cleanup(task: asyncio.Future) -> None:
    cleanup = asyncio.gather(task, return_exceptions=True)
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            continue


async def run_cancellable_thread(event: threading.Event, work: Callable[..., T], /, *args, **kwargs) -> T:
    task = asyncio.create_task(asyncio.to_thread(work, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        event.set()
        # Keep the callers' media and browser leases until the thread is done.
        await _wait_for_cleanup(task)
        raise


async def wait_with_cancel_event(
    work: Awaitable[T], event: threading.Event | None, check_cancelled: Callable[[], None],
) -> T:
    if event is None:
        return await work
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            check_cancelled()
            await asyncio.wait({task}, timeout=0.1)
        check_cancelled()
        return task.result()
    finally:
        if task.done():
            if not task.cancelled():
                task.exception()
        else:
            task.cancel()
            await _wait_for_cleanup(task)
