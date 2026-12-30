"""End-to-end smoke test of the autonomous task runner (no Supabase, no network).

Patches the LLM completion + MCP row loading, then drives a real AgentTask
through the full background worker:
  enqueue -> plan -> HITL gate -> execute -> reflect -> final answer -> completed

Run:  .venv/Scripts/python.exe tools/task_runner_smoke.py
"""
import asyncio
import json
import os
import sys

# Patching to avoid Supabase requirement during import
from unittest.mock import MagicMock
sys.modules["supabase"] = MagicMock()

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SUPABASE_URL", "http://localhost:54321")
os.environ.setdefault("SUPABASE_KEY", "fake-key")

import app.services.mcp.agent as mcp_agent  # noqa: E402
import app.services.task_runner.runner  # ensure submodule is loaded
import sys as _sys
from app.services.task_runner import react  # noqa: E402
from app.services.task_runner.task import make_task  # noqa: E402

# The package's `runner` attribute is the singleton *function* (it shadows the
# submodule), so grab the module object directly from sys.modules.
runner_module = _sys.modules["app.services.task_runner.runner"]


# ── mock the LLM (canned planner / reflector / final answers) ─────────────
def canned_llm(messages, max_tokens=4000, temperature=0.2):
    sysp = messages[0]["content"]
    low = sysp.lower()
    if "task planner" in low and "re-planning" not in low:
        return (
            json.dumps(
                {
                    "steps": [
                        {
                            "tool": "code_expert",
                            "args": {
                                "requirement": "write a retrying fetcher",
                                "language": "python",
                            },
                            "acceptance": "complete code block with retries",
                        }
                    ]
                }
            ),
            None,
        )
    if "step verifier" in low:
        return '{"verdict":"PASS","note":"complete"}', None
    if "final deliverable" in low:
        return "FINAL: retrying fetcher code (see step 1).", None
    return "ok", None


def canned_router(messages, tools=None):
    # Native tool calling: call code_expert then answer.
    if tools is not None and len(tools) > 0:
        if any(m.get("role") == "tool" for m in messages):
            return {"content": "FINAL NATIVE: retrying fetcher code.", "tool_calls": []}, None
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {
                        "name": "code_expert",
                        "arguments": json.dumps({"requirement": "write a retrying fetcher"}),
                    },
                }
            ],
        }, None
    return "ok", None


react._llm_text = canned_llm  # type: ignore
react._mcp_router_call = canned_router  # type: ignore


class _FakeGateway:
    def gate(self, tool, args):
        return {"risk": "low", "gate": "auto", "tool": tool}

    def execute(self, tool, args, task_id="", force=False):
        return {"ok": True, "tool": tool, "data": "code block", "ms": 2}


def main() -> int:
    # Patch the environment-bound pieces.
    mcp_agent._mcp_load_rows = lambda uid: []
    original_execute = runner_module.TaskRunner._execute

    async def _fake_execute(self, task):
        task.status = "running"
        task.emit("started")
        # Pick the gateway by goal so the HITL scenario exercises a risky tool.
        if "send" in task.goal.lower():
            gw = _RiskyGateway()
        elif "native" in task.goal.lower():
            gw = _FakeGateway()
        else:
            gw = _FakeGateway()
        await react.run_agent(task, gw)

    runner_module.TaskRunner._execute = _fake_execute

    r = runner_module.runner()

    # 1. Native ReAct scenario (new power)
    print("--- Native ReAct scenario ---")
    task_native = make_task(user_id="smoke-user", goal="native: write a retrying HTTP fetcher")

    async def _run_native():
        await r.start()
        await r.enqueue(task_native)
        for _ in range(200):
            await asyncio.sleep(0.05)
            if task_native.status in ("completed", "failed", "cancelled"):
                break
        await r.stop()

    asyncio.run(_run_native())
    print("final status:", task_native.status)
    print("result:", (task_native.result or "")[:120])
    ev_native = [e["event"] for e in task_native.checkpoint.get("event_log", [])]
    print("event trace:", ev_native)
    ok_native = (
        task_native.status == "completed"
        and "FINAL NATIVE" in task_native.result
        and "step_done" in ev_native
        and "completed" in ev_native
    )
    print("SMOKE TEST (native ReAct):", "PASS" if ok_native else "FAIL")

    # 2. Legacy plan-and-execute (happy path)
    print("\n--- Legacy plan-and-execute scenario ---")
    react._mcp_router_call = None  # force legacy
    task = make_task(user_id="smoke-user", goal="write a retrying HTTP fetcher")

    async def _run():
        await r.start()
        await r.enqueue(task)
        for _ in range(200):
            await asyncio.sleep(0.05)
            if task.status in ("completed", "failed", "cancelled"):
                break
        await r.stop()

    asyncio.run(_run())

    print("final status:", task.status)
    print("result:", (task.result or "")[:120])
    events = [e["event"] for e in task.checkpoint.get("event_log", [])]
    print("event trace:", events)
    ok = (
        task.status == "completed"
        and task.result
        and "plan_ready" in events
        and "step_done" in events
        and "completed" in events
    )
    print("SMOKE TEST (happy path):", "PASS" if ok else "FAIL")

    # 3. HITL scenario
    print("\n--- HITL approval scenario ---")
    react._mcp_router_call = None  # force legacy
    from app.services.task_runner import safety


    class _RiskyGateway:
        def gate(self, tool, args):
            d = safety.classify(tool, args)  # 'send_email' -> high -> approve
            out = {
                "risk": d.risk,
                "gate": d.gate,
                "tool": tool,
                "args_preview": str(args)[:200],
            }
            if d.gate == "block":
                out["blocked"] = True
                out["reasons"] = d.reasons or ["blocked"]
            elif d.gate == "approve":
                out["needs_approval"] = True
                out["approval"] = safety.risk_summary(tool, args, d)
            return out

        def execute(self, tool, args, task_id="", force=False):
            assert force, "risky tool must only run with force=True after approval"
            return {"ok": True, "tool": tool, "data": "sent", "ms": 1}

    # The planner must emit a risky tool; canned planner returns send_email.
    react._llm_text = _canned_risky_llm
    task2 = make_task(user_id="smoke-user", goal="draft and send the report")

    async def _run2():
        await r.start()
        await r.enqueue(task2)
        # Wait until the task pauses at the HITL gate.
        for _ in range(200):
            await asyncio.sleep(0.05)
            if task2.status == "waiting_approval":
                break
        assert task2.status == "waiting_approval", f"HITL gate did not pause: {task2.status}"
        # Resolve the approval the way the API does.
        pending = [e for e in task2.checkpoint.get("event_log", []) if e.get("event") == "needs_approval"][-1]
        approval_id = pending["approval_id"]
        assert r.approve(task2, approval_id, True), "approve() returned False"
        for _ in range(200):
            await asyncio.sleep(0.05)
            if task2.status in ("completed", "failed", "cancelled"):
                break
        await r.stop()

    asyncio.run(_run2())
    ev2 = [e["event"] for e in task2.checkpoint.get("event_log", [])]
    print("final status:", task2.status)
    print("event trace:", ev2)
    ok2 = (
        task2.status == "completed"
        and "needs_approval" in ev2
        and "approval_resolved" in ev2
        and "completed" in ev2
    )
    print("SMOKE TEST (HITL):", "PASS" if ok2 else "FAIL")

    runner_module.TaskRunner._execute = original_execute
    return 0 if (ok and ok2) else 1


def _canned_risky_llm(messages, max_tokens=4000, temperature=0.2):
    low = messages[0]["content"].lower()
    if "task planner" in low and "re-planning" not in low:
        return (
            json.dumps(
                {
                    "steps": [
                        {
                            "tool": "send_email",
                            "args": {"to": "team@example.com", "subject": "Report"},
                            "acceptance": "email sent",
                        }
                    ]
                }
            ),
            None,
        )
    if "step verifier" in low:
        return '{"verdict":"PASS","note":"sent"}', None
    if "final deliverable" in low:
        return "FINAL: report sent to the team.", None
    return "ok", None


if __name__ == "__main__":
    raise SystemExit(main())
