"""api.tasks — REST + SSE control plane for the autonomous agent tasks.

Routes (all behind require_auth, matching the rest of the app):
  POST /api/tasks                      enqueue a goal -> 202 {task_id}
  GET  /api/tasks/{task_id}            status + plan + result
  GET  /api/tasks/{task_id}/stream    SSE live progress (queued -> completed)
  POST /api/tasks/{task_id}/pause     pause at the next step boundary
  POST /api/tasks/{task_id}/resume    resume a paused task
  POST /api/tasks/{task_id}/cancel    abort now
  POST /api/tasks/{task_id}/approve   resolve a pending HITL approval

The SSE stream replays the last events for late joiners (the in-memory event
log on the task) then follows the live bus, so opening the stream mid-task
never loses context.
"""

from __future__ import annotations

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.core.application import limiter
from app.core.security import require_auth
from app.services.files import app
from app.services.task_runner.runner import runner as _runner, shutdown, startup
from app.services.task_runner.task import make_task

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


class TaskIn(BaseModel):
    goal: str = Field(min_length=3, max_length=4000)
    context: Optional[str] = Field(default="", max_length=6000)
    max_steps: Optional[int] = Field(default=25, ge=3, le=50)


class ApprovalIn(BaseModel):
    approval_id: str
    approve: bool = True


# ── enqueue ──────────────────────────────────────────────────────────────────
@router.post("", status_code=202)
@limiter.limit("5/minute")
async def create_task(
    request: Request,
    payload: TaskIn,
    auth: dict = Depends(require_auth),
):
    task = make_task(
        user_id=auth["user_id"],
        goal=payload.goal,
        context=payload.context or "",
        max_steps=payload.max_steps or 25,
    )
    await _runner.enqueue(task)
    return {"task_id": task.id, "status": "pending"}


# ── list my tasks (most recent first) ───────────────────────────────────────
@router.get("")
async def list_tasks(auth: dict = Depends(require_auth)):
    tasks = await _runner.list_for_user(auth["user_id"])
    return {
        "ok": True,
        "tasks": [
            {
                "task_id": t.id,
                "goal": t.goal,
                "status": t.status,
                "created_at": t.created_at,
            }
            for t in tasks
        ],
    }


# ── status ───────────────────────────────────────────────────────────────────
@router.get("/{task_id}")
async def get_task(task_id: str, auth: dict = Depends(require_auth)):
    task = await _runner.get(task_id)
    if not task or task.user_id != auth["user_id"]:
        raise HTTPException(status_code=404, detail="task not found")
    snap = task.snapshot()
    if task.status == "waiting_approval":
        pending = [
            e
            for e in task.checkpoint.get("event_log", [])
            if e.get("event") == "needs_approval"
        ]
        snap["pending_approval"] = pending[-1] if pending else None
    return snap


# ── SSE progress stream ──────────────────────────────────────────────────────
_SSE_TERMINAL = {"completed", "failed", "cancelled"}


@router.get("/{task_id}/stream")
async def stream_task(task_id: str, auth: dict = Depends(require_auth)):
    task = await _runner.get(task_id)
    if not task or task.user_id != auth["user_id"]:
        raise HTTPException(status_code=404, detail="task not found")

    def _sse(record: dict) -> str:
        return f"data: {json.dumps(record, default=str)}\n\n"

    async def _gen():
        # Replay the in-memory event log so a late joiner sees the history.
        for past in task.checkpoint.get("event_log", []):
            yield _sse(past)
        # Then follow the live bus until a terminal event.
        while True:
            try:
                record = await asyncio.wait_for(task.event_q.get(), timeout=15)
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
                continue
            yield _sse(record)
            if record.get("event") in _SSE_TERMINAL:
                break

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# ── pause / resume / cancel ─────────────────────────────────────────────────
@router.post("/{task_id}/pause")
async def pause_task(task_id: str, auth: dict = Depends(require_auth)):
    task = await _runner.get(task_id)
    if not task or task.user_id != auth["user_id"]:
        raise HTTPException(status_code=404, detail="task not found")
    if not _runner.pause(task):
        raise HTTPException(
            status_code=409, detail=f"cannot pause task in status '{task.status}'"
        )
    return {"task_id": task_id, "status": "paused"}


@router.post("/{task_id}/resume")
async def resume_task(task_id: str, auth: dict = Depends(require_auth)):
    task = await _runner.get(task_id)
    if not task or task.user_id != auth["user_id"]:
        raise HTTPException(status_code=404, detail="task not found")
    if not _runner.resume(task):
        raise HTTPException(
            status_code=409, detail=f"cannot resume task in status '{task.status}'"
        )
    return {"task_id": task_id, "status": "running"}


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, auth: dict = Depends(require_auth)):
    task = await _runner.get(task_id)
    if not task or task.user_id != auth["user_id"]:
        raise HTTPException(status_code=404, detail="task not found")
    if task.status not in _SSE_TERMINAL:
        _runner.cancel(task)
    return {"task_id": task_id, "status": task.status}


# ── HITL approval ────────────────────────────────────────────────────────────
@router.post("/{task_id}/approve")
async def approve_task(
    task_id: str, payload: ApprovalIn, auth: dict = Depends(require_auth)
):
    task = await _runner.get(task_id)
    if not task or task.user_id != auth["user_id"]:
        raise HTTPException(status_code=404, detail="task not found")
    if task.status != "waiting_approval":
        raise HTTPException(status_code=409, detail="task is not waiting for approval")
    ok = _runner.approve(task, payload.approval_id, payload.approve)
    if not ok:
        raise HTTPException(status_code=409, detail="approval could not be resolved")
    return {
        "task_id": task_id,
        "approved": payload.approve,
        "status": task.status,
    }


# ── FastAPI lifecycle: start / stop the worker pool exactly once ────────────
# These are fault-tolerant on purpose: the agentic runner is an *addition* to
# the app, so if anything fails to spin up it must never block the existing
# chat / MCP / search routes from serving. Startup failures are logged, not
# raised.
@app.on_event("startup")
async def _task_runner_startup():
    try:
        await startup()
    except Exception as e:  # nosec — log and keep the core app alive
        from app.core.config import logger as _l

        _l.warning(f"⚠️ [TaskRunner] failed to start (non-fatal): {e}")


@app.on_event("shutdown")
async def _task_runner_shutdown():
    try:
        await shutdown()
    except Exception as e:  # nosec — non-fatal on the way out
        from app.core.config import logger as _l

        _l.warning(f"⚠️ [TaskRunner] failed to stop cleanly: {e}")


app.include_router(router)
__all__ = ["router"]
