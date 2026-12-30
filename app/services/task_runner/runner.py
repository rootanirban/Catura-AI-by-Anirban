"""services.task_runner.runner — the process-local autonomous task runner.

A supervisor coroutine spawns N asyncio workers (default 2, env TASK_WORKERS),
each popping an AgentTask off the queue and driving it through the ReAct loop
(react.run_agent). Pause / resume / cancel / approval are all cooperative,
handled via the task's CancellationToken and a per-task approval event, so a
user pressing 'pause' between two steps is atomic — never mid tool call.

This is intentionally in-process (zero new dependencies): the production app
is a single uvicorn host. The queue is an interface (enqueue/declaim/ack via
the asyncio.Queue) so a Celery/Redis backend can replace it later without
touching the runner body.
"""

from __future__ import annotations

import asyncio
import os
from typing import Optional

from app.core.config import logger
from app.services.task_runner import react
from app.services.task_runner.task import (
    AgentTask,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    TERMINAL_STATUSES,
    TaskCancelled,
    TaskStore,
    _store,
)
from app.services.task_runner.tools import ToolGateway

_TASK_WORKERS = int(os.getenv("TASK_WORKERS", "2"))
_APPROVAL_TTL_S = int(os.getenv("TASK_APPROVAL_TTL_S", "300"))


class TaskRunner:
    """Supervises N worker coroutines that execute AgentTasks."""

    def __init__(
        self, workers: int = _TASK_WORKERS, store: Optional[TaskStore] = None
    ) -> None:
        self._workers: list = []
        self._n_workers = max(1, workers)
        self._store = store or _store
        self._queue: Optional[asyncio.Queue] = None
        self._started = False
        self._lock = asyncio.Lock()

    # ── lifecycle ──────────────────────────────────────────────────────────
    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return
            self._queue = asyncio.Queue()
            self._workers = [
                asyncio.create_task(self._worker(i), name=f"catura-task-worker-{i}")
                for i in range(self._n_workers)
            ]
            self._started = True
            logger.info(f"⚙️ [TaskRunner] started with {self._n_workers} worker(s)")

    async def stop(self) -> None:
        async with self._lock:
            if not self._started:
                return
            for w in self._workers:
                w.cancel()
            for w in self._workers:
                try:
                    await w
                except (asyncio.CancelledError, Exception):  # nosec
                    pass
            self._workers = []
            self._started = False
            logger.info("⚙️ [TaskRunner] stopped")

    # ── enqueue ────────────────────────────────────────────────────────────
    async def enqueue(self, task: AgentTask) -> None:
        await self._store.add(task)
        if self._queue is None:
            await self.start()
        task.emit("queued", position=self._queue.qsize())
        await self._queue.put(task.id)

    # ── list / query ──────────────────────────────────────────────────────
    async def list_for_user(self, user_id: str) -> list:
        """All live tasks for one user, most recent first (bounded view)."""
        tasks = [t for t in await self._store.all() if t.user_id == user_id]
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return tasks[:50]

    # ── control ────────────────────────────────────────────────────────────
    async def get(self, task_id: str) -> Optional[AgentTask]:
        return await self._store.get(task_id)

    def pause(self, task: AgentTask) -> bool:
        if task.status == STATUS_RUNNING:
            task.status = "paused"
            task.token.request_pause()
            task.emit("paused")
            task.touch()
            return True
        return False

    def resume(self, task: AgentTask) -> bool:
        if task.status == "paused":
            task.status = STATUS_RUNNING
            task.token.request_resume()
            task.emit("resumed")
            task.touch()
            return True
        return False

    def cancel(self, task: AgentTask) -> None:
        task.token.request_cancel()
        # Unblock any worker sitting in the HITL approval wait so a cancel is
        # prompt instead of waiting out the approval TTL (the worker's loop
        # then raises TaskCancelled and records the terminal state).
        task.token.approval_event.set()
        task.status = "cancelled"
        task.error = "cancelled by user"
        task.emit("cancelled")
        task.touch()

    def approve(self, task: AgentTask, approval_id: str, ok: bool) -> bool:
        """Resolve a pending HITL approval (from POST /api/tasks/{id}/approve)."""
        if task.status != "waiting_approval":
            return False
        task.token.approved[approval_id] = bool(ok)
        task.token.approval_event.set()  # unblock the worker thread
        task.touch()
        return True

    # ── the worker loop ───────────────────────────────────────────────────
    async def _worker(self, idx: int) -> None:
        logger.info(f"⚙️ [TaskRunner] worker {idx} up")
        while True:
            try:
                task_id = await self._queue.get()
            except asyncio.CancelledError:
                raise  # genuine shutdown — propagate so stop() can join
            try:
                task = await self._store.get(task_id)
                if task is None:
                    continue
                await self._execute(task)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # nosec — one bad task must never kill a worker
                from app.core.config import _log_unexpected

                _log_unexpected(f"TaskRunner worker {idx}", e)
                await asyncio.sleep(0.5)  # brief backoff, keep serving the queue
            finally:
                # task_id was successfully dequeued -> exactly one task_done.
                self._queue.task_done()

    async def _execute(self, task: AgentTask) -> None:
        # Load the user's connected MCP/built-in tool rows so the gateway can
        # call their real connectors (Gmail/Drive/Slack/GitHub/Composio).
        try:
            from app.services.mcp.agent import _mcp_load_rows

            rows = await asyncio.to_thread(_mcp_load_rows, task.user_id)
        except Exception:  # nosec — no connectors is a valid (common) case
            rows = []
        gateway = ToolGateway(mcp_rows=rows)

        task.status = STATUS_RUNNING
        task.touch()
        task.emit("started")
        try:
            await react.run_agent(task, gateway)
        except TaskCancelled:
            pass  # run_agent already set the terminal status
        except Exception as e:  # nosec — never let one task kill the worker
            from app.core.config import _log_unexpected

            _log_unexpected(f"TaskRunner task {task.id}", e)
            if task.status not in TERMINAL_STATUSES:
                task.status = STATUS_FAILED
                task.error = str(e)[:300]
                task.emit("failed", error=task.error)
        # Heartbeat so a recovery sweep (if we ever add one) can tell a busy
        # worker from a dead one.
        task.touch()


# Module-level singleton so the API layer (app/api/tasks.py) and tests can
# share one runner. The FastAPI startup hook calls `startup()` exactly once.
_runner = TaskRunner()


def runner() -> TaskRunner:
    """The shared TaskRunner singleton."""
    return _runner


async def startup() -> None:
    await _runner.start()


async def shutdown() -> None:
    await _runner.stop()


__all__ = ["TaskRunner", "runner", "startup", "shutdown"]
