"""api.skills (split from the original main.py)."""

from fastapi import Request, Depends, HTTPException
from fastapi.responses import JSONResponse
from datetime import datetime, timezone
from app.services.mcp.client import (
    SkillInstallRequest,
    SkillToggleRequest,
    _resolve_owner,
)
from app.utils.url_safety import (
    _client_safe_error,
    _get_allowed_skill_hosts,
    _safe_httpx_get,
)
from app.core.security import (
    _db,
    require_auth,
)
from app.core.config import (
    _log_unexpected,
)
from app.services.skills import (
    _parse_skill_md,
    _slugify,
)
from app.core.application import (
    _supabase_admin,
    limiter,
)
from app.services.files import (
    app,
)


@app.post("/api/skills/install")
@limiter.limit("10/minute")
async def install_skill(
    request: Request, req: SkillInstallRequest, auth: dict = Depends(require_auth)
):
    """
    Installs a skill from a URL. Supports:
      - Direct raw SKILL.md links (raw.githubusercontent.com/.../SKILL.md)
      - GitHub blob links (auto-converted to raw)
    """
    try:
        user_id = _resolve_owner(auth, req.user_id)
        url = req.source_url.strip()
        if not url:
            return JSONResponse(
                {"ok": False, "error": "Missing source_url"}, status_code=400
            )

        # Convert github.com/.../blob/... links to raw links automatically
        fetch_url = url
        if "github.com" in url and "/blob/" in url:
            fetch_url = url.replace("github.com", "raw.githubusercontent.com").replace(
                "/blob/", "/"
            )

        # SSRF guard: only ever fetch from GitHub (raw or blob), reject
        # private/internal IPs, and re-validate every redirect hop by hand
        # instead of following redirects blindly.
        resp, err = await _safe_httpx_get(
            fetch_url, allowed_hosts=_get_allowed_skill_hosts(), timeout=15.0
        )
        if resp is None:
            return JSONResponse(
                {"ok": False, "error": err or "Could not fetch skill. Check the link."},
                status_code=400,
            )
        if resp.status_code != 200:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Could not fetch skill (HTTP {resp.status_code}). Check the link.",
                },
                status_code=400,
            )
        raw_content = resp.text

        if len(raw_content.strip()) < 10:
            return JSONResponse(
                {"ok": False, "error": "Fetched file is empty or invalid."},
                status_code=400,
            )

        fallback_name = (
            url.rstrip("/").split("/")[-1].replace(".md", "").replace("-", " ").title()
        )
        parsed = _parse_skill_md(raw_content, fallback_name=fallback_name)

        row = {
            "user_id": user_id,
            "name": parsed["name"][:120],
            "slug": _slugify(parsed["name"]),
            "description": parsed["description"][:500],
            "trigger_hint": parsed["trigger_hint"][:300],
            "content": parsed["content"][:20000],  # sane cap to protect prompt size
            "source_url": url,
            "is_preinstalled": False,
            "enabled": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        result = await _db(
            lambda: _supabase_admin.table("skills").insert(row).execute()
        )
        return JSONResponse(
            {"ok": True, "skill": result.data[0] if result.data else row}
        )

    except HTTPException:
        raise
    except Exception as e:
        _log_unexpected("Skills install", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Skills install")},
            status_code=500,
        )


@app.get("/api/skills/list")
@limiter.limit("30/minute")
async def list_skills(request: Request, auth: dict = Depends(require_auth)):
    try:
        user_id = auth["user_id"]

        def _load():
            own = (
                _supabase_admin.table("skills")
                .select(
                    "id, name, slug, description, trigger_hint, source_url, is_preinstalled, enabled, created_at"
                )
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .execute()
            )
            preinstalled = (
                _supabase_admin.table("skills")
                .select(
                    "id, name, slug, description, trigger_hint, source_url, is_preinstalled, enabled, created_at"
                )
                .is_("user_id", "null")
                .eq("is_preinstalled", True)
                .execute()
            )
            return (own.data or []) + (preinstalled.data or [])

        skills = await _db(_load)
        return JSONResponse({"ok": True, "skills": skills})
    except Exception as e:
        _log_unexpected("Skills list", e)
        return JSONResponse({"ok": False, "skills": []})


@app.post("/api/skills/toggle")
@limiter.limit("30/minute")
async def toggle_skill(
    request: Request, req: SkillToggleRequest, auth: dict = Depends(require_auth)
):
    try:
        user_id = auth["user_id"]
        await _db(
            lambda: _supabase_admin.table("skills")
            .update({"enabled": req.enabled})
            .eq("id", req.skill_id)
            .eq("user_id", user_id)
            .execute()
        )
        return JSONResponse({"ok": True})
    except Exception as e:
        _log_unexpected("Skills toggle", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Skills toggle")},
            status_code=500,
        )


@app.delete("/api/skills/delete")
@limiter.limit("10/minute")
async def delete_skill(request: Request, id: str, auth: dict = Depends(require_auth)):
    try:
        user_id = auth["user_id"]
        await _db(
            lambda: _supabase_admin.table("skills")
            .delete()
            .eq("id", id)
            .eq("user_id", user_id)
            .execute()
        )
        return JSONResponse({"ok": True})
    except Exception as e:
        _log_unexpected("Skills delete", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Skills delete")},
            status_code=500,
        )
