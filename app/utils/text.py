"""utils.text (split from the original main.py)."""
import re
import re as _re


_UNTRUSTED_TAG_RE = re.compile(
    r"(?i)</?\s*(skill|user_memories|memory|tool_output|mcp_tool_result|system|assistant|user)\b[^>]*>"
)


def _neutralize_untrusted(text, limit: int) -> str:
    """Prepares third-party / user-supplied text for embedding in a prompt:
    strips control characters, removes any tag that could close or fake one of
    our fences, and caps the length."""
    s = "".join(ch for ch in str(text or "") if ch in "\n\t" or ord(ch) >= 32)
    s = _UNTRUSTED_TAG_RE.sub("[tag removed]", s)
    return s[:limit]


# ── PII Sanitizer (mirrors frontend) ─────────────────────────
_PII_PATTERNS = [
    (_re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"), "[email]"),
    (_re.compile(r"(\+?\d[\d\s\-().]{7,}\d)"), "[phone]"),
    (_re.compile(r"password\s*[=:]\s*\S+", _re.IGNORECASE), "[credential]"),
    (_re.compile(r"bearer\s+[A-Za-z0-9\-_.~+/]+=*", _re.IGNORECASE), "[bearer]"),
    (_re.compile(r"\b(?:\d[ \-]?){13,19}\b"), "[card]"),
    (_re.compile(r"\b\d{3}[-\s]?\d{2}[-\s]?\d{4}\b"), "[id-number]"),
    (_re.compile(r"[-+]?\d{1,3}\.\d{4,},\s*[-+]?\d{1,3}\.\d{4,}"), "[coordinates]"),
    (
        _re.compile(
            r"\b(session[_-]?id|auth[_-]?token|access[_-]?token)\s*=\s*\S+",
            _re.IGNORECASE,
        ),
        "[session]",
    ),
    # Long token-like strings (API keys, JWTs, etc.)
    (_re.compile(r"\b([A-Za-z0-9_\-]{32,})\b"), "[token]"),
]


def _sanitize(text: str) -> str:
    if not text:
        return ""
    out = str(text)
    for pattern, mask in _PII_PATTERNS:
        out = pattern.sub(mask, out)
    return out.strip()


# ── <think> stripping ────────────────────────────────────────────────────────
# The server stores replies as "<think>reasoning</think>answer" so the UI can
# show the thinking panel. That is fine for display, but it must NEVER be sent
# back to Gemini as conversation history: it bloats every follow-up request with
# thousands of reasoning tokens (slower + costlier) and makes the model "read"
# its own scratch-work as if it were the answer it gave.
_G_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)


def _strip_think(text: str) -> str:
    if not text:
        return ""
    cleaned = _G_THINK_BLOCK_RE.sub("", text)
    idx = cleaned.lower().find("<think>")  # unclosed block (cut-off reasoning)
    if idx != -1:
        cleaned = cleaned[:idx]
    return cleaned.replace("</think>", "").strip()
