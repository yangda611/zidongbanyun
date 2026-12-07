"""Scheduler control, live queue, publish history, error screenshots, and logs API routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from backend.api.state import AppContext, get_ctx
from backend.db.database import TaskRetryConflict

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


class RetryTaskRequest(BaseModel):
    confirm_uncertain: bool = False


@router.get("/dashboard")
def get_dashboard(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    return {
        "stats": ctx.db.get_dashboard_stats(),
        "scheduler": ctx.scheduler.status_dict(),
    }


@router.post("/scheduler/start")
async def start_scheduler(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    await ctx.scheduler.start()
    return {"scheduler": ctx.scheduler.status_dict()}


@router.post("/scheduler/stop")
async def stop_scheduler(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    await ctx.scheduler.stop()
    return {"scheduler": ctx.scheduler.status_dict()}


@router.post("/scheduler/poll-now")
async def poll_now(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    ctx.log_bus.info("手动触发立即检测博主新作品...", module="monitor")
    res = await ctx.scheduler.poll_all_creators_once()
    return {"result": res}


@router.post("/scheduler/dispatch-backlog")
def dispatch_backlog_now(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    ctx.log_bus.info("手动触发存量配额调度检查...", module="backlog")
    tasks = ctx.scheduler.dispatch_backlog_once()
    if tasks:
        ctx.log_bus.success(f"存量配额调度完成：本次入队 {len(tasks)} 条视频", module="backlog")
    else:
        ctx.log_bus.info("存量配额调度完成：当前无满足时间窗、间隔或配额条件的待发视频", module="backlog")
    return {"dispatched": len(tasks), "tasks": tasks}


@router.get("/queue")
def get_live_queue(
    target_browser_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=500),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    return ctx.db.list_tasks(
        statuses=["pending", "downloading", "deduping", "uploading", "failed"],
        target_browser_id=target_browser_id,
        limit=limit,
    )


@router.get("/history")
def get_publish_history(
    target_browser_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    return ctx.db.list_tasks(
        statuses=["published", "failed", "cancelled"],
        target_browser_id=target_browser_id,
        limit=limit,
        offset=offset,
    )


@router.post("/{task_id}/retry")
def retry_task(
    task_id: int,
    ctx: AppContext = Depends(get_ctx),
    payload: RetryTaskRequest | None = Body(default=None),
    confirm_uncertain: bool = Query(default=False),
) -> dict[str, Any]:
    task = ctx.db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] == "published":
        raise HTTPException(status_code=400, detail="已发布成功的任务无需重试")
    confirmed = (confirm_uncertain is True) or (
        isinstance(payload, RetryTaskRequest) and bool(payload.confirm_uncertain)
    )
    try:
        updated = ctx.scheduler.retry_task_execution(task_id, confirm_uncertain=confirmed)
    except TaskRetryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=409, detail="任务正在等待 YouTube 发布确认或已发布，请刷新后查看状态")
    ctx.log_bus.info(
        f"任务 #{task_id} 已重新加入队列等待执行",
        browser_id=task["target_browser_id"],
        task_id=task_id,
        module="queue",
    )
    return {"task": updated}


@router.post("/{task_id}/cancel")
def cancel_task(task_id: int, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    task = ctx.db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    updated = ctx.scheduler.cancel_task_execution(task_id)
    if not updated:
        raise HTTPException(status_code=409, detail="任务已提交至 YouTube 或已发布，无法取消，请刷新后查看状态")
    ctx.log_bus.warn(
        f"任务 #{task_id} 已手动取消",
        browser_id=task["target_browser_id"],
        task_id=task_id,
        module="queue",
    )
    return {"task": updated}


@router.post("/{task_id}/prioritize")
def prioritize_task(task_id: int, ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    task = ctx.db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    updated = ctx.db.update_task(
        task_id, expected_statuses=("pending",), priority=200, stage_message="已插队优先执行"
    )
    if not updated:
        raise HTTPException(status_code=409, detail="仅排队中的任务支持插队")
    ctx.log_bus.broadcast_event("task_progress", updated)
    ctx.log_bus.info(
        f"任务 #{task_id} 已设为最高优先级插队",
        browser_id=task["target_browser_id"],
        task_id=task_id,
        module="queue",
    )
    return {"task": updated}


@router.get("/screenshots/{filename}")
def get_error_screenshot(filename: str, ctx: AppContext = Depends(get_ctx)) -> FileResponse:
    screenshot_dir = ctx.data_dirs["error_screenshots"].resolve()
    target = (screenshot_dir / Path(filename).name).resolve()
    if not target.is_relative_to(screenshot_dir) or not target.is_file():
        raise HTTPException(status_code=404, detail="错误截图不存在")
    return FileResponse(str(target), media_type="image/png")


@router.get("/logs")
def get_logs(
    level: str | None = None,
    browser_id: str | None = None,
    keyword: str = "",
    limit: int = Query(default=500, ge=1, le=2000),
    ctx: AppContext = Depends(get_ctx),
) -> dict[str, Any]:
    return {"items": ctx.log_bus.list_logs(level=level, browser_id=browser_id, keyword=keyword, limit=limit)}


@router.post("/logs/clear")
def clear_logs(ctx: AppContext = Depends(get_ctx)) -> dict[str, Any]:
    ctx.log_bus.clear()
    return {"cleared": True}


@router.get("/logs/export")
def export_logs(ctx: AppContext = Depends(get_ctx)) -> PlainTextResponse:
    text = ctx.log_bus.export_text()
    line_count = len(text.splitlines())
    ctx.log_bus.info(f"已导出当前实时运行日志（共 {line_count} 行）", module="system")
    return PlainTextResponse(
        content=text,
        headers={"Content-Disposition": "attachment; filename=zidongbanyun_logs.txt"},
    )
