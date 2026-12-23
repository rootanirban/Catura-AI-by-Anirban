"""api.privacy (split from the original main.py)."""

from app.core.config import PUBLIC_DIR
from fastapi import Request, Depends
from fastapi.responses import FileResponse, JSONResponse
import requests
import os
import json
import ipaddress
from datetime import timezone
from app.services.answering import self_improve as si
from pydantic import BaseModel as _BaseModel
from typing import Optional as _Optional, List as _List, Any as _Any, Dict as _Dict
from datetime import datetime as _dt
from app.core.application import (
    BASE_DIR,
    _supabase_admin,
    limiter,
    supabase,
)
from app.core.security import (
    _db,
    require_auth,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)
from app.utils.url_safety import (
    _is_public_ip,
)
from app.utils.text import (
    _sanitize,
)
from app.services.files import (
    app,
)


@app.get("/robots.txt")
async def serve_robots():
    p = os.path.join(PUBLIC_DIR, "robots.txt")
    if not os.path.isfile(p):
        return JSONResponse({"error": "robots.txt not found"}, status_code=404)
    return FileResponse(p, media_type="text/plain")


# ✅ ADD THIS ↓
@app.get("/sitemap.xml")
async def serve_sitemap():
    p = os.path.join(PUBLIC_DIR, "sitemap.xml")
    if not os.path.isfile(p):
        return JSONResponse({"error": "sitemap.xml not found"}, status_code=404)
    return FileResponse(p, media_type="application/xml")


# ── Pydantic models ───────────────────────────────────────────
class _AnalyticsEvent(_BaseModel):
    anonymous_user_id: str
    event_name: str
    metadata: _Dict[str, _Any] = {}


class _AnalyticsBatch(_BaseModel):
    events: _List[_AnalyticsEvent]


class _TrainingConvo(_BaseModel):
    anonymous_user_id: str
    sanitized_user_message: str
    sanitized_assistant_response: str
    feedback_score: _Optional[float] = None
    language: _Optional[str] = "en"
    coarse_region: _Optional[str] = None


class _TrainingBatch(_BaseModel):
    conversations: _List[_TrainingConvo]


# ── Memory request models ─────────────────────────────────────
# ── IP → coarse region helper ─────────────────────────────────
def _client_ip(request: Request) -> str:
    """Best-effort real client IP, safe against X-Forwarded-For spoofing.

    A client can put anything it likes at the FRONT of X-Forwarded-For; each
    trusted proxy appends the address it actually saw to the END. So we take the
    Nth entry from the right, where N = TRUSTED_PROXY_HOPS (default 1: the
    platform's edge proxy, e.g. Render). Set TRUSTED_PROXY_HOPS=2 if another
    proxy/CDN (e.g. Cloudflare) sits in front, or 0 to ignore the header.
    Returns "" if no valid IP can be determined.
    """
    try:
        hops = max(0, int(os.getenv("TRUSTED_PROXY_HOPS", "1")))
    except ValueError:
        hops = 1
    candidate = ""
    xff = [
        x.strip()
        for x in request.headers.get("x-forwarded-for", "").split(",")
        if x.strip()
    ]
    if hops > 0 and len(xff) >= hops:
        candidate = xff[-hops]
    elif request.client:
        candidate = request.client.host or ""
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


def _coarse_region_from_request(request: Request) -> _Optional[str]:
    """Extract country/region from the client IP — never stores raw IP."""
    try:
        ip = _client_ip(request)
        if not ip or not _is_public_ip(ip):
            return None
        # Use ipapi.co free tier — returns country_name, region
        r = _http.get(f"https://ipapi.co/{ip}/json/", timeout=3)
        if r.status_code == 200:
            d = r.json()
            return d.get("country_name") or d.get("country") or None
    except (requests.exceptions.RequestException, ValueError, KeyError) as e:
        logger.info(f"[_coarse_region_from_request] lookup failed (non-fatal): {e}")
    return None


# ── Analytics endpoint ────────────────────────────────────────
@app.post("/api/privacy/analytics")
@limiter.limit("30/minute")
async def collect_analytics(
    batch: _AnalyticsBatch, request: Request, auth: dict = Depends(require_auth)
):
    """
    Receives batched analytics events.
    • Strips any PII from metadata values before storage.
    • Stores to analytics_events table in Supabase.
    • Never logs raw IP addresses.
    """
    try:
        rows = []
        for ev in batch.events[:50]:  # cap at 50 per batch
            # Sanitize any string values in metadata
            safe_meta = {
                k: _sanitize(str(v)) if isinstance(v, str) else v
                for k, v in ev.metadata.items()
                if k not in ("password", "token", "key", "secret", "auth")
            }
            if len(json.dumps(safe_meta, default=str)) > 2000:
                continue  # cap per-event metadata size (storage-exhaustion guard)
            rows.append(
                {
                    "anonymous_user_id": ev.anonymous_user_id[:64],
                    "event_name": ev.event_name[:64],
                    "metadata": safe_meta,
                    "created_at": _dt.now(timezone.utc).isoformat(),
                }
            )

        if rows:
            await _db(lambda: supabase.table("analytics_events").insert(rows).execute())

        return JSONResponse({"ok": True, "stored": len(rows)})
    except Exception as e:
        # Never surface internal errors to client — but do log with a
        # traceback so a real bug in the batch-insert path isn't invisible.
        _log_unexpected("Analytics collect", e)
        return JSONResponse({"ok": False}, status_code=200)  # always 200 to client


# ── Training endpoint ─────────────────────────────────────────
@app.post("/api/privacy/training")
@limiter.limit("12/minute")
async def collect_training(
    batch: _TrainingBatch, request: Request, auth: dict = Depends(require_auth)
):
    """
    Receives batched training conversations.
    • Runs server-side PII sanitization on top of client-side sanitization.
    • Resolves coarse region from IP (country only) — raw IP is discarded.
    • Stores to training_conversations table in Supabase.
    • Models are NEVER trained live — data feeds offline dataset pipeline only.
    """
    try:
        coarse_region = _coarse_region_from_request(request)
        rows = []
        for convo in batch.conversations[:10]:  # cap at 10 per batch
            # Double-sanitize (client already ran PII filter, we run it again server-side)
            clean_user = _sanitize(convo.sanitized_user_message)
            clean_asst = _sanitize(convo.sanitized_assistant_response)

            # Skip if either side is empty after sanitization
            if not clean_user.strip() or not clean_asst.strip():
                continue

            rows.append(
                {
                    "anonymous_user_id": convo.anonymous_user_id[:64],
                    "sanitized_user_message": clean_user[:4000],
                    "sanitized_assistant_response": clean_asst[:8000],
                    "feedback_score": convo.feedback_score,
                    "language": (convo.language or "en")[:10],
                    "coarse_region": coarse_region,
                    "created_at": _dt.now(timezone.utc).isoformat(),
                }
            )

        if rows:
            await _db(
                lambda: supabase.table("training_conversations").insert(rows).execute()
            )

        return JSONResponse({"ok": True, "stored": len(rows)})
    except Exception as e:
        _log_unexpected("Training collect", e)
        return JSONResponse({"ok": False}, status_code=200)


# ── Quality signal helper (called from existing thumbs up/down) ─
@app.post("/api/privacy/feedback")
@limiter.limit("30/minute")
async def collect_feedback(request: Request, auth: dict = Depends(require_auth)):
    """Single-event shortcut for thumbs up/down — wires into training pipeline."""
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"ok": False}, status_code=200)
        score = body.get("score")  # 1 or -1
        score = (
            max(-1.0, min(1.0, float(score)))
            if isinstance(score, (int, float)) and not isinstance(score, bool)
            else None
        )
        user_msg = _sanitize(str(body.get("user_message") or ""))
        asst_resp = _sanitize(str(body.get("assistant_response") or ""))
        anon_id = str(body.get("anonymous_user_id") or "unknown")[:64]
        coarse_region = _coarse_region_from_request(request)

        if user_msg and asst_resp:
            await _db(
                lambda: supabase.table("training_conversations")
                .insert(
                    {
                        "anonymous_user_id": anon_id,
                        "sanitized_user_message": user_msg[:4000],
                        "sanitized_assistant_response": asst_resp[:8000],
                        "feedback_score": score,
                        "language": str(body.get("language") or "en")[:10],
                        "coarse_region": coarse_region,
                        "created_at": _dt.now(timezone.utc).isoformat(),
                    }
                )
                .execute()
            )

        return JSONResponse({"ok": True})
    except Exception as e:
        _log_unexpected("Feedback collect", e)
        return JSONResponse({"ok": False}, status_code=200)


# ── Self-improve Step 3: thumbs tied to the exact answer ─────────────────────
@app.post("/api/si/feedback")
@limiter.limit("30/minute")
async def si_feedback(request: Request, auth: dict = Depends(require_auth)):
    """Rate ONE logged answer (+1 / -1 / 0). Only the owner of the row can rate it."""
    try:
        b = await request.json()
        if not isinstance(b, dict):
            return JSONResponse({"ok": False}, status_code=200)
        score = int(b.get("score", 0))
        iid = str(b.get("interaction_id", ""))[:64]
        if not iid:
            return JSONResponse({"ok": False}, status_code=200)
        ok = await _db(si.record_feedback, _supabase_admin, auth["user_id"], iid, score)
        return JSONResponse({"ok": bool(ok)}, status_code=200)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False}, status_code=200)
    except Exception as e:
        _log_unexpected("SI feedback", e)
        return JSONResponse({"ok": False}, status_code=200)


@app.post("/api/si/clear")
@limiter.limit("5/minute")
async def si_clear(request: Request, auth: dict = Depends(require_auth)):
    """Delete every answer saved for self-improvement for THIS user (right to delete)."""
    try:
        await _db(
            lambda: _supabase_admin.table("interactions")
            .delete()
            .eq("user_id", auth["user_id"])
            .execute()
        )
        return JSONResponse({"ok": True}, status_code=200)
    except Exception as e:
        _log_unexpected("SI clear", e)
        return JSONResponse({"ok": False}, status_code=200)


class _CoarseCoords(_BaseModel):
    coarse_lat: float
    coarse_lng: float
