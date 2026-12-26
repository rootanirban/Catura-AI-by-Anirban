"""core.config (split from the original main.py)."""

import requests
import os
import logging
from app.services.agent_core import RetrySession

# Project root (the folder that holds static/ and web/).
PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
PAGES_DIR = os.path.join(PROJECT_ROOT, "web", "pages")
PUBLIC_DIR = os.path.join(PROJECT_ROOT, "web", "public")


# ── Centralized logging ────────────────────────────────────────────────────
# Was: 118 bare print() calls scattered through this file. print() has no
# levels (info/warning/error), can't be filtered, doesn't ship cleanly to a
# log aggregator, and on Render its stdout buffering can interleave oddly
# with SSE heartbeat writes. Every print() below has been converted to the
# matching logger call based on its emoji prefix (❌ → error, ⚠️ → warning,
# everything else → info), so verbosity can now be turned down in production
# (e.g. `logging.WARNING`) by changing the `level=` below — one place,
# instead of touching every call site again.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


logger = logging.getLogger("catura")


# ── Exception-handling policy ──────────────────────────────────────────────
# Broad `except Exception` blocks below are intentional in a few narrow
# places (best-effort cleanup, optional enrichment) but were previously
# used everywhere, which meant a real bug (e.g. a typo in a payload key
# raising TypeError/KeyError) looked identical in the logs to a transient
# network blip (requests.ConnectionError). The fix applied throughout this
# file:
#   1. Narrow `except` clauses to the specific exceptions a block can
#      actually raise (requests.exceptions.RequestException, KeyError,
#      TypeError, json.JSONDecodeError, etc.) wherever the failure mode is
#      known and expected — these are logged at WARNING/INFO without a
#      traceback, since they're routine.
#   2. Any remaining `except Exception` is a last-resort safety net for
#      *unexpected* errors only, and always logs via `logger.exception(...)`
#      (or the `_log_unexpected` helper below), which attaches the full
#      traceback — so a new bug is immediately visually distinct from a
#      known/expected failure in the logs.
#   3. A single top-level FastAPI exception handler (registered right after
#      `app = FastAPI()`) is the final backstop for anything that escapes
#      every route's own handling — it logs the full traceback once and
#      returns a generic 500 to the client, so unexpected errors can never
#      leak internals or crash silently.
def _log_unexpected(context: str, exc: Exception) -> None:
    """Log an exception that reached a generic `except Exception` fallback.

    Always includes the full traceback (via logger.exception) so these are
    easy to tell apart from routine, narrowly-caught, expected failures.
    """
    logger.exception(f"❌ [UNEXPECTED] {context}: {exc.__class__.__name__}: {exc}")


# ── Shared HTTP session (connection reuse / keep-alive) ────────────────────
# Every outbound call in this file (OpenRouter, Groq, Gemini,
# Supabase admin API, weather/finance/news tools, etc.) was going through
# the plain `requests.get`/`requests.post`/`requests.delete` module-level
# functions, each of which opens a brand-new TCP+TLS connection per call —
# there's no connection reuse between requests, even to the same host, even
# from the same worker thread. On a Render instance making dozens of
# outbound calls a minute, that's a fresh TLS handshake every time.
#
# A single process-wide `requests.Session()` reuses connections via
# HTTP keep-alive (urllib3's connection pooling) whenever consecutive calls
# hit the same host, which is the common case here (repeated OpenRouter/
# Groq/Gemini calls in particular). `requests.Session` is documented as
# thread-safe for making requests concurrently from multiple threads, which
# matters since these calls run inside `anyio`'s worker-thread pool — so one
# shared instance across all routes/threads is safe and correct.
#
# Everywhere below that used to call the bare `requests.get(...)` /
# `requests.post(...)` / `requests.delete(...)` functions now calls
# `_http.get(...)` / `_http.post(...)` / `_http.delete(...)` instead.
# `requests.exceptions.*` references are untouched — those are exception
# classes, not calls, and stay on the `requests` module itself.
_http = RetrySession()


_http.headers.update({"User-Agent": "CaturaAI/1.0"})


# ── Centralized session cookie helper ─────────────────────────────────────────
# Every place in this file that issues the session_id cookie must go through
# this helper so the security flags stay consistent. Never hand-construct a
# "session_id=..." Set-Cookie string anywhere else.
SESSION_COOKIE_MAX_AGE = 31536000  # 1 year, in seconds


def build_session_cookie(session_id: str) -> str:
    """Builds the hardened Set-Cookie header value for the session cookie.

    Flags:
      - Secure    -> cookie is only ever sent over HTTPS, never plain HTTP.
      - HttpOnly  -> not readable via document.cookie, so XSS can't steal it.
      - SameSite=Strict -> not sent on cross-site requests (tighter than Lax).
    """
    return (
        f"session_id={session_id}; Path=/; SameSite=Strict; "
        f"Max-Age={SESSION_COOKIE_MAX_AGE}; Secure; HttpOnly"
    )


def set_session_cookie(response, session_id: str) -> None:
    """Attaches the hardened session cookie to a Response/StreamingResponse object."""
    response.headers["Set-Cookie"] = build_session_cookie(session_id)


# ── Production Search Engine (Tavily + Serper + Firecrawl + Cohere) ──────────
try:
    from app.services.search.web_search_engine import (
        run_production_search,
        build_production_search_context,
        build_production_sources_payload,
    )

    PRODUCTION_SEARCH_ENABLED = True
    logger.info(
        "✅ [Search] Production search engine loaded (Tavily + Serper + Firecrawl + Cohere)"
    )
except ImportError as _e:
    PRODUCTION_SEARCH_ENABLED = False
    logger.warning(
        f"⚠️ [Search] Production engine not available ({_e}) — falling back to legacy Tavily/DDG"
    )


# ✅ SUPABASE CLIENT
SUPABASE_URL = os.getenv("SUPABASE_URL", "")


SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")
