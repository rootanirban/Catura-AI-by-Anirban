"""services.task_runner.task — data model + state machine for the autonomous agent.

An "AgentTask" is a high-level goal the user wants Catura to complete
*autonomously* (multi-step, no human in the loop until it needs approval).
The TaskRunner (runner.py) pops tasks off a process-local asyncio queue and
drives each one through a Plan -> Act -> Reflect -> Replan loop (react.py).

Design notes (kept safe on purpose):
  * Task *durable* state lives in-process only (a bounded dict). The production
    deployment is a single uvicorn host, so this survives a single task's life
    but intentionally does NOT add a hard dependency on Supabase tables that
    may not exist yet. A persistence layer can be slotted in behind TaskStore
    without touching the runner.
  * A CancellationToken carries pause/cancel signals. Pause is always honoured
    at a step boundary (atomic), never mid-tool-call. Cancel aborts an in-flight
    HTTP call after a short grace period.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from app.core.config import logger

# ── Task lifecycle statuses ──────────────────────────────────────────────
# pending -> running -> (paused <-> running) -> completed | failed | cancelled
#                                  \-> interrupted (process died; resume later)
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

TERMINAL_STATUSES = {STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED}


class TaskCancelled(Exception):
    """Raised inside the agent loop when the user cancels the task."""


class TaskPaused(Exception):
    """Transient control-flow marker (caught by the runner, not a real error)."""


# ── CancellationToken ─────────────────────────────────────────────────────
@dataclass
class CancellationToken:
    """Cooperative pause/cancel signal, checked at every loop boundary.

    pause : an asyncio.Event that is CLEARED while paused. The runner awaits it
            before each step; /resume sets it again.
    cancel: a one-way flag. Once set, the loop raises TaskCancelled at the next
            boundary and any in-flight HTTP tool call is abandoned after ~3s.
    approval_event : a threading.Event for the HITL gate — cleared while the
            task waits for user approval of a risky tool call, set again by
            POST /api/tasks/{id}/approve (or on timeout the wait simply ends).
    approved : {approval_id: bool} — which pending approvals the user took.
    """

    _paused: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    cancel_requested: bool = field(default=False, init=False)
    approval_event: "object" = field(default=None, init=False, repr=False)
    approved: dict = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        # Start in the "not paused" state.
        self._paused.set()
        import threading

        if self.approval_event is None:
            self.approval_event = threading.Event()

    # -- pause / resume -----------------------------------------------------
    def request_pause(self) -> None:
        self._paused.clear()

    def request_resume(self) -> None:
        self._paused.set()

    @property
    def is_paused(self) -> bool:
        return (not self._paused.is_set()) and not self.cancel_requested

    async def wait_while_paused(self) -> None:
        """Block (between steps) until resume or cancel. Raises TaskCancelled."""
        while not self._paused.is_set():
            if self.cancel_requested:
                raise TaskCancelled("task cancelled while paused")
            try:
                await asyncio.wait_for(self._paused.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                continue  # re-check cancel each second so cancellation is prompt

    # -- cancel -------------------------------------------------------------
    def request_cancel(self) -> None:
        self.cancel_requested = True
        self._paused.set()  # unblock any wait_while_paused so it sees the cancel

    def check(self) -> None:
        """Call at every loop boundary; raises TaskCancelled if cancelled."""
        if self.cancel_requested:
            raise TaskCancelled("task cancelled by user")


# ── A single step in the plan ─────────────────────────────────────────────
@dataclass
class TaskStep:
    step_no: int
    title: str
    tool: str
    args: dict = field(default_factory=dict)
    # "acceptance": a short description of what 'done' means for this step.
    acceptance: str = ""
    # step status: planned | in_progress | done | failed | skipped
    status: str = "planned"
    attempts: int = 0
    output_summary: Optional[dict] = None
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "step_no": self.step_no,
            "title": self.title,
            "tool": self.tool,
            "args": self.args,
            "acceptance": self.acceptance,
            "status": self.status,
            "attempts": self.attempts,
            "output_summary": self.output_summary,
            "error": self.error,
        }


# ── The full task + its live state ────────────────────────────────────────
@dataclass
class AgentTask:
    id: str
    user_id: str
    goal: str
    status: str = STATUS_PENDING
    plan: list = field(default_factory=list)  # list[TaskStep]
    checkpoint: dict = field(
        default_factory=dict
    )  # {current_step, step_outputs_digest, ...}
    token: CancellationToken = field(default_factory=CancellationToken, repr=False)
    # SSE event bus (asyncio.Queue) consumed by GET /api/tasks/{id}/stream.
    event_q: "asyncio.Queue" = field(
        default_factory=lambda: asyncio.Queue(), repr=False
    )
    # Final answer / result payload.
    result: Optional[str] = None
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    # Soft caps (also mirrored on the durable row when persistence lands).
    max_steps: int = 25
    token_budget: int = 0
    # Free-form context the user attached (repo notes, constraints, etc.)
    context: str = ""

    # -- helpers -----------------------------------------------------------
    def touch(self) -> None:
        self.updated_at = time.time()

    def current_step(self) -> Optional[TaskStep]:
        k = int(self.checkpoint.get("current_step", -1))
        if 0 <= k < len(self.plan):
            return self.plan[k]
        return None

    def emit(self, event: str, **payload: Any) -> None:
        """Push an SSE event onto this task's stream bus (non-blocking)."""
        record = {"event": event, "ts": time.time(), **payload}
        try:
            self.event_q.put_nowait(record)
        except Exception:  # bus full / closed — drop, never crash the loop
            pass
        # Keep a bounded in-memory log so a late GET /status still has a trace.
        log = self.checkpoint.setdefault("event_log", [])
        log.append(
            {"event": event, **{k: v for k, v in payload.items() if k != "payload"}}
        )
        if len(log) > 200:
            del log[: len(log) - 200]

    def snapshot(self) -> dict:
        """JSON-safe view for GET /api/tasks/{id}."""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "goal": self.goal,
            "status": self.status,
            "plan": [s.to_dict() for s in self.plan],
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "max_steps": self.max_steps,
        }


# ── In-process task store (bounded; swappable for Supabase later) ─────────
class TaskStore:
    """Holds live AgentTasks in a dict. Bounded so a long-running host never
    grows without limit (mirrors the LRUDict pattern used in core.security)."""

    def __init__(self, max_tasks: int = 1000) -> None:
        self._tasks: dict = {}
        self._max = max_tasks
        self._lock = asyncio.Lock()

    async def add(self, task: AgentTask) -> None:
        async with self._lock:
            self._tasks[task.id] = task
            self._evict_terminal_locked()

    async def get(self, task_id: str) -> Optional[AgentTask]:
        async with self._lock:
            return self._tasks.get(task_id)

    async def all(self) -> list:
        """Snapshot list of every live task (bounded store -> bounded scan)."""
        async with self._lock:
            return list(self._tasks.values())

    def _evict_terminal_locked(self) -> None:
        """Drop terminal tasks beyond the cap (oldest first). Call with lock held."""
        if len(self._tasks) <= self._max:
            return
        terminal = [
            (t.updated_at, tid)
            for tid, t in self._tasks.items()
            if t.status in TERMINAL_STATUSES
        ]
        terminal.sort()  # oldest first
        overflow = len(self._tasks) - self._max
        for _, tid in terminal[:overflow]:
            self._tasks.pop(tid, None)


def new_task_id() -> str:
    return uuid.uuid4().hex


def make_task(
    user_id: str,
    goal: str,
    context: str = "",
    max_steps: int = 25,
    store: Optional[TaskStore] = None,
) -> AgentTask:
    task = AgentTask(
        id=new_task_id(),
        user_id=user_id,
        goal=goal.strip(),
        context=context or "",
        max_steps=max(3, min(int(max_steps or 25), 50)),
    )
    return task


_store = TaskStore()
__all__ = [
    "AgentTask",
    "TaskStep",
    "TaskStore",
    "CancellationToken",
    "TaskCancelled",
    "make_task",
    "new_task_id",
    "_store",
    "STATUS_PENDING",
    "STATUS_RUNNING",
    "STATUS_PAUSED",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_CANCELLED",
    "STATUS_INTERRUPTED",
    "TERMINAL_STATUSES",
]
