"""services.tools.search (split from the original main.py)."""
import requests
import re
from duckduckgo_search import DDGS
from app.services.search.wiki import search_wikipedia
from app.core.config import PRODUCTION_SEARCH_ENABLED, _http, _log_unexpected, logger
from app.services.search.web_search_engine import run_production_search
from app.core.security import (
    TAVILY_API_KEY,
)


# ============================================================
# ✅ TOOL: WEB SEARCH (DuckDuckGo — Multi-Query Intelligence)
# Runs 2-3 targeted queries, deduplicates, cross-references,
# and returns rich context so the AI can reason like ChatGPT.
# ============================================================
def _ddg_search(query: str, max_results: int = 5) -> list:
    """
    Search using Tavily (preferred — reliable, AI-optimized, current events)
    with DuckDuckGo as fallback.

    Tavily advantages over DDG:
    - Returns a direct answer field (perfect for political/government queries)
    - Crawls live pages — not cached results
    - Never rate-blocks Indian news queries
    - Free tier: 1000 searches/month at tavily.com
    """

    # ── Tavily (primary) ────────────────────────────────────────────────────
    if TAVILY_API_KEY:
        try:
            resp = _http.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": TAVILY_API_KEY,
                    "query": query,
                    "max_results": max_results,
                    "include_answer": True,  # asks Tavily to synthesize a direct answer
                    "include_raw_content": False,
                    "search_depth": "basic",  # "advanced" uses 2x credits — basic is enough
                    "include_domains": [],
                    "exclude_domains": [],
                },
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                results = []

                # Prepend Tavily's direct answer as a synthetic top result
                if data.get("answer"):
                    results.append(
                        {
                            "title": "Direct Answer",
                            "body": data["answer"],
                            "href": "",
                            "query_used": query,
                            "is_direct_answer": True,
                        }
                    )

                for r in data.get("results", []):
                    results.append(
                        {
                            "title": r.get("title", ""),
                            "body": (r.get("content", "") or "")[:400],
                            "href": r.get("url", ""),
                            "query_used": query,
                        }
                    )

                logger.info(
                    f"✅ [Tavily] '{query}' → {len(results)} results"
                    + (
                        f" | direct answer: {data['answer'][:80]}"
                        if data.get("answer")
                        else ""
                    )
                )
                return results[
                    : max_results + 1
                ]  # +1 to account for the direct answer prepend

            else:
                logger.warning(
                    f"⚠️ [Tavily] HTTP {resp.status_code} for '{query}' — falling back to DDG"
                )

        except (
            requests.exceptions.RequestException,
            KeyError,
            ValueError,
            TypeError,
        ) as e:
            logger.warning(
                f"⚠️ [Tavily] expected failure for '{query}': {e} — falling back to DDG"
            )
        except Exception as e:
            _log_unexpected(f"Tavily search ({query!r})", e)

    # ── DuckDuckGo (fallback) ───────────────────────────────────────────────
    try:
        with DDGS() as ddgs:
            raw = list(ddgs.text(query, max_results=max_results))
        results = [
            {
                "title": r.get("title", ""),
                "body": r.get("body", "")[:400],
                "href": r.get("href", ""),
                "query_used": query,
            }
            for r in raw
            if r.get("title")
        ]
        logger.info(f"✅ [DDG fallback] '{query}' → {len(results)} results")
        return results
    except (KeyError, ValueError, TypeError) as e:
        logger.warning(f"⚠️ [DDG] query={query!r} expected failure: {e}")
        return []
    except Exception as e:
        # duckduckgo_search doesn't guarantee a single stable exception type
        # for rate limits/network issues, so this stays as the last resort.
        _log_unexpected(f"DDG search ({query!r})", e)
        return []


def _build_smart_queries(original_query: str) -> list[str]:
    """
    Generate 2-3 smart, targeted search queries from the original user query.
    This is the key to ChatGPT-level information quality — multiple angles.
    """
    lower = original_query.lower().strip().rstrip("?.,!")
    queries = [original_query]  # always include the original

    # Political / government positions → add recency + official source queries
    political_patterns = [
        r"\b(cm|chief minister|prime minister|president|governor|minister)\b",
        r"\b(mayor|mla|mp|senator|chancellor|premier|ceo|director|chairman)\b",
        r"\b(who (is|are|was|won|became|got elected|was elected|was appointed))\b",
        r"\b(election|elected|appointed|result|winner)\b",
    ]
    is_political = any(re.search(p, lower) for p in political_patterns)

    if is_political:
        # Add a "2024 2025" recency query
        queries.append(lower + " 2025")
        # Add a "latest news" angle
        queries.append("latest " + lower)

    # Current events / news → add date-qualified query
    elif any(
        w in lower for w in ["now", "today", "current", "latest", "new", "recent"]
    ):
        queries.append(lower + " 2025")
        # Add a news-specific query
        if not lower.startswith("news"):
            queries.append("news " + lower)

    # Factual lookups → add Wikipedia + authoritative source query
    elif any(
        w in lower for w in ["what is", "who is", "when was", "where is", "how does"]
    ):
        queries.append(lower + " explained")
        queries.append(lower + " official")

    # Deduplicate while preserving order
    seen = set()
    unique = []
    for q in queries:
        q_clean = q.strip().lower()
        if q_clean not in seen:
            seen.add(q_clean)
            unique.append(q.strip())

    return unique[:3]  # max 3 queries


def tool_web_search(query: str, max_results: int = 5) -> dict:
    """
    Production web search pipeline:
      Primary  → Tavily + Serper (parallel) + Firecrawl + Cohere reranking
      Fallback → Legacy Tavily-then-DDG (if production engine unavailable)

    Returns a rich result dict with citations, trust scores, and cross-reference data.
    """
    logger.info(f"🔍 [TOOL] web_search | query_len={len(query)}")

    # ── Production engine (Tavily + Serper + Firecrawl + Cohere) ─────────────
    if PRODUCTION_SEARCH_ENABLED:
        try:
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _pool:
                future = _pool.submit(run_production_search, query)
                result = future.result(
                    timeout=30
                )  # 30s wall-clock max for whole pipeline
            if result.get("results"):
                result["tool"] = "web_search"
                logger.info(
                    f"✅ [TOOL] Production search: {result['result_count']} results"
                )
                return result
            logger.warning(
                "⚠️ [TOOL] Production search returned no results — falling back"
            )
        except concurrent.futures.TimeoutError:
            logger.warning(
                "⚠️ [TOOL] Production search timed out after 30s — falling back"
            )
        except Exception as _pe:
            _log_unexpected("TOOL Production search", _pe)

    # ── Legacy fallback (Tavily-then-DDG — original logic) ───────────────────
    logger.info("🔁 [TOOL] Using legacy search fallback")
    smart_queries = _build_smart_queries(query)
    all_results = []
    seen_urls = set()

    for q in smart_queries:
        batch = _ddg_search(q, max_results=max_results)
        for r in batch:
            url = r.get("href", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                all_results.append(r)
        if len(all_results) >= 10:
            break

    primary_results = [r for r in all_results if r.get("query_used", "") == query]
    supplemental = [r for r in all_results if r.get("query_used", "") != query]
    final_results = (primary_results + supplemental)[:10]

    logger.info(f"✅ [TOOL] Legacy search: {len(final_results)} results")
    return {
        "tool": "web_search",
        "query": query,
        "queries_run": smart_queries,
        "result_count": len(final_results),
        "results": final_results,
        "citations": {},
        "search_engine": "legacy",
    }


def tool_wikipedia(prompt: str) -> dict:
    """
    Wikipedia intelligence tool.
    Searches Wikipedia for the best matching article and returns a context dict.
    If Wikipedia has no good result, automatically falls back to DuckDuckGo web search.
    """
    logger.info(f"📚 [TOOL] wikipedia | prompt_len={len(prompt)}")
    result = search_wikipedia(prompt)

    if result["found"]:
        return (
            result  # {"tool": "wikipedia", "found": True, "title": ..., "context": ...}
        )

    # Fallback: Wikipedia had no useful answer — use web search silently
    reason = result.get("reason", "")
    logger.info(f"⚡ [Wiki→Web] fallback reason='{reason}' — running web_search")
    web_result = tool_web_search(prompt)
    web_result["wiki_fallback"] = True  # flag so context builder knows
    return web_result
