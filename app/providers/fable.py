"""providers.fable (split from the original main.py)."""
import requests
import os
import json
import time
import base64
import io
from PIL import Image
from app.providers.direct import (
    BANSOS_BASE_URL,
    FABLE_API_VERSION,
    FABLE_EXTRA_BODY,
    FABLE_MAX_TOKENS,
    FABLE_MODEL_ID,
    FABLE_NATIVE_PDF,
    FABLE_PROTOCOL,
    _FABLE_IMAGE_MIMES,
    _FABLE_REJECTED_EFFORTS,
    _FABLE_RETRY_NOTE,
    _FABLE_TRANSIENT_STATUS,
)
from app.utils.url_safety import (
    MAX_TEXT_FILE_BYTES,
    _client_safe_error,
)
from app.services.files import (
    _extract_pdf_text,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)
from app.utils.text import (
    _strip_think,
)


def _fable_error_message(resp, status):
    """Best-effort error text from an OpenAI- or Anthropic-style error body."""
    try:
        body = resp.json()
    except ValueError:
        return f"HTTP {status}"
    msg = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
        elif isinstance(err, str):
            msg = err
        if not msg:
            msg = body.get("message") or body.get("detail")
    return msg if isinstance(msg, str) and msg else f"HTTP {status}"


def _fable_retry_wait(resp, attempt):
    """Seconds to back off before retrying a transient error (honours Retry-After)."""
    try:
        return min(10.0, float(resp.headers.get("retry-after")))
    except (TypeError, ValueError):
        return 2.0 * attempt


def _fable_image_block(img):
    """{"mime","b64"} -> Anthropic-style image block, or None if it can't be
    converted. Only jpeg/png/gif/webp are accepted, so bmp/tiff/ico etc. are
    re-encoded to PNG with Pillow (svg can't be rasterised here → None)."""
    mime = (img.get("mime") or "").lower().split(";")[0].strip()
    if mime == "image/jpg":
        mime = "image/jpeg"
    b64 = img.get("b64") or ""
    if not b64:
        return None
    if mime in _FABLE_IMAGE_MIMES:
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": mime, "data": b64},
        }
    try:
        im = Image.open(io.BytesIO(base64.b64decode(b64)))
        im.load()
        if im.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            im = im.convert("RGBA")
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(buf.getvalue()).decode("utf-8"),
            },
        }
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        logger.info(f"[fable] image skipped (unsupported format {mime!r}): {e}")
        return None


def _fable_clean_turns(messages):
    """
    Chat history -> plain [{"role","content": str}] turns the API will accept:
    system turns are skipped (sent separately), <think>…</think> saved in older
    assistant replies is stripped (the model never receives its own reasoning
    back), empty turns are dropped, consecutive same-role turns are merged, and
    the list is forced to start with a user turn.
    """
    out = []
    for m in messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content", "")
        text = (
            content
            if isinstance(content, str)
            else ("" if content is None else str(content))
        )
        if role == "assistant":
            text = _strip_think(text)
        if not text.strip():
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": role, "content": text})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _last_user_index(turns):
    return next(
        (i for i in range(len(turns) - 1, -1, -1) if turns[i]["role"] == "user"),
        None,
    )


def _to_anthropic_messages(messages, vision_images=None, pdf_docs=None):
    """Anthropic Messages format. Files go on the LAST user turn, before the text."""
    out = _fable_clean_turns(messages)
    idx = _last_user_index(out)
    if (vision_images or pdf_docs) and idx is not None:
        blocks, skipped = [], 0
        for doc in pdf_docs or []:
            block = {
                "type": "document",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": doc["b64"],
                },
            }
            if doc.get("title"):
                block["title"] = doc["title"]
            blocks.append(block)
        for img in vision_images or []:
            b = _fable_image_block(img)
            if b:
                blocks.append(b)
            else:
                skipped += 1
        text = out[idx]["content"] or "Please analyse the attached file(s) in detail."
        if skipped:
            text += (
                f"\n\n[Note: {skipped} attached image(s) were in a format that "
                "could not be processed (e.g. SVG).]"
            )
        blocks.append({"type": "text", "text": text})
        out[idx]["content"] = blocks
    return out


def _to_openai_messages(
    system_blocks, messages, vision_images=None, pdf_docs=None, pdf_mode="auto"
):
    """
    OpenAI Chat Completions format (system message first).
      images → {"type":"image_url"} data-URL parts
      PDFs   → pdf_mode "auto": extracted text inlined when the PDF has a text
               layer, else a native {"type":"file"} part; "native": always a
               file part; "text": text only (unreadable scans are dropped).
    """
    sys_text = "\n\n".join(
        b.get("text", "")
        for b in (system_blocks or [])
        if isinstance(b, dict) and b.get("text")
    )
    turns = _fable_clean_turns(messages)
    out = ([{"role": "system", "content": sys_text}] if sys_text else []) + turns
    idx = _last_user_index(turns)
    if (vision_images or pdf_docs) and idx is not None:
        pos = idx + (1 if sys_text else 0)
        parts, extra_text, skipped = [], "", 0
        for doc in pdf_docs or []:
            title = doc.get("title") or "document.pdf"
            text = ""
            if pdf_mode != "native":
                try:
                    text = _extract_pdf_text(base64.b64decode(doc["b64"]))
                except ValueError:
                    text = ""
            if text:
                extra_text += (
                    f"\n\n=== ATTACHED FILE (PDF: {title}) ===\n"
                    f"{text[:MAX_TEXT_FILE_BYTES]}\n=== END OF PDF ==="
                )
            elif pdf_mode == "text":
                skipped += 1
            else:
                parts.append(
                    {
                        "type": "file",
                        "file": {
                            "filename": title,
                            "file_data": "data:application/pdf;base64," + doc["b64"],
                        },
                    }
                )
        for img in vision_images or []:
            b = _fable_image_block(img)
            if b:
                src = b["source"]
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{src['media_type']};base64,{src['data']}"
                        },
                    }
                )
            else:
                skipped += 1
        text = out[pos]["content"] or "Please analyse the attached file(s) in detail."
        text += extra_text
        if skipped:
            text += (
                f"\n\n[Note: {skipped} attached file(s) could not be processed "
                "(unsupported format, e.g. SVG or a scanned PDF).]"
            )
        out[pos]["content"] = [{"type": "text", "text": text}] + parts
    return out


def _fable_append_note(messages, note):
    """Copy of `messages` with `note` appended to the last user turn."""
    msgs = [dict(m) for m in messages]
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            msgs[i]["content"] = str(msgs[i].get("content", "")) + note
            break
    return msgs


def _fable_request_openai(
    api_key, system_blocks, messages, effort, model_id, vision_images, pdf_docs
):
    """One OpenAI-format streaming request with self-healing retries.
    Returns (resp, err, endpoint_unsupported)."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    if effort in _FABLE_REJECTED_EFFORTS:
        effort = "high" if "high" not in _FABLE_REJECTED_EFFORTS else None
    payload = {"model": model_id, "stream": True, "max_tokens": FABLE_MAX_TOKENS}
    if effort:
        payload["reasoning_effort"] = effort
    payload.update(FABLE_EXTRA_BODY)

    use_images = bool(vision_images)
    pdf_mode = "native" if FABLE_NATIVE_PDF else "auto"
    msgs = messages
    transient = 0
    err_msg = "Unknown error"
    for _attempt in range(9):
        payload["messages"] = _to_openai_messages(
            system_blocks,
            msgs,
            vision_images if use_images else None,
            pdf_docs,
            pdf_mode,
        )
        resp = _http.post(
            f"{BANSOS_BASE_URL}/chat/completions",
            headers=headers,
            json=payload,
            stream=True,
            timeout=(10, 300),
        )
        if resp.status_code == 200:
            return resp, None, False

        status = resp.status_code
        err_msg = _fable_error_message(resp, status)
        retry_resp = resp
        low = err_msg.lower()
        if status in _FABLE_TRANSIENT_STATUS and transient < 3:
            transient += 1
            wait = _fable_retry_wait(retry_resp, transient)
            retry_resp.close()
            logger.warning(f"⚠️ [fable/openai] HTTP {status} — retry in {wait:.1f}s")
            time.sleep(wait)
            continue
        retry_resp.close()
        if status in (404, 405):
            return None, err_msg, True
        if status in (401, 403):
            return (
                None,
                f"authentication failed — check BANSOS_API_KEY ({err_msg})",
                False,
            )
        if status in (400, 422):
            if (
                pdf_docs
                and pdf_mode != "text"
                and any(k in low for k in ("pdf", "file", "document"))
            ):
                logger.warning(f"⚠️ [fable/openai] PDF part rejected ({err_msg})")
                pdf_mode = "text"
                continue
            if use_images and any(k in low for k in ("image", "media_type", "base64")):
                logger.warning(f"⚠️ [fable/openai] image rejected ({err_msg})")
                use_images = False
                msgs = _fable_append_note(messages, _FABLE_RETRY_NOTE)
                continue
            if "reasoning_effort" in payload and (
                "effort" in low or "reasoning" in low
            ):
                bad = payload["reasoning_effort"]
                _FABLE_REJECTED_EFFORTS.add(bad)
                if bad in ("max", "xhigh"):
                    payload["reasoning_effort"] = "high"
                else:
                    payload.pop("reasoning_effort", None)
                continue
            if "max_tokens" in payload and "max" in low and "token" in low:
                smaller = payload["max_tokens"] // 2
                if smaller >= 4096:
                    payload["max_tokens"] = smaller
                else:
                    payload.pop("max_tokens", None)
                continue
        return None, err_msg, False
    return None, err_msg, False


def _fable_request_anthropic(
    api_key, system_blocks, messages, effort, model_id, vision_images, pdf_docs
):
    """One Anthropic-Messages-format streaming request with self-healing retries.
    Returns (resp, err, endpoint_unsupported)."""
    headers = {
        "x-api-key": api_key,
        "Authorization": f"Bearer {api_key}",  # some gateways only read this one
        "anthropic-version": FABLE_API_VERSION,
        "content-type": "application/json",
        "accept": "text/event-stream",
    }
    payload = {
        "model": model_id,
        "max_tokens": FABLE_MAX_TOKENS,
        "stream": True,
        "system": system_blocks,
        "thinking": {"type": "adaptive", "display": "summarized"},
    }
    if effort:
        payload["output_config"] = {"effort": effort}
    payload.update(FABLE_EXTRA_BODY)

    use_images = bool(vision_images)
    use_pdfs = bool(pdf_docs)
    msgs = messages
    transient = 0
    err_msg = "Unknown error"
    for _attempt in range(9):
        payload["messages"] = _to_anthropic_messages(
            msgs,
            vision_images if use_images else None,
            pdf_docs if use_pdfs else None,
        )
        if not payload["messages"]:
            return None, "Nothing to send — the conversation is empty.", False
        resp = _http.post(
            f"{BANSOS_BASE_URL}/messages",
            headers=headers,
            json=payload,
            stream=True,
            timeout=(10, 300),
        )
        if resp.status_code == 200:
            return resp, None, False

        status = resp.status_code
        err_msg = _fable_error_message(resp, status)
        low = err_msg.lower()
        if status in _FABLE_TRANSIENT_STATUS and transient < 3:
            transient += 1
            wait = _fable_retry_wait(resp, transient)
            resp.close()
            logger.warning(f"⚠️ [fable/anthropic] HTTP {status} — retry in {wait:.1f}s")
            time.sleep(wait)
            continue
        resp.close()
        if status in (404, 405):
            return None, err_msg, True
        if status in (401, 403):
            return (
                None,
                f"authentication failed — check BANSOS_API_KEY ({err_msg})",
                False,
            )
        if status in (400, 422):
            if use_pdfs and any(k in low for k in ("pdf", "document")):
                use_pdfs = False
                msgs = _fable_append_note(messages, _FABLE_RETRY_NOTE)
                continue
            if use_images and any(k in low for k in ("image", "media_type", "base64")):
                use_images = False
                msgs = _fable_append_note(messages, _FABLE_RETRY_NOTE)
                continue
            thinking = payload.get("thinking")
            if (
                isinstance(thinking, dict)
                and "display" in thinking
                and "display" in low
            ):
                thinking.pop("display", None)
                continue
            if "output_config" in payload and (
                "effort" in low or "output_config" in low
            ):
                payload.pop("output_config", None)
                continue
            if "thinking" in payload and "thinking" in low:
                payload.pop("thinking", None)  # omitting it = adaptive on Fable
                continue
        return None, err_msg, False
    return None, err_msg, False


def call_fable_stream(
    system_blocks,
    messages,
    api_key,
    effort=None,
    model_id=None,
    vision_images=None,
    pdf_docs=None,
):
    """
    Streaming call for Claude Fable 5.2 through the BANSOS gateway. Isolated from
    every other model — only uses BANSOS_API_KEY (+ optional BANSOS_BASE_URL).

    `effort` = low|medium|high|xhigh|max (None → gateway default). Returns
    (resp, None) on success or (None, error_text). `resp` is tagged with the
    protocol that worked so iter_fable_stream() parses it correctly.
    """
    if not api_key:
        return None, "BANSOS_API_KEY not set in environment variables"
    model_id = model_id or FABLE_MODEL_ID
    order = ["openai", "anthropic"] if FABLE_PROTOCOL == "auto" else [FABLE_PROTOCOL]
    err = "Unknown error"
    try:
        for proto in order:
            fn = (
                _fable_request_openai if proto == "openai" else _fable_request_anthropic
            )
            resp, err, unsupported = fn(
                api_key,
                system_blocks,
                messages,
                effort,
                model_id,
                vision_images,
                pdf_docs,
            )
            if resp is not None:
                resp._fable_protocol = proto
                return resp, None
            if not unsupported:
                return None, err
            logger.warning(
                f"⚠️ [call_fable_stream] {proto} route not available ({err})"
            )
        return None, err
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_fable_stream] network error: {e}")
        return None, _client_safe_error(e, "call_fable_stream")
    except Exception as e:
        _log_unexpected("call_fable_stream", e)
        return None, _client_safe_error(e, "call_fable_stream")


def _fable_text(content):
    """Message/delta content (str or list of parts) -> text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    return ""


_FABLE_FINISH_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "content_filter": "refusal",
}


_FABLE_REASONING_KEYS = ("reasoning_content", "reasoning", "thinking")


def _iter_fable_openai(resp):
    """OpenAI chat-completions SSE (or a plain JSON body if the gateway ignored
    stream=true) -> (kind, value) events."""
    try:
        ctype = (resp.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                if body.get("error"):
                    yield "error", _fable_error_message(resp, resp.status_code)
                    return
                for ch in body.get("choices") or []:
                    msg = ch.get("message") or {}
                    for key in _FABLE_REASONING_KEYS:
                        if isinstance(msg.get(key), str) and msg[key]:
                            yield "thinking", msg[key]
                            break
                    text = _fable_text(msg.get("content"))
                    if text:
                        yield "token", text
                    fr = ch.get("finish_reason")
                    if fr:
                        yield "stop", {
                            "reason": _FABLE_FINISH_MAP.get(fr, str(fr)),
                            "details": {},
                        }
            return
        for raw in resp.iter_lines():
            if not raw:
                continue
            line = (
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            )
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                break
            if not body:
                continue
            try:
                chunk = json.loads(body)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                err = chunk["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                yield "error", str(msg or "Gateway error")
                break
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                for key in _FABLE_REASONING_KEYS:
                    if isinstance(delta.get(key), str) and delta[key]:
                        yield "thinking", delta[key]
                        break
                text = _fable_text(delta.get("content"))
                if text:
                    yield "token", text
                fr = ch.get("finish_reason")
                if fr:
                    yield "stop", {
                        "reason": _FABLE_FINISH_MAP.get(fr, str(fr)),
                        "details": {},
                    }
    finally:
        try:
            resp.close()
        except Exception:  # nosec
            pass


def _iter_fable_anthropic(resp):
    """Anthropic Messages SSE -> (kind, value) events (signature_delta, pings and
    redacted thinking are ignored)."""
    try:
        for raw in resp.iter_lines():
            if not raw:
                continue
            line = (
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            )
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if not body:
                continue
            try:
                evt = json.loads(body)
            except ValueError:
                continue
            if not isinstance(evt, dict):
                continue
            etype = evt.get("type")
            if etype == "content_block_delta":
                d = evt.get("delta") or {}
                dtype = d.get("type")
                if dtype == "thinking_delta" and d.get("thinking"):
                    yield "thinking", d["thinking"]
                elif dtype == "text_delta" and d.get("text"):
                    yield "token", d["text"]
            elif etype == "message_delta":
                d = evt.get("delta") or {}
                reason = d.get("stop_reason")
                if reason:
                    details = d.get("stop_details") or evt.get("stop_details") or {}
                    yield "stop", {
                        "reason": str(reason),
                        "details": details if isinstance(details, dict) else {},
                    }
            elif etype == "message_stop":
                break
            elif etype == "error":
                err = evt.get("error") or {}
                yield "error", str(err.get("message") or "Gateway error")
                break
    finally:
        try:
            resp.close()
        except Exception:  # nosec
            pass


def iter_fable_stream(resp):
    """
    Yields (kind, value) from a call_fable_stream() response, whichever protocol
    it came back in:
      ("thinking", str) reasoning · ("token", str) answer text
      ("stop", {"reason", "details"}) · ("error", str)
    """
    if getattr(resp, "_fable_protocol", "openai") == "anthropic":
        yield from _iter_fable_anthropic(resp)
    else:
        yield from _iter_fable_openai(resp)


def _bansos_key() -> str:
    return os.getenv("BANSOS_API_KEY", "").strip()


def _bansos_env(*names, default=""):
    for n in names:
        v = os.getenv(n)
        if v is not None and v.strip():
            return v.strip()
    return default


def _bansos_int(names, default, lo, hi):
    try:
        return max(lo, min(hi, int(_bansos_env(*names, default=str(default)))))
    except ValueError:
        return default


def _bansos_flag(names, default):
    v = _bansos_env(*names).lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def _bansos_float(name):
    try:
        return float(os.getenv(name, "").strip())
    except ValueError:
        return None


def _bansos_json(name):
    # Escape hatch, e.g. QWEN4MAX_EXTRA_BODY={"enable_search":false}
    try:
        v = json.loads(os.getenv(name) or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _bansos_groups_off(name, valid):
    return {
        g.strip() for g in os.getenv(name, "").lower().split(",") if g.strip() in valid
    }


# ── Settings shared by every gateway model (old QWEN4MAX_* env names still work) ──
_BANSOS_TRANSIENT_STATUS = (429, 500, 502, 503, 504, 529)


BANSOS_NATIVE_TOOLS = _bansos_flag(
    ("BANSOS_NATIVE_TOOLS", "QWEN4MAX_NATIVE_TOOLS"), True
)


BANSOS_MAX_TOOL_ROUNDS = _bansos_int(
    ("BANSOS_MAX_TOOL_ROUNDS", "QWEN4MAX_MAX_TOOL_ROUNDS"), 3, 0, 6
)


# Continuation legs when a model hits max_tokens mid-answer (same idea as GLM).
BANSOS_MAX_LEGS = _bansos_int(("BANSOS_MAX_LEGS", "QWEN4MAX_MAX_LEGS"), 6, 1, 10)


BANSOS_MAX_IMAGES = _bansos_int(("BANSOS_MAX_IMAGES", "QWEN4MAX_MAX_IMAGES"), 4, 1, 8)


# ── Qwen4-Max ────────────────────────────────────────────────────────────
# Alibaba docs: 1,000,000-token context; max output 131,072 with thinking OFF;
# with thinking ON reasoning + answer SHARE 262,144 tokens (max_tokens is that
# combined cap). If the gateway enforces less, the probe lowers it by itself.
QWEN4MAX_MODEL_ID = _bansos_env("QWEN4MAX_MODEL_ID", default="qwen4-max")


QWEN4MAX_MAX_OUTPUT_THINKING = 262144


QWEN4MAX_MAX_OUTPUT_PLAIN = 131072


QWEN4MAX_MAX_TOKENS = _bansos_int(
    ("QWEN4MAX_MAX_TOKENS",),
    QWEN4MAX_MAX_OUTPUT_THINKING,
    4096,
    QWEN4MAX_MAX_OUTPUT_THINKING,
)


# Unset -> Alibaba's recommended values per mode (thinking 1.0/0.95, plain 0.7/0.8).
QWEN4MAX_TEMPERATURE = _bansos_float("QWEN4MAX_TEMPERATURE")


QWEN4MAX_TOP_P = _bansos_float("QWEN4MAX_TOP_P")


# Send attached images as native image_url parts. Off by default because text
# extraction already reaches the model through the existing file pipeline.
QWEN4MAX_VISION = _bansos_flag(("QWEN4MAX_VISION",), False)


QWEN4MAX_EXTRA_BODY = _bansos_json("QWEN4MAX_EXTRA_BODY")


# Alibaba: do NOT set reasoning_effort and thinking_budget together. So:
#   low / medium / high -> reasoning_effort only (budget is only the fallback
#                          when the gateway rejects reasoning_effort)
#   max                 -> thinking_budget only, the model's full default 131,072
#   off                 -> thinking disabled, nothing else
QWEN4MAX_EFFORT_NATIVE = {
    "off": {"reasoning_effort": None, "enable_thinking": False, "budget": 0},
    "low": {"reasoning_effort": "low", "enable_thinking": True, "budget": 2048},
    "medium": {"reasoning_effort": "medium", "enable_thinking": True, "budget": 8192},
    "high": {"reasoning_effort": "high", "enable_thinking": True, "budget": 32768},
    "max": {"reasoning_effort": None, "enable_thinking": True, "budget": 131072},
}


QWEN4MAX_DEFAULT_EFFORT = _bansos_env(
    "QWEN4MAX_DEFAULT_EFFORT", default="medium"
).lower()


if QWEN4MAX_DEFAULT_EFFORT not in QWEN4MAX_EFFORT_NATIVE:
    QWEN4MAX_DEFAULT_EFFORT = "medium"


# ── Kimi K3.1 Pro (Moonshot) ─────────────────────────────────────────────
# Docs: 1,048,576-token context, max output 1,048,576 (reasoning + answer
# share it). Thinking is ALWAYS ON and cannot be disabled; reasoning_effort
# accepts low | high | max. Moonshot thinking models fix temperature/top_p, so
# we send neither. max_tokens defaults to 262,144 (raise up to 1,048,576 with
# KIMI_MAX_TOKENS; input + max_tokens must still fit the context window).
KIMI_MODEL_ID = _bansos_env("KIMI_MODEL_ID", default="kimi-k3.1-pro")


KIMI_MAX_OUTPUT = 1048576


KIMI_MAX_TOKENS = _bansos_int(("KIMI_MAX_TOKENS",), 262144, 4096, KIMI_MAX_OUTPUT)


KIMI_VISION = _bansos_flag(("KIMI_VISION",), False)


KIMI_EXTRA_BODY = _bansos_json("KIMI_EXTRA_BODY")


KIMI_EFFORT_NATIVE = {
    "low": {"reasoning_effort": "low", "enable_thinking": True, "budget": 0},
    "high": {"reasoning_effort": "high", "enable_thinking": True, "budget": 0},
    "max": {"reasoning_effort": "max", "enable_thinking": True, "budget": 0},
}


KIMI_DEFAULT_EFFORT = _bansos_env("KIMI_DEFAULT_EFFORT", default="high").lower()


if KIMI_DEFAULT_EFFORT not in KIMI_EFFORT_NATIVE:
    KIMI_DEFAULT_EFFORT = "high"


# ── GLM-5.4 (Z.ai) ───────────────────────────────────────────────────────
# Docs (Z.ai, Alibaba Model Studio): 1,048,576-token context; max output
# 131,072 tokens (reasoning + answer share it; a few hosts allow 262,144, so
# GLM54_MAX_TOKENS may go that high). Thinking is ALWAYS ON and cannot be
# disabled; Z.ai maps effort to three real levels: low | high | max (medium ->
# high, xhigh -> max; Z.ai's own default is max). Reasoning arrives in
# reasoning_content and Z.ai recommends sending it back on tool-call turns
# (interleaved thinking). Recommended sampling is temperature 1.0 / top_p 0.95.
GLM54_MODEL_ID = _bansos_env("GLM54_MODEL_ID", default="glm-5.4")


GLM54_MAX_OUTPUT = 262144


GLM54_MAX_TOKENS = _bansos_int(("GLM54_MAX_TOKENS",), 131072, 4096, GLM54_MAX_OUTPUT)


GLM54_TEMPERATURE = _bansos_float("GLM54_TEMPERATURE")


GLM54_TOP_P = _bansos_float("GLM54_TOP_P")


GLM54_VISION = _bansos_flag(("GLM54_VISION",), False)


GLM54_EXTRA_BODY = _bansos_json("GLM54_EXTRA_BODY")


GLM54_EFFORT_NATIVE = {
    "low": {"reasoning_effort": "low", "enable_thinking": True, "budget": 0},
    "high": {"reasoning_effort": "high", "enable_thinking": True, "budget": 0},
    "max": {"reasoning_effort": "max", "enable_thinking": True, "budget": 0},
}


GLM54_DEFAULT_EFFORT = _bansos_env("GLM54_DEFAULT_EFFORT", default="high").lower()


if GLM54_DEFAULT_EFFORT not in GLM54_EFFORT_NATIVE:
    GLM54_DEFAULT_EFFORT = "high"


# ── Profiles: what differs per model; state is learned at runtime ───────────
#   think    = chat_template_kwargs.enable_thinking (vLLM style)
#   thinkflag= top-level enable_thinking (DashScope / Qwen style)
#   thinkobj = thinking {"type": "enabled"} (Moonshot Kimi / Z.ai GLM style)
#   effort   = reasoning_effort
#   budget   = thinking_budget                            tools  = tools + tool_choice
#   sampling = temperature + top_p
# Pre-disable groups without waiting for the probe, e.g. QWEN4MAX_DISABLE=think,tools
_BANSOS_ALL_GROUPS = (
    "think",
    "thinkflag",
    "thinkobj",
    "effort",
    "budget",
    "tools",
    "sampling",
)
