"""core.application (split from the original main.py)."""

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import os
from supabase import create_client, Client
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from app.core.config import (
    SUPABASE_KEY,
    SUPABASE_URL,
    logger,
)
from app.services.files import (
    app,
)
from app.core.config import PROJECT_ROOT


# ── Single top-level handler for genuinely unexpected exceptions ──────────
# This is the final backstop: individual routes below still catch and
# narrow the exceptions they expect (network errors, bad JSON, missing
# keys, auth failures) and respond appropriately. Anything that isn't
# caught there — a real bug — lands here exactly once, gets logged with a
# full traceback, and the client gets a generic, non-leaky 500. This is
# what makes a *new* bug visibly different from routine, expected errors.
@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(
        f"❌ [UNHANDLED] {request.method} {request.url.path} — "
        f"{exc.__class__.__name__}: {exc}"
    )
    return JSONResponse(
        status_code=500,
        content={"ok": False, "error": "Internal server error"},
    )


limiter = Limiter(key_func=get_remote_address)


app.state.limiter = limiter


app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# ✅ CORS MIDDLEWARE
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://catura.duckdns.org",
        "https://my-ai-assistant-9bbd.onrender.com",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)


# ✅ MOUNT STATIC FILES
BASE_DIR = PROJECT_ROOT


STATIC_DIR = os.path.join(BASE_DIR, "static")


os.makedirs(STATIC_DIR, exist_ok=True)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError(
        "SUPABASE_URL and SUPABASE_KEY must be set (see your Render environment variables)."
    )


supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


# Admin client uses service_role key → bypasses Row Level Security for server-side writes
# Set SUPABASE_SERVICE_KEY in your Render env vars (Supabase → Project Settings → API → service_role)
_svc_key = os.getenv("SUPABASE_SERVICE_KEY", "") or os.getenv(
    "SUPABASE_SERVICE_ROLE_KEY", ""
)


_supabase_admin: Client = (
    create_client(SUPABASE_URL, _svc_key) if _svc_key else supabase
)
