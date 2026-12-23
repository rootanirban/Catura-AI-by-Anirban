"""providers.openai_nvidia (split from the original main.py)."""

import requests
import json
import re
from app.providers.bansos import (
    _OPENAI_REASONING_EFFORTS,
)
from app.utils.url_safety import (
    _client_safe_error,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)


def _to_openai_responses_input(messages, vision_images=None):
    """
    Converts our chat-style messages into Responses-API (instructions, input).
    - system messages  -> `instructions`
    - <think>…</think> blocks saved in earlier assistant turns are stripped so
      the model never receives its own reasoning summaries back as context.
    - vision_images ({"mime","b64"}) are attached to the last user message as
      `input_image` blocks.
    """
    instructions = []
    items = []
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        if role == "system":
            instructions.append(content)
        elif role == "assistant":
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
            content = content.replace("<think>", "").strip()
            if content:
                items.append({"role": "assistant", "content": content})
        elif role == "user":
            items.append({"role": "user", "content": content})

    if vision_images:
        for i in range(len(items) - 1, -1, -1):
            if items[i]["role"] == "user":
                text = items[i]["content"] or "Please analyse this image in detail."
                blocks = [{"type": "input_text", "text": text}]
                for img in vision_images:
                    blocks.append(
                        {
                            "type": "input_image",
                            "image_url": f"data:{img['mime']};base64,{img['b64']}",
                        }
                    )
                items[i]["content"] = blocks
                break
    return "\n\n".join(instructions), items


def call_openai_stream(
    messages,
    api_key,
    model_id="gpt-6-luna",
    reasoning_effort="high",
    vision_images=None,
):
    """
    Dedicated OpenAI streaming call for GPT-6 Luna via the Responses API.
    Completely isolated from every other model — only uses OPENAI_API_KEY.

    Thinking mode: `reasoning.summary="auto"` makes OpenAI stream a readable
    summary of the model's reasoning (response.reasoning_summary_text.delta),
    which iter_openai_responses_stream() hands to the existing thinking UI.
    If the account isn't allowed reasoning summaries (HTTP 400 mentioning
    "summary"), the call is retried once without them so chat still works.
    """
    if not api_key:
        return None, "OPENAI_API_KEY not set in environment variables"

    effort = (
        reasoning_effort if reasoning_effort in _OPENAI_REASONING_EFFORTS else "high"
    )
    instructions, input_items = _to_openai_responses_input(messages, vision_images)
    payload = {
        "model": model_id,
        "input": input_items,
        "stream": True,
        "store": False,
        "max_output_tokens": 16000,
        "reasoning": {"effort": effort, "summary": "auto"},
    }
    if instructions:
        payload["instructions"] = instructions
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        for attempt in range(2):
            resp = _http.post(
                "https://api.openai.com/v1/responses",
                headers=headers,
                json=payload,
                stream=True,
                timeout=(10, 180),
            )
            if resp.status_code == 200:
                return resp, None

            try:
                err_msg = (resp.json().get("error") or {}).get(
                    "message", f"HTTP {resp.status_code}"
                )
            except (ValueError, KeyError, AttributeError):
                err_msg = f"HTTP {resp.status_code}"
            status = resp.status_code
            resp.close()

            if (
                attempt == 0
                and status == 400
                and "summary" in err_msg.lower()
                and "summary" in payload["reasoning"]
            ):
                logger.warning(
                    f"⚠️ [call_openai_stream] reasoning summary refused, retrying without it: {err_msg}"
                )
                payload["reasoning"].pop("summary", None)
                continue

            logger.warning(f"⚠️ [call_openai_stream] HTTP {status}: {err_msg}")
            if status == 401:
                return None, "authentication failed — check OPENAI_API_KEY"
            if status == 429:
                return None, "rate limit or quota reached on the OpenAI account"
            return None, err_msg
        return None, "request failed"
    except requests.exceptions.Timeout:
        return None, "Request timed out"
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_openai_stream] network error: {e}")
        return None, _client_safe_error(e, "call_openai_stream")
    except Exception as e:
        _log_unexpected("call_openai_stream", e)
        return None, _client_safe_error(e, "call_openai_stream")


def iter_openai_responses_stream(resp):
    """
    Parses an OpenAI Responses-API SSE stream and yields (kind, text) tuples:
      ("thinking", reasoning-summary text) | ("token", answer text) | ("error", msg)
    Shared by the POST and GET /chat handlers so both behave identically.
    """
    thinking_started = False
    try:
        for raw in resp.iter_lines():
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace")
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                break
            try:
                evt = json.loads(payload)
            except json.JSONDecodeError:
                continue
            etype = evt.get("type", "")

            if etype == "response.reasoning_summary_part.added":
                if thinking_started:
                    yield ("thinking", "\n\n")  # blank line between summary parts
            elif etype == "response.reasoning_summary_text.delta":
                delta = evt.get("delta") or ""
                if delta:
                    thinking_started = True
                    yield ("thinking", delta)
            elif etype in ("response.output_text.delta", "response.refusal.delta"):
                delta = evt.get("delta") or ""
                if delta:
                    yield ("token", delta)
            elif etype == "response.failed":
                msg = ((evt.get("response") or {}).get("error") or {}).get(
                    "message"
                ) or "response failed"
                yield ("error", msg)
                break
            elif etype == "error":
                yield ("error", evt.get("message") or "stream error")
                break
            elif etype in ("response.completed", "response.incomplete"):
                break
    finally:
        resp.close()


# ============================================================
# ✅ HELPER: Call NVIDIA NIM API — meta/muse-glimmer-30b
# OpenAI-compatible endpoint at integrate.api.nvidia.com (NVIDIA_API_KEY)
# ============================================================
def call_nvidia_stream(
    messages,
    api_key,
    model_id,
    temperature=1.0,
    top_p=0.95,
    max_tokens=8192,
    template_kwargs=None,
):
    """
    Dedicated NVIDIA NIM streaming function. Uses NVIDIA's official
    OpenAI-compatible endpoint (integrate.api.nvidia.com), matching the
    Python example on the NVIDIA NIM model card for this model. Completely
    isolated from all other models — does NOT touch any other API key.

    Reasoning support: NVIDIA NIM serves this as a hybrid-reasoning model
    on a vLLM/SGLang-style stack, so thinking is toggled via the standard
    `chat_template_kwargs.enable_thinking` field (same mechanism already
    used elsewhere in this app for other hybrid-reasoning models). When on,
    reasoning is streamed back in the `reasoning_content` delta field,
    separate from the final answer's `content` field, so the existing
    thinking-token parsing just works.

    Tool support: this app doesn't use native OpenAI function-calling —
    tools (weather, search, stocks, etc.) are run server-side via
    run_tool()/build_tool_context() before the call and injected straight
    into the system prompt, the same way every other model handler here
    gets tool support.
    """
    if not api_key:
        return None, "NVIDIA_API_KEY not set in environment variables"
    try:
        payload = {
            "model": model_id,
            "messages": messages,
            "stream": True,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens,
        }
        if template_kwargs:
            payload["chat_template_kwargs"] = template_kwargs

        resp = _http.post(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            stream=True,
            timeout=(15, None),  # no read timeout — let long thinking runs finish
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
        logger.warning(f"⚠️ [call_nvidia_stream] network error: {e}")
        return None, _client_safe_error(e, "call_nvidia_stream")
    except Exception as e:
        _log_unexpected("call_nvidia_stream", e)
        return None, _client_safe_error(e, "call_nvidia_stream")


# ============================================================
# 🏷️ TITLE GENERATION ENDPOINT
# Generates a short, descriptive chat title from the first message
# ============================================================
_TITLE_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)


_TITLE_STRAY_TAG_RE = re.compile(r"</?think>", re.IGNORECASE)
