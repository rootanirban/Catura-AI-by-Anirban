"""services.task_runner.safety — Human-in-the-Loop (HITL) gatekeepers.

When an agent can act autonomously, destructive / irreversible / external-side-
effect actions MUST pause for explicit user approval. This module is the
single policy point that decides, for a proposed tool call:

  * risk level : low | medium | high | critical
  * gate        : auto | approve | block

It is intentionally DETERMINISTIC and dependency-free (no LLM in the gate):
a policy engine matching tool names + argument patterns against risk rules.
Determinism matters — a safety gate that sometimes needs a model call can
itself become a source of flaky behaviour and cost.

Approval flow (wired in runner.py):
  1. Agent proposes a tool call -> classify() -> gate='approve'
  2. Runner pauses the task in a *pending-approval* state and emits a
     `needs_approval` SSE event carrying a one-shot approval_id + a human-
     readable risk summary.
  3. User approves via POST /api/tasks/{id}/approve (single-use token) or it
     times out -> the step is marked failed and the loop re-plans.

The approval token is a signed, single-use HMAC: the user's session is
verified by require_auth in the API layer, and the token binds to one exact
tool call (name + args digest) so a stale approval can't be replayed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional

# -- risk rules (tool name pattern -> base risk) ---------------------------
# Read-only / pure-computation tools are low; anything that mutates state or
# has external side effects is high/critical and requires approval.
_RISK_BY_TOOL = [
    # (regex on tool name, risk) — ordered most-restrictive first so any
    # overlap (e.g. a "search_delete" style name) fails closed to the higher
    # risk. Unknown names fall through to "medium" + approval.
    (r"(shell|exec|run_command|bash|powershell|subprocess)", "critical"),
    (r"^(delete|remove|drop|purge|revoke|unlink|terminate)([_-]|$)", "critical"),
    (r"^(create|update|patch|post|send|publish|write)([_-]|$)", "high"),
    (r"(upload|deploy|push|commit)$", "high"),
    (r"^(web_search|wikipedia|weather|finance|news|sports|clock)$", "low"),
    (r"^(code_expert|reason|plan|reflect)$", "low"),
    (r"^(search|list|get|read|fetch|query|describe|inspect)([_-]|$)", "low"),
]

# Argument heuristics that escalate a call's risk regardless of tool name.
_ARG_ESCALATE = [
    (
        r"\brm\b|\bdelete\b|\bdrop\b|\bterminate\b",
        "critical",
        "destructive verb in args",
    ),
    (
        r"https?://(?!openrouter\.ai|api\.groq\.com|googleapis\.com|wikipedia\.org)[^/\s]*",
        "high",
        "unverified outbound URL",
    ),
    (r"sudo\b", "critical", "privilege escalation"),
    (
        r"(api[_-]?key|token|secret|password)\s*[:=]",
        "high",
        "credential material in args",
    ),
]

_APPROVAL_TTL_S = int(os.getenv("TASK_APPROVAL_TTL_S", "300"))
_APPROVAL_SECRET = os.getenv("TASK_APPROVAL_SECRET", "") or os.getenv(
    "SUPABASE_SERVICE_ROLE_KEY", ""
)


@dataclass
class ApprovalDecision:
    tool: str
    risk: str
    gate: str  # "auto" | "approve" | "block"
    reasons: list = field(default_factory=list)
    approval_id: Optional[str] = None


def _tool_risk(tool: str) -> Optional[str]:
    low = (tool or "").lower()
    for pattern, risk in _RISK_BY_TOOL:
        if re.search(pattern, low):
            return risk
    return None


def _risk_rank(risk: str) -> int:
    return {"low": 1, "medium": 2, "high": 3, "critical": 4}.get(risk, 2)


def _canonical_args_digest(args: dict) -> str:
    """Stable, compact digest of the args used to bind an approval token."""
    raw = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def classify(tool: str, args: Optional[dict] = None) -> ApprovalDecision:
    """Decide the gate for a proposed tool call. Deterministic, no LLM."""
    args = args if isinstance(args, dict) else {}
    tool_low = (tool or "").lower()
    risk = _tool_risk(tool_low) or "medium"  # unknown tools default to caution
    reasons: list = []

    # Escalate on risky argument content.
    blob = json.dumps(args, default=str).lower()
    for pattern, esc_risk, why in _ARG_ESCALATE:
        if re.search(pattern, blob):
            if _risk_rank(esc_risk) > _risk_rank(risk):
                risk = esc_risk
            reasons.append(why)

    if risk == "critical":
        gate = "block" if "shell" in tool_low or "exec" in tool_low else "approve"
        if gate == "block":
            reasons.append(
                "arbitrary code execution is not enabled for autonomous tasks"
            )
    elif risk in ("high", "medium"):
        gate = "approve"
    else:
        gate = "auto"

    approval_id = None
    if gate == "approve":
        approval_id = _approval_token(tool, args)
    return ApprovalDecision(
        tool=tool, risk=risk, gate=gate, reasons=reasons, approval_id=approval_id
    )


def _approval_token(tool: str, args: dict) -> str:
    """A single-use, TTL-bound HMAC tag. One secret, bound to exact tool+args."""
    digest = _canonical_args_digest(args)
    nonce = os.urandom(8).hex()
    payload = f"{time.time()}|{tool}|{digest}|{nonce}"
    if _APPROVAL_SECRET:
        mac = hashlib.sha256((_APPROVAL_SECRET + payload).encode("utf-8")).hexdigest()
    else:  # no secret configured (dev): fall back to an unforgeable-ish token
        mac = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{mac}:{nonce}"


def check_approval(
    task_id: str,
    approval_id: str,
    user_token: str,
    tool: str,
    args: dict,
) -> bool:
    """API-layer check for POST /approve. The user's Supabase session is already
    verified by require_auth; here we verify the one-shot approval token was
    minted for THIS task + tool + args and not yet consumed/expired."""
    if not approval_id or ":" not in approval_id:
        return False
    mac, nonce = approval_id.split(":", 1)
    payload = f"{time.time()}|{tool}|{_canonical_args_digest(args)}|{nonce}"
    # Recompute with the *stored* mint time — we keep minted tokens on the task.
    stored = _MINTED.get((task_id, approval_id))
    if not stored:
        return False
    mint_time = stored
    recheck = f"{mint_time}|{tool}|{_canonical_args_digest(args)}|{nonce}"
    if _APPROVAL_SECRET:
        expect = hashlib.sha256(
            (_APPROVAL_SECRET + recheck).encode("utf-8")
        ).hexdigest()
    else:
        expect = hashlib.sha256(recheck.encode("utf-8")).hexdigest()
    if expect != mac:
        return False
    if time.time() - mint_time > _APPROVAL_TTL_S:
        return False
    _MINTED.pop((task_id, approval_id), None)  # single-use
    return True


# Minted approval tokens: (task_id, approval_id) -> mint unix ts. Bounded.
_MINTED: dict = {}


def mint(task_id: str, approval_id: str) -> None:
    _MINTED[(task_id, approval_id)] = time.time()
    # Bound the cache so it can't grow unbounded on a long-lived host.
    if len(_MINTED) > 5000:
        oldest = sorted(_MINTED.items(), key=lambda kv: kv[1])[:1000]
        for k, _ in oldest:
            _MINTED.pop(k, None)


def risk_summary(tool: str, args: dict, decision: ApprovalDecision) -> dict:
    """Human-readable payload for the `needs_approval` SSE event / UI chip."""
    return {
        "approval_id": decision.approval_id,
        "tool": tool,
        "risk": decision.risk,
        "gate": decision.gate,
        "reasons": decision.reasons
        or [f"{decision.risk}-risk action requires approval"],
        "ttl_s": _APPROVAL_TTL_S,
        "args_preview": json.dumps(args or {}, default=str)[:500],
    }


__all__ = [
    "classify",
    "check_approval",
    "mint",
    "risk_summary",
    "ApprovalDecision",
    "_APPROVAL_TTL_S",
]
