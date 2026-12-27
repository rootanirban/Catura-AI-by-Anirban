"""api.connectors (split from the original main.py)."""

from fastapi import Request, Depends, HTTPException
from fastapi.responses import JSONResponse
import requests
import anyio
import uuid
import json
import re
from urllib.parse import urlparse
from datetime import datetime, timezone
from html import escape as _html_escape
from pydantic import BaseModel as _MemBaseModel
from app.core.security import (
    APP_URL,
    _db,
    require_auth,
)
from app.services.mcp.client import (
    ConnectorBuiltinConnectRequest,
    ConnectorIdRequest,
    McpClient,
    McpDiscoverRequest,
    McpError,
    McpFinalizeRequest,
    _BUILTIN_CONNECTORS,
    _builtin_client,
    _connector_public_row,
    _connector_token,
    _decrypt_secret,
    _encrypt_secret,
    _mcp_clean_tools,
    _mcp_validate_token,
)
from app.utils.url_safety import (
    _MCPBlocked,
    _client_safe_error,
    _resolve_public_https_url,
)
from app.services.mcp.builtin import (
    _gmail_imap_verify,
)
from app.core.config import (
    _http,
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


@app.get("/api/connectors/list")
@limiter.limit("30/minute")
async def list_connectors(request: Request, auth: dict = Depends(require_auth)):
    """
    Returns the full connector list the settings UI renders: the 4 built-in
    providers (status pulled from the user's row if they've connected one)
    plus every custom MCP connector the user has added.
    """
    try:
        user_id = auth["user_id"]

        def _load():
            return (
                _supabase_admin.table("connectors")
                .select(
                    "id, name, provider, type, mcp_url, status, tools, enabled_tools, created_at"
                )
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .execute()
            )

        rows = (await _db(_load)).data or []
        by_provider = {
            r["provider"]: r
            for r in rows
            if r.get("type") == "builtin" and r.get("provider")
        }
        custom_rows = [
            r
            for r in rows
            if r.get("type") == "custom" and r.get("status") != "pending"
        ]

        popular = []
        for provider, meta in _BUILTIN_CONNECTORS.items():
            existing = by_provider.get(provider)
            popular.append(
                {
                    "id": existing["id"] if existing else None,
                    "provider": provider,
                    "name": meta["name"],
                    "icon": meta["icon"],
                    "type": "builtin",
                    "status": existing["status"] if existing else "not_connected",
                    "configured": bool(_builtin_client(meta)[0]),
                    "token_supported": provider in _TOKEN_PROVIDERS,
                }
            )

        custom = [_connector_public_row(r) for r in custom_rows]
        return JSONResponse({"ok": True, "popular": popular, "custom": custom})
    except Exception as e:
        _log_unexpected("Connectors list", e)
        return JSONResponse({"ok": False, "popular": [], "custom": []})


def _mcp_discover_sync(user_id: str, req: McpDiscoverRequest):
    sb = _supabase_admin
    token, terr = _mcp_validate_token(req.api_token)
    if terr:
        return 400, {"ok": False, "error": terr}

    row = None
    if req.connector_id:
        found = (
            sb.table("connectors")
            .select("*")
            .eq("id", req.connector_id)
            .eq("user_id", user_id)
            .eq("type", "custom")
            .limit(1)
            .execute()
            .data
        )
        if not found:
            return 404, {"ok": False, "error": "Connector not found."}
        row = found[0]
        name, url = row["name"], row["mcp_url"]
        if not token:  # reconnect without typing a new token → keep the stored one
            token = _decrypt_secret(row.get("access_token")) or ""
    else:
        name = (req.name or "").strip()[:120]
        url = (req.mcp_url or "").strip()
        if not name:
            return 400, {"ok": False, "error": "Name is required."}
        if not url or urlparse(url).scheme != "https":
            return 400, {
                "ok": False,
                "error": "MCP server URL must start with https://",
            }
        try:
            _resolve_public_https_url(url)
        except _MCPBlocked as e:
            msg = (
                "Could not resolve the MCP server host."
                if "resolve host" in str(e)
                else "That MCP server URL is not reachable."
            )
            return 400, {"ok": False, "error": msg}

    try:
        tools = McpClient(url, token or None).list_tools()
    except McpError as e:
        if e.auth:
            msg = (
                "The server rejected this API token. Check it and try again."
                if token
                else "This server requires an API token."
            )
            return 400, {"ok": False, "error": msg, "needs_token": True}  # nosec
        return 400, {"ok": False, "error": f"Couldn't connect: {e}"}

    clean = _mcp_clean_tools(tools)
    if not clean:
        return 400, {
            "ok": False,
            "error": "Connected, but this server doesn't expose any tools.",
        }
    names = [t["name"] for t in clean]
    enc = _encrypt_secret(token) if token else None
    now = datetime.now(timezone.utc).isoformat()

    if row:
        sb.table("connectors").update(
            {"access_token": enc, "tools": clean, "updated_at": now}
        ).eq("id", row["id"]).eq("user_id", user_id).execute()
        cid = row["id"]
        prev = row.get("enabled_tools")
        enabled = (
            names if not isinstance(prev, list) else [n for n in prev if n in names]
        )
        if not enabled:
            enabled = names
    else:
        # one unfinished draft per user at a time
        sb.table("connectors").delete().eq("user_id", user_id).eq("type", "custom").eq(
            "status", "pending"
        ).execute()
        ins = (
            sb.table("connectors")
            .insert(
                {
                    "user_id": user_id,
                    "name": name,
                    "provider": None,
                    "type": "custom",
                    "mcp_url": url,
                    "access_token": enc,
                    "status": "pending",
                    "tools": clean,
                    "enabled_tools": [],
                    "updated_at": now,
                }
            )
            .execute()
        )
        cid = ins.data[0]["id"]
        enabled = names

    return 200, {
        "ok": True,
        "connector_id": cid,
        "name": name,
        "is_draft": row is None,
        "tools": [
            {"name": t["name"], "description": t["description"][:300]} for t in clean
        ],
        "enabled": enabled,
    }


@app.post("/api/connectors/mcp/discover")
@limiter.limit("10/minute")
async def mcp_discover(
    request: Request, req: McpDiscoverRequest, auth: dict = Depends(require_auth)
):
    """Name + URL (+ API token) → live MCP handshake → the server's tool list."""
    try:
        status, payload = await anyio.to_thread.run_sync(
            _mcp_discover_sync, auth["user_id"], req
        )
        return JSONResponse(payload, status_code=status)
    except HTTPException:
        raise
    except Exception as e:
        _log_unexpected("Connectors mcp discover", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors mcp discover")},
            status_code=500,
        )


@app.post("/api/connectors/mcp/finalize")
@limiter.limit("20/minute")
async def mcp_finalize(
    request: Request, req: McpFinalizeRequest, auth: dict = Depends(require_auth)
):
    """Saves which tools the user ticked and marks the connector connected."""
    try:
        user_id = auth["user_id"]

        def _run():
            sb = _supabase_admin
            found = (
                sb.table("connectors")
                .select("*")
                .eq("id", req.connector_id)
                .eq("user_id", user_id)
                .eq("type", "custom")
                .limit(1)
                .execute()
                .data
            )
            if not found:
                return 404, {"ok": False, "error": "Connector not found."}
            row = found[0]
            valid = {t.get("name") for t in (row.get("tools") or [])}
            chosen = []
            for n in req.enabled_tools:
                if n in valid and n not in chosen:
                    chosen.append(n)
            if not chosen:
                return 400, {"ok": False, "error": "Select at least one tool."}
            upd = (
                sb.table("connectors")
                .update(
                    {
                        "enabled_tools": chosen,
                        "status": "connected",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                .eq("id", row["id"])
                .eq("user_id", user_id)
                .execute()
            )
            saved = (
                upd.data[0]
                if upd.data
                else {**row, "enabled_tools": chosen, "status": "connected"}
            )
            return 200, {"ok": True, "connector": _connector_public_row(saved)}

        status, payload = await anyio.to_thread.run_sync(_run)
        return JSONResponse(payload, status_code=status)
    except HTTPException:
        raise
    except Exception as e:
        _log_unexpected("Connectors mcp finalize", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors mcp finalize")},
            status_code=500,
        )


@app.get("/api/connectors/mcp/tools")
@limiter.limit("30/minute")
async def mcp_tools(request: Request, id: str = "", auth: dict = Depends(require_auth)):
    """Stored tool list + the user's current selection (no network call)."""
    try:
        user_id = auth["user_id"]
        rows = (
            await _db(
                lambda: _supabase_admin.table("connectors")
                .select("id, name, tools, enabled_tools")
                .eq("id", id)
                .eq("user_id", user_id)
                .eq("type", "custom")
                .limit(1)
                .execute()
            )
        ).data
        if not rows:
            return JSONResponse(
                {"ok": False, "error": "Connector not found."}, status_code=404
            )
        row = rows[0]
        tools = row.get("tools") or []
        names = [t.get("name") for t in tools]
        enabled = row.get("enabled_tools")
        return JSONResponse(
            {
                "ok": True,
                "connector_id": row["id"],
                "name": row["name"],
                "tools": [
                    {
                        "name": t.get("name"),
                        "description": str(t.get("description") or "")[:300],
                    }
                    for t in tools
                ],
                "enabled": (
                    names
                    if not isinstance(enabled, list)
                    else [n for n in enabled if n in names]
                ),
            }
        )
    except Exception as e:
        _log_unexpected("Connectors mcp tools", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors mcp tools")},
            status_code=500,
        )


@app.post("/api/connectors/builtin/connect")
@limiter.limit("20/minute")
async def connect_builtin_connector(
    request: Request,
    req: ConnectorBuiltinConnectRequest,
    auth: dict = Depends(require_auth),
):
    """
    Starts the OAuth flow for a built-in "popular" connector (Gmail, Google
    Drive, Slack, GitHub). Returns an authorize_url the frontend redirects
    (or opens a popup) to. Needs the provider's OAuth app credentials set
    in env vars — see _BUILTIN_CONNECTORS for the exact var names; returns
    a clear 'not configured' error until they're set, rather than pretending
    to work.
    """
    try:
        provider = req.provider
        meta = _BUILTIN_CONNECTORS.get(provider)
        if not meta:
            return JSONResponse(
                {"ok": False, "error": "Unknown connector."}, status_code=400
            )

        client_id = _builtin_client(meta)[0]
        if not client_id:
            if provider in _TOKEN_PROVIDERS:
                return JSONResponse(
                    {
                        "ok": False,
                        "needs_token": True,  # nosec
                        "name": meta["name"],
                        "provider": provider,
                    }
                )
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"{meta['name']} needs a Google OAuth client on the server: set "
                    "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET (one client covers "
                    f"Gmail and Drive) and add {APP_URL.rstrip('/')}/api/connectors/oauth/callback "
                    "as an authorized redirect URI.",
                },
                status_code=400,
            )

        user_id = auth["user_id"]
        state = str(uuid.uuid4())
        # Stash the state on a pending row so the callback can verify it and
        # know which user/provider it belongs to (OAuth state has no other
        # way to carry that safely).
        await _db(
            lambda: _supabase_admin.table("connectors")
            .upsert(
                {
                    "user_id": user_id,
                    "provider": provider,
                    "type": "builtin",
                    "name": meta["name"],
                    "status": "not_connected",
                    "oauth_state": state,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
                on_conflict="user_id,provider",
            )
            .execute()
        )

        redirect_uri = f"{APP_URL.rstrip('/')}/api/connectors/oauth/callback"
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": meta["scope"],
            # Opaque single-use nonce only — the user is looked up server-side from
            # the pending connector row, so no user id travels through the provider.
            "state": f"{provider}:{state}",
            "response_type": "code",
            "access_type": "offline",
        }
        if provider in ("gmail", "google_drive"):
            params["prompt"] = "select_account consent"
        auth_url = (
            meta["authorize_url"]
            + "?"
            + "&".join(f"{k}={requests.utils.quote(str(v))}" for k, v in params.items())
        )
        return JSONResponse({"ok": True, "auth_url": auth_url})
    except Exception as e:
        _log_unexpected("Connectors builtin connect", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors builtin connect")},
            status_code=500,
        )


_TOKEN_PROVIDERS = {"github", "slack"}


class ConnectorBuiltinTokenRequest(_MemBaseModel):
    provider: str
    token: str
    email: str = ""  # Gmail address (Gmail App Password login)


def _verify_builtin_token(provider: str, token: str):
    """Calls the provider with the token. Returns (ok, who_or_error)."""
    if provider == "gmail":
        return _gmail_imap_verify(token)
    try:
        if provider == "github":
            r = _http.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                timeout=15,
                allow_redirects=False,
            )
            if r.status_code == 200:
                return True, str(r.json().get("login") or "GitHub")
            if r.status_code in (401, 403):
                return (
                    False,
                    "GitHub rejected this token (wrong, expired or no access).",
                )
            return False, f"GitHub returned HTTP {r.status_code}."
        if provider == "slack":
            r = _http.post(
                "https://slack.com/api/auth.test",
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
                allow_redirects=False,
            )
            d = r.json()
            if d.get("ok"):
                return True, str(d.get("team") or "Slack")
            return (
                False,
                f"Slack rejected this token ({str(d.get('error') or 'invalid')[:40]}).",
            )
    except (requests.exceptions.RequestException, ValueError):
        return False, "Could not reach the provider to verify the token."
    return False, "Unknown connector."


@app.post("/api/connectors/builtin/token")
@limiter.limit("10/minute")
async def connect_builtin_with_token(
    request: Request,
    req: ConnectorBuiltinTokenRequest,
    auth: dict = Depends(require_auth),
):
    """Real authentication without an OAuth app: the user pastes a GitHub token or a
    Slack bot token. It is verified LIVE against the provider before the connector
    is marked connected, then stored encrypted."""
    try:
        provider = req.provider
        meta = _BUILTIN_CONNECTORS.get(provider)
        if not meta or provider not in _TOKEN_PROVIDERS:
            return JSONResponse(
                {"ok": False, "error": "Unknown connector."}, status_code=400
            )
        token, terr = _mcp_validate_token(re.sub(r"\s+", "", req.token or ""))
        if terr or not token:
            return JSONResponse(
                {"ok": False, "error": terr or "Paste the token first."},
                status_code=400,
            )
        if provider == "gmail":
            addr = (req.email or "").strip()
            if not re.fullmatch(r"[^@\s:]{1,64}@[^@\s:]{1,255}", addr):
                return JSONResponse(
                    {"ok": False, "error": "Enter your full Gmail address."},
                    status_code=400,
                )
            token = f"imap:{addr}:{token}"
        ok, who = await anyio.to_thread.run_sync(
            lambda: _verify_builtin_token(provider, token)
        )
        if not ok:
            return JSONResponse({"ok": False, "error": who}, status_code=400)
        await _db(
            lambda: _supabase_admin.table("connectors")
            .upsert(
                {
                    "user_id": auth["user_id"],
                    "provider": provider,
                    "type": "builtin",
                    "name": meta["name"],
                    "status": "connected",
                    "access_token": _encrypt_secret(token),
                    "refresh_token": None,  # nosec
                    "oauth_state": None,  # nosec
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
                on_conflict="user_id,provider",
            )
            .execute()
        )
        return JSONResponse(
            {"ok": True, "message": f"{meta['name']} connected ({who})."}
        )
    except Exception as e:
        _log_unexpected("Connectors builtin token", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors builtin token")},
            status_code=500,
        )


_OAUTH_STATE_TTL_SECONDS = 15 * 60


def _oauth_state_fresh(updated_at) -> bool:
    """True if the pending OAuth row is younger than the TTL. Unparseable
    timestamps are treated as fresh (the single-use random nonce is still
    verified) so a Postgres timestamp-format quirk can never brick connectors."""
    try:
        s = str(updated_at or "").strip()
        m = re.match(
            r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$",
            s,
        )
        if not m:
            return True
        frac = (m.group(3) or "0")[:6].ljust(6, "0")
        tz = m.group(4)
        if not tz or tz == "Z":
            tz = "+00:00"
        else:
            digits = tz[1:].replace(":", "")
            tz = f"{tz[0]}{digits[:2]}:{digits[2:4] or '00'}"
        dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}.{frac}{tz}")
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        return age <= _OAUTH_STATE_TTL_SECONDS
    except Exception:
        return True


@app.get("/api/connectors/oauth/callback")
@limiter.limit("20/minute")
async def connectors_oauth_callback(
    request: Request, code: str = "", state: str = "", error: str = ""
):
    """
    OAuth redirect target for built-in connectors. Exchanges the code for
    an access token and marks the connector connected, then posts the result
    back to the opener window (same-origin only).

    The `state` parameter is an opaque, single-use nonce (`provider:nonce`).
    The owning user is resolved from the pending connector row — never from
    anything in the URL — and the nonce is consumed before the code exchange.
    """
    try:
        if error:
            # Never reflect provider-controlled text. RFC 6749 error codes are
            # short lowercase tokens; show that only if it looks like one.
            if re.fullmatch(r"[a-z_]{1,40}", error):
                return _oauth_result_page(
                    False, f"Connection was not completed ({error})."
                )
            return _oauth_result_page(False, "Connection was not completed.")

        parts = state.split(":")  # tolerate the legacy 3-part state; user id ignored
        if len(parts) < 2:
            return _oauth_result_page(False, "Invalid OAuth state.")
        provider, oauth_state = parts[0], parts[1]
        try:
            uuid.UUID(oauth_state)
        except ValueError:
            return _oauth_result_page(False, "Invalid OAuth state.")

        meta = _BUILTIN_CONNECTORS.get(provider)
        if not meta:
            return _oauth_result_page(False, "Unknown connector.")

        def _get_row():
            return (
                _supabase_admin.table("connectors")
                .select("*")
                .eq("provider", provider)
                .eq("oauth_state", oauth_state)
                .limit(1)
                .execute()
            )

        existing = (await _db(_get_row)).data
        if not existing:
            return _oauth_result_page(
                False, "OAuth state mismatch — please try connecting again."
            )
        pending_id = existing[0]["id"]

        # Consume the nonce NOW (single use, conditional on it still matching) so
        # a replayed callback — or a failed exchange — can never be retried.
        consumed = await _db(
            lambda: _supabase_admin.table("connectors")
            .update({"oauth_state": None})
            .eq("id", pending_id)
            .eq("oauth_state", oauth_state)
            .execute()
        )
        if not consumed.data:
            return _oauth_result_page(
                False, "OAuth state mismatch — please try connecting again."
            )
        if not _oauth_state_fresh(existing[0].get("updated_at")):
            return _oauth_result_page(
                False, "This connection attempt expired — please try again."
            )

        client_id = _builtin_client(meta)[0]
        client_secret = _builtin_client(meta)[1]
        redirect_uri = f"{APP_URL.rstrip('/')}/api/connectors/oauth/callback"

        resp = await anyio.to_thread.run_sync(
            lambda: _http.post(
                meta["token_url"],
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                headers={"Accept": "application/json"},
                timeout=15,
            )
        )
        token_data = (
            resp.json()
            if resp.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        access_token = token_data.get("access_token")
        if not access_token:
            logger.info(
                f"[Connectors] token exchange failed for {provider}: "
                f"{str(token_data.get('error') or 'unknown')[:60]}"
            )
            return _oauth_result_page(False, "Token exchange failed.")

        await _db(
            lambda: _supabase_admin.table("connectors")
            .update(
                {
                    "status": "connected",
                    "access_token": _encrypt_secret(access_token),
                    "refresh_token": _encrypt_secret(token_data.get("refresh_token")),
                    "oauth_state": None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .eq("id", pending_id)
            .execute()
        )

        return _oauth_result_page(
            True,
            f"{meta['name']} connected successfully",
            provider=meta.get("icon"),
        )
    except Exception as e:
        _log_unexpected("Connectors OAuth callback", e)
        return _oauth_result_page(
            False, "Something went wrong connecting this account."
        )


_OAUTH_ICONS = {
    "gmail": '<svg viewBox="0 0 48 48" width="44" height="44"><path fill="#fff" d="M6 12h36v26a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2z"/><path fill="#ea4335" d="M6 12l18 14 18-14v-2a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2z"/><path fill="#c5221f" d="M6 12v26h6V19.5zM42 12v26h-6V19.5z"/><path fill="#fbbc04" d="M36 19.5V40h4a2 2 0 0 0 2-2V12z"/><path fill="#34a853" d="M12 19.5V40H8a2 2 0 0 1-2-2V12z"/></svg>',
    "google_drive": '<svg viewBox="0 0 48 48" width="44" height="44"><path fill="#0066da" d="M7 36l4 7h26l4-7z"/><path fill="#00ac47" d="M17 5L3 30l4 6 14-24z"/><path fill="#ea4335" d="M31 5H17l14 25h14z" opacity=".0"/><path fill="#ffba00" d="M31 5l14 25-4 6L27 11z"/><path fill="#00832d" d="M17 5h14l-4 6H21z"/></svg>',
    "slack": '<svg viewBox="0 0 48 48" width="44" height="44"><rect x="6" y="19" width="14" height="6" rx="3" fill="#36c5f0"/><rect x="19" y="6" width="6" height="14" rx="3" fill="#2eb67d"/><rect x="28" y="23" width="14" height="6" rx="3" fill="#ecb22e"/><rect x="23" y="28" width="6" height="14" rx="3" fill="#e01e5a"/></svg>',
    "github": '<svg viewBox="0 0 16 16" width="44" height="44" fill="#fff"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>',
}


_OAUTH_PAGE_TEMPLATE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Catura</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0d0d0d;color:#eee;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.card{width:min(440px,92vw);background:#181818;border:1px solid #2a2a2a;border-radius:18px;padding:34px 28px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.5)}
.row{display:flex;align-items:center;justify-content:center;gap:14px;margin-bottom:22px}
.logo{width:68px;height:68px;border-radius:16px;background:#232323;border:1px solid #333;display:flex;align-items:center;justify-content:center;overflow:hidden}
.logo img{width:46px;height:46px;object-fit:contain;border-radius:10px}
.link{display:flex;align-items:center;gap:6px}
.dots{width:22px;border-top:2px dashed #3a3a3a}
.tick{width:46px;height:46px;border-radius:50%;background:__TICKBG__;display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:700;color:#fff;animation:pop .45s ease-out}
@keyframes pop{0%{transform:scale(.3);opacity:0}70%{transform:scale(1.15)}100%{transform:scale(1);opacity:1}}
h1{font-size:19px;margin:0 0 8px}
p{margin:0;color:#9a9a9a;font-size:13.5px;line-height:1.5}
.small{margin-top:18px;font-size:12px;color:#6d6d6d}
</style></head>
<body><div class="card">
<div class="row">
  <div class="logo">__PROVIDER_ICON__</div>
  <div class="link"><span class="dots"></span><div class="tick">__ICON__</div><span class="dots"></span></div>
  <div class="logo"><img src="/static/logos.png" alt="Catura"></div>
</div>
<h1>__TEXT__</h1>
<p>__SUB__</p>
<p class="small">This window will close automatically.</p>
</div>
<script nonce="__NONCE__">
(function () {
  var result = __RESULT__;
  // Same-origin only: never broadcast to "*".
  try { if (window.opener) window.opener.postMessage(result, window.location.origin); } catch (e) {}
  // The opener may have been opened with noopener; BroadcastChannel is same-origin by design.
  try { var bc = new BroadcastChannel("catura_connector"); bc.postMessage(result); bc.close(); } catch (e) {}
  setTimeout(function () { window.close(); }, 3500);
})();
</script>
</body></html>"""


def _oauth_result_page(ok: bool, message: str, provider: str | None = None):
    """Result page shown in the OAuth popup: [app logo] ✓ [Catura logo], then reports
    the result to the app window and closes itself.

    `message` is escaped for the HTML body AND hardened for the inline script
    (json.dumps does NOT escape '<', '>' or '&', so a '</script>' inside the
    message would otherwise break out of the <script> block).
    """
    import secrets
    from fastapi.responses import HTMLResponse

    message = str(message or "")[:300]
    result_json = json.dumps(
        {"catura_connector_result": {"ok": bool(ok), "message": message}}
    )
    result_json = (
        result_json.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    nonce = secrets.token_urlsafe(16)
    icon_svg = _OAUTH_ICONS.get(provider or "", "")  # fixed server-side markup only
    sub = (
        "Your account is linked. Catura can now use it when you ask."
        if ok
        else "Close this window and try again from Connectors."
    )
    html_doc = (
        _OAUTH_PAGE_TEMPLATE.replace("__PROVIDER_ICON__", icon_svg)
        .replace("__TICKBG__", "#10a37f" if ok else "#d0453f")
        .replace("__ICON__", "✓" if ok else "✗")
        .replace("__TEXT__", _html_escape(message, quote=True))
        .replace("__SUB__", sub)
        .replace("__NONCE__", nonce)
        .replace("__RESULT__", result_json)
    )
    return HTMLResponse(
        html_doc,
        headers={
            # Strict page-level CSP: only our nonce'd inline script may run; images
            # only from our own origin (the Catura logo).
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; "
                "style-src 'unsafe-inline'; img-src 'self'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            ),
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.post("/api/connectors/disconnect")
@limiter.limit("20/minute")
async def disconnect_connector(
    request: Request, req: ConnectorIdRequest, auth: dict = Depends(require_auth)
):
    try:
        user_id = auth["user_id"]
        await _db(
            lambda: _supabase_admin.table("connectors")
            .update(
                {
                    "status": "not_connected",
                    "access_token": None,  # nosec
                    "refresh_token": None,  # nosec
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            .eq("id", req.connector_id)
            .eq("user_id", user_id)
            .execute()
        )
        return JSONResponse({"ok": True})
    except Exception as e:
        _log_unexpected("Connectors disconnect", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors disconnect")},
            status_code=500,
        )


@app.delete("/api/connectors/delete")
@limiter.limit("10/minute")
async def delete_connector(
    request: Request, id: str, auth: dict = Depends(require_auth)
):
    try:
        user_id = auth["user_id"]
        await _db(
            lambda: _supabase_admin.table("connectors")
            .delete()
            .eq("id", id)
            .eq("user_id", user_id)
            .execute()
        )
        return JSONResponse({"ok": True})
    except Exception as e:
        _log_unexpected("Connectors delete", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors delete")},
            status_code=500,
        )


@app.post("/api/connectors/custom/test")
@limiter.limit("15/minute")
async def test_custom_connector(
    request: Request, id: str = "", auth: dict = Depends(require_auth)
):
    """Re-runs the MCP handshake for an existing custom connector and refreshes
    its tool list. A 401/403 flips the connector to 'needs_auth' so the UI asks
    for a (new) API token instead of just saying "error"."""
    try:
        user_id = auth["user_id"]

        def _run():
            sb = _supabase_admin
            rows = (
                sb.table("connectors")
                .select("*")
                .eq("id", id)
                .eq("user_id", user_id)
                .eq("type", "custom")
                .limit(1)
                .execute()
                .data
            )
            if not rows:
                return 404, {"ok": False, "error": "Connector not found."}
            row = rows[0]
            now = datetime.now(timezone.utc).isoformat()
            try:
                tools = _mcp_clean_tools(
                    McpClient(row["mcp_url"], _connector_token(row)).list_tools()
                )
            except McpError as e:
                sb.table("connectors").update(
                    {"status": "needs_auth" if e.auth else "error", "updated_at": now}
                ).eq("id", id).eq("user_id", user_id).execute()
                return 200, {"ok": False, "error": str(e), "needs_token": e.auth}

            names = [t["name"] for t in tools]
            prev = row.get("enabled_tools")
            update = {"status": "connected", "tools": tools, "updated_at": now}
            if isinstance(prev, list):  # keep the user's selection, drop vanished tools
                update["enabled_tools"] = [n for n in prev if n in names]
            sb.table("connectors").update(update).eq("id", id).eq(
                "user_id", user_id
            ).execute()
            return 200, {"ok": True, "tool_count": len(tools)}

        status, payload = await anyio.to_thread.run_sync(_run)
        return JSONResponse(payload, status_code=status)
    except Exception as e:
        _log_unexpected("Connectors custom test", e)
        return JSONResponse(
            {"ok": False, "error": _client_safe_error(e, "Connectors custom test")},
            status_code=500,
        )
