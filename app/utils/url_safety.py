"""utils.url_safety (split from the original main.py)."""
import requests
import os
import ipaddress
import socket
from urllib.parse import urlparse
from app.core.config import (
    SUPABASE_URL,
    logger,
)


# ── File content fetcher ──────────────────────────────────────────────────────
# Extension → broad category map used when Content-Type is missing/wrong
_CODE_EXTENSIONS = {
    "py",
    "js",
    "ts",
    "jsx",
    "tsx",
    "html",
    "htm",
    "css",
    "json",
    "java",
    "c",
    "cpp",
    "cs",
    "go",
    "rs",
    "rb",
    "php",
    "swift",
    "kt",
    "sh",
    "bash",
    "zsh",
    "xml",
    "yaml",
    "yml",
    "toml",
    "md",
    "markdown",
    "sql",
    "r",
    "lua",
    "dart",
    "scala",
    "hs",
    "txt",
    "csv",
    "dockerfile",
    "makefile",
    "gitignore",
    "env",
    "ini",
    "cfg",
    "conf",
    "log",
}


_IMAGE_EXTENSIONS = {
    "jpg",
    "jpeg",
    "png",
    "gif",
    "webp",
    "bmp",
    "svg",
    "ico",
    "tiff",
    "tif",
}


_PDF_EXTENSION = {"pdf"}


_DOC_EXTENSIONS = {"doc", "docx"}


MAX_TEXT_FILE_BYTES = 200_000  # ~200 KB — enough for large code files


MAX_IMAGE_B64_BYTES = 4_000_000  # 4 MB base64 limit for vision APIs


MAX_IMAGE_RAW_BYTES = (
    15_000_000  # 15 MB raw download ceiling for images (before compression)
)


MAX_BINARY_DOC_BYTES = (
    15_000_000  # 15 MB raw download ceiling for PDF/docx (need full body to parse)
)


HARD_DOWNLOAD_CEILING_BYTES = (
    25_000_000  # 25 MB — reject anything claiming to be bigger than this, of any type
)


def _read_capped(resp, cap_bytes: int):
    """
    Reads a streaming `requests` response in chunks, stopping as soon as
    more than `cap_bytes` have been read — so we never buffer more than
    ~cap_bytes (+ one chunk) into memory, regardless of how large the
    remote file actually is.

    Returns (data: bytes, was_truncated: bool). `data` is capped to
    exactly `cap_bytes`.
    """
    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=8192):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total > cap_bytes:
            break
    data = b"".join(chunks)
    return data[:cap_bytes], total > cap_bytes


def _ext(url: str) -> str:
    """Return lowercase extension from a URL path, no dot."""
    path = url.split("?")[0].rstrip("/")
    dot = path.rfind(".")
    return path[dot + 1 :].lower() if dot != -1 else ""


# ── SSRF protection for user-supplied file URLs ───────────────────────────────
# Only ever fetch files from hosts we explicitly trust (our own Supabase
# storage project, plus anything added via FILE_FETCH_EXTRA_HOSTS). This is
# resolved lazily (not at import time) so it always reflects the current
# SUPABASE_URL / env, and it re-validates on every call so nothing can bypass
# it by importing the module differently.
def _get_allowed_file_hosts() -> set:
    hosts = set()
    try:
        supa_host = urlparse(SUPABASE_URL).hostname
        if supa_host:
            hosts.add(supa_host.lower())
    except (ValueError, AttributeError) as e:
        logger.warning(
            f"⚠️ [_get_allowed_file_hosts] could not parse SUPABASE_URL: {e}"
        )
    extra = os.getenv("FILE_FETCH_EXTRA_HOSTS", "")
    for h in extra.split(","):
        h = h.strip().lower()
        if h:
            hosts.add(h)
    return hosts


# ── SSRF protection for /api/skills/install ───────────────────────────────
# Skills are fetched from GitHub (raw file or blob link, auto-converted).
# This is a *separate* allow-list from _get_allowed_file_hosts() (our own
# Supabase storage host) — skill installs have no business reaching our own
# storage bucket or anywhere else, so they get their own narrow host list.
def _get_allowed_skill_hosts() -> set:
    hosts = {"github.com", "raw.githubusercontent.com"}
    extra = os.getenv("SKILL_FETCH_EXTRA_HOSTS", "")
    for h in extra.split(","):
        h = h.strip().lower()
        if h:
            hosts.add(h)
    return hosts


def _is_safe_public_url(url: str, allowed_hosts: set | None = None) -> tuple:
    """
    Returns (ok: bool, reason: str). Blocks:
      - non-http(s) schemes
      - hosts outside the allow-list (defaults to our own Supabase storage
        domain; pass a different `allowed_hosts` set to validate URLs
        against a different trusted host list, e.g. GitHub for skill installs)
      - hostnames that resolve to private / loopback / link-local / reserved
        IPs (defeats DNS rebinding, cloud metadata endpoints like
        169.254.169.254, localhost, internal Render service addresses, etc.)
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "Malformed URL"

    if parsed.scheme not in ("https", "http"):
        return False, "Unsupported URL scheme"

    if not parsed.hostname:
        return False, "URL has no hostname"

    allowed_hosts = (
        allowed_hosts if allowed_hosts is not None else _get_allowed_file_hosts()
    )
    if not allowed_hosts:
        # Fail closed: if we don't know our own storage host, don't fetch anything.
        return False, "File fetching is not configured (no allowed hosts)"

    if parsed.hostname.lower() not in allowed_hosts:
        return False, "URL host is not on the allowed file-storage domain"

    # Resolve the hostname and reject anything pointing at internal/private
    # network space. This also defeats DNS-rebinding attacks where the
    # allow-listed hostname is later re-pointed at an internal IP, since we
    # resolve fresh on every call right before use.
    try:
        resolved_ips = {res[4][0] for res in socket.getaddrinfo(parsed.hostname, None)}
    except (socket.gaierror, UnicodeError) as e:
        logger.info(
            f"[_is_safe_public_url] DNS resolution failed for {parsed.hostname!r}: {e}"
        )
        return False, "Could not resolve host"

    for ip_str in resolved_ips:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, "Invalid resolved IP"
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False, "URL resolves to a private/internal address"

    return True, ""


class _MCPBlocked(Exception):
    """Raised when an MCP URL fails the public-https / non-internal-IP check."""


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)  # ::ffff:127.0.0.1 etc.
    if mapped is not None:
        ip = mapped
    # is_global is False for private, loopback, link-local, reserved, CGNAT
    # (100.64/10), documentation ranges, etc.
    return bool(ip.is_global) and not ip.is_multicast


def _resolve_public_https_url(url: str):
    """Returns (host, port, [ip, ...]) or raises _MCPBlocked."""
    try:
        parsed = urlparse(url)
        port = parsed.port or 443
    except ValueError:
        raise _MCPBlocked("Malformed URL")
    if parsed.scheme != "https":
        raise _MCPBlocked("MCP server URL must use https")
    if not parsed.hostname:
        raise _MCPBlocked("URL has no hostname")
    if parsed.username or parsed.password:
        raise _MCPBlocked("Credentials in the URL are not allowed")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise _MCPBlocked("Could not resolve host")
    ips = []
    for info in infos:
        ip = info[4][0]
        if not _is_public_ip(ip):
            raise _MCPBlocked("URL resolves to a non-public address")
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise _MCPBlocked("Could not resolve host")
    return host, port, ips


class _PinnedHostAdapter(requests.adapters.HTTPAdapter):
    """Connects to whatever IP is in the URL, but uses `hostname` for TLS SNI and
    certificate verification (classic DNS-pinning recipe)."""

    def __init__(self, hostname, *args, **kwargs):
        self._pinned_hostname = hostname  # must be set before super().__init__
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["server_hostname"] = self._pinned_hostname
        pool_kwargs["assert_hostname"] = self._pinned_hostname
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)


def _mcp_post_sync(url: str, payload: dict, headers: dict | None, timeout: float):
    """Blocking, SSRF-safe POST for MCP servers. Validates the URL right now,
    pins the validated IP, never follows redirects. Raises _MCPBlocked."""
    host, port, ips = _resolve_public_https_url(url)
    parsed = urlparse(url)
    default_port = port == 443
    req_headers = dict(headers or {})
    req_headers["Host"] = host if default_port else f"{host}:{port}"
    last_exc = None
    for ip in ips[:3]:
        ip_literal = f"[{ip}]" if ":" in ip else ip
        netloc = ip_literal if default_port else f"{ip_literal}:{port}"
        pinned_url = parsed._replace(netloc=netloc).geturl()
        session = requests.Session()
        session.trust_env = False  # ignore HTTP(S)_PROXY — it would defeat pinning
        session.mount("https://", _PinnedHostAdapter(host))
        try:
            return session.post(
                pinned_url,
                json=payload,
                headers=req_headers,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.exceptions.ConnectionError as e:
            last_exc = e  # try the next validated IP
        finally:
            session.close()
    raise last_exc


async def _safe_httpx_get(
    url: str, allowed_hosts: set, timeout: float = 15.0, max_redirects: int = 5
):
    """
    SSRF-safe async GET: validates `url` against `allowed_hosts` (host
    allow-list + private/loopback/link-local IP rejection, via
    _is_safe_public_url) *before* every single request — including
    redirects. `follow_redirects` is intentionally left off: a host that
    passes the allow-list on the first request could otherwise 302 us
    anywhere (e.g. an internal address or cloud metadata endpoint), so each
    redirect hop is re-validated by hand instead of trusted blindly.

    Returns (response: httpx.Response | None, error: str | None).
    """
    import httpx as _safe_httpx

    ok, reason = _is_safe_public_url(url, allowed_hosts=allowed_hosts)
    if not ok:
        return None, f"URL not allowed: {reason}"

    async with _safe_httpx.AsyncClient(
        timeout=timeout, follow_redirects=False
    ) as client:
        hops = 0
        while True:
            resp = await client.get(url)
            if resp.status_code not in (301, 302, 303, 307, 308):
                return resp, None
            hops += 1
            if hops > max_redirects:
                return None, "Too many redirects"
            location = resp.headers.get("Location")
            if not location:
                return None, "Redirect with no Location header"
            next_url = str(_safe_httpx.URL(url).join(location))
            ok, reason = _is_safe_public_url(next_url, allowed_hosts=allowed_hosts)
            if not ok:
                return None, f"Redirect target not allowed: {reason}"
            url = next_url


def _client_safe_error(e: Exception, context: str = "") -> str:
    """
    Use this everywhere an exception needs to be reflected back to the
    client (JSON error body, SSE `error` event, etc.).

    Never put `str(e)` directly into a response: exception text can contain
    internal file paths, Supabase/SQL error internals, upstream hostnames,
    or other implementation details that are useful in server logs but are
    an information-disclosure risk if sent to the browser. This logs the
    full exception (same `print`-based logging style already used
    throughout this file, so it still shows up in Render's log viewer) and
    returns a single generic, safe string for the response body instead.
    """
    logger.error(f"❌ [{context or 'error'}] {type(e).__name__}: {e}")
    return "Something went wrong. Please try again."
