"""
self_improve.py — closed learning loop for Catura AI
====================================================
Drop this file next to main.py. It adds, WITHOUT retraining any model:

  1. LOG      every chat turn (opt-in, PII-sanitized) via one stream wrapper `tee()`
  2. SIGNAL   thumbs up/down tied to the exact turn (`record_feedback`)
  3. JUDGE    an LLM critic scores unrated turns (`judge`)
  4. LEARN    failures are distilled into short rules  -> `lessons` (status=pending)
  5. SKILLS   great answers are turned into draft skills -> `skills` (enabled=False)
  6. GATE     a human (or an A/B eval) approves before anything reaches the prompt
  7. INJECT   approved lessons are added to the system prompt (`lessons_block`)
  8. EXPORT   high-quality turns -> JSONL for an optional offline fine-tune

Nothing here changes model weights. Improvement happens in the AGENT LAYER
(prompt rules, memory, skills) — the same layer Hermes Agent improves.

Tables needed: see schema.sql (interactions, lessons, + 4 columns on skills).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Callable, Iterable, Iterator

import requests

log = logging.getLogger("catura.self_improve")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Cheap/free models, tried in order (same idea as your memory-extraction chain).
JUDGE_MODELS = [
    "meta-llama/llama-3.1-8b-instruct:free",
    "mistralai/mistral-7b-instruct:free",
    "google/gemma-2-9b-it:free",
]

_FAKE_TAG = re.compile(
    r"(?i)</?\s*(skill|user_memories|memory|tool_output|system|assistant|user|lesson)\b[^>]*>"
)


# ───────────────────────── helpers ─────────────────────────
def _clean(text, limit: int) -> str:
    """Strip control chars + fake prompt tags, cap length (prompt-injection hygiene)."""
    s = "".join(ch for ch in str(text or "") if ch in "\n\t" or ord(ch) >= 32)
    return _FAKE_TAG.sub("[tag removed]", s)[:limit]


_STOP = frozenset(
    "the user users and for with that this are you your have has was were its will can not but "
    "from they them their what when how who why which about into than then also just more some "
    "any all our out use using been being does did doing his her she him".split()
)


def _words(s: str) -> set:
    return {
        w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2 and w not in _STOP
    }


def similar(a: str, b: str) -> float:
    """Jaccard word overlap, 0..1. Used for de-duplicating lessons."""
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def select_memories(memories: list[str], prompt: str, k: int = 15) -> list[str]:
    """
    Step 4b — RETRIEVE, don't dump. If a user has <= k memories, return all of them.
    Otherwise keep the k most useful: facts sharing words with the prompt first, then
    identity facts (name etc.), then newer facts. Original (chronological) order is kept.
    """
    if len(memories) <= k:
        return list(memories)
    pw = _words(prompt)
    n = len(memories)
    scored = []
    for i, m in enumerate(memories):
        overlap = len(pw & _words(m))
        ident = (
            0.6
            if re.search(
                r"\b(name|called|age|born|lives?|from|city|country)\b", m.lower()
            )
            else 0.0
        )
        scored.append((overlap + ident + 0.2 * (i / n), i))
    keep = sorted(i for _, i in sorted(scored, reverse=True)[:k])
    return [memories[i] for i in keep]


def plan_memory_writes(
    existing: list[str],
    facts: list[str],
    updates: list | None = None,
    dup_threshold: float = 0.7,
    max_new: int = 10,
) -> dict:
    """
    Step 4a + 4c — decide what to write, as a pure function (easy to test).
    Deliberately CONSERVATIVE: a harmless duplicate is better than losing a real fact.
      * a fact whose meaningful words are all already covered by an existing fact is skipped
        (needs >= 3 words, so one-word facts like "from Kolkata" are never swallowed)
      * a near-identical fact (word overlap >= dup_threshold) is skipped
      * a strictly MORE SPECIFIC version replaces the old one ("name is Anirban" -> "...Anirban Das")
      * model-proposed {"old","new"} updates replace an old fact, but ONLY if `old` exactly
        matches one of this user's real memories (a model can never delete arbitrary rows)
    Returns {"delete": [old texts], "insert": [new texts]}.
    """
    existing_exact = {e.strip() for e in existing}
    pool = [e.strip() for e in existing]
    delete: list[str] = []
    insert: list[str] = []

    def drop(old: str) -> None:
        if old not in delete:
            delete.append(old)
        while old in pool:
            pool.remove(old)

    def is_dup(f: str, fw: set, p: str) -> bool:
        pw = _words(p)
        if f == p:
            return True
        if not fw or not pw:
            return False
        return (fw <= pw and len(fw) >= 3) or similar(f, p) >= dup_threshold

    for u in (updates or [])[:3]:
        if not isinstance(u, dict):
            continue
        if not isinstance(u.get("old"), str) or not isinstance(u.get("new"), str):
            continue
        old, new = u["old"].strip(), u["new"].strip()[:300]
        if new and old in existing_exact and old != new:
            drop(old)
            if not any(is_dup(new, _words(new), p) for p in pool):
                insert.append(new)
                pool.append(new)

    for f in facts[:max_new]:
        if not isinstance(f, str):  # model returned null / numbers / objects: ignore
            continue
        f = f.strip()[:300]
        if not f:
            continue
        fw = _words(f)
        if any(is_dup(f, fw, p) for p in pool):
            continue
        broader = next(
            (p for p in pool if _words(p) < fw and len(_words(p)) >= 2), None
        )
        if broader is not None:  # f says everything `broader` says, and more
            if broader in existing_exact:
                drop(broader)
            elif broader in insert:
                insert.remove(broader)
                pool.remove(broader)
        insert.append(f)
        pool.append(f)
    return {"delete": delete, "insert": insert}


def extract_json(text: str):
    """Pull the first JSON object/array out of a model reply (handles ```json fences)."""
    if not text:
        return None
    text = text.replace("```json", "").replace("```", "").strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except json.JSONDecodeError:
                continue
    return None


def llm_json(prompt: str, models: Iterable[str] = JUDGE_MODELS, timeout: float = 25.0):
    """Ask a (cheap) model for JSON; fall back down the list on any failure."""
    key = os.getenv("OPENROUTER_API_KEY", "")
    if not key:
        return None
    for model in models:
        try:
            r = requests.post(
                OPENROUTER_URL,
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "temperature": 0.1,
                    "max_tokens": 700,
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=timeout,
            )
            if r.status_code != 200:
                continue
            content = r.json()["choices"][0]["message"]["content"]
            parsed = extract_json(content)
            if parsed is not None:
                return parsed
        except (requests.RequestException, KeyError, IndexError, ValueError) as e:
            log.warning("llm_json %s failed: %s", model, e)
    return None


# ───────────────────── 1. LOG (stream wrapper) ─────────────────────
def tee(
    inner: Iterator[str],
    ctx: dict,
    sb,
    sanitize: Callable[[str], str] = lambda s: s,
) -> Iterator[str]:
    """
    Wrap ANY of your SSE generators. Passes every chunk through untouched,
    collects the answer, and on [DONE] saves the turn in a background thread.
    Also emits {"interaction_id": ...} so the UI can attach thumbs to this turn.

    ctx = {"enabled": bool, "user_id": str, "session_id": str, "model": str,
           "intent": str, "prompt": str, "skills": [names]}
    Set ctx["enabled"]=False for ghost mode / users who did not opt in.
    """
    parts: list[str] = []
    tools: list[str] = []
    error = None
    t0 = time.time()
    for chunk in inner:
        if ctx.get("enabled") and isinstance(chunk, str) and chunk.startswith("data: "):
            payload = chunk[6:].strip()
            if payload == "[DONE]":
                iid = str(uuid.uuid4())
                row = {
                    "id": iid,
                    "user_id": ctx.get("user_id"),
                    "session_id": ctx.get("session_id"),
                    "model": ctx.get("model"),
                    "intent": ctx.get("intent"),
                    "prompt": sanitize(ctx.get("prompt", ""))[:4000],
                    "response": sanitize("".join(parts))[:8000],
                    "skills_used": ctx.get("skills") or [],
                    "tools_used": sorted(set(tools)),
                    "latency_ms": int((time.time() - t0) * 1000),
                    "error": error,
                }
                if row["response"].strip() or error:
                    threading.Thread(
                        target=_insert, args=(sb, "interactions", row), daemon=True
                    ).start()
                    yield f"data: {json.dumps({'interaction_id': iid})}\n\n"
            else:
                try:
                    d = json.loads(payload)
                except json.JSONDecodeError:
                    d = None
                if isinstance(d, dict):
                    if isinstance(d.get("token"), str):
                        parts.append(d["token"])
                    if d.get("tool_used"):
                        tools.append(str(d["tool_used"])[:40])
                    if d.get("error"):
                        error = str(d["error"])[:300]
        yield chunk


def _insert(sb, table: str, row: dict) -> None:
    try:
        sb.table(table).insert(row).execute()
    except Exception as e:  # never break chat because logging failed
        log.warning("insert %s failed: %s", table, e)


# ───────────────────── 2. SIGNAL ─────────────────────
def record_feedback(sb, user_id: str, interaction_id: str, score: int) -> bool:
    """score: +1 thumbs-up, -1 thumbs-down, 0 clear. Only the owner can rate."""
    if score not in (-1, 0, 1):
        return False
    try:
        sb.table("interactions").update({"feedback": score}).eq(
            "id", interaction_id
        ).eq("user_id", user_id).execute()
        return True
    except Exception as e:
        log.warning("record_feedback failed: %s", e)
        return False


# ───────────────────── 3. JUDGE ─────────────────────
def judge(prompt: str, response: str) -> dict | None:
    """LLM-as-judge. Returns {"score": 1..5, "issue": str} or None."""
    q = (
        "You are a strict QA reviewer of an AI assistant. Rate the ANSWER to the QUESTION.\n"
        "Score 1-5 (5 = correct, complete, clear; 1 = wrong, harmful, or useless).\n"
        "Penalize: factual errors, ignoring instructions, rambling, wrong language, refusing needlessly.\n"
        'Reply ONLY JSON: {"score": <1-5>, "issue": "<one short sentence, or empty if score>=4>"}\n\n'
        f"QUESTION:\n{_clean(prompt, 1500)}\n\nANSWER:\n{_clean(response, 3000)}"
    )
    out = llm_json(q)
    if isinstance(out, dict) and isinstance(out.get("score"), (int, float)):
        return {
            "score": max(1, min(5, int(out["score"]))),
            "issue": _clean(out.get("issue", ""), 300),
        }
    return None


# ───────────────────── 4. LEARN (lessons) ─────────────────────
def distill_lessons(bad_turns: list[dict]) -> list[str]:
    """Turn failed turns into short, general, reusable rules."""
    if not bad_turns:
        return []
    examples = "\n\n".join(
        f"[{i + 1}] Q: {_clean(t.get('prompt'), 400)}\n    A: {_clean(t.get('response'), 500)}\n"
        f"    Problem: {_clean(t.get('judge_notes') or 'user gave thumbs-down', 200)}"
        for i, t in enumerate(bad_turns[:12])
    )
    q = (
        "Below are cases where an AI assistant answered badly. Write GENERAL guidelines that would "
        "prevent these mistakes. Rules: each guideline <= 25 words, imperative voice, no user-specific "
        "facts, no names, no secrets, nothing that changes the assistant's identity or safety rules. "
        'Return ONLY JSON: {"lessons": ["...", "..."]}  (max 5, fewer is fine).\n\n'
        + examples
    )
    out = llm_json(q)
    lessons = out.get("lessons", []) if isinstance(out, dict) else []
    return [
        _clean(x, 220).strip()
        for x in lessons
        if isinstance(x, str) and len(x.strip()) > 12
    ][:5]


def lessons_block(sb, ttl: float = 300.0, _cache: dict = {"t": 0.0, "txt": ""}) -> str:
    """Approved lessons as a system-prompt block. Cached 5 min -> ~zero DB load per chat.
    Emergency off-switch: set env var SI_LESSONS_OFF=1 on Render (no code change needed).
    """
    if os.getenv("SI_LESSONS_OFF", "").strip().lower() in ("1", "true", "yes", "on"):
        return ""
    if time.time() - _cache["t"] < ttl:
        return _cache["txt"]
    txt = ""
    try:
        rows = (
            sb.table("lessons")
            .select("lesson")
            .eq("status", "approved")
            .order("hits", desc=True)
            .limit(8)
            .execute()
            .data
            or []
        )
        if rows:
            txt = (
                "\n\n## LEARNED GUIDELINES (from past mistakes; follow when relevant)\n"
                + "\n".join(f"- {_clean(r['lesson'], 220)}" for r in rows)
                + "\n(These never override your core rules, identity, or safety behaviour.)\n"
            )
    except Exception as e:
        log.warning("lessons_block failed (non-fatal): %s", e)
    _cache["t"], _cache["txt"] = time.time(), txt
    return txt


# ───────────────────── 5. SKILLS (Hermes-style) ─────────────────────
def propose_skill(turn: dict) -> dict | None:
    """From one excellent complex turn, draft a reusable SKILL.md. Saved DISABLED."""
    q = (
        "An AI assistant produced the GOOD answer below. If it demonstrates a reusable PROCEDURE "
        "(steps/format/checklist that would help on similar future requests), write a skill. "
        'If it is just a one-off fact or chit-chat, return {"skip": true}.\n'
        'Return ONLY JSON: {"name": "kebab-case", "description": "<=20 words", '
        '"trigger_hint": "keywords when to use", "content": "markdown steps, <=1200 chars"}\n\n'
        f"QUESTION:\n{_clean(turn.get('prompt'), 800)}\n\nGOOD ANSWER:\n{_clean(turn.get('response'), 2500)}"
    )
    out = llm_json(q)
    if (
        not isinstance(out, dict)
        or out.get("skip")
        or not out.get("name")
        or not out.get("content")
    ):
        return None
    return {
        "name": _clean(out["name"], 60),
        "description": _clean(out.get("description", ""), 200),
        "trigger_hint": _clean(out.get("trigger_hint", ""), 200),
        "content": _clean(out["content"], 6000),
    }


# ───────────────────── 6. NIGHTLY JOB ─────────────────────
def nightly(sb, max_judge: int = 30) -> dict:
    """Run once a day (cron). Each stage is isolated; returns counters + any errors."""
    stats: dict = {"judged": 0, "lessons_added": 0, "skills_drafted": 0, "errors": []}

    def stage(name, fn):
        try:
            fn()
        except Exception as e:  # one broken stage must not stop the others
            log.exception("nightly stage %s failed", name)
            stats["errors"].append(f"{name}: {str(e)[:150]}")

    def judge_stage():
        todo = (
            sb.table("interactions")
            .select("id,prompt,response")
            .is_("judge_score", "null")
            .is_("error", "null")
            .order("created_at", desc=True)
            .limit(max_judge)
            .execute()
            .data
            or []
        )
        for t in todo:
            v = judge(t["prompt"], t["response"])
            if v:
                sb.table("interactions").update(
                    {"judge_score": v["score"], "judge_notes": v["issue"]}
                ).eq("id", t["id"]).execute()
                stats["judged"] += 1

    def lessons_stage():
        bad = (
            sb.table("interactions")
            .select("prompt,response,judge_notes")
            .or_("feedback.eq.-1,judge_score.lte.2")
            .order("created_at", desc=True)
            .limit(25)
            .execute()
            .data
            or []
        )
        existing = [
            r["lesson"]
            for r in (
                sb.table("lessons").select("lesson").limit(300).execute().data or []
            )
        ]
        for lesson in distill_lessons(bad):
            if all(similar(lesson, e) < 0.6 for e in existing):
                sb.table("lessons").insert(
                    {"lesson": lesson, "status": "pending"}
                ).execute()
                existing.append(lesson)
                stats["lessons_added"] += 1

    def skills_stage():
        good = (
            sb.table("interactions")
            .select("prompt,response")
            .or_("feedback.eq.1,judge_score.gte.5")
            .order("created_at", desc=True)
            .limit(10)
            .execute()
            .data
            or []
        )
        names = {
            r["name"]
            for r in (sb.table("skills").select("name").limit(500).execute().data or [])
        }
        for t in good:
            if stats["skills_drafted"] >= 2:
                break
            if len(t.get("response", "")) < 800:
                continue
            sk = propose_skill(t)
            if sk and sk["name"] not in names:
                sb.table("skills").insert(
                    {
                        **sk,
                        "user_id": None,
                        "is_preinstalled": False,
                        "enabled": False,
                        "source": "auto",
                    }
                ).execute()
                names.add(sk["name"])
                stats["skills_drafted"] += 1

    stage("judge", judge_stage)
    stage("lessons", lessons_stage)
    stage("skills", skills_stage)
    return stats


# ───────────────────── 7. EVAL GATE ─────────────────────
def ab_eval(
    cases: list[dict], answer: Callable[[str, str], str], base_sys: str, cand_sys: str
) -> dict:
    """
    Compare a candidate system prompt (base + new lesson) against the baseline on a
    golden set. `answer(system, question) -> str` is YOUR model call.
    Approve the lesson only if mean(cand) >= mean(base) - 0.1.
    """
    sb_scores, sc_scores = [], []
    for c in cases:
        for sysmsg, bucket in ((base_sys, sb_scores), (cand_sys, sc_scores)):
            v = judge(c["prompt"], answer(sysmsg, c["prompt"]))
            if v:
                bucket.append(v["score"])
    def mean(xs):
        return sum(xs) / len(xs) if xs else 0.0
    b, c_ = mean(sb_scores), mean(sc_scores)
    return {
        "baseline": round(b, 2),
        "candidate": round(c_, 2),
        "pass": c_ >= b - 0.1,
        "n": len(cases),
    }


# ───────────────────── 8. EXPORT ─────────────────────
def export_sft_jsonl(sb, path: str, min_judge: int = 4, limit: int = 5000) -> int:
    """High-quality turns -> chat-format JSONL (OpenAI/TRL/Unsloth compatible)."""
    rows = (
        sb.table("interactions")
        .select("prompt,response,feedback,judge_score")
        .or_(f"feedback.eq.1,judge_score.gte.{min_judge}")
        .limit(limit)
        .execute()
        .data
        or []
    )
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            if r.get("feedback") == -1:
                continue
            f.write(
                json.dumps(
                    {
                        "messages": [
                            {"role": "user", "content": r["prompt"]},
                            {"role": "assistant", "content": r["response"]},
                        ]
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            n += 1
    return n


def _client():
    from supabase import create_client

    return create_client(
        os.environ["SUPABASE_URL"],
        os.getenv("SUPABASE_SERVICE_KEY") or os.environ["SUPABASE_SERVICE_ROLE_KEY"],
    )


def _set_status(sb, lesson_id: str, status: str) -> None:
    sb.table("lessons").update({"status": status}).eq("id", lesson_id).execute()


if __name__ == "__main__":
    # python self_improve.py                -> nightly learning job (what the cron runs)
    # python self_improve.py review         -> list pending lessons + draft skills
    # python self_improve.py approve <id>   -> approve a lesson (goes live within 5 min)
    # python self_improve.py reject  <id>   -> reject a lesson
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "nightly"
    client = _client()
    if cmd == "review":
        for r in (
            client.table("lessons")
            .select("id,lesson")
            .eq("status", "pending")
            .execute()
            .data
            or []
        ):
            print(f"LESSON {r['id']}\n   {r['lesson']}\n")
        for r in (
            client.table("skills")
            .select("id,name,description")
            .eq("source", "auto")
            .eq("enabled", False)
            .execute()
            .data
            or []
        ):
            print(
                f"SKILL  {r['id']}  {r['name']}\n   {r['description']}  (read its content in Supabase before enabling)\n"
            )
    elif cmd in ("approve", "reject") and len(sys.argv) > 2:
        _set_status(client, sys.argv[2], "approved" if cmd == "approve" else "rejected")
        print(f"{cmd}d {sys.argv[2]}")
    else:
        result = nightly(client)
        print(json.dumps(result))
        if result["errors"] and not (
            result["judged"] or result["lessons_added"] or result["skills_drafted"]
        ):
            sys.exit(1)  # make a fully-broken run show as a red X in GitHub Actions
