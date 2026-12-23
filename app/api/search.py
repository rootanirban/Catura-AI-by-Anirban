"""api.search (split from the original main.py)."""

from fastapi import Request
from app.core.security import (
    _db,
)
from app.services.files import (
    app,
)
from app.services.intent import (
    detect_intent,
)
from app.core.application import (
    limiter,
)
from app.services.tools.search import (
    tool_web_search,
)


# ============================================================
# ✅ DETECT INTENT ENDPOINT (debug / frontend use)
# ============================================================
@app.get("/detect_intent")
async def detect_intent_endpoint(q: str):
    intent = detect_intent(q)
    return {"query": q, "intent": intent}


# ============================================================
# ✅ LEGACY WEB SEARCH ENDPOINT (keep for backward compat)
# ============================================================
@app.get("/search")
@limiter.limit("30/minute")
async def web_search_endpoint(request: Request, q: str, max_results: int = 5):
    # tool_web_search → _ddg_search makes a blocking network call (DDGS);
    # keep it off the event loop.
    result = await _db(tool_web_search, q, max_results)
    return {"results": result.get("results", []), "query": q}
