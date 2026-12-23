"""services.engine (split from the original main.py)."""

import threading
import requests
import os
import json
from app.services.answering import self_improve as si
from app.services.answering import answer_engine as ae
import time as _rl_time
import threading as _rl_threading
from app.providers.bansos import (
    BANSOS_TOOL_SPECS,
    _bansos_run_tool,
)
from app.core.security import (
    LRUDict,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)
from app.services.mcp.agent import (
    _mcp_router_call,
    mcp_agent_stage,
)
from app.utils.text import (
    _neutralize_untrusted,
    _sanitize,
)
from app.core.application import (
    _supabase_admin,
)
from app.services.tools.context import (
    build_tool_context,
)

# ============================================================
# 🧠 ANSWER ENGINE — understand → act → draft → verify → correct
# ENGINE_MODE=off (default) | shadow (verdicts logged, users see nothing new) | on
# ENGINE_ALLOW_USERS=comma,separated,user_ids  (empty = everyone) — use it to test on yourself first
# ============================================================
ENGINE_MODE = os.getenv("ENGINE_MODE", "off").strip().lower()


_ENGINE_ALLOW = {
    u.strip() for u in os.getenv("ENGINE_ALLOW_USERS", "").split(",") if u.strip()
}


try:
    ENGINE_DEEP_PER_HOUR = max(1, int(os.getenv("ENGINE_DEEP_PER_HOUR", "20")))
except ValueError:
    ENGINE_DEEP_PER_HOUR = 20


_engine_breaker = ae.CircuitBreaker()


_engine_budget: "LRUDict" = LRUDict(
    maxsize=20000
)  # user_id -> [timestamps] (single instance, like the chat quota)


_engine_budget_lock = _rl_threading.Lock()


def _engine_budget_ok(user_id: str, depth: int) -> bool:
    """Standard/Deep runs cost extra side-model calls: cap them per user per hour."""
    if depth < ae.DEPTH_STANDARD:
        return True
    now = _rl_time.time()
    with _engine_budget_lock:
        ts = [x for x in _engine_budget.get_touch(user_id, []) if now - x < 3600]
        if len(ts) >= ENGINE_DEEP_PER_HOUR:
            _engine_budget[user_id] = ts
            return False
        ts.append(now)
        _engine_budget[user_id] = ts
        return True


def _engine_side_text(
    prompt: str, models=None, max_tokens: int = 1500, timeout: float = 15.0
):
    """One fast non-streaming side-model call (Groq gpt-oss first, OpenRouter fallback). None on failure."""
    cands = []
    gk = os.getenv("GROQ_API_KEY", "")
    if gk:
        for m in models or (
            os.getenv("ENGINE_GROQ_MODEL", "openai/gpt-oss-20b"),
            os.getenv("ENGINE_GROQ_FALLBACK", "openai/gpt-oss-120b"),
        ):
            cands.append(
                (
                    "https://api.groq.com/openai/v1/chat/completions",
                    gk,
                    m,
                    {"reasoning_effort": "low"},
                )
            )
    ok = os.getenv("OPENROUTER_API_KEY", "")
    if ok:
        cands.append(
            (
                "https://openrouter.ai/api/v1/chat/completions",
                ok,
                os.getenv("ENGINE_OR_MODEL", "openai/gpt-oss-20b:free"),
                {},
            )
        )
    for url, key, model, extra in cands:
        try:
            r = _http.post(
                url,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    "max_tokens": max_tokens,
                    **extra,
                },
                timeout=timeout,
            )
            if r.status_code != 200:
                logger.warning(f"⚠️ [ENGINE] side model {model} HTTP {r.status_code}")
                continue
            txt = ((r.json().get("choices") or [{}])[0].get("message") or {}).get(
                "content"
            ) or ""
            if txt.strip():
                return txt
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning(f"⚠️ [ENGINE] side model {model} failed: {e}")
    return None


def _engine_side_json(prompt: str):
    txt = _engine_side_text(prompt, max_tokens=1500)
    parsed = si.extract_json(txt) if txt else None
    return parsed if isinstance(parsed, dict) else None


def _engine_correct(prompt: str):
    """Corrections get the stronger side model first."""
    return _engine_side_text(
        prompt,
        models=(os.getenv("ENGINE_GROQ_FALLBACK", "openai/gpt-oss-120b"),),
        max_tokens=1800,
        timeout=25.0,
    )


def _engine_trace_writer(user_id: str):
    """Loop B input. Only called for opted-in, non-ghost users; text is PII-sanitised."""

    def _write(trace: dict) -> None:
        row = {
            "user_id": user_id,
            "depth": trace.get("depth"),
            "understanding_text": _sanitize(
                json.dumps(trace.get("understanding") or {}, ensure_ascii=False)
            )[:4000],
            "verdict_text": _sanitize(
                json.dumps(trace.get("verdict") or {}, ensure_ascii=False)
            )[:4000],
            "tools": list(trace.get("tools") or []),
            "corrected": bool(trace.get("corrected")),
            "events": list(trace.get("events") or []),
            "ms": trace.get("ms") or {},  # per-stage latency in milliseconds
        }
        threading.Thread(
            target=si._insert, args=(_supabase_admin, "loop_traces", row), daemon=True
        ).start()

    return _write


def _make_engine(
    *, user_id, prompt, effort, mode_hint, intent, ghost_mode, file_urls, learning
):
    """Returns an ae.Engine, or None => the chat behaves exactly as it did before."""
    if ENGINE_MODE not in ("shadow", "on"):
        return None
    if _ENGINE_ALLOW and user_id not in _ENGINE_ALLOW:
        return None
    if file_urls:  # v1: attachments keep the old path
        return None
    depth = ae.compute_depth(
        prompt, effort, mode_hint, ENGINE_MODE, _engine_breaker.is_open
    )
    if depth and not _engine_budget_ok(user_id, depth):
        depth = 0
    if depth == 0:
        return None
    return ae.Engine(
        prompt=prompt,
        depth=depth,
        shadow=(ENGINE_MODE == "shadow"),
        side_json=_engine_side_json,
        planner=_mcp_router_call,
        run_tool=_bansos_run_tool,
        tool_specs=BANSOS_TOOL_SPECS,
        format_result=build_tool_context,
        neutralize=_neutralize_untrusted,
        correct_fn=_engine_correct,
        breaker=_engine_breaker,
        keyword_intent_fired=(intent != "general"),
        on_trace=(
            _engine_trace_writer(user_id) if (learning and not ghost_mode) else None
        ),
    )


def mcp_stream_wrapper(inner, holder, user_id, prompt, history, enabled, engine=None):
    """Runs the MCP stage first (streaming its events live), then hands over to
    the model's own generator. A failure here never breaks the chat."""
    if (
        engine is not None
    ):  # Answer Engine pre-stage: understand + tools -> holder["ctx"] briefing
        try:
            yield from engine.pre_stage(holder, history)
        except Exception as e:
            _log_unexpected("Answer engine pre-stage (non-fatal)", e)
    if enabled and user_id:
        try:
            yield from mcp_agent_stage(user_id, prompt, history, holder)
        except Exception as e:  # GeneratorExit (client left) is not an Exception
            _log_unexpected("MCP stage (non-fatal, answering without tools)", e)
    yield from inner
