"""WebSocket endpoint for real-time color-coded logs, task progress, and dashboard updates."""

from __future__ import annotations

import asyncio

from anyio import CancelScope
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    await websocket.accept()
    ctx = websocket.app.state.ctx
    loop = asyncio.get_running_loop()
    queue = ctx.log_bus.subscribe(loop)

    try:
        # Send initial snapshot so UI hydrates immediately
        await websocket.send_json(
            {
                "type": "init",
                "data": {
                    "logs": ctx.log_bus.list_logs(limit=200),
                    "stats": ctx.db.get_dashboard_stats(),
                    "scheduler": ctx.scheduler.status_dict(),
                },
            }
        )

        async def _reader() -> None:
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_json({"type": "pong"})

        async def _writer() -> None:
            while True:
                event = await queue.get()
                await websocket.send_json(event)

        tasks = {asyncio.create_task(_reader()), asyncio.create_task(_writer())}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            # Finish stopping both tasks if an ASGI cancel scope is also closing the connection.
            with CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        ctx.log_bus.unsubscribe(loop, queue)
