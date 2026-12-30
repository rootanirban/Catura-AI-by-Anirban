"""services.task_runner.tools — the ToolGateway.

Wraps Catura's existing execution primitives into a single, risk-gated,
async-safe interface the ReAct loop can call:

  * live-data tools   -> services.tools.context.run_tool (search, weather, ...)
  * MCP built-ins     -> services.mcp.builtin._builtin_call (the user's
                         connected Gmail / Drive / Slack / GitHub / Composio)
  * code_expert       -> the strong model, forced through the "WORK RULES"
                         agentic prompt (the Claude-Code-style step: plan the
                         code, write it, self-verify)
  * reason            -> plain reasoning completion (reuses the MCP router's
                         multi-provider fallback so it's resilient)

Every dispatch goes through safety.classify first, so destructive or
external-side-effect actions pause the task for human approval (HITL) instead
of running blind.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Optional

from app.core.config import _http, _log_unexpected, logger
from app.utils.text import _neutralize_untrusted
from app.services.task_runner.safety import classify, mint, risk_summary

STEP_TIMEOUT_S = 90
_MAX_RESULT_CHARS = 12_000


# ── LLM helper (non-streaming, multi-provider fallback) ────────────────────
def _llm_text(
    messages: list, max_tokens: int = 4000, temperature: float = 0.2
) -> tuple:
    """One text completion via the app's own provider stack (Groq -> OpenRouter
    fallback, reusing the exact candidate logic from the MCP router). Returns
    (text, error). Keeps the agent resilient: if one provider 429s, the next
    is tried automatically. Degraded-mode safe: when the MCP router stack can't
    be imported (e.g. Supabase env vars missing in a hermetic test), return an
    error instead of crashing the loop."""
    try:
        from app.services.mcp.agent import _mcp_router_call
    except Exception as e:  # pragma: no cover - degraded test environments
        return "", f"LLM provider unavailable: {type(e).__name__}: {e}"

    try:
        # Reuse the router's non-streaming tool-calling completion with tools=[]
        # so we just get a plain text message back.
        msg, err = _mcp_router_call(messages, [])
        if msg is None:
            return "", err or "no LLM provider available"
        content = msg.get("content") or ""
        # GPT-OSS style models wrap reasoning in <reasoning> tags; strip them.
        try:
            from app.utils.text import _strip_think

            content = _strip_think(content)
        except ImportError:  # pragma: no cover
            pass
        return content, None
    except Exception as e:  # pragma: no cover - provider failures are surfaced as errors
        return "", f"LLM provider error: {type(e).__name__}: {e}"


# ── Tool implementations ───────────────────────────────────────────────────
def _run_live_tool(tool: str, args: dict) -> dict:
    """Dispatch to the keyword-routed live-data tools (services.tools.context)."""
    from app.services.tools.context import run_tool

    prompt = (
        args.get("query")
        or args.get("topic")
        or args.get("location")
        or args.get("symbol")
        or json.dumps(args)
    )
    result = run_tool(tool, str(prompt))
    if not result:
        return {"ok": False, "error": f"no tool handler for '{tool}'"}
    result["tool"] = result.get("tool", tool)
    return result


def _run_mcp_builtin(rows: list, tool: str, args: dict) -> dict:
    """Call one of the user's connected built-in MCP tools."""
    from app.services.mcp.builtin import _builtin_call

    row = next(
        (
            r
            for r in rows
            if (
                r.get("tools")
                and any(t.get("name") == tool for t in r.get("tools", []))
            )
        ),
        None,
    )
    if not row:
        return {"ok": False, "error": f"no connected connector provides tool '{tool}'"}
    text, is_err = _builtin_call(row, tool, args)
    if is_err:
        return {"ok": False, "error": text[:500]}
    return {"ok": True, "data": _neutralize_untrusted(text, _MAX_RESULT_CHARS)}


def _run_code_expert(args: dict) -> dict:
    """The 'Claude Code' step: plan -> write -> self-verify, as a completion."""
    requirement = args.get("requirement", "")
    language = args.get("language", "python")
    context = args.get("context", "")
    messages = [
        {
            "role": "system",
            "content": (
                "You are Catura's expert software engineer. For the requirement, "
                "first think through a short plan (approach, edge cases, "
                "security), then produce a complete, runnable, well-indented "
                "solution wrapped in a fenced ```" + language + " code block with "
                "brief inline comments. After the code, list what you verified "
                "(correctness, security, performance) in 2-4 bullets. Never "
                "leave TODO stubs unless explicitly requested."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Requirement:\n{requirement}\n"
                + (f"Additional context:\n{context}\n" if context else "")
                + f"Language: {language}"
            ),
        },
    ]
    text, err = _llm_text(messages, max_tokens=4000)
    if err:
        return {"ok": False, "error": f"code_expert: {err}"}
    return {"ok": True, "data": text[:_MAX_RESULT_CHARS]}


def _run_reason(args: dict) -> dict:
    """Pure reasoning step: the agent thinks through a sub-problem."""
    prompt = args.get("prompt", "")
    focus = args.get("focus", "")
    messages = [
        {
            "role": "system",
            "content": (
                "You are Catura's reasoning engine. Work through the prompt "
                "step by step, state assumptions, and end with a clear "
                "conclusion plus any open risks."
            ),
        },
        {"role": "user", "content": f"{prompt}\n\nFocus: {focus}" if focus else prompt},
    ]
    text, err = _llm_text(messages, max_tokens=2500)
    if err:
        return {"ok": False, "error": f"reason: {err}"}
    return {"ok": True, "data": text[:_MAX_RESULT_CHARS]}


_LIVE_TOOLS = {
    "web_search",
    "wikipedia",
    "weather",
    "finance",
    "news",
    "sports",
    "clock",
}
_LLM_TOOLS = {"code_expert": _run_code_expert, "reason": _run_reason}


# ── The gateway ────────────────────────────────────────────────────────────
class ToolGateway:
    """Executes one tool call for a task, applying the safety gate.

    Returns a normalized observation:
      {"ok": bool, "tool": str, "data": str, "error": str, "ms": int,
       "risk": str, "gate": str}
    If the gate is 'approve' it returns {"needs_approval": {...}, ...} and the
    caller (the runner) pauses the task; the same call is then re-issued with
    force=True after the user approves.
    """

    def __init__(self, mcp_rows: Optional[list] = None) -> None:
        self.mcp_rows = mcp_rows or []

    # -- risk-gated dispatch -------------------------------------------------
    def gate(self, tool: str, args: dict) -> dict:
        decision = classify(tool, args)
        out = {
            "risk": decision.risk,
            "gate": decision.gate,
            "tool": tool,
            "args_preview": json.dumps(args or {}, default=str)[:300],
        }
        if decision.gate == "block":
            out["blocked"] = True
            out["reasons"] = decision.reasons or ["blocked by policy"]
        elif decision.gate == "approve":
            out["needs_approval"] = True
            out["approval"] = risk_summary(tool, args, decision)
        return out

    # -- execution -----------------------------------------------------------
    def execute(
        self, tool: str, args: dict, task_id: str = "", force: bool = False
    ) -> dict:
        """Synchronous core (runs in a worker thread). `force=True` means the
        HITL gate has already been cleared for this exact call."""
        t0 = time.time()
        gate = self.gate(tool, args)
        if gate.get("blocked") and not force:
            return {
                "ok": False,
                "tool": tool,
                "error": "blocked by safety policy: "
                + "; ".join(gate.get("reasons", [])),
                "ms": 0,
            }
        if gate.get("needs_approval") and not force:
            # Runner will mint the token and pause here.
            return {
                "ok": False,
                "tool": tool,
                "needs_approval": True,
                "gate_info": gate,
                "ms": 0,
            }

        try:
            if tool in _LIVE_TOOLS:
                raw = _run_live_tool(tool, args)
            elif tool in _LLM_TOOLS:
                raw = _LLM_TOOLS[tool](args)
            else:
                # Assume an MCP built-in tool (gmail_search, drive_read, ...)
                raw = _run_mcp_builtin(self.mcp_rows, tool, args)
        except (
            Exception
        ) as e:  # nosec — broad by design: a tool must never kill the loop
            _log_unexpected(f"ToolGateway {tool}", e)
            raw = {
                "ok": False,
                "error": f"tool '{tool}' raised {type(e).__name__}: {e}",
            }

        obs = {
            "ok": bool(raw.get("ok", True)),
            "tool": tool,
            "ms": int((time.time() - t0) * 1000),
        }
        if obs["ok"]:
            data = raw.get("data") or json.dumps(raw, default=str)
            obs["data"] = _neutralize_untrusted(str(data), _MAX_RESULT_CHARS)
        else:
            obs["error"] = str(raw.get("error") or "tool failed")[:500]
        return obs


# ── Native tool specs for the ReAct router ────────────────────────────────────
def tool_specs() -> list:
    """OpenAI-style function specs for every tool the agent can call natively."""
    specs = []
    for name in sorted(_LIVE_TOOLS):
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Live-data tool: {name}",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": [],
                    },
                },
            }
        )
    specs.append(
        {
            "type": "function",
            "function": {
                "name": "code_expert",
                "description": "Write / fix / design code. Returns a complete solution.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "requirement": {"type": "string"},
                        "language": {"type": "string"},
                        "context": {"type": "string"},
                    },
                    "required": ["requirement"],
                },
            },
        }
    )
    specs.append(
        {
            "type": "function",
            "function": {
                "name": "reason",
                "description": "Deep reasoning / planning / analysis step.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string"},
                        "focus": {"type": "string"},
                    },
                    "required": ["prompt"],
                },
            },
        }
    )
    return specs


__all__ = ["ToolGateway", "STEP_TIMEOUT_S", "tool_specs", "_llm_text"]
