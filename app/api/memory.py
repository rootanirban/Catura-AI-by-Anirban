"""api.memory (split from the original main.py)."""

from fastapi import Request, Depends, HTTPException
from fastapi.responses import JSONResponse
import os
import json
from datetime import datetime, timezone
from app.services.answering import self_improve as si
from app.services.mcp.client import (
    MemoryClearRequest,
    MemoryExtractRequest,
    MemorySaveRequest,
    _resolve_owner,
)
from app.utils.url_safety import (
    _client_safe_error,
)
from app.core.security import (
    _db,
    require_auth,
)
from app.services.skills import (
    _load_user_memory_texts,
)
from app.core.config import (
    _log_unexpected,
    logger,
)
from app.core.application import (
    _supabase_admin,
    limiter,
)
from app.services.files import (
    app,
)


@app.post("/api/memory/save")
@limiter.limit("10/minute")
async def save_memory(
    request: Request, req: MemorySaveRequest, auth: dict = Depends(require_auth)
):
    try:
        user_id = _resolve_owner(auth, req.user_id)
        if not req.memory_text.strip():
            return JSONResponse(
                {"ok": False, "error": "Missing fields"}, status_code=400
            )
        await _db(
            lambda: _supabase_admin.table("user_memories")
            .insert(
                {
                    "user_id": user_id,
                    "memory_text": req.memory_text.strip()[:500],
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .execute()
        )
        return JSONResponse({"ok": True})
    except HTTPException:
        raise
    except Exception as e:
        _log_unexpected("Memory save", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Memory save")},
            status_code=500,
        )


@app.get("/api/memory/load")
@limiter.limit("10/minute")
async def load_memory(request: Request, auth: dict = Depends(require_auth)):
    try:
        user_id = auth["user_id"]
        result = await _db(
            lambda: _supabase_admin.table("user_memories")
            .select("id, memory_text, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=False)
            .limit(100)
            .execute()
        )
        return JSONResponse({"ok": True, "memories": result.data or []})
    except Exception as e:
        _log_unexpected("Memory load", e)
        return JSONResponse({"ok": False, "memories": []})


@app.delete("/api/memory/clear")
@limiter.limit("10/minute")
async def clear_memory(
    request: Request, req: MemoryClearRequest, auth: dict = Depends(require_auth)
):
    try:
        user_id = _resolve_owner(auth, req.user_id)
        await _db(
            lambda: _supabase_admin.table("user_memories")
            .delete()
            .eq("user_id", user_id)
            .execute()
        )
        return JSONResponse({"ok": True})
    except HTTPException:
        raise
    except Exception as e:
        _log_unexpected("Memory clear", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Memory clear")},
            status_code=500,
        )


@app.delete("/api/memory/delete-one")
@limiter.limit("10/minute")
async def delete_one_memory(
    request: Request, id: str, auth: dict = Depends(require_auth)
):
    try:
        user_id = auth["user_id"]
        await _db(
            lambda: _supabase_admin.table("user_memories")
            .delete()
            .eq("id", id)
            .eq("user_id", user_id)
            .execute()
        )
        return JSONResponse({"ok": True})
    except Exception as e:
        _log_unexpected("Memory delete-one", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Memory delete-one")},
            status_code=500,
        )


@app.post("/api/memory/extract")
@limiter.limit("10/minute")
async def extract_and_save_memory(
    request: Request, req: MemoryExtractRequest, auth: dict = Depends(require_auth)
):
    """AI-powered: extract personal facts from a message, save new ones to Supabase."""
    try:
        user_id = _resolve_owner(auth, req.user_id)
        if not req.message.strip():
            return JSONResponse({"ok": False, "facts": []})

        existing_str = (
            "\n".join(f"- {m}" for m in req.existing_memories[:30])
            if req.existing_memories
            else "None yet."
        )

        extraction_prompt = (
            "You are a personal memory extraction assistant for an AI chat app.\n"
            "Your ONLY job: read the user message below and extract personal facts as JSON.\n\n"
            f'User message: "{req.message}"\n\n'
            f"Already known (DO NOT repeat these):\n{existing_str}\n\n"
            "Extract ALL that apply: name, age, location/city/country, job/profession, "
            "education/course/year/semester, hobbies, interests, preferences, goals, dreams, "
            "skills, languages, relationships, schedule, subjects studied, projects.\n\n"
            "STRICT RULES:\n"
            "- Only extract facts EXPLICITLY stated — never infer or assume\n"
            "- Write each fact as: 'The user [fact]' e.g. 'The user's name is Anirban Das'\n"
            "- 'my name is X' → 'The user's name is X'\n"
            "- 'I study BCA' → 'The user studies BCA'\n"
            "- 'I am from Kolkata' → 'The user is from Kolkata'\n"
            "- Return empty list if zero personal facts\n"
            "- Output ONLY raw JSON — no markdown, no backticks, no explanation\n"
            "- If a new fact CORRECTS or UPDATES one listed in 'Already known' (e.g. the user "
            'moved city), put it in "updates" as {"old": "<exact old text>", "new": "<new fact>"} '
            'instead of "facts". Otherwise leave "updates" empty.\n'
            'REQUIRED FORMAT (nothing else): {"facts": ["fact1"], "updates": [{"old": "...", "new": "..."}]}\n'
        )

        api_key = os.getenv("OPENROUTER_API_KEY", "")
        if not api_key:
            return JSONResponse({"ok": False, "facts": []})

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://catura.duckdns.org",
        }

        # Model fallback chain — try in order until one succeeds
        # Primary: a reliable small model; fallbacks in case of rate limit or empty response
        EXTRACTION_MODELS = [
            "particle-ai/particle-1:free",
            "meta-llama/llama-3.1-8b-instruct:free",
            "mistralai/mistral-7b-instruct:free",
            "inclusionai/ling-3.0-flash-fin:free",
            "google/gemma-2-9b-it:free",
        ]

        import httpx as _httpx

        text = None
        for model_name in EXTRACTION_MODELS:
            payload = {
                "model": model_name,
                "max_tokens": 300,
                "temperature": 0.1,
                "messages": [{"role": "user", "content": extraction_prompt}],
            }
            try:
                async with _httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.post(
                        "https://openrouter.ai/api/v1/chat/completions",
                        headers=headers,
                        json=payload,
                    )
                if r.status_code == 200:
                    raw = r.json()
                    candidate = (
                        raw.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", "")
                        .strip()
                    )
                    candidate = (
                        candidate.replace("```json", "").replace("```", "").strip()
                    )
                    if candidate and "{" in candidate:
                        text = candidate
                        logger.info(f"🧠 [Memory] extraction model used: {model_name}")
                        break
                    else:
                        logger.warning(
                            f"⚠️ [Memory] {model_name} returned empty/bad content, trying next"
                        )
                else:
                    logger.warning(
                        f"⚠️ [Memory] {model_name} HTTP {r.status_code}, trying next"
                    )
            except _httpx.HTTPError as model_err:
                logger.warning(
                    f"⚠️ [Memory] {model_name} network error: {model_err}, trying next"
                )
            except Exception as model_err:
                _log_unexpected(f"Memory extraction model {model_name}", model_err)

        if not text:
            logger.error("❌ [Memory] all extraction models failed")
            return JSONResponse({"ok": False, "facts": []})

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            # Try to salvage a partial JSON response
            import re as _re_mem

            match = _re_mem.search(r'\{.*?"facts".*?\].*?\}', text, _re_mem.DOTALL)
            if match:
                try:
                    parsed = json.loads(match.group())
                except json.JSONDecodeError:
                    logger.error(f"❌ [Memory] AI returned invalid JSON: {text[:200]}")
                    return JSONResponse({"ok": False, "facts": []})
            else:
                logger.error(f"❌ [Memory] AI returned invalid JSON: {text[:200]}")
                return JSONResponse({"ok": False, "facts": []})
        facts = parsed.get("facts", [])
        if not isinstance(facts, list):
            return JSONResponse({"ok": False, "facts": []})
        updates = parsed.get("updates", [])
        if not isinstance(updates, list):
            updates = []

        # Self-improve Step 4: skip near-duplicates, and let a corrected / more specific
        # fact replace the old one. A model can only replace a memory that EXACTLY matches
        # one of this user's own saved memories, so it can never delete arbitrary rows.
        existing_db = await _load_user_memory_texts(user_id)
        plan = si.plan_memory_writes(existing_db, facts, updates)

        def _save_facts():
            saved = []
            for fact in plan["insert"]:
                try:
                    _supabase_admin.table("user_memories").insert(
                        {
                            "user_id": user_id,
                            "memory_text": fact,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ).execute()
                    saved.append(fact)
                except Exception as save_err:
                    # supabase-py doesn't expose a narrow, stable exception
                    # type for insert failures, so this stays broad — but a
                    # failed save is unusual enough to warrant a traceback.
                    _log_unexpected(
                        f"Memory save in extract (fact={fact[:40]!r})", save_err
                    )
            if saved:  # only remove outdated facts once their replacement is stored
                for old in plan["delete"]:
                    try:
                        _supabase_admin.table("user_memories").delete().eq(
                            "user_id", user_id
                        ).eq("memory_text", old).execute()
                    except Exception as del_err:
                        _log_unexpected(
                            f"Memory replace in extract (old={old[:40]!r})", del_err
                        )
            return saved

        saved_facts = await _db(_save_facts)

        logger.info(f"🧠 [Memory] extracted {len(saved_facts)} facts for {user_id[:8]}")
        return JSONResponse(
            {
                "ok": True,
                "facts": saved_facts,
                "replaced": plan["delete"] if saved_facts else [],
            }
        )

    except Exception as e:
        _log_unexpected("Memory extract", e)
        return JSONResponse({"ok": False, "facts": []})


# ── Guaranteed direct save — no AI, no models, just write to Supabase ────────
@app.post("/api/memory/save-direct")
@limiter.limit("10/minute")
async def save_memory_direct(
    request: Request, req: MemorySaveRequest, auth: dict = Depends(require_auth)
):
    """Saves a fact directly to Supabase — used as frontend fallback when AI extraction fails."""
    try:
        # user_id is NEVER taken from the client body for this endpoint — the field is
        # accepted only for schema compatibility and is fully ignored. Always use the
        # authenticated identity so a forged user_id can't poison another user's AI context.
        user_id = auth["user_id"]
        if not req.memory_text.strip():
            return JSONResponse({"ok": False})
        fact = req.memory_text.strip()[:500]
        # Self-improve Step 4: don't store the same fact twice
        _known = await _load_user_memory_texts(user_id)
        if not si.plan_memory_writes(_known, [fact])["insert"]:
            return JSONResponse({"ok": True, "fact": fact, "duplicate": True})
        await _db(
            lambda: _supabase_admin.table("user_memories")
            .insert(
                {
                    "user_id": user_id,
                    "memory_text": fact,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .execute()
        )
        logger.info(f"🧠 [Memory] direct-saved: {len(fact)} chars for {user_id[:8]}")
        return JSONResponse({"ok": True, "fact": fact})
    except HTTPException:
        raise
    except Exception as e:
        _log_unexpected("Memory direct-save", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Memory direct-save")},
            status_code=500,
        )
