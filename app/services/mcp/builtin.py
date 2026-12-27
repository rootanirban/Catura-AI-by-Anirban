"""services.mcp.builtin (split from the original main.py)."""
import json
import re
from datetime import datetime, timezone
from app.services.mcp.client import (
    McpError,
    _BUILTIN_CONNECTORS,
    _builtin_client,
    _connector_token,
    _decrypt_secret,
    _encrypt_secret,
)
from app.core.config import (
    _http,
    _log_unexpected,
)
from app.utils.text import (
    _neutralize_untrusted,
)
from app.core.application import (
    _supabase_admin,
)


# ── Native tools for the built-in connectors (Gmail / Drive / Slack / GitHub) ──
# Before this block the chat agent only ever looked at `custom` MCP rows, so a
# connected built-in connector was never used. Now every connected built-in
# connector exposes real tools to the router, exactly like an MCP server does.
_BUILTIN_TOOL_DEFS = {
    "gmail": [
        {
            "name": "gmail_search",
            "description": "Search the user's Gmail with Gmail search syntax (e.g. 'from:bob is:unread newer_than:7d'). Empty query returns the latest messages. Returns id, sender, subject, date and snippet.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer"},
                },
            },
        },
        {
            "name": "gmail_read",
            "description": "Read the full text of one Gmail message by its id (from gmail_search).",
            "inputSchema": {
                "type": "object",
                "properties": {"message_id": {"type": "string"}},
                "required": ["message_id"],
            },
        },
    ],
    "google_drive": [
        {
            "name": "drive_search",
            "description": "Search the user's Google Drive by text. Empty query lists recently modified files. Returns id, name, type, modified time and link.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer"},
                },
            },
        },
        {
            "name": "drive_read",
            "description": "Read the text content of a Google Drive file by id (Docs, Sheets, Slides and text files).",
            "inputSchema": {
                "type": "object",
                "properties": {"file_id": {"type": "string"}},
                "required": ["file_id"],
            },
        },
    ],
    "slack": [
        {
            "name": "slack_list_channels",
            "description": "List the Slack channels in the user's workspace (id, name, topic).",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "slack_read_channel",
            "description": "Read the latest messages of a Slack channel (channel id or name).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["channel"],
            },
        },
        {
            "name": "slack_post_message",
            "description": "Post a message to a Slack channel. ONLY use when the user explicitly asks to send/post something.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["channel", "text"],
            },
        },
    ],
    "github": [
        {
            "name": "github_list_repos",
            "description": "List the user's GitHub repositories, most recently updated first.",
            "inputSchema": {
                "type": "object",
                "properties": {"max_results": {"type": "integer"}},
            },
        },
        {
            "name": "github_list_issues",
            "description": "List issues and pull requests of a repository ('owner/name').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "state": {"type": "string", "enum": ["open", "closed", "all"]},
                },
                "required": ["repo"],
            },
        },
        {
            "name": "github_search",
            "description": "Search GitHub. kind = repos | issues | code.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kind": {"type": "string", "enum": ["repos", "issues", "code"]},
                },
                "required": ["query"],
            },
        },
    ],
}


def _gateway_connected(rows: list) -> bool:
    """True if the user has a connected gateway MCP server (Composio) — it can
    reach Gmail / Drive / Slack / GitHub on its own, with no OAuth app of ours."""
    for r in rows or []:
        if r.get("type") != "custom" or r.get("status") != "connected":
            continue
        hay = f"{r.get('name') or ''} {r.get('mcp_url') or ''}".lower()
        if "composio" in hay:
            return True
        for t in r.get("tools") or []:
            if isinstance(t, dict) and str(t.get("name", "")).upper().startswith(
                "COMPOSIO_"
            ):
                return True
    return False


def _builtin_native_rows(rows: list) -> list:
    """Built-in rows that finished OAuth, with their tool list attached."""
    out = []
    for r in rows or []:
        prov = r.get("provider")
        if (
            r.get("type") == "builtin"
            and r.get("status") == "connected"
            and prov in _BUILTIN_TOOL_DEFS
            and r.get("access_token")
        ):
            out.append(dict(r, tools=_BUILTIN_TOOL_DEFS[prov], enabled_tools=None))
    return out


def _builtin_refresh_token(row: dict):
    """Gets a fresh access token from the stored refresh token (Google expires
    access tokens after ~1h). Persists it. Returns the new token or None."""
    meta = _BUILTIN_CONNECTORS.get(row.get("provider")) or {}
    rt = _decrypt_secret(row.get("refresh_token"))
    cid, cs = _builtin_client(meta) if meta else ("", "")
    if not (rt and cid and cs and meta.get("token_url")):
        return None
    try:
        r = _http.post(
            meta["token_url"],
            data={
                "client_id": cid,
                "client_secret": cs,
                "refresh_token": rt,
                "grant_type": "refresh_token",
            },
            headers={"Accept": "application/json"},
            timeout=15,
        )
        tok = r.json().get("access_token") if r.status_code == 200 else None
        if tok:
            _supabase_admin.table("connectors").update(
                {
                    "access_token": _encrypt_secret(tok),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", row["id"]).execute()
        return tok
    except Exception as e:
        _log_unexpected("Builtin token refresh (non-fatal)", e)
        return None


def _builtin_request(row: dict, method: str, url: str, params=None, json_body=None):
    """Authenticated call to a provider API (fixed https hosts only). Refreshes
    an expired token once. Raises McpError(auth=True) when the token is dead."""
    token = _connector_token(row)
    if not token:
        raise McpError("Not connected.", 401, auth=True)
    resp = None
    for attempt in range(2):
        resp = _http.request(
            method,
            url,
            params=params,
            json=json_body,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=20,
            allow_redirects=False,
        )
        if resp.status_code == 401 and attempt == 0:
            fresh = _builtin_refresh_token(row)
            if fresh:
                token = fresh
                continue
        break
    if resp.status_code == 401:
        raise McpError("The account authorization expired.", 401, auth=True)
    if resp.status_code >= 400:
        raise McpError(f"{row.get('name')} API returned HTTP {resp.status_code}.")
    try:
        return resp.json()
    except ValueError:
        raise McpError(f"{row.get('name')} sent a response Catura couldn't read.")


def _bi_int(v, default, lo=1, hi=10):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _bi_str(v, limit=500):
    return str(v or "").strip()[:limit]


def _gmail_body_text(payload: dict) -> str:
    import base64

    def walk(p):
        mime = p.get("mimeType", "")
        data = (p.get("body") or {}).get("data")
        if mime == "text/plain" and data:
            try:
                return base64.urlsafe_b64decode(data + "==").decode("utf-8", "replace")
            except Exception:
                return ""
        for sub in p.get("parts") or []:
            t = walk(sub)
            if t:
                return t
        if mime == "text/html" and data:
            try:
                html = base64.urlsafe_b64decode(data + "==").decode("utf-8", "replace")
                return re.sub(r"<[^>]+>", " ", html)
            except Exception:
                return ""
        return ""

    return re.sub(r"[ \t]+", " ", walk(payload)).strip()


# ── Gmail over IMAP with a Google App Password (no Google Cloud project needed) ──
def _gmail_imap_open(token: str):
    import imaplib

    _, addr, pw = token.split(":", 2)
    M = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
    M.login(addr, pw)
    return M, addr


def _gmail_imap_verify(token: str):
    import imaplib

    try:
        M, addr = _gmail_imap_open(token)
        try:
            M.logout()
        except Exception:  # nosec
            pass
        return True, addr
    except imaplib.IMAP4.error:
        return False, (
            "Gmail rejected the login. Use a 16-character App Password (not your normal "
            "password), and make sure 2-Step Verification is on for that Google account."
        )
    except OSError:
        return False, "Could not reach Gmail to verify the login."


def _gmail_imap_select(M):
    """Prefer 'All Mail' (so search sees everything); fall back to INBOX."""
    typ, _ = M.select('"[Gmail]/All Mail"', readonly=True)
    if typ != "OK":
        M.select("INBOX", readonly=True)


def _gmail_imap_call(row: dict, tool: str, args: dict):
    import imaplib
    import email as _email
    from email import policy

    try:
        M, _addr = _gmail_imap_open(_connector_token(row) or "")
    except imaplib.IMAP4.error:
        raise McpError("The Gmail App Password was rejected.", 401, auth=True)
    except OSError:
        raise McpError("Could not reach Gmail.")

    def raw_of(data):
        raw = b""
        for part in data or []:
            if isinstance(part, tuple):
                raw = part[1]
        return raw

    try:
        _gmail_imap_select(M)
        if tool == "gmail_search":
            n = _bi_int(args.get("max_results"), 5)
            q = _bi_str(args.get("query"), 200).encode("ascii", "ignore").decode()
            q = q or "in:inbox"
            q = q.replace("\\", " ").replace('"', " ")
            typ, data = M.uid("SEARCH", "X-GM-RAW", f'"{q}"')
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            lines = []
            for u in uids[-n:][::-1]:
                typ, d = M.uid(
                    "FETCH", u, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
                )
                msg = _email.message_from_bytes(raw_of(d), policy=policy.default)
                lines.append(
                    f"id={u.decode()} | from={msg.get('From', '?')} | date={msg.get('Date', '?')} | "
                    f"subject={msg.get('Subject', '(no subject)')}"
                )
            return ("\n".join(lines) or "No messages found."), False
        if tool == "gmail_read":
            uid = re.sub(r"\D", "", _bi_str(args.get("message_id"), 20))
            if not uid:
                return "message_id is required.", True
            typ, d = M.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = raw_of(d)
            if not raw:
                return "Message not found.", True
            msg = _email.message_from_bytes(raw, policy=policy.default)
            part = msg.get_body(preferencelist=("plain", "html"))
            text = part.get_content() if part else ""
            if part is not None and part.get_content_type() == "text/html":
                text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"[ \t]+", " ", text).strip()
            return (
                f"From: {msg.get('From', '?')}\nTo: {msg.get('To', '?')}\n"
                f"Date: {msg.get('Date', '?')}\nSubject: {msg.get('Subject', '')}\n\n{text[:6000]}"
            ), False
        return "Unknown tool.", True
    finally:
        try:
            M.logout()
        except Exception:  # nosec
            pass


def _builtin_call(row: dict, tool: str, args: dict):
    """Runs one native built-in tool. Returns (text, is_error)."""
    if tool in ("gmail_search", "gmail_read") and (
        _connector_token(row) or ""
    ).startswith("imap:"):
        return _gmail_imap_call(row, tool, args)
    g = "https://gmail.googleapis.com/gmail/v1/users/me"
    if tool == "gmail_search":
        n = _bi_int(args.get("max_results"), 5)
        data = _builtin_request(
            row,
            "GET",
            f"{g}/messages",
            params={"q": _bi_str(args.get("query")), "maxResults": n},
        )
        lines = []
        for m in (data.get("messages") or [])[:n]:
            d = _builtin_request(
                row,
                "GET",
                f"{g}/messages/{m['id']}",
                params={
                    "format": "metadata",
                    "metadataHeaders": ["From", "Subject", "Date"],
                },
            )
            h = {
                x["name"].lower(): x["value"]
                for x in (d.get("payload") or {}).get("headers", [])
            }
            lines.append(
                f"id={m['id']} | from={h.get('from', '?')} | date={h.get('date', '?')} | "
                f"subject={h.get('subject', '(no subject)')} | snippet={d.get('snippet', '')}"
            )
        return ("\n".join(lines) or "No messages found."), False
    if tool == "gmail_read":
        mid = re.sub(r"[^A-Za-z0-9_-]", "", _bi_str(args.get("message_id"), 64))
        if not mid:
            return "message_id is required.", True
        d = _builtin_request(
            row, "GET", f"{g}/messages/{mid}", params={"format": "full"}
        )
        h = {
            x["name"].lower(): x["value"]
            for x in (d.get("payload") or {}).get("headers", [])
        }
        body = _gmail_body_text(d.get("payload") or {}) or d.get("snippet", "")
        return (
            f"From: {h.get('from', '?')}\nTo: {h.get('to', '?')}\nDate: {h.get('date', '?')}\n"
            f"Subject: {h.get('subject', '')}\n\n{body[:6000]}"
        ), False

    dv = "https://www.googleapis.com/drive/v3/files"
    if tool == "drive_search":
        n = _bi_int(args.get("max_results"), 8)
        q = _bi_str(args.get("query"), 200).replace("\\", "\\\\").replace("'", "\\'")
        params = {
            "pageSize": n,
            "fields": "files(id,name,mimeType,modifiedTime,webViewLink)",
            "orderBy": "modifiedTime desc",
            "q": "trashed=false" + (f" and fullText contains '{q}'" if q else ""),
        }
        data = _builtin_request(row, "GET", dv, params=params)
        lines = [
            f"id={f['id']} | {f.get('name')} | {f.get('mimeType')} | modified={f.get('modifiedTime')} | {f.get('webViewLink', '')}"
            for f in data.get("files") or []
        ]
        return ("\n".join(lines) or "No files found."), False
    if tool == "drive_read":
        fid = re.sub(r"[^A-Za-z0-9_-]", "", _bi_str(args.get("file_id"), 100))
        if not fid:
            return "file_id is required.", True
        meta = _builtin_request(
            row, "GET", f"{dv}/{fid}", params={"fields": "name,mimeType"}
        )
        mime = meta.get("mimeType", "")
        export = {
            "application/vnd.google-apps.document": "text/plain",
            "application/vnd.google-apps.presentation": "text/plain",
            "application/vnd.google-apps.spreadsheet": "text/csv",
        }.get(mime)
        if not export and not mime.startswith("text/"):
            return (
                f"'{meta.get('name')}' is a {mime} file; only text-like files can be read.",
                False,
            )
        url = f"{dv}/{fid}/export" if export else f"{dv}/{fid}"
        params = {"mimeType": export} if export else {"alt": "media"}
        token = _connector_token(row)
        r = _http.get(
            url,
            params=params,
            timeout=25,
            allow_redirects=False,
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code == 401:
            fresh = _builtin_refresh_token(row)
            if fresh:
                r = _http.get(
                    url,
                    params=params,
                    timeout=25,
                    allow_redirects=False,
                    headers={"Authorization": f"Bearer {fresh}"},
                )
        if r.status_code == 401:
            raise McpError("The account authorization expired.", 401, auth=True)
        if r.status_code >= 400:
            return f"Drive returned HTTP {r.status_code}.", True
        return f"# {meta.get('name')}\n{r.text[:8000]}", False

    sl = "https://slack.com/api"

    def slack(method, http="GET", params=None, body=None):
        d = _builtin_request(row, http, f"{sl}/{method}", params=params, json_body=body)
        if not d.get("ok"):
            err = str(d.get("error") or "unknown_error")[:60]
            if err in (
                "invalid_auth",
                "token_revoked",
                "not_authed",
                "account_inactive",
            ):
                raise McpError("The Slack authorization expired.", 401, auth=True)
            raise McpError(f"Slack error: {err}")
        return d

    def slack_channel_id(name_or_id):
        c = _bi_str(name_or_id, 80).lstrip("#")
        if re.fullmatch(r"[CGD][A-Z0-9]{6,}", c):
            return c
        d = slack(
            "conversations.list",
            params={
                "types": "public_channel,private_channel",
                "limit": 500,
                "exclude_archived": "true",
            },
        )
        for ch in d.get("channels") or []:
            if ch.get("name", "").lower() == c.lower():
                return ch["id"]
        raise McpError(
            f"Slack channel '{c}' not found (is the Catura app invited to it?)."
        )

    if tool == "slack_list_channels":
        d = slack(
            "conversations.list",
            params={
                "types": "public_channel,private_channel",
                "limit": 200,
                "exclude_archived": "true",
            },
        )
        lines = [
            f"id={c['id']} | #{c.get('name')} | members={c.get('num_members', '?')} | {((c.get('topic') or {}).get('value') or '')[:80]}"
            for c in d.get("channels") or []
        ]
        return ("\n".join(lines) or "No channels visible."), False
    if tool == "slack_read_channel":
        cid = slack_channel_id(args.get("channel"))
        d = slack(
            "conversations.history",
            params={"channel": cid, "limit": _bi_int(args.get("limit"), 15, 1, 30)},
        )
        lines = [
            f"[{m.get('ts')}] {m.get('user', '?')}: {m.get('text', '')}"
            for m in reversed(d.get("messages") or [])
        ]
        return ("\n".join(lines) or "No messages."), False
    if tool == "slack_post_message":
        cid = slack_channel_id(args.get("channel"))
        text = _bi_str(args.get("text"), 3000)
        if not text:
            return "text is required.", True
        slack("chat.postMessage", http="POST", body={"channel": cid, "text": text})
        return "Message posted.", False

    gh = "https://api.github.com"
    if tool == "github_list_repos":
        d = _builtin_request(
            row,
            "GET",
            f"{gh}/user/repos",
            params={
                "sort": "updated",
                "per_page": _bi_int(args.get("max_results"), 10, 1, 30),
            },
        )
        lines = [
            f"{r['full_name']} | {'private' if r.get('private') else 'public'} | ★{r.get('stargazers_count', 0)} | {(r.get('description') or '')[:100]}"
            for r in d
        ]
        return ("\n".join(lines) or "No repositories."), False
    if tool == "github_list_issues":
        repo = _bi_str(args.get("repo"), 120)
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            return "repo must look like 'owner/name'.", True
        state = (
            args.get("state")
            if args.get("state") in ("open", "closed", "all")
            else "open"
        )
        d = _builtin_request(
            row,
            "GET",
            f"{gh}/repos/{repo}/issues",
            params={"state": state, "per_page": 20},
        )
        lines = [
            f"#{i['number']} [{i['state']}]{' (PR)' if i.get('pull_request') else ''} {i['title']} — {i['user']['login']}"
            for i in d
        ]
        return ("\n".join(lines) or "No issues."), False
    if tool == "github_search":
        kind = (
            args.get("kind")
            if args.get("kind") in ("repos", "issues", "code")
            else "repos"
        )
        path = {"repos": "repositories", "issues": "issues", "code": "code"}[kind]
        d = _builtin_request(
            row,
            "GET",
            f"{gh}/search/{path}",
            params={"q": _bi_str(args.get("query"), 256), "per_page": 10},
        )
        out = []
        for it in d.get("items") or []:
            if kind == "repos":
                out.append(
                    f"{it['full_name']} | ★{it.get('stargazers_count', 0)} | {(it.get('description') or '')[:100]}"
                )
            elif kind == "issues":
                out.append(
                    f"{it.get('repository_url', '').split('repos/')[-1]}#{it['number']} {it['title']}"
                )
            else:
                out.append(f"{it['repository']['full_name']}: {it['path']}")
        return ("\n".join(out) or "No results."), False

    return "Unknown tool.", True


# ── MCP agent stage (runs inside the chat stream) ───────────────────────────
# For every chat message of a user who has connected MCP servers:
#   1. a small, fast "router" model is shown the tools the user ENABLED and
#      decides whether any are needed (and fills in the arguments) — real
#      function calling, replacing the old keyword-overlap guess;
#   2. each call is executed live on the MCP server while the browser receives
#      `mcp` SSE events (start → done) that drive the "Tool calling MCP server"
#      row in the chat;
#   3. results are folded into the answering model's system prompt (via
#      build_tool_context, which every model branch already calls).
# If a server answers 401/403, or the message clearly needs a connector that
# isn't connected, a `needs_connect` event makes the chat show a clickable
# "Connect <name>" chip.
_MCP_MAX_ROUNDS = (
    8  # router <-> tool loop (Composio needs search -> connect -> execute)
)


_MCP_MAX_CALLS = 12


_MCP_MAX_TOOLS_TO_ROUTER = 64


_MCP_TIME_BUDGET_S = 100


_MCP_RESULT_CHARS = 12000  # per result, in the answering model's prompt


_MCP_ROUTER_RESULT_CHARS = 6000  # per result, fed back to the router


_MCP_CONTEXT_TOTAL_CHARS = 40000


_MCP_CALL_TIMEOUT_S = 60


# Only phrases that clearly ask to USE the service (a bare "github" or "email"
# in a normal question must not pop up a connect chip).
_MCP_BUILTIN_HINTS = {
    "gmail": r"\b(my|check|read|search|summari[sz]e|access|open|show|fetch|any|latest|new)\b.{0,30}\b(gmail|inbox|e-?mails?|mails?)\b|\bgmail\b.{0,20}\b(inbox|messages?|mails?)\b",
    "google_drive": r"\b(my|open|search|find|read|access|show)\b.{0,30}\b(google drive|gdrive|drive (files?|docs?|folders?))\b",
    "slack": r"\b(my|check|read|search|post|send|access|show)\b.{0,30}\bslack\b",
    "github": r"\b(my|check|list|open|search|access|show)\b.{0,30}\b(github( (repos?|repositories|issues?|prs?|pull requests?|notifications?))?)\b",
}


def _mcp_sse(obj: dict) -> str:
    return f"data: {json.dumps({'mcp': obj}, ensure_ascii=False)}\n\n"


def _mcp_attr(value, limit: int = 80) -> str:
    return re.sub(r'[<>"\'\n\r]', "", _neutralize_untrusted(value, limit)).strip()
