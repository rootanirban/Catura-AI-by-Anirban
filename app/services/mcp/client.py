"""services.mcp.client (split from the original main.py)."""
from app.core.config import PUBLIC_DIR
from fastapi import HTTPException
from fastapi.responses import FileResponse, JSONResponse
import requests
import anyio
import os
import uuid
import json
import re
from datetime import datetime, timezone
from pydantic import BaseModel as _MemBaseModel
from app.core.security import (
    APP_VERSION,
)
from app.utils.url_safety import (
    _MCPBlocked,
    _mcp_post_sync,
)
from app.services.files import (
    app,
)
from app.core.config import (
    logger,
)


@app.get("/ping")
def ping():
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "version": APP_VERSION,
    }


@app.get("/google5869a60ba00ea65a.html")
def google_verify():
    p = os.path.join(PUBLIC_DIR, "google5869a60ba00ea65a.html")
    if not os.path.isfile(p):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(p, media_type="text/html")


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "version": APP_VERSION,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


class MemorySaveRequest(_MemBaseModel):
    memory_text: str
    user_id: str | None = (
        None  # optional legacy field; ignored if it doesn't match the authed user
    )


class MemoryClearRequest(_MemBaseModel):
    user_id: str | None = (
        None  # optional legacy field; ignored if it doesn't match the authed user
    )


class MemoryExtractRequest(_MemBaseModel):
    message: str
    existing_memories: list = []
    user_id: str | None = (
        None  # optional legacy field; ignored if it doesn't match the authed user
    )


# Small helper: if the client still sends a user_id, it must match the authenticated
# user or we reject outright. Otherwise we always use the token's user_id.
def _resolve_owner(auth: dict, client_supplied_user_id: str | None) -> str:
    if client_supplied_user_id and client_supplied_user_id != auth["user_id"]:
        raise HTTPException(
            status_code=403, detail="user_id does not match authenticated user"
        )
    return auth["user_id"]


class SkillInstallRequest(_MemBaseModel):
    source_url: str
    user_id: str | None = None


class SkillToggleRequest(_MemBaseModel):
    skill_id: str
    enabled: bool


class SkillDeleteRequest(_MemBaseModel):
    skill_id: str


class McpDiscoverRequest(_MemBaseModel):
    connector_id: str | None = (
        None  # set when reconnecting / refreshing an existing connector
    )
    name: str | None = None
    mcp_url: str | None = None
    api_token: str | None = None


class McpFinalizeRequest(_MemBaseModel):
    connector_id: str
    enabled_tools: list[str]


class ConnectorIdRequest(_MemBaseModel):
    connector_id: str


class ConnectorBuiltinConnectRequest(_MemBaseModel):
    provider: str  # "gmail" | "google_drive" | "slack" | "github"


# ── Built-in "popular" connector catalog ────────────────────────────────
# Each entry's OAuth env vars are read lazily (at connect-time), so adding
# real credentials later just works — no code changes needed.
_BUILTIN_CONNECTORS = {
    "gmail": {
        "name": "Gmail",
        "icon": "gmail",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",  # nosec
        "token_url": "https://oauth2.googleapis.com/token",  # nosec
        "scope": "https://www.googleapis.com/auth/gmail.readonly",  # nosec
        "client_id_env": "GMAIL_OAUTH_CLIENT_ID",  # nosec
        "client_secret_env": "GMAIL_OAUTH_CLIENT_SECRET",  # nosec
    },
    "google_drive": {
        "name": "Google Drive",
        "icon": "google_drive",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",  # nosec
        "token_url": "https://oauth2.googleapis.com/token",  # nosec
        "scope": "https://www.googleapis.com/auth/drive.readonly",  # nosec
        "client_id_env": "GDRIVE_OAUTH_CLIENT_ID",  # nosec
        "client_secret_env": "GDRIVE_OAUTH_CLIENT_SECRET",  # nosec
    },
    "slack": {
        "name": "Slack",
        "icon": "slack",
        "authorize_url": "https://slack.com/oauth/v2/authorize",  # nosec
        "token_url": "https://slack.com/api/oauth.v2.access",  # nosec
        "scope": "channels:read,channels:history,chat:write,users:read",  # nosec
        "client_id_env": "SLACK_OAUTH_CLIENT_ID",  # nosec
        "client_secret_env": "SLACK_OAUTH_CLIENT_SECRET",  # nosec
    },
    "github": {
        "name": "GitHub Integration",
        "icon": "github",
        "authorize_url": "https://github.com/login/oauth/authorize",  # nosec
        "token_url": "https://github.com/login/oauth/access_token",  # nosec
        "scope": "repo read:user",  # nosec
        "client_id_env": "GITHUB_OAUTH_CLIENT_ID",  # nosec
        "client_secret_env": "GITHUB_OAUTH_CLIENT_SECRET",  # nosec
    },
}


def _connector_public_row(row: dict) -> dict:
    """Strips secrets (tokens, oauth client secret) before sending a connector row to the client."""
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "provider": row.get("provider"),
        "type": row.get("type"),
        "mcp_url": row.get("mcp_url"),
        "status": row.get("status", "not_connected"),
        "tool_count": len(row.get("tools") or []),
        "enabled_count": (
            len(row.get("enabled_tools"))
            if isinstance(row.get("enabled_tools"), list)
            else len(row.get("tools") or [])
        ),
        "created_at": row.get("created_at"),
    }


# ── MCP client (streamable-HTTP transport) ──────────────────────────────
# Synchronous on purpose: it is used both from regular endpoints (inside a
# worker thread) and from the chat stream generators (which already run in a
# worker thread). Every request still goes through _mcp_post_sync(), so the
# SSRF rules (https only, public IPs only, IP pinning, no redirects) apply to
# every single call.
#
# Per the MCP spec the client must:
#   1. POST `initialize`, remember the optional `Mcp-Session-Id` response header
#   2. POST `notifications/initialized`
#   3. send `Mcp-Session-Id` + `MCP-Protocol-Version` on every later request
# The old client skipped step 3, which breaks every stateful MCP server.
_MCP_PROTOCOL_VERSION = "2025-06-18"


_MCP_TOKEN_RE = re.compile(r"^[\x21-\x7e]{1,4096}$")  # printable ASCII, no spaces


_MCP_MAX_TOOLS_STORED = 200


class McpError(Exception):
    """Raised by McpClient. `auth=True` means the server rejected our credentials
    (HTTP 401/403) — the chat UI turns that into a "Connect <name>" chip."""

    def __init__(self, message: str, status: int | None = None, auth: bool = False):
        super().__init__(message)
        self.status = status
        self.auth = auth


def _mcp_sse_json_messages(text: str):
    """Yields every JSON object found in the `data:` lines of an SSE body."""
    for block in re.split(r"\r?\n\r?\n", text or ""):
        data_lines = [
            ln[5:].lstrip() for ln in block.splitlines() if ln.startswith("data:")
        ]
        if not data_lines:
            continue
        try:
            yield json.loads("\n".join(data_lines))
        except ValueError:
            continue


class McpClient:
    def __init__(self, url: str, token: str | None = None, timeout: float = 30):
        self.url = url
        self.token = token or None
        self.timeout = timeout
        self.session_id = None
        self.protocol = _MCP_PROTOCOL_VERSION
        self.initialized = False

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.initialized:
            h["MCP-Protocol-Version"] = self.protocol
        return h

    def _post(self, payload: dict):
        try:
            resp = _mcp_post_sync(self.url, payload, self._headers(), self.timeout)
        except _MCPBlocked as e:
            logger.info(f"[MCP] blocked URL: {e}")
            raise McpError("That MCP server URL is not allowed.")
        except requests.exceptions.Timeout:
            raise McpError("The MCP server timed out.")
        except requests.exceptions.RequestException as e:
            raise McpError(f"Could not reach the MCP server ({type(e).__name__}).")
        code = resp.status_code
        if resp.is_redirect or 300 <= code < 400:
            # Never follow: a redirect would carry the bearer token to a host
            # that was never validated.
            raise McpError("The MCP server tried to redirect the request.", code)
        if code in (401, 403):
            raise McpError(
                f"The server rejected the credentials (HTTP {code}).", code, auth=True
            )
        if code >= 400:
            raise McpError(f"The MCP server returned HTTP {code}.", code)
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            self.session_id = sid
        return resp

    def rpc(self, method: str, params: dict | None = None) -> dict:
        req_id = str(uuid.uuid4())
        resp = self._post(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        )
        ctype = (resp.headers.get("content-type") or "").lower()
        try:
            if "text/event-stream" in ctype:
                msgs = list(_mcp_sse_json_messages(resp.text))
            else:
                body = resp.json()
                msgs = body if isinstance(body, list) else [body]
        except ValueError:
            raise McpError("The MCP server sent a response Catura couldn't read.")
        dicts = [m for m in msgs if isinstance(m, dict)]
        # Prefer the message answering our request id; tolerate servers that
        # don't echo it back when there is exactly one reply.
        match = next((m for m in dicts if m.get("id") == req_id), None) or next(
            (m for m in dicts if "result" in m or "error" in m), None
        )
        if match is None:
            raise McpError("The MCP server didn't answer the request.")
        if "error" in match:
            err = match["error"] if isinstance(match["error"], dict) else {}
            raise McpError(
                str(err.get("message") or "The MCP server returned an error.")[:300]
            )
        return match.get("result") or {}

    def initialize(self):
        if self.initialized:
            return
        result = self.rpc(
            "initialize",
            {
                "protocolVersion": _MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "Catura AI", "version": APP_VERSION},
            },
        )
        pv = result.get("protocolVersion")
        if isinstance(pv, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", pv):
            self.protocol = pv
        self.initialized = True
        try:  # per spec this has no response body; failure is non-fatal
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except McpError as e:
            if e.auth:
                raise
            logger.debug(f"[MCP] 'initialized' notification failed (non-fatal): {e}")

    def list_tools(self) -> list:
        self.initialize()
        tools, cursor = [], None
        for _ in range(10):  # follow pagination, bounded
            res = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(t for t in (res.get("tools") or []) if isinstance(t, dict))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict | None):
        """Returns (text, is_error)."""
        self.initialize()
        res = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        return _mcp_result_text(res)


def _mcp_result_text(result: dict):
    """Flattens an MCP tools/call result into (text, is_error)."""
    parts = []
    for c in result.get("content") or []:
        if not isinstance(c, dict):
            continue
        ctype = c.get("type")
        if ctype == "text":
            parts.append(str(c.get("text") or ""))
        elif ctype == "resource":
            res = c.get("resource") or {}
            parts.append(str(res.get("text") or res.get("uri") or "[resource]"))
        elif ctype:
            parts.append(f"[{ctype} content omitted]")
    text = "\n".join(p for p in parts if p).strip()
    if not text and result.get("structuredContent") is not None:
        try:
            text = json.dumps(result["structuredContent"], ensure_ascii=False)
        except (TypeError, ValueError):
            text = ""
    return (text or "(tool returned no output)"), bool(result.get("isError"))


def _mcp_validate_token(raw):
    """Returns (token, error). Empty token is allowed (public servers)."""
    t = (raw or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    if not t:
        return "", None
    if not _MCP_TOKEN_RE.match(t):
        return None, "That API token contains invalid characters."
    return t, None


def _mcp_clean_tools(tools: list) -> list:
    """Keeps only what Catura needs from a server's tool list, with size caps
    (the list is stored in the DB and later sent to the tool-routing model)."""
    out = []
    for t in tools or []:
        name = t.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        schema = t.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        try:
            if len(json.dumps(schema)) > 20000:
                schema = {"type": "object", "properties": {}}
        except (TypeError, ValueError):
            schema = {"type": "object", "properties": {}}
        out.append(
            {
                "name": name.strip()[:128],
                "description": str(t.get("description") or "")[:1000],
                "inputSchema": schema,
            }
        )
        if len(out) >= _MCP_MAX_TOOLS_STORED:
            break
    return out


# Kept for the existing "Retry" endpoint — now a thin async wrapper.
async def mcp_handshake_and_list_tools(url: str, token: str | None = None):
    """Returns (tools_list, error_message, is_auth_error)."""

    def _run():
        try:
            return McpClient(url, token).list_tools(), None, False
        except McpError as e:
            return None, str(e), e.auth

    return await anyio.to_thread.run_sync(_run)


# ── Connector secrets at rest ────────────────────────────────────────────────
# OAuth access/refresh tokens are encrypted with Fernet before they touch the
# `connectors` table. Set CONNECTOR_ENCRYPTION_KEY to a urlsafe-base64 32-byte
# key (generate: python -c "from cryptography.fernet import Fernet;
# print(Fernet.generate_key().decode())"). Values without the "enc:v1:" prefix
# are legacy plaintext and are still read fine (and get re-encrypted the next
# time the connector is re-authorised). If the key is missing we fall back to
# plaintext and log a loud warning rather than breaking connectors.
_CONNECTOR_ENC_PREFIX = "enc:v1:"


_fernet_cache = {"loaded": False, "obj": None, "warned": False}


def _get_fernet():
    if not _fernet_cache["loaded"]:
        _fernet_cache["loaded"] = True
        key = os.getenv("CONNECTOR_ENCRYPTION_KEY", "").strip()
        if key:
            try:
                from cryptography.fernet import Fernet

                _fernet_cache["obj"] = Fernet(key.encode())
            except Exception as e:  # bad key format / missing dependency
                logger.error(
                    f"❌ [Secrets] CONNECTOR_ENCRYPTION_KEY is set but unusable: {type(e).__name__}"
                )
    return _fernet_cache["obj"]


def _encrypt_secret(value):
    if (
        not value
        or not isinstance(value, str)
        or value.startswith(_CONNECTOR_ENC_PREFIX)
    ):
        return value
    f = _get_fernet()
    if f is None:
        if not _fernet_cache["warned"]:
            _fernet_cache["warned"] = True
            logger.warning(
                "⚠️ [Secrets] CONNECTOR_ENCRYPTION_KEY not configured — connector "
                "OAuth tokens are being stored in PLAINTEXT. Set the env var."
            )
        return value
    return _CONNECTOR_ENC_PREFIX + f.encrypt(value.encode()).decode()


def _decrypt_secret(value):
    if not isinstance(value, str) or not value.startswith(_CONNECTOR_ENC_PREFIX):
        return value  # legacy plaintext (or None)
    f = _get_fernet()
    if f is None:
        logger.error("❌ [Secrets] encrypted connector token found but no usable key")
        return None
    try:
        return f.decrypt(value[len(_CONNECTOR_ENC_PREFIX):].encode()).decode()
    except Exception:
        logger.error("❌ [Secrets] could not decrypt a connector token (wrong key?)")
        return None


def _connector_headers(row: dict) -> dict:
    """Builds auth headers for calling a connector's MCP server, if it has an access token.
    The token is only ever sent to the connector's own stored URL (redirects are
    never followed — see _mcp_post_sync), so it cannot be forwarded elsewhere."""
    token = _decrypt_secret(row.get("access_token"))
    return {"Authorization": f"Bearer {token}"} if token else {}


def _builtin_client(meta: dict):
    """(client_id, client_secret). Gmail and Drive may share one Google OAuth
    client via GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET."""
    cid = os.getenv(meta["client_id_env"], "") or ""
    cs = os.getenv(meta["client_secret_env"], "") or ""
    if not cid and "google" in str(meta.get("authorize_url", "")):
        cid = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "") or ""
        cs = cs or os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "") or ""
    return cid, cs


def _connector_token(row: dict) -> str | None:
    return _decrypt_secret(row.get("access_token")) or None
