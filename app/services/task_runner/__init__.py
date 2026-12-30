"""services.task_runner — Catura's autonomous agentic runtime.

Turns a high-level goal into a Plan -> Act -> Reflect -> Replan loop that
runs to completion in the background, reusing the app's existing tools
(live-data + connected MCP servers) and LLM providers, with a
Human-in-the-Loop safety gate on every risky action.

Public surface:
  runner_instance -> the shared TaskRunner singleton
  startup() / shutdown()  -> FastAPI lifecycle hooks
  task / react / safety / tools submodules
"""
from app.services.task_runner import react, safety, task, tools
from app.services.task_runner.runner import runner as runner_instance, shutdown, startup
from app.services.task_runner.task import AgentTask, TaskStore, make_task

__all__ = [
    "react",
    "safety",
    "task",
    "tools",
    "runner_instance",
    "startup",
    "shutdown",
    "AgentTask",
    "TaskStore",
    "make_task",
]
