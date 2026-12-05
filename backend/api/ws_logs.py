"""WebSocket endpoint for real-time color-coded logs, task progress, and dashboard updates."""

from __future__ import annotations

import asyncio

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

        reader_task = asyncio.create_task(_reader())
        try:
            while True:
                event = await queue.get()
                await websocket.send_json(event)
        finally:
            reader_task.cancel()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        ctx.log_bus.unsubscribe(loop, queue)
