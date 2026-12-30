"""providers.bansos (split from the original main.py)."""
import requests
import os
import json
import re
import time
import threading as _g_threading
from app.providers.direct import (
    BANSOS_BASE_URL,
)
from app.providers.fable import (
    BANSOS_MAX_IMAGES,
    GLM54_DEFAULT_EFFORT,
    GLM54_EFFORT_NATIVE,
    GLM54_EXTRA_BODY,
    GLM54_MAX_TOKENS,
    GLM54_MODEL_ID,
    GLM54_TEMPERATURE,
    GLM54_TOP_P,
    GLM54_VISION,
    KIMI_DEFAULT_EFFORT,
    KIMI_EFFORT_NATIVE,
    KIMI_EXTRA_BODY,
    KIMI_MAX_TOKENS,
    KIMI_MODEL_ID,
    KIMI_VISION,
    QWEN4MAX_DEFAULT_EFFORT,
    QWEN4MAX_EFFORT_NATIVE,
    QWEN4MAX_EXTRA_BODY,
    QWEN4MAX_MAX_OUTPUT_PLAIN,
    QWEN4MAX_MAX_TOKENS,
    QWEN4MAX_MODEL_ID,
    QWEN4MAX_TEMPERATURE,
    QWEN4MAX_TOP_P,
    QWEN4MAX_VISION,
    _BANSOS_ALL_GROUPS,
    _BANSOS_TRANSIENT_STATUS,
    _bansos_groups_off,
    _bansos_key,
    _fable_error_message,
)
from app.utils.url_safety import (
    _client_safe_error,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)
from app.services.tools.live_data import (
    tool_clock,
    tool_finance,
    tool_news,
    tool_sports,
    tool_weather,
)
from app.services.tools.search import (
    tool_web_search,
    tool_wikipedia,
)


def _bansos_profile(**p):
    p.setdefault("thinkflag", False)
    p.setdefault("thinkobj", False)
    p.setdefault("tool_turn_reasoning", False)
    p["bad_groups"] = _bansos_groups_off(p["disable_env"], _BANSOS_ALL_GROUPS)
    p["bad_efforts"] = set()  # individual reasoning_effort values the gateway refused
    p["token_cap"] = [p["max_tokens"]]  # max_tokens known to be accepted
    p["probe"] = {"done": False, "last": 0.0}
    p["lock"] = _g_threading.Lock()
    return p


_BANSOS_PROFILES = {
    "qwen4max": _bansos_profile(
        label="Qwen4-Max",
        model_id=QWEN4MAX_MODEL_ID,
        max_tokens=QWEN4MAX_MAX_TOKENS,
        plain_cap=QWEN4MAX_MAX_OUTPUT_PLAIN,  # cap when thinking is off
        effort_native=QWEN4MAX_EFFORT_NATIVE,
        default_effort=QWEN4MAX_DEFAULT_EFFORT,
        effort_order=("low", "medium", "high"),
        groups=("think", "thinkflag", "effort", "budget", "tools", "sampling"),
        think_flag=True,  # chat_template_kwargs.enable_thinking
        thinkflag=True,  # top-level enable_thinking (DashScope)
        # (env temp, env top_p, (temp, top_p) thinking, (temp, top_p) plain)
        sampling=(QWEN4MAX_TEMPERATURE, QWEN4MAX_TOP_P, (1.0, 0.95), (0.7, 0.8)),
        assistant_reasoning_field=False,
        vision=QWEN4MAX_VISION,
        extra_body=QWEN4MAX_EXTRA_BODY,
        disable_env="QWEN4MAX_DISABLE",
    ),
    "kimik31pro": _bansos_profile(
        label="Kimi K3.1 Pro",
        model_id=KIMI_MODEL_ID,
        max_tokens=KIMI_MAX_TOKENS,
        plain_cap=None,  # thinking cannot be turned off
        effort_native=KIMI_EFFORT_NATIVE,
        default_effort=KIMI_DEFAULT_EFFORT,
        effort_order=("low", "high", "max"),
        groups=("effort", "thinkobj", "tools"),
        think_flag=False,
        thinkobj=True,  # thinking {"type": "enabled"} (Moonshot)
        sampling=None,  # fixed by Moonshot for thinking models
        # Moonshot requires reasoning_content on assistant messages
        assistant_reasoning_field=True,
        vision=KIMI_VISION,
        extra_body=KIMI_EXTRA_BODY,
        disable_env="KIMI_DISABLE",
    ),
    "glm54": _bansos_profile(
        label="GLM-5.4",
        model_id=GLM54_MODEL_ID,
        max_tokens=GLM54_MAX_TOKENS,
        plain_cap=None,  # thinking cannot be turned off
        effort_native=GLM54_EFFORT_NATIVE,
        default_effort=GLM54_DEFAULT_EFFORT,
        effort_order=("low", "high", "max"),
        groups=("effort", "thinkobj", "tools", "sampling"),
        think_flag=False,
        thinkobj=True,  # thinking {"type": "enabled"} (Z.ai)
        sampling=(GLM54_TEMPERATURE, GLM54_TOP_P, (1.0, 0.95), (1.0, 0.95)),
        assistant_reasoning_field=False,
        # Z.ai interleaved thinking: send reasoning_content back on tool-call turns
        tool_turn_reasoning=True,
        vision=GLM54_VISION,
        extra_body=GLM54_EXTRA_BODY,
        disable_env="GLM54_DISABLE",
    ),
}


# ── Native tool schemas: the same tools every other model here already uses ──
# run_tool()/tool_*() are reused verbatim, so behaviour, caching, API keys and
# source badges stay identical to the rest of the app.
BANSOS_TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the live web for current, niche or checkable facts. Use whenever the answer could be out of date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query, in natural language.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "City name, e.g. Kolkata"}
                },
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "Current date and time in a city, country or timezone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "City, country or timezone, e.g. Tokyo",
                    }
                },
                "required": ["location"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_news",
            "description": "Latest news headlines about a topic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "Topic or keyword."}
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock_price",
            "description": "Live share price / market data for a company or ticker.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Company name or ticker, e.g. Reliance, AAPL",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sports",
            "description": "Live cricket / sports scores and fixtures.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Match, team or league."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wikipedia_lookup",
            "description": "Encyclopaedic summary of a person, place, event or concept.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "What to look up."}
                },
                "required": ["topic"],
            },
        },
    },
]


def _bansos_run_tool(name: str, args: dict):
    """
    Map a model-issued tool call onto this app's existing tool_* functions.
    Returns the same dict shape run_tool() returns (so build_tool_context()
    and build_sources_payload() work unchanged), or None.
    """
    if not isinstance(args, dict):
        args = {}

    def _s(key: str) -> str:
        v = args.get(key)
        return str(v).strip() if v is not None else ""

    try:
        if name == "web_search":
            return tool_web_search(_s("query") or _s("topic"))
        if name == "get_weather":
            return tool_weather(f"weather in {_s('city')}")
        if name == "get_time":
            return tool_clock(f"what is the time in {_s('location')}")
        if name == "get_news":
            return tool_news(f"latest news about {_s('topic')}")
        if name == "get_stock_price":
            return tool_finance(f"{_s('query')} share price")
        if name == "get_sports":
            return tool_sports(_s("query"))
        if name == "wikipedia_lookup":
            return tool_wikipedia(f"wikipedia {_s('topic')}")
    except Exception as e:
        _log_unexpected(f"_bansos_run_tool({name})", e)
        return None
    return None


def _bansos_attach_images(prof, messages, vision_images):
    """
    Attach already-downloaded images to the last user turn as OpenAI
    image_url parts (only when this model's *_VISION flag is on). Accepts the
    shapes this codebase produces ({"b64","mime"}), raw data: URLs, or
    ready-made content parts.
    """
    if not vision_images or not prof["vision"]:
        return messages
    parts = []
    for img in vision_images[:BANSOS_MAX_IMAGES]:
        try:
            if isinstance(img, str) and img.startswith("data:"):
                parts.append({"type": "image_url", "image_url": {"url": img}})
            elif isinstance(img, dict) and img.get("type") == "image_url":
                parts.append(img)
            elif isinstance(img, dict) and img.get("b64"):
                mime = img.get("mime") or "image/png"
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{img['b64']}"},
                    }
                )
        except (TypeError, KeyError):
            continue
    if not parts:
        return messages
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user" and isinstance(
            messages[i].get("content"), str
        ):
            messages[i] = {
                "role": "user",
                "content": [{"type": "text", "text": messages[i]["content"]}] + parts,
            }
            break
    return messages


_BANSOS_THINK_RE = re.compile(r"<think>.*?(</think>|$)", re.IGNORECASE | re.DOTALL)


def _bansos_sanitize_history(history):
    """Keep only well-formed turns, drop saved <think> blocks (they are shown
    in the UI but must not be fed back to the model) and never send empty
    content to the gateway."""
    clean = []
    for m in history or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant", "system"):
            continue
        content = m.get("content")
        if isinstance(content, str):
            if role == "assistant":
                content = _BANSOS_THINK_RE.sub("", content)
            if content.strip():
                clean.append({"role": role, "content": content})
        elif isinstance(content, list) and content:
            clean.append({"role": role, "content": content})
    return clean


def _bansos_state(prof):
    return (
        frozenset(prof["bad_groups"]),
        frozenset(prof["bad_efforts"]),
        prof["token_cap"][0],
    )


def _bansos_pick_effort(prof, value):
    """`value`, or the nearest accepted level when the gateway refused it."""
    if not value or value not in prof["bad_efforts"]:
        return value
    order = list(prof["effort_order"])
    if value not in order:
        return None
    i = order.index(value)
    for v in list(reversed(order[:i])) + order[i + 1:]:
        if v not in prof["bad_efforts"]:
            return v
    return None


def _bansos_prepare_messages(prof, messages):
    """Some models (Kimi) require a reasoning_content field on every assistant turn."""
    if not prof["assistant_reasoning_field"]:
        return messages
    out = []
    for m in messages:
        if (
            isinstance(m, dict)
            and m.get("role") == "assistant"
            and "reasoning_content" not in m
        ):
            m = dict(m, reasoning_content="")
        out.append(m)
    return out


def _bansos_payload(prof, messages, native, tools, stream=True):
    """Build the request body from the capability groups this gateway accepts."""
    bad = prof["bad_groups"]
    thinking_on = bool(native["enable_thinking"])
    cap = prof["token_cap"][0]
    if not thinking_on and prof["plain_cap"]:
        cap = min(cap, prof["plain_cap"])
    payload = {
        "model": prof["model_id"],
        "messages": _bansos_prepare_messages(prof, messages),
        "stream": stream,
        "max_tokens": cap,
    }
    if prof["sampling"] and "sampling" not in bad:
        env_t, env_p, (t_on, p_on), (t_off, p_off) = prof["sampling"]
        payload["temperature"] = (
            env_t if env_t is not None else (t_on if thinking_on else t_off)
        )
        payload["top_p"] = (
            env_p if env_p is not None else (p_on if thinking_on else p_off)
        )
    if prof["think_flag"] and "think" not in bad:
        payload["chat_template_kwargs"] = {"enable_thinking": thinking_on}
    if prof["thinkflag"] and "thinkflag" not in bad:
        payload["enable_thinking"] = thinking_on
    if prof["thinkobj"] and "thinkobj" not in bad:
        payload["thinking"] = {"type": "enabled" if thinking_on else "disabled"}
    if thinking_on:
        # Never both reasoning_effort and thinking_budget (Alibaba: unsupported combo).
        effort_val = _bansos_pick_effort(prof, native["reasoning_effort"])
        if effort_val and "effort" not in bad:
            payload["reasoning_effort"] = effort_val
        elif native["budget"] and "budget" in prof["groups"] and "budget" not in bad:
            # Leave at least half of the combined cap for the visible answer.
            payload["thinking_budget"] = min(native["budget"], max(1024, cap // 2))
    if tools and "tools" not in bad:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if prof["extra_body"]:
        payload.update(prof["extra_body"])
    return payload


def _bansos_probe(prof, key):
    """
    One-time capability probe (tiny, non-streaming). Returns True when it
    learned something new (so the caller should rebuild + retry), False when
    there is nothing to learn (already probed, throttled, or the gateway is
    down even for a bare request — in which case nothing is remembered).
    """
    with prof["lock"]:
        now = time.time()
        if prof["probe"]["done"] or now - prof["probe"]["last"] < 30:
            return False
        prof["probe"]["last"] = now

        tag = prof["label"]
        url = f"{BANSOS_BASE_URL}/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

        def ping(extra, max_tokens=2048):
            body = {
                "model": prof["model_id"],
                "messages": _bansos_prepare_messages(
                    prof,
                    [{"role": "user", "content": "Reply with the single word OK."}],
                ),
                "max_tokens": max_tokens,
                "stream": False,
            }
            body.update(extra)
            try:
                r = _http.post(url, headers=headers, json=body, timeout=(10, 60))
                ok = r.status_code == 200
                if not ok:
                    logger.warning(
                        f"⚠️ [{tag} probe] {sorted(extra) or 'bare'} -> HTTP {r.status_code}: {r.text[:200]}"
                    )
                r.close()
                return ok
            except Exception as e:
                logger.warning(
                    f"⚠️ [{tag} probe] {sorted(extra) or 'bare'} failed: {e}"
                )
                return False

        # Bare request must work, otherwise it is an outage / key problem —
        # learn nothing so a temporary blip never disables features.
        if not ping({}):
            time.sleep(1.5)
            if not ping({}):
                return False

        groups = prof["groups"]
        bad = prof["bad_groups"]
        changed = False

        def learn_group(group, extra):
            nonlocal changed
            if group not in groups or group in bad:
                return
            if not ping(extra) and not ping(extra):  # confirm once before learning
                bad.add(group)
                changed = True
                logger.warning(
                    f"⚠️ [{tag}] gateway cannot take '{group}' fields — disabled for this process"
                )

        if prof["sampling"]:
            learn_group("sampling", {"temperature": 0.7, "top_p": 0.8})
        learn_group("think", {"chat_template_kwargs": {"enable_thinking": False}})
        learn_group("thinkflag", {"enable_thinking": False})
        learn_group("thinkobj", {"thinking": {"type": "enabled"}})
        learn_group("budget", {"thinking_budget": 1024})
        learn_group("tools", {"tools": [BANSOS_TOOL_SPECS[0]], "tool_choice": "auto"})

        # reasoning_effort: test every level this model uses; learn per value.
        if "effort" in groups and "effort" not in bad:
            values = []
            for n in prof["effort_native"].values():
                v = n["reasoning_effort"]
                if v and v not in values:
                    values.append(v)
            refused = []
            for v in values:
                if not ping({"reasoning_effort": v}) and not ping(
                    {"reasoning_effort": v}
                ):
                    refused.append(v)
            if refused and len(refused) == len(values):
                bad.add("effort")
                changed = True
                logger.warning(
                    f"⚠️ [{tag}] gateway cannot take 'effort' fields — disabled for this process"
                )
            elif refused:
                prof["bad_efforts"].update(refused)
                changed = True
                logger.warning(
                    f"⚠️ [{tag}] gateway refused reasoning_effort {refused} — using the nearest accepted level"
                )

        # Largest max_tokens the gateway accepts.
        cap_ok = 4096
        top = prof["token_cap"][0]
        ladder = [top] + [
            c
            for c in (1048576, 524288, 262144, 131072, 65536, 32768, 16384, 8192, 4096)
            if c < top
        ]
        for cap in dict.fromkeys(ladder):
            if ping({}, cap):
                cap_ok = cap
                break
        if cap_ok != prof["token_cap"][0]:
            logger.warning(f"⚠️ [{tag}] max_tokens lowered to {cap_ok}")
            prof["token_cap"][0] = cap_ok
            changed = True

        prof["probe"]["done"] = True
        logger.info(
            f"✅ [{tag}] probe done — disabled groups: {sorted(bad) or 'none'}, "
            f"refused efforts: {sorted(prof['bad_efforts']) or 'none'}, max_tokens={prof['token_cap'][0]}"
        )
        return changed


def call_bansos_stream(prof, messages, api_key=None, effort=None, tools=None):
    """
    Streaming call to a gateway reasoning model (see _BANSOS_PROFILES) via the
    bansos.gratis OpenAI-compatible endpoint. Returns (response, None) on
    success or (None, error_message).

    Requests the full feature set for the model (reasoning, native tools, ...).
    If the gateway fails the request — 5xx included — it runs a one-time probe
    to find which of those fields the gateway cannot take, drops them for the
    rest of the process and retries immediately.
    """
    key = (api_key or _bansos_key()).strip()
    if not key:
        return None, "BANSOS_API_KEY not set in environment variables"

    table = prof["effort_native"]
    level = (effort or prof["default_effort"]).strip().lower()
    native = table.get(level) or table[prof["default_effort"]]

    url = f"{BANSOS_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    tag = prof["label"]
    attempts = 0
    transient_retries = 0
    err_msg = "Model unavailable"
    while attempts < 6:
        attempts += 1
        snapshot = _bansos_state(prof)
        payload = _bansos_payload(prof, messages, native, tools)

        try:
            resp = _http.post(
                url,
                headers=headers,
                json=payload,
                stream=True,
                timeout=(20, None),  # no read timeout: long thinking runs must finish
            )
        except requests.exceptions.Timeout:
            return None, "Request timed out"
        except requests.exceptions.RequestException as e:
            logger.warning(f"⚠️ [{tag}] network error: {e}")
            return None, _client_safe_error(e, "call_bansos_stream")
        except Exception as e:
            _log_unexpected("call_bansos_stream", e)
            return None, _client_safe_error(e, "call_bansos_stream")

        if resp.status_code == 200:
            resp._bansos_fields = sorted(k for k in payload if k != "messages")
            return resp, None

        status = resp.status_code
        try:
            body_text = resp.text[:500]
        except Exception:  # nosec
            body_text = ""
        err_msg = _fable_error_message(resp, status)
        try:
            resp.close()
        except Exception:  # nosec
            pass
        logger.warning(
            f"⚠️ [{tag}] HTTP {status} with fields {sorted(k for k in payload if k != 'messages')}: {body_text}"
        )

        if status in (401, 403):
            return None, f"authentication failed — check BANSOS_API_KEY ({err_msg})"

        # Not a rate limit -> maybe one of our optional fields. Probe once,
        # then retry straight away with whatever the gateway can take.
        if status != 429:
            learned = _bansos_probe(prof, key)
            if learned or _bansos_state(prof) != snapshot:
                continue

        if status in _BANSOS_TRANSIENT_STATUS and transient_retries < 2:
            transient_retries += 1
            time.sleep(1.5 * transient_retries)
            continue

        return None, f"{err_msg} (HTTP {status})"

    return None, f"{err_msg} (after retries)"


_BANSOS_REASONING_KEYS = (
    "reasoning_content",
    "reasoning",
    "thinking",
    "reasoning_text",
)


_BANSOS_THINK_OPEN = ("<think>", "<thinking>")


_BANSOS_THINK_CLOSE = ("</think>", "</thinking>")


class _BansosThinkSplitter:
    """
    Some gateways send a model's reasoning INLINE as <think>…</think> at the
    start of the answer instead of in a separate reasoning field. This splits a
    streamed answer into ("thinking", text) / ("token", text) pieces. It only
    splits when the reply BEGINS with a think tag (so an answer that merely
    mentions the tag later is never touched) and copes with tags that are cut
    across chunks.
    """

    def __init__(self):
        self.mode = "detect"  # detect -> split | plain
        self.inside = False
        self.buf = ""

    def _kind(self):
        return "thinking" if self.inside else "token"

    def feed(self, text):
        if self.mode == "plain":
            return [("token", text)] if text else []
        self.buf += text
        out = []
        if self.mode == "detect":
            probe = self.buf.lstrip()
            if not probe:
                return out
            if any(
                t.startswith(probe) and len(probe) < len(t) for t in _BANSOS_THINK_OPEN
            ):
                return out  # could still become "<think>" — wait for more
            if probe.startswith(_BANSOS_THINK_OPEN):
                self.mode = "split"
                self.buf = probe
            else:
                self.mode = "plain"
                out.append(("token", self.buf))
                self.buf = ""
                return out
        while True:
            tags = _BANSOS_THINK_CLOSE if self.inside else _BANSOS_THINK_OPEN
            idx, tag = -1, None
            for t in tags:
                i = self.buf.find(t)
                if i != -1 and (idx == -1 or i < idx):
                    idx, tag = i, t
            if idx != -1:
                if idx:
                    out.append((self._kind(), self.buf[:idx]))
                self.buf = self.buf[idx + len(tag):]
                self.inside = not self.inside
                continue
            keep = 0  # hold back a possible half-received tag
            for t in tags:
                for n in range(min(len(t) - 1, len(self.buf)), 0, -1):
                    if t.startswith(self.buf[-n:]):
                        keep = max(keep, n)
                        break
            emit = self.buf[: len(self.buf) - keep] if keep else self.buf
            if emit:
                out.append((self._kind(), emit))
            self.buf = self.buf[len(emit):]
            return out

    def flush(self):
        out = []
        if self.buf:
            out.append((self._kind() if self.mode == "split" else "token", self.buf))
        self.buf = ""
        return out


def _bansos_delta_events(delta, splitter):
    """One stream delta -> [("thinking"|"token", text), ...], whichever reasoning
    format the gateway uses: reasoning_content / reasoning / thinking /
    reasoning_details, reasoning parts inside a content array, or inline <think>."""
    events = []
    reasoning = ""
    for key in _BANSOS_REASONING_KEYS:
        v = delta.get(key)
        if isinstance(v, str) and v:
            reasoning = v
            break
        if isinstance(v, dict):
            t = v.get("text") or v.get("content") or v.get("summary")
            if isinstance(t, str) and t:
                reasoning = t
                break
    if not reasoning:
        details = delta.get("reasoning_details")
        if isinstance(details, list):
            for d in details:
                if isinstance(d, dict):
                    t = d.get("text") or d.get("summary") or d.get("content")
                    if isinstance(t, str):
                        reasoning += t
    if reasoning:
        events.append(("thinking", reasoning))
    content = delta.get("content")
    if isinstance(content, list):
        texts = []
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") in ("thinking", "reasoning", "reasoning_content"):
                t = p.get("thinking") or p.get("reasoning") or p.get("text") or ""
                if isinstance(t, str) and t:
                    events.append(("thinking", t))
            elif isinstance(p.get("text"), str):
                texts.append(p["text"])
        content = "".join(texts)
    if isinstance(content, str) and content:
        events.extend(splitter.feed(content))
    return events


def _bansos_iter_chunks(resp):
    """Yield parsed JSON objects from an OpenAI-style SSE stream. If the gateway
    ignored stream=true and sent one plain JSON body, it is converted into the
    same chunk shape so the rest of the code does not care."""
    try:
        ctype = (resp.headers.get("content-type") or "").lower()
    except Exception:
        ctype = ""
    if "application/json" in ctype:
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            if body.get("error"):
                yield {"error": body["error"]}
                return
            choices = []
            for ch in body.get("choices") or []:
                msg = dict(ch.get("message") or {})
                if isinstance(msg.get("tool_calls"), list):
                    msg["tool_calls"] = [
                        dict(tc, index=i) for i, tc in enumerate(msg["tool_calls"])
                    ]
                choices.append(
                    {
                        "index": ch.get("index", 0),
                        "delta": msg,
                        "finish_reason": ch.get("finish_reason"),
                    }
                )
            yield {"model": body.get("model"), "choices": choices}
        return
    for line in resp.iter_lines():
        if not line:
            continue
        try:
            decoded = line.decode("utf-8", "ignore").strip()
        except Exception as e:
            logger.error(f"⚠️ Failed to decode stream line: {e}")
            continue
        if not decoded.startswith("data:"):
            continue
        payload = decoded[5:].strip()
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except ValueError:
            continue


def _bansos_log_leg(prof, resp, served, finish, think_chars, answer_chars, delta_keys):
    """One diagnostics line per request: what the gateway really returned."""
    tag = prof["label"]
    logger.info(
        f"🧠 [{tag}] leg done — served_model={served or '?'} finish={finish} "
        f"reasoning_chars={think_chars} answer_chars={answer_chars} "
        f"delta_keys={sorted(delta_keys)} sent_fields={getattr(resp, '_bansos_fields', None)}"
    )
    def norm(x):
        return re.sub(r"[^a-z0-9]", "", str(x).lower())
    if (
        served
        and norm(prof["model_id"]) not in norm(served)
        and norm(served) not in norm(prof["model_id"])
    ):
        logger.warning(
            f"⚠️ [{tag}] requested '{prof['model_id']}' but the gateway served '{served}' — "
            "it is routing this id to a different model (answers will not match the selected model)"
        )
    if think_chars == 0 and answer_chars > 0 and prof.get("_nothink_warned", 0) < 3:
        prof["_nothink_warned"] = prof.get("_nothink_warned", 0) + 1
        logger.warning(
            f"⚠️ [{tag}] the gateway returned NO reasoning for this request (answer-only stream). "
            "Short/simple prompts may legitimately skip thinking; for a hard prompt this means the "
            "gateway hides or disables reasoning — run gateway_think_test.py to see which fields it honours."
        )


# ============================================================
# ✅ HELPER: Call OpenAI Responses API — gpt-6-luna
# Official OpenAI endpoint (OPENAI_API_KEY, set in Render env vars)
# ============================================================
# gpt-6-luna accepts reasoning.effort: none | low | medium | high | xhigh | max.
# Override the default with the optional GPT6_LUNA_REASONING_EFFORT env var.
_OPENAI_REASONING_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}


GPT6_LUNA_REASONING_EFFORT = (
    os.getenv("GPT6_LUNA_REASONING_EFFORT", "high").strip().lower()
)
