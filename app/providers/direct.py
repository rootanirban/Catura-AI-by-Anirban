"""providers.direct (split from the original main.py)."""
import requests
import os
import json
from app.utils.url_safety import (
    _client_safe_error,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)
from app.utils.text import (
    _strip_think,
)


# ============================================================
# ✅ HELPER: Call Groq with streaming — OpenAI-compatible
# ============================================================
def call_groq_stream(messages, api_key, reasoning_effort=None):
    """
    Calls Groq API with streaming using qwen/qwen3.8-27b model.
    Uses GROQ_API_KEY set on Render. Completely isolated from all
    other models — does NOT touch OPENROUTER_API_KEY or GEMINI_API_KEY.
    Groq has a generous free tier with very fast inference.
    """
    if not api_key:
        return None, "GROQ_API_KEY not set in environment variables"
    try:
        resp = _http.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "openai/gpt-oss-120b",
                "messages": messages,
                "stream": True,
                "temperature": 0.3,
                "max_completion_tokens": 8000,
                # GPT-OSS accepts low|medium|high only
                **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
            },
            stream=True,
            timeout=(10, 120),
        )
        if resp.status_code != 200:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get(
                    "message", f"HTTP {resp.status_code}"
                )
            except (ValueError, KeyError, AttributeError):
                err_msg = f"HTTP {resp.status_code}"
            return None, err_msg
        return resp, None
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_groq_stream] network error: {e}")
        return None, _client_safe_error(e, "call_groq_stream")
    except Exception as e:
        _log_unexpected("call_groq_stream", e)
        return None, _client_safe_error(e, "call_groq_stream")


# ============================================================
# ✅ HELPER: Call Groq for Sambhav — completely independent of Nivo
# Uses qwen/qwen3.8-27b via Groq API (GROQ_API_KEY)
# ============================================================
def call_sambhav_groq_stream(
    messages, api_key, max_completion_tokens=12000, reasoning_effort=None
):
    """
    Dedicated Groq streaming function for Sambhav.
    Completely separate from call_groq_stream — does NOT share state or signature.
    Uses qwen/qwen3.8-27b via Groq's OpenAI-compatible endpoint.

    ⚠️ TPM FIX (was: max_completion_tokens=32768):
    Groq's tokens-per-minute rate limit is enforced against the REQUESTED
    token budget (prompt tokens + max_completion_tokens), not just what the
    model actually ends up generating — the API reserves that capacity up
    front. On the free tier (12000 TPM for qwen/qwen3.8-27b), asking
    for 32768 completion tokens alone guarantees a
    "Request too large ... Limit 12000, Requested ~34000" error on
    basically every call, even a one-word "hi". Dropped the default to
    6000 (plenty for a normal chat reply) and exposed it as a parameter
    instead of hardcoding it, so future tuning doesn't require touching
    this function's body again.

    On a 413/429 rate-limit response, retries once automatically with a
    much smaller budget (2000) in case the caller's messages payload is
    itself large enough to still be over budget even after the cut above.
    """
    if not api_key:
        return None, "GROQ_API_KEY not set in environment variables"

    def _attempt(budget):
        return _http.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "qwen/qwen3.8-27b",
                "messages": messages,
                "stream": True,
                "temperature": 0.4,
                "max_completion_tokens": budget,
                # Qwen 3.8: none|low|medium|high. "hidden" keeps <think> text
                # out of the reply (this handler only reads delta.content).
                **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
                **(
                    {"reasoning_format": "hidden"}
                    if reasoning_effort and reasoning_effort != "none"
                    else {}
                ),
            },
            stream=True,
            timeout=(10, 120),
        )

    try:
        resp = _attempt(max_completion_tokens)
        if resp.status_code != 200:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get(
                    "message", f"HTTP {resp.status_code}"
                )
                err_code = err_body.get("error", {}).get("code", "")
            except (ValueError, KeyError, AttributeError):
                err_msg, err_code = f"HTTP {resp.status_code}", ""

            # Rate-limit/too-large → retry once with a much smaller budget
            # instead of failing outright. Covers cases where the caller's
            # message history is large enough to still exceed TPM even at
            # the reduced default above.
            if resp.status_code in (413, 429) or err_code == "rate_limit_exceeded":
                if max_completion_tokens > 2000:
                    logger.warning(
                        f"⚠️ [call_sambhav_groq_stream] TPM limit hit ({err_msg}) — "
                        f"retrying with a smaller token budget"
                    )
                    resp = _attempt(2000)
                    if resp.status_code == 200:
                        return resp, None
                    try:
                        err_body = resp.json()
                        err_msg = err_body.get("error", {}).get(
                            "message", f"HTTP {resp.status_code}"
                        )
                    except (ValueError, KeyError, AttributeError):
                        err_msg = f"HTTP {resp.status_code}"

            return None, err_msg
        return resp, None
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_sambhav_groq_stream] network error: {e}")
        return None, _client_safe_error(e, "call_sambhav_groq_stream")
    except Exception as e:
        _log_unexpected("call_sambhav_groq_stream", e)
        return None, _client_safe_error(e, "call_sambhav_groq_stream")


# ============================================================
# ✅ HELPER: Call Z.ai for GLM — glm-4.7-flash (free tier)
# Uses OpenAI-compatible endpoint at api.z.ai
# ============================================================
def call_zai_stream(messages, api_key, thinking=None):
    """
    Dedicated Z.ai streaming function for GLM model.
    Uses glm-4.7-flash via Z.ai's OpenAI-compatible endpoint (free tier).
    """
    if not api_key:
        return None, "ZAI_API_KEY not set in environment variables"
    try:
        resp = _http.post(
            "https://api.z.ai/api/paas/v4/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "glm-4.7-flash",
                "messages": messages,
                "stream": True,
                "temperature": 0.7,
                "max_tokens": 65536,
                # "enabled" | "disabled" (GLM-4.7 thinking switch)
                **({"thinking": {"type": thinking}} if thinking else {}),
            },
            stream=True,
            timeout=(10, 120),
        )
        if resp.status_code != 200:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get(
                    "message", f"HTTP {resp.status_code}"
                )
            except (ValueError, KeyError, AttributeError):
                err_msg = f"HTTP {resp.status_code}"
            return None, err_msg
        return resp, None
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_zai_stream] network error: {e}")
        return None, _client_safe_error(e, "call_zai_stream")
    except Exception as e:
        _log_unexpected("call_zai_stream", e)
        return None, _client_safe_error(e, "call_zai_stream")


# ============================================================
# ✅ HELPER: Call Inception Labs API — mercury-3
# OpenAI-compatible endpoint at api.inceptionlabs.ai (INCEPTION_API_KEY)
# ============================================================
def call_inception_stream(
    messages, api_key, model_id="mercury-3", reasoning_effort="high"
):
    """
    Dedicated Inception Labs streaming function for mercury 3 (diffusion LLM).
    Uses Inception's official OpenAI-compatible endpoint. Completely isolated
    from all other models — does NOT touch any other API key.

    Thinking mode: unlike models that toggle reasoning via
    chat_template_kwargs.enable_thinking), Inception's mercury 3 exposes a
    top-level `reasoning_effort` field ("instant" | "low" | "medium" | "high").
    Passing "high" turns on full extended thinking; the model streams its
    reasoning back in the `reasoning_content` delta field, same shape as
    other reasoning models, so the existing thinking-token parsing just works.
    """
    if not api_key:
        return None, "INCEPTION_API_KEY not set in environment variables"
    try:
        resp = _http.post(
            "https://api.inceptionlabs.ai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model_id,
                "messages": messages,
                "stream": True,
                "temperature": 0.7,
                "max_tokens": 8000,
                "reasoning_effort": reasoning_effort,
            },
            stream=True,
            timeout=(10, 120),
        )
        if resp.status_code != 200:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get(
                    "message", f"HTTP {resp.status_code}"
                )
            except (ValueError, KeyError, AttributeError):
                err_msg = f"HTTP {resp.status_code}"
            return None, err_msg
        return resp, None
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_inception_stream] network error: {e}")
        return None, _client_safe_error(e, "call_inception_stream")
    except Exception as e:
        _log_unexpected("call_inception_stream", e)
        return None, _client_safe_error(e, "call_inception_stream")


# ============================================================
# ✅ HELPER: Call Cohere v2 Chat API — command-a-plus-05-2026
# Official endpoint (COHERE_API_KEY, set in Render env vars)
# ============================================================
COHERE_CHAT_URL = "https://api.cohere.com/v2/chat"


COHERE_PLUS_MODEL_ID = (
    os.getenv("COHERE_PLUS_MODEL_ID", "command-a-plus-05-2026").strip()
    or "command-a-plus-05-2026"
)


# Cohere's `max_tokens` covers thinking + answer, so always leave room for the
# final answer on top of the thinking budget (Cohere recommends >= 1K).
_COHERE_ANSWER_RESERVE = 8000


_COHERE_IMAGE_FALLBACK_NOTE = (
    "\n\n[Note: the user attached an image, but it could not be processed by "
    "this model. Tell them you could not see the image.]"
)


def _to_cohere_messages(messages, vision_images=None):
    """
    Chat-style messages -> Cohere v2 `messages`.
    - <think>…</think> saved in earlier assistant turns is stripped so the model
      never receives its own reasoning back as context.
    - vision_images ({"mime","b64"}) are attached to the last user message as
      `image_url` blocks.
    """
    out = []
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        if role == "assistant":
            content = _strip_think(content)
            if content:
                out.append({"role": "assistant", "content": content})
        elif role in ("system", "user"):
            out.append({"role": role, "content": content})

    # Failed/empty assistant turns are dropped above, which leaves back-to-back
    # user messages — Cohere answers those with "No valid response generated".
    merged = []
    for msg in out:
        if msg["role"] != "system" and not str(msg["content"]).strip():
            continue
        if merged and merged[-1]["role"] == msg["role"] and msg["role"] != "system":
            merged[-1]["content"] += "\n\n" + msg["content"]
        else:
            merged.append(dict(msg))
    out = merged

    if vision_images:
        for i in range(len(out) - 1, -1, -1):
            if out[i]["role"] == "user":
                text = out[i]["content"] or "Please analyse this image in detail."
                blocks = [{"type": "text", "text": text}]
                for img in vision_images:
                    blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{img['mime']};base64,{img['b64']}"
                            },
                        }
                    )
                out[i]["content"] = blocks
                break
    return out


def call_cohere_stream(
    messages,
    api_key,
    model_id=COHERE_PLUS_MODEL_ID,
    thinking_budget=None,
    vision_images=None,
):
    """
    Dedicated Cohere streaming call for Command A+ via the v2 Chat API.
    Completely isolated from every other model — only uses COHERE_API_KEY.

    Thinking mode: `thinking` = {"type": "enabled", "token_budget": N} turns on
    reasoning (streamed back as `delta.message.content.thinking`), and
    {"type": "disabled"} turns it off. `thinking_budget` <= 0 means disabled;
    None leaves the model's default (enabled, unlimited).

    The call self-heals: if Cohere rejects images / max_tokens / the thinking
    block with a 400/422, it retries without the offending part so the chat
    still works.
    """
    if not api_key:
        return None, "COHERE_API_KEY not set in environment variables"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    payload = {
        "model": model_id,
        "stream": True,
        "temperature": 0.7,
    }
    if thinking_budget is not None:
        if thinking_budget <= 0:
            payload["thinking"] = {"type": "disabled"}
            payload["max_tokens"] = _COHERE_ANSWER_RESERVE
        else:
            payload["thinking"] = {
                "type": "enabled",
                "token_budget": int(thinking_budget),
            }
            payload["max_tokens"] = int(thinking_budget) + _COHERE_ANSWER_RESERVE

    use_images = bool(vision_images)
    msgs = messages
    err_msg = "Unknown error"
    try:
        for _attempt in range(4):
            payload["messages"] = _to_cohere_messages(
                msgs, vision_images if use_images else None
            )
            resp = _http.post(
                COHERE_CHAT_URL,
                headers=headers,
                json=payload,
                stream=True,
                timeout=(10, 180),
            )
            if resp.status_code == 200:
                return resp, None

            try:
                err_body = resp.json()
                err_msg = (
                    err_body.get("message")
                    or (err_body.get("error") or {}).get("message")
                    or f"HTTP {resp.status_code}"
                )
                if not isinstance(err_msg, str):
                    err_msg = f"HTTP {resp.status_code}"
            except (ValueError, KeyError, AttributeError):
                err_msg = f"HTTP {resp.status_code}"
            resp.close()

            low = err_msg.lower()
            if resp.status_code in (400, 422):
                if use_images and any(
                    k in low for k in ("image", "vision", "multimodal", "content type")
                ):
                    logger.warning(
                        f"⚠️ [call_cohere_stream] images rejected ({err_msg}) — retrying text-only"
                    )
                    use_images = False
                    msgs = [dict(m) for m in messages]
                    for i in range(len(msgs) - 1, -1, -1):
                        if msgs[i].get("role") == "user":
                            msgs[i]["content"] = (
                                str(msgs[i].get("content", ""))
                                + _COHERE_IMAGE_FALLBACK_NOTE
                            )
                            break
                    continue
                if "max_tokens" in payload and "max_tokens" in low:
                    payload.pop("max_tokens", None)
                    continue
                if "thinking" in payload and (
                    "thinking" in low or "token_budget" in low or "reasoning" in low
                ):
                    payload.pop("thinking", None)
                    payload.pop("max_tokens", None)
                    continue
            return None, err_msg
        return None, err_msg
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_cohere_stream] network error: {e}")
        return None, _client_safe_error(e, "call_cohere_stream")
    except Exception as e:
        _log_unexpected("call_cohere_stream", e)
        return None, _client_safe_error(e, "call_cohere_stream")


def iter_cohere_stream(resp):
    """
    Parses Cohere v2 SSE and yields (kind, text):
      ("thinking", str)  — reasoning tokens   (delta.message.content.thinking)
      ("token", str)     — answer tokens      (delta.message.content.text)
      ("error", str)     — provider error
    """
    try:
        for raw in resp.iter_lines():
            if not raw:
                continue
            line = (
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            )
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                break
            try:
                evt = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(evt, dict):
                continue
            etype = evt.get("type")
            if etype == "content-delta":
                content = ((evt.get("delta") or {}).get("message") or {}).get(
                    "content"
                ) or {}
                th = content.get("thinking")
                tx = content.get("text")
                if th:
                    yield "thinking", th
                if tx:
                    yield "token", tx
            elif etype == "message-end":
                delta = evt.get("delta") or {}
                fr = str(delta.get("finish_reason", "")).upper()
                if fr == "ERROR":
                    yield "error", str(delta.get("error") or "Cohere returned an error")
                yield "end", fr or "UNKNOWN"
                break
            elif etype == "error" or ("message" in evt and "type" not in evt):
                yield "error", str(
                    evt.get("message") or evt.get("error") or "Cohere error"
                )
                break
    finally:
        try:
            resp.close()
        except Exception:  # nosec
            pass


# ============================================================
# ✅ HELPER: Claude Fable 5.2 via the BANSOS gateway ("Special models")
# Gateway: https://bansos.gratis/v1   key = BANSOS_API_KEY (Render env var)
#   model id (as listed by the gateway): claude-fable-5.2
#
# The gateway is a third-party proxy, NOT api.anthropic.com, so the request goes
# to BANSOS_BASE_URL. It is OpenAI-compatible, so the primary protocol is
# Chat Completions (`/chat/completions`, `reasoning_effort`, reasoning streamed
# back in `reasoning_content`). If the gateway answers 404/405 for that route
# the call transparently falls back to the Anthropic Messages format
# (`/messages`, adaptive thinking + output_config.effort). Force one with
# FABLE_PROTOCOL=openai|anthropic.
#
# Underlying model facts (Claude Fable 5.2): adaptive thinking is always on and
# cannot be disabled; effort low|medium|high|xhigh|max; no temperature/top_p;
# no assistant prefill; 1M context, up to 128K output; native image + PDF input;
# safety classifiers can end a turn with a "refusal".
# ============================================================
BANSOS_BASE_URL = (
    os.getenv("BANSOS_BASE_URL", "https://bansos.gratis/v1").strip().rstrip("/")
    or "https://bansos.gratis/v1"
)


FABLE_API_VERSION = "2023-06-01"


FABLE_MODEL_ID = (
    os.getenv("FABLE_MODEL_ID", "claude-fable-5.2").strip() or "claude-fable-5.2"
)


FABLE_PROTOCOL = os.getenv("FABLE_PROTOCOL", "auto").strip().lower()


if FABLE_PROTOCOL not in ("auto", "openai", "anthropic"):
    FABLE_PROTOCOL = "auto"


# Send PDFs as native file parts on the OpenAI route. Off by default: many
# gateways ignore unknown part types silently, so extracted text is the safe
# default (scanned PDFs with no text layer still go as a native file part).
FABLE_NATIVE_PDF = os.getenv("FABLE_NATIVE_PDF", "").strip().lower() in (
    "1",
    "true",
    "yes",
)


try:
    # Thinking tokens count toward max_tokens, so keep generous headroom.
    FABLE_MAX_TOKENS = max(
        4096, min(128000, int(os.getenv("FABLE_MAX_TOKENS", "64000")))
    )
except ValueError:
    FABLE_MAX_TOKENS = 64000


FABLE_MAX_EFFORT = os.getenv("FABLE_MAX_EFFORT", "max").strip().lower()


if FABLE_MAX_EFFORT not in ("max", "xhigh"):
    FABLE_MAX_EFFORT = "max"


try:
    # Escape hatch: extra JSON merged into the request body, e.g.
    # FABLE_EXTRA_BODY={"thinking":{"type":"adaptive","display":"summarized"}}
    FABLE_EXTRA_BODY = json.loads(os.getenv("FABLE_EXTRA_BODY") or "{}")
    if not isinstance(FABLE_EXTRA_BODY, dict):
        FABLE_EXTRA_BODY = {}
except ValueError:
    FABLE_EXTRA_BODY = {}


_FABLE_IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


_FABLE_TRANSIENT_STATUS = (429, 500, 502, 503, 504, 529)


_FABLE_RETRY_NOTE = (
    "\n\n[Note: the user attached an image or PDF that could not be processed. "
    "Tell them you could not see it.]"
)


# Effort values the gateway rejected (e.g. "max") — remembered so later requests
# skip straight to a value it accepts instead of failing once per message.
_FABLE_REJECTED_EFFORTS = set()
