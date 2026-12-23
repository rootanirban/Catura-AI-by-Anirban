"""api.pages (split from the original main.py)."""

from app.core.config import PAGES_DIR, PUBLIC_DIR
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse
import os
from urllib.parse import urlparse
from app.core.application import (
    BASE_DIR,
)
from app.core.security import (
    _CSP_MODE,
    _csp_cache,
)
from app.services.files import (
    app,
)


def _app_csp() -> str:
    if "v" in _csp_cache:
        return _csp_cache["v"]
    supa_host = (urlparse(os.getenv("SUPABASE_URL", "")).hostname or "").strip()
    connect = [
        "'self'",
        "https://en.wikipedia.org",
        # Firebase Realtime Database (live-sync) + Firebase/Google APIs
        "https://*.firebaseio.com",
        "wss://*.firebaseio.com",
        "https://*.firebasedatabase.app",
        "wss://*.firebasedatabase.app",
        "https://*.googleapis.com",
        # Puter.js (client-side models)
        "https://api.puter.com",
        "wss://api.puter.com",
        "https://*.puter.com",
        "wss://*.puter.com",
    ]
    if supa_host:
        connect += [f"https://{supa_host}", f"wss://{supa_host}"]
    connect += os.getenv("CSP_EXTRA_CONNECT_SRC", "").split()
    directives = [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://js.puter.com https://www.gstatic.com",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' data: https://fonts.gstatic.com",
        "img-src 'self' data: blob: https:",
        "media-src 'self' data: blob:",
        "connect-src " + " ".join(connect),
        "frame-src 'self' https://puter.com https://*.puter.com",
        "worker-src 'self' blob:",
        "manifest-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'self'",
    ]
    _csp_cache["v"] = "; ".join(directives)
    return _csp_cache["v"]


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" and _CSP_MODE in ("enforce", "report-only"):
        _csp_name = (
            "Content-Security-Policy"
            if _CSP_MODE == "enforce"
            else "Content-Security-Policy-Report-Only"
        )
        response.headers.setdefault(_csp_name, _app_csp())
    # same-origin-allow-popups (NOT same-origin): the connector OAuth popup and
    # Puter's sign-in popup both need to keep their window.opener link.
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers.setdefault(
            "Cross-Origin-Opener-Policy", "same-origin-allow-popups"
        )
    if request.url.path.startswith("/api/") or request.url.path in (
        "/chat",
        "/search",
        "/generate-title",
        "/detect_intent",
        "/delete_account",
    ):
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), payment=()")
    response.headers.setdefault(
        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
    )
    return response


# ============================================================
# ✅ CACHE CONTROL MIDDLEWARE
# ============================================================
@app.middleware("http")
async def add_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in ("/", "/auth") or request.url.path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif request.url.path in ["/manifest.json", "/service-worker.js"]:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


# ============================================================
# ✅ STATIC PAGE ROUTES
# ============================================================
@app.get("/")
def home():
    return FileResponse(os.path.join(PAGES_DIR, "index.html"), media_type="text/html")


@app.get("/auth.html")
def auth_page_html():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/auth", status_code=301)


@app.get("/auth")
def auth_page():
    p = os.path.join(PAGES_DIR, "auth.html")
    if not os.path.isfile(p):
        return JSONResponse({"error": "auth.html not found"}, status_code=404)
    return FileResponse(p, media_type="text/html")


@app.get("/manifest.json")
async def serve_manifest():
    p = os.path.join(PUBLIC_DIR, "manifest.json")
    if not os.path.isfile(p):
        return JSONResponse({"error": "manifest.json not found"}, status_code=404)
    return FileResponse(p, media_type="application/manifest+json")


@app.get("/service-worker.js")
async def serve_sw():
    p = os.path.join(PUBLIC_DIR, "service-worker.js")
    if not os.path.isfile(p):
        return JSONResponse({"error": "service-worker.js not found"}, status_code=404)
    return FileResponse(p, media_type="application/javascript")


@app.get("/share/{slug}")
def share_page(slug: str):
    # Serves the read-only viewer shell. The page itself fetches the
    # actual conversation from Supabase client-side using the slug —
    # this route just needs to exist so refresh / direct-visit works
    # (i.e. it's not a client-side-only route that 404s on reload).
    p = os.path.join(PAGES_DIR, "share.html")
    if not os.path.isfile(p):
        return JSONResponse({"error": "share.html not found"}, status_code=404)
    return FileResponse(p, media_type="text/html")
