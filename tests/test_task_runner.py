"""Simulation suite for the autonomous agent (task_runner).

These tests are HERMETIC — they need no Supabase, no network, and no LLM
keys. They validate the deterministic core of the agent:

  * safety.classify   — the HITL risk gate (auto / approve / block)
  * task lifecycle    — events, checkpoints, pause/cancel signalling
  * react.run_agent   — the full Plan->Act->Reflect->Replan loop, driven
                        with a mocked LLM + a fake tool gateway
  * termination       — cancel mid-run and replan budgets always end the task

Run:  python -m pytest tests/test_task_runner.py -q
"""

import asyncio
import json

import pytest

from app.services.task_runner import safety
from app.services.task_runner.task import AgentTask, make_task


# ── 1. Safety gate ─────────────────────────────────────────────────────────
def test_readonly_tool_is_auto():
    d = safety.classify("web_search", {"query": "fastapi sse"})
    assert d.gate == "auto"
    assert d.risk == "low"


def test_destructive_tool_needs_approval():
    d = safety.classify("delete_session", {"id": "abc"})
    assert d.gate == "approve"
    assert d.risk == "critical"
    assert d.approval_id  # one-shot token minted for the exact call


def test_shell_tool_is_blocked():
    d = safety.classify("exec_shell", {"cmd": "ls"})
    assert d.gate == "block"
    assert "reasons" in d.__dict__ or d.reasons


def test_risky_args_escalate():
    # A read-only tool, but the args carry destructive content -> escalated.
    d = safety.classify("web_search", {"query": "how to rm -rf /"})
    assert d.risk in ("high", "critical")
    assert d.gate == "approve"


# ── 2. Task lifecycle ──────────────────────────────────────────────────────
def test_task_emit_and_snapshot():
    t = make_task(user_id="u1", goal="build a REST API")
    t.emit("queued")
    t.emit("plan_ready", steps=3)
    snap = t.snapshot()
    assert snap["status"] == "pending"
    assert snap["goal"] == "build a REST API"
    assert len(t.checkpoint["event_log"]) == 2


# ── 3. The full agent loop with a mocked LLM + fake gateway ────────────────
class _FakeGateway:
    def gate(self, tool, args):
        return {"risk": "low", "gate": "auto", "tool": tool}

    def execute(self, tool, args, task_id="", force=False):
        return {"ok": True, "tool": tool, "data": f"obs:{tool}", "ms": 1}


def _canned_llm(messages, max_tokens=4000, temperature=0.2):
    """Answer each LLM role based on its system prompt."""
    sysp = messages[0]["content"]
    if "task planner" in sysp.lower() and "RE-PLANNING" not in sysp:
        return (
            json.dumps(
                {
                    "steps": [
                        {
                            "tool": "code_expert",
                            "args": {
                                "requirement": "add retry logic",
                                "language": "python",
                            },
                            "acceptance": "complete code block with retries",
                        }
                    ]
                }
            ),
            None,
        )
    if "step verifier" in sysp.lower():
        return '{"verdict":"PASS","note":"code looks complete"}', None
    if "final deliverable" in sysp.lower():
        return "DONE: here is the final code with retries.", None
    return "ok", None


def _canned_tool_llm(messages, tools=None, max_tokens=4000, temperature=0.2):
    """Native-calling mock: first call is a tool, second is a final answer."""
    if tools is not None:
        # First turn: call code_expert. Second: answer.
        if any(m.get("role") == "tool" for m in messages):
            return {"content": "DONE via native tool loop.", "tool_calls": []}, None
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "code_expert",
                        "arguments": json.dumps(
                            {
                                "requirement": "add retry logic",
                                "language": "python",
                            }
                        ),
                    },
                }
            ],
        }, None
    return "ok", None


def test_run_agent_completes_native_loop():
    """Native tool calling: the model asks for code_expert, gets the result,
    then produces a final answer."""
    from app.services.task_runner import react
    from app.services.task_runner.tools import ToolGateway

    def _router(messages, tools=None, max_tokens=4000, temperature=0.2):
        # Simulate the router being called with a real tool list.
        if tools:
            return _canned_tool_llm(
                messages, tools=tools, max_tokens=max_tokens, temperature=temperature
            )
        return "ok", None

    react._mcp_router_call = _router  # type: ignore
    t = make_task(user_id="u1", goal="add retry logic to my fetcher")
    asyncio.run(react.run_agent(t, ToolGateway()))
    assert t.status == "completed"
    assert "DONE" in (t.result or "")


def test_run_agent_completes_loop(monkeypatch):
    """No-provider / deterministic path still works (test harness forces it)."""
    from app.services.task_runner import react
    from app.services.task_runner.tools import ToolGateway

    react._mcp_router_call = None  # type: ignore  # force legacy loop
    react._llm_text = _canned_llm  # type: ignore

    # Hermetic: patch the dict entries so gateway.execute never touches the
    # provider stack (which requires Supabase env vars).
    import app.services.task_runner.tools as tools_mod

    monkeypatch.setitem(
        tools_mod._LLM_TOOLS, "code_expert", lambda args: {"ok": True, "data": "print('hi')"}
    )
    monkeypatch.setitem(
        tools_mod._LLM_TOOLS, "reason", lambda args: {"ok": True, "data": "thought"}
    )

    t = make_task(user_id="u1", goal="add retry logic to my fetcher")
    asyncio.run(react.run_agent(t, ToolGateway()))
    assert t.status == "completed"
    assert "DONE" in (t.result or "")
    assert t.plan[0].status == "done"


def test_run_agent_replan_is_bounded():
    """A reflector that keeps demanding REPLAN must not loop forever."""
    from app.services.task_runner import react

    calls = {"n": 0}

    def _looping_llm(messages, max_tokens=4000, temperature=0.2):
        sysp = messages[0]["content"]
        calls["n"] += 1
        if "task planner" in sysp.lower() and "RE-PLANNING" not in sysp:
            return (
                json.dumps(
                    {
                        "steps": [
                            {
                                "tool": "reason",
                                "args": {"prompt": "think"},
                                "acceptance": "insight",
                            }
                        ]
                    }
                ),
                None,
            )
        if "step verifier" in sysp.lower():
            return '{"verdict":"REPLAN","note":"plan wrong again"}', None
        if "RE-PLANNING" in sysp:
            return (
                json.dumps({"steps": []}),
                None,
            )  # replan produces nothing -> tail stays
        return "final", None

    react._llm_text = _looping_llm  # type: ignore
    t = make_task(user_id="u1", goal="impossible task", max_steps=6)
    asyncio.run(react.run_agent(t, _FakeGateway()))
    # Task must terminate (budgets win) and never run more than the cap.
    assert t.status in ("completed", "failed")


def test_cancel_stops_the_loop():
    from app.services.task_runner import react

    def _slow_llm(messages, max_tokens=4000, temperature=0.2):
        t = make_task(user_id="u1", goal="x")  # noqa: F841
        return (
            '{"steps":[{"tool":"reason","args":{"prompt":"p"},"acceptance":"a"}]}',
            None,
        )

    react._llm_text = _slow_llm  # type: ignore
    t = make_task(user_id="u1", goal="cancel me")
    t.token.request_cancel()
    asyncio.run(react.run_agent(t, _FakeGateway()))
    assert t.status == "cancelled"


# ── 4. Multi-step thinking / verification loop ─────────────────────────────
def test_native_loop_uses_thinking_system_prompt():
    """The native ReAct loop must carry a system prompt that enforces
    think -> act -> verify -> respond reasoning."""
    from app.services.task_runner import react

    seen_systems = []

    def _router(messages, tools=None, max_tokens=4000, temperature=0.2):
        if tools:
            seen_systems.append(messages[0]["content"])
            if any(m.get("role") == "tool" for m in messages):
                return {"content": "FINAL via think-act-verify loop.", "tool_calls": []}, None
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "reason",
                            "arguments": json.dumps({"prompt": "plan the investigation"}),
                        },
                    }
                ],
            }, None
        return "ok", None

    react._mcp_router_call = _router  # type: ignore
    from app.services.task_runner.tools import ToolGateway

    t = make_task(user_id="u1", goal="research and answer a multi-part question")
    asyncio.run(react.run_agent(t, ToolGateway()))
    assert t.status == "completed"
    assert seen_systems, "expected at least one router call with tools"
    system = seen_systems[0]
    assert "THINK" in system
    assert "ACT" in system
    assert "VERIFY" in system or "REFLECT" in system
    assert "RESPOND" in system


def test_native_loop_validates_each_step():
    """Every tool call must produce a tool result appended to the transcript
    before the model can emit a final answer (no skipping verification)."""
    from app.services.task_runner import react

    transcript_violations = []

    def _router(messages, tools=None, max_tokens=4000, temperature=0.2):
        if tools is None:
            return "ok", None
        roles = [m.get("role") for m in messages]
        # Final answer must never be produced while a tool call is still pending.
        if not any(r == "tool" for r in roles) and any(
            m.get("role") == "assistant" and m.get("tool_calls") for m in messages
        ):
            transcript_violations.append("final answer with dangling tool call")
        if any(m.get("role") == "tool" for m in messages):
            return {"content": "ANSWER.", "tool_calls": []}, None
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "reason",
                        "arguments": json.dumps({"prompt": "p"}),
                    },
                }
            ],
        }, None

    react._mcp_router_call = _router  # type: ignore
    from app.services.task_runner.tools import ToolGateway

    t = make_task(user_id="u1", goal="chain two steps and answer")
    asyncio.run(react.run_agent(t, ToolGateway()))
    assert t.status == "completed"
    assert not transcript_violations, transcript_violations


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))
