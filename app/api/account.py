"""api.account (split from the original main.py)."""
from fastapi import Request, Depends
from fastapi.responses import JSONResponse
import os
from app.core.config import (
    SUPABASE_URL,
    _http,
    _log_unexpected,
    logger,
)
from app.utils.url_safety import (
    _client_safe_error,
)
from app.core.security import (
    _db,
    require_auth,
    user_memory,
)
from app.core.application import (
    _supabase_admin,
    limiter,
    supabase,
)
from app.services.files import (
    app,
)


# ============================================================
# ✅ DELETE ACCOUNT ENDPOINT
# Deletes the user from Supabase using the Admin API.
# The session cookie identifies who is making the request.
# ============================================================
# Tables whose rows belong to a user and must go when the account goes
# (the service-role client bypasses RLS, so this works regardless of policies).
_ACCOUNT_PURGE_TABLES = (
    ("messages", "user_id"),
    ("chat_sessions", "user_id"),
    ("shared_chats", "owner_id"),
    ("user_memories", "user_id"),
    ("user_settings", "user_id"),
    ("skills", "user_id"),
    ("connectors", "user_id"),
    ("interactions", "user_id"),  # answers saved for self-improvement (opt-in)
)


def _drop_server_session(user_id: str) -> None:
    """Forget every in-memory chat buffer that belongs to this user."""
    prefix = f"{user_id}:"
    for k in [k for k in list(user_memory.keys()) if str(k).startswith(prefix)]:
        user_memory.pop(k, None)


@app.post("/api/session/clear")
@limiter.limit("30/minute")
async def clear_server_session(request: Request, auth: dict = Depends(require_auth)):
    """Called by the frontend on logout: drops this user's server-side chat
    buffers and expires the (HttpOnly) session cookie, which JS cannot clear."""
    _drop_server_session(auth["user_id"])
    resp = JSONResponse({"ok": True})
    resp.headers["Set-Cookie"] = (
        "session_id=; Path=/; SameSite=Strict; Max-Age=0; Secure; HttpOnly"
    )
    return resp


@app.post("/delete_account")
@limiter.limit("5/minute")
async def delete_account(request: Request):
    """
    Deletes the authenticated user's Supabase account.
    Requires SUPABASE_SERVICE_KEY (service_role key — keep secret, server-only).
    """
    try:
        # Get the user's JWT from the Authorization header or cookie
        auth_header = request.headers.get("Authorization", "")
        token = auth_header.replace("Bearer ", "").strip()

        if not token:
            return JSONResponse({"error": "Not authenticated"}, status_code=401)

        # Verify the token and get the user ID using the regular client
        try:
            user_resp = await _db(supabase.auth.get_user, token)
            user_id = user_resp.user.id
        except Exception as e:
            # Any failure validating the token here means "not authenticated" —
            # gotrue doesn't expose a stable exception type across versions.
            logger.info(f"[DELETE_ACCOUNT] Auth verification failed: {e}")
            return JSONResponse(
                {"error": "Auth verification failed. Please sign in again."},
                status_code=401,
            )

        if not user_id:
            return JSONResponse({"error": "Could not identify user"}, status_code=401)

        # Use the Admin API (requires service_role key) to hard-delete the user
        service_key = os.getenv("SUPABASE_SERVICE_KEY", "")
        if not service_key:
            return JSONResponse(
                {
                    "error": "Account deletion is not configured yet. Please contact support."
                },
                status_code=501,
            )

        # Purge user-owned rows first (incl. shared-chat snapshots, memories,
        # settings, skills, connectors). Best-effort per table: a table that
        # doesn't exist or a transient error must not block the deletion itself.
        for _tbl, _col in _ACCOUNT_PURGE_TABLES:
            try:
                await _db(
                    lambda t=_tbl, c=_col: _supabase_admin.table(t)
                    .delete()
                    .eq(c, user_id)
                    .execute()
                )
            except Exception as e:
                logger.warning(
                    f"[DELETE_ACCOUNT] purge of '{_tbl}' failed (non-fatal): {e}"
                )
        _drop_server_session(str(user_id))

        admin_resp = await _db(
            _http.delete,
            f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}",
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Content-Type": "application/json",
            },
            timeout=10,
        )

        if admin_resp.status_code in (200, 204):
            logger.info(f"✅ [DELETE_ACCOUNT] User {user_id} deleted successfully")
            return JSONResponse(
                {"success": True, "message": "Account deleted successfully"}
            )
        else:
            err = admin_resp.json().get("message", f"HTTP {admin_resp.status_code}")
            logger.error(f"❌ [DELETE_ACCOUNT] Failed for {user_id}: {err}")
            return JSONResponse({"error": err}, status_code=admin_resp.status_code)

    except Exception as e:
        _log_unexpected("DELETE_ACCOUNT", e)
        return JSONResponse(
            {"error": _client_safe_error(e, "DELETE_ACCOUNT")}, status_code=500
        )


# ============================================================
# ✅ HELPER: Call OpenRouter with streaming
# ============================================================
# ── Handoff continuation instruction ──────────────────────────────────────────
# Used whenever a reply got cut off (hit max_tokens / stream broke) and we're
# handing off to another leg — same model or a different one in the pool.
# Without this, the next leg only sees a stray "assistant" message sitting in
# history and has no reason not to just start a brand-new answer from
# scratch — which is what produced the "restart/loop" behavior. This message
# is appended as the LAST turn (role=user) so it works reliably across every
# backend/model regardless of whether they special-case a trailing assistant
# turn.
HANDOFF_CONTINUE_PROMPT = (
    "Your previous response was cut off before it finished. "
    "Continue EXACTLY from the point it stopped — do not repeat any text you "
    "already wrote, do not restart the file/answer, do not add any preamble, "
    "explanation, apology, or markdown code fences at the resume point. "
    "Resume mid-content as if there had been no interruption at all, and "
    "keep going until the entire response (e.g. the full HTML file) is "
    "completely finished."
)
