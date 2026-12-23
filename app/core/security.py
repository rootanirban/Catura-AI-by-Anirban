"""core.security (split from the original main.py)."""
from fastapi import HTTPException, Header
import anyio
import os
import time as _rl_time
import threading as _rl_threading
from collections import OrderedDict as _RL_OrderedDict
from app.core.application import (
    supabase,
)


async def _db(func, *args, **kwargs):
    """
    Run a blocking call (supabase-py, or anything else synchronous) in a
    worker thread instead of the event loop.

    supabase-py has no official async client, so every `supabase.table(...)`
    / `supabase.auth.get_user(...)` call is a blocking network call. Calling
    one of those directly inside an `async def` route freezes Uvicorn's
    single-threaded event loop for the duration of the call — no other
    request (not even /health) can be served in the meantime. Wrapping the
    call with this helper (a thin wrapper over anyio.to_thread.run_sync, the
    mechanism FastAPI itself uses for sync path operations) moves it off the
    event loop so concurrent requests keep flowing.

    Usage:  result = await _db(lambda: supabase.table("x").select("*").execute())
    """
    return await anyio.to_thread.run_sync(lambda: func(*args, **kwargs))


# ✅ AUTH DEPENDENCY — validates Supabase JWT from Authorization header
async def require_auth(authorization: str = Header(default=None)) -> dict:
    """
    FastAPI dependency that requires a valid Supabase-issued JWT.
    Expects header: Authorization: Bearer <access_token>
    Raises 401 if missing/invalid. Returns {"user_id": ..., "email": ...} on success.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401, detail="Missing or malformed Authorization header"
        )

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer token")

    try:
        # Validate against Supabase using the anon-key client (not the admin client).
        # This runs on every authenticated request, so keeping it off the event
        # loop (via _db) matters a lot for concurrency. Any failure here (bad
        # signature, expired token, network hiccup talking to Supabase) is an
        # expected "not authenticated" case — gotrue doesn't expose a single
        # stable exception type across versions, so we deliberately treat any
        # failure as "invalid token" rather than leaking internals.
        user_response = await _db(supabase.auth.get_user, token)
    except Exception as e:
        raise HTTPException(status_code=401, detail="Invalid or expired token") from e

    user = getattr(user_response, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return {"user_id": user.id, "email": user.email}


class LRUDict(_RL_OrderedDict):
    """
    Ordinary dict semantics, but bounded: once `maxsize` keys are stored,
    the least-recently-used key is evicted on the next insert. Access via
    __getitem__ or get_touch() refreshes recency.
    """

    def __init__(self, maxsize=5000, *args, **kwargs):
        self.maxsize = maxsize
        super().__init__(*args, **kwargs)

    def __getitem__(self, key):
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def __setitem__(self, key, value):
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        if len(self) > self.maxsize:
            self.popitem(last=False)  # evict oldest / least-recently-used

    def get_touch(self, key, default=None):
        if key in self:
            self.move_to_end(key)
            return super().__getitem__(key)
        return default


# 🧠 In-memory session store — was a plain `{}`, which never removes a
# session_id once created, so the process grew forever on a long-running
# Render instance (each session's message list was capped at 40, but the
# dict of sessions itself was unbounded — a slow memory leak / eventual
# OOM risk). Reuses the same bounded LRU-eviction pattern as
# _chat_rate_store below: once 20,000 distinct sessions are stored, the
# least-recently-used session is evicted automatically on the next insert.
# All existing `user_memory[session_id] = ...` / `user_memory[session_id]`
# call sites work unchanged since LRUDict is a drop-in OrderedDict subclass.
user_memory: "LRUDict" = LRUDict(maxsize=20000)


# ============================================================
# ✅ FAIR-USE QUOTA — 15 messages per model per rolling 20-minute window
# Keyed on "user_id:model" so each model has its own independent counter.
# In-memory + a lock: fine for a single Render instance. If this app ever
# scales to multiple instances/dynos, this must move to Redis (e.g.
# INCR + PEXPIRE or a sorted-set sliding-window) since each instance would
# otherwise track its own independent counters and users could get up to
# N_instances × 15 messages per window by hitting different instances.
# ============================================================
CHAT_RATE_LIMIT = 15  # messages


CHAT_RATE_WINDOW_SECONDS = 20 * 60  # 20 minutes, rolling — not a fixed clock reset


_chat_rate_store: "LRUDict" = LRUDict(maxsize=20000)  # "user_id:model" -> [timestamps]


_chat_rate_lock = _rl_threading.Lock()


def _chat_quota_check(user_id: str, model: str):
    """
    Call once, at the very start of /chat, before any upstream AI call.
    Returns (allowed, remaining, reset_epoch_seconds, retry_after_seconds).
    """
    key = f"{user_id}:{model}"
    now = _rl_time.time()
    with _chat_rate_lock:
        timestamps = _chat_rate_store.get_touch(key, [])
        # Rolling window — each timestamp expires independently 20 min after it was recorded
        timestamps = [ts for ts in timestamps if now - ts < CHAT_RATE_WINDOW_SECONDS]

        if len(timestamps) >= CHAT_RATE_LIMIT:
            oldest = timestamps[0]
            reset_epoch = oldest + CHAT_RATE_WINDOW_SECONDS
            retry_after = max(1, int(round(reset_epoch - now)))
            _chat_rate_store[key] = (
                timestamps  # keep pruned list; don't record this rejected attempt
            )
            return False, 0, reset_epoch, retry_after

        timestamps.append(now)
        _chat_rate_store[key] = timestamps
        remaining = CHAT_RATE_LIMIT - len(timestamps)
        reset_epoch = timestamps[0] + CHAT_RATE_WINDOW_SECONDS
        return True, remaining, reset_epoch, 0


# Every model key POST /chat accepts. The quota key, the pool lookup and the
# routing branches all use THIS normalised value — never the raw client string —
# so inventing model names can no longer mint fresh quota buckets.
# KEEP IN SYNC with `model_pools` / `GEMMA_GOOGLE_MODELS` inside chat_post()
# (a runtime check there logs a warning if they ever drift apart).
_CHAT_MODEL_KEYS = frozenset(
    {
        "dagr",
        "apep",
        "sambhav",
        "nivo",
        "glm",
        "gpt6_luna",
        "mercury3",
        "muse_glimmer",
        "cohere_plus",
        "fable52",
        "cohere",
        "nemotron",
        "n_nano",
        "omni",
        "gemma",
        "gemma4",
        "gemini35flash",
        "gemini4hydrogen",
        "qwen4max",
        "kimik31pro",
        "glm54",
    }
)


_MAX_FILE_URLS_PER_REQUEST = 10


def _normalize_chat_model(raw) -> str:
    key = raw.strip().lower() if isinstance(raw, str) else ""
    return key if key in _CHAT_MODEL_KEYS else "dagr"


# ✅ RENDER APP URL
APP_URL = os.getenv("APP_URL", "https://my-ai-assistant-9bbd.onrender.com/")


# ✅ API KEYS (set these as environment variables)
OPENWEATHER_API_KEY = os.getenv(
    "OPENWEATHER_API_KEY", ""
)  # https://openweathermap.org/api (free)


NEWSDATA_API_KEY = os.getenv("NEWSDATA_API_KEY", "")  # https://newsdata.io (free)


ALPHAVANTAGE_KEY = os.getenv(
    "ALPHAVANTAGE_API_KEY", ""
)  # https://www.alphavantage.co (free)


CRICAPI_KEY = os.getenv("CRICAPI_KEY", "")  # https://www.cricapi.com (free)


GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")  # https://aistudio.google.com (free)


# Gemini 4 Hydrogen thinking level: auto | low | medium | high | xhigh
#   auto   (default) = picks low/medium/high per message (greetings -> low,
#                      code/math/files -> high). Fast for simple chat.
#   xhigh  = Google says it is for the very hardest problems and can "overthink"
#            simple prompts for minutes. Only set it manually if you want that.
# "minimal" is rejected by this model.
GEMINI_HYDROGEN_THINKING_LEVEL = (
    os.getenv("GEMINI_HYDROGEN_THINKING_LEVEL", "auto").strip().lower()
)


try:
    GEMINI_HYDROGEN_MAX_OUTPUT_TOKENS = int(
        os.getenv("GEMINI_HYDROGEN_MAX_OUTPUT_TOKENS", "32768")
    )
except ValueError:
    GEMINI_HYDROGEN_MAX_OUTPUT_TOKENS = 32768


TAVILY_API_KEY = os.getenv(
    "TAVILY_API_KEY", ""
)  # https://tavily.com (free — 1000 searches/month)


GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")  # https://console.groq.com (free tier)


ZAI_API_KEY = os.getenv("ZAI_API_KEY", "")  # https://z.ai (GLM-4.7-Flash — free tier)


SERPER_API_KEY = os.getenv(
    "SERPER_API_KEY", ""
)  # https://serper.dev (2500 free searches)


FIRECRAWL_API_KEY = os.getenv(
    "FIRECRAWL_API_KEY", ""
)  # https://firecrawl.dev (free tier)


COHERE_API_KEY = os.getenv(
    "COHERE_API_KEY", ""
)  # https://cohere.com (1000 free reranks/month)


APP_VERSION = "0.0.507"


# ============================================================
# ✅ SECURITY HEADERS MIDDLEWARE
# ============================================================
# Content-Security-Policy for the app shell (GET /).
#   CSP_MODE=report-only (default) → violations are only logged in the browser
#                                    console; nothing is blocked. Start here.
#   CSP_MODE=enforce               → blocks violations. Flip once the console is clean.
#   CSP_MODE=off                   → no CSP header.
# Extra origins (e.g. a Firebase RTDB URL we couldn't see) can be added without
# a code change: CSP_EXTRA_CONNECT_SRC="https://x.firebaseio.com wss://x.firebaseio.com".
# 'unsafe-inline' for scripts stays for now because the HTML uses inline onclick
# handlers; connect-src / frame-ancestors / object-src / base-uri still limit what
# an injected script can do (notably: fetch() to an attacker's server is blocked).
_CSP_MODE = os.getenv("CSP_MODE", "report-only").strip().lower()


_csp_cache = {}
