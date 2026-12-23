"""providers.openrouter (split from the original main.py)."""
import requests
from app.core.security import (
    APP_URL,
)
from app.utils.url_safety import (
    _client_safe_error,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)


# ============================================================
# 🎚️ EFFORT LEVEL — per-model capability table
# ============================================================
# The UI exposes 5 generic levels: off | low | medium | high | max.
# Each model declares ONLY the levels it really supports, mapped to the
# provider's native value. A level that is not listed is unsupported and
# is rejected here (the frontend greys it out using the same table — keep
# EFFORT_CAPS in logic.js in sync with this one).
#
# "max" is the model's top tier whatever the provider calls it
# (GPT-6 Luna: "max", Gemini 4 Hydrogen: "xhigh").
# "off" maps to the provider's way of disabling/minimising thinking
# (OpenAI "none", Inception "instant", Gemini 3.5 "minimal", Groq-Qwen "none").
#
# Models NOT listed (OpenRouter free models, Gemma, Puter-routed models)
# expose no effort control; for them resolve_effort() returns None and the
# request behaves exactly as before.
EFFORT_CAPS = {
    # OpenAI Responses API: reasoning.effort none|low|medium|high|xhigh|max
    "gpt6_luna": {
        "off": "none",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "max": "max",
    },
    # Gemini 4 Hydrogen: thinkingLevel low|medium|high|xhigh (no off; minimal is rejected)
    "gemini4hydrogen": {
        "low": "low",
        "medium": "medium",
        "high": "high",
        "max": "xhigh",
    },
    # Qwen4-Max (bansos gateway): off disables thinking, max = deepest tier
    "qwen4max": {
        "off": "off",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "max": "max",
    },
    # Kimi K3.1 Pro (bansos gateway): thinking is always on (no "off");
    # reasoning_effort low | high | max. Keep in sync with EFFORT_CAPS.kimik31pro in logic.js.
    "kimik31pro": {
        "low": "low",
        "high": "high",
        "max": "max",
    },
    # GLM-5.4 (bansos gateway): thinking is always on (no "off"); effort low | high | max.
    # Keep in sync with EFFORT_CAPS.glm54 in logic.js.
    "glm54": {
        "low": "low",
        "high": "high",
        "max": "max",
    },
    # Gemini 3.5 Flash-Lite: thinkingLevel minimal|low|medium|high
    "gemini35flash": {
        "off": "minimal",
        "low": "low",
        "medium": "medium",
        "high": "high",
    },
    # mercury 3: reasoning_effort instant|low|medium|high
    "mercury3": {"off": "instant", "low": "low", "medium": "medium", "high": "high"},
    # Groq Qwen 3.8 27B: reasoning_effort none|low|medium|high
    "sambhav": {"off": "none", "low": "low", "medium": "medium", "high": "high"},
    # Groq GPT-OSS 120B: reasoning_effort low|medium|high (cannot be turned off)
    "nivo": {"low": "low", "medium": "medium", "high": "high"},
    # Z.ai GLM-4.7-Flash: thinking {type: enabled|disabled} (on/off only)
    "glm": {"off": "disabled", "high": "enabled"},
    # NVIDIA Muse Glimmer: chat_template_kwargs.enable_thinking (on/off only)
    "muse_glimmer": {"off": False, "high": True},
    # Cohere Command A+ (05-2026): thinking {type: enabled|disabled, token_budget}.
    # Levels map to a thinking-token budget (0 = thinking disabled). Keep in sync
    # with EFFORT_CAPS.cohere_plus in logic.js.
    "cohere_plus": {
        "off": 0,
        "low": 1024,
        "medium": 4096,
        "high": 12000,
        "max": 31000,
    },
    # Claude Fable 5.2 (via the BANSOS gateway): adaptive thinking is ALWAYS on and
    # cannot be disabled, so there is no "off" level. output_config.effort accepts
    # low | medium | high | xhigh | max (API default: high). The UI has 5 stops, so
    # "max" is the top stop; set FABLE_MAX_EFFORT=xhigh to make it send "xhigh".
    # Keep in sync with EFFORT_CAPS.fable52 in logic.js.
    "fable52": {
        "low": "low",
        "medium": "medium",
        "high": "high",
        "max": "max",
    },
}


_G35_LEVELS = ("minimal", "low", "medium", "high")


def resolve_effort(model_key, requested):
    """Return the provider-native value for `requested`, or None when the
    model has no effort control / the level is unsupported / nothing was
    requested (callers then keep their legacy default behaviour)."""
    caps = EFFORT_CAPS.get(model_key)
    if not caps or not isinstance(requested, str):
        return None
    level = requested.strip().lower()
    if level not in caps:
        return None
    return caps[level]


def call_openrouter_stream(
    model_id, messages, api_key, file_urls=None, vision_images=None
):
    """
    Call OpenRouter streaming.
    - Text/code/PDF content is already injected into `messages` by the caller.
    - vision_images: list of {"mime":…, "b64":…} — appended as vision content blocks
      to the last user message for image-capable models.
    """
    try:
        if vision_images:
            # Find last user message and upgrade to multimodal content array
            last_user_idx = None
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "user":
                    last_user_idx = i
                    break

            if last_user_idx is not None:
                original_content = messages[last_user_idx].get("content", "")
                content_blocks = []

                for img in vision_images:
                    content_blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{img['mime']};base64,{img['b64']}"
                            },
                        }
                    )

                text_str = original_content if isinstance(original_content, str) else ""
                if not text_str:
                    text_str = "Please analyse this image in detail."
                content_blocks.append({"type": "text", "text": text_str})
                messages[last_user_idx]["content"] = content_blocks

        resp = _http.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": APP_URL,
                "X-Title": "Catura AI",
            },
            json={
                "model": model_id,
                "messages": messages,
                "stream": True,
                "temperature": 1.0,
                "max_completion_tokens": 33000,
                "max_tokens": 33000,  # optional compatibility
                **(
                    {"provider": {"order": ["OpenAI"], "allow_fallbacks": True}}
                    if "gpt-oss" in model_id
                    else {}
                ),
                # ✅ Cohere North Mini Code and Ling-3.0-flash are reasoning/thinking
                # models — OpenRouter only runs the thinking pass when a "reasoning"
                # object is explicitly sent. Ling-3.0-flash is a hybrid-reasoning model
                # (thinking + non-thinking modes); "enabled": True turns thinking on.
                # Scoped to these models only; no other model gets this field.
                **(
                    {"reasoning": {"enabled": True}}
                    if (
                        "north-mini-code" in model_id
                        or "ling-3.0-flash" in model_id
                        or "nemotron-3-ultra" in model_id
                    )
                    else {}
                ),
            },
            stream=True,
            timeout=(10, 90),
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
        logger.warning(f"⚠️ [call_openrouter_stream] network error: {e}")
        return None, _client_safe_error(e, "call_openrouter_stream")
    except Exception as e:
        _log_unexpected("call_openrouter_stream", e)
        return None, _client_safe_error(e, "call_openrouter_stream")
