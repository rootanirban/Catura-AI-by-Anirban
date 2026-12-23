"""providers.google (split from the original main.py)."""
import requests
import json
import re
import time
import queue as _g_queue
import threading as _g_threading
from app.core.security import (
    GEMINI_API_KEY,
    GEMINI_HYDROGEN_MAX_OUTPUT_TOKENS,
    GEMINI_HYDROGEN_THINKING_LEVEL,
)
from app.providers.openrouter import (
    _G35_LEVELS,
)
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
# ✅ HELPER: Call Google Gemini with streaming
# ============================================================
def call_gemini_stream(messages, system_prompt):
    """
    Calls Gemini 2.5 Flash via Google AI Studio REST API with streaming.
    Converts OpenAI-style messages to Gemini format.
    """
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY not set in environment variables"

    try:
        # Build Gemini contents from messages (skip system role)
        contents = []
        for msg in messages:
            role = msg["role"]
            if role == "system":
                continue  # handled via system_instruction
            gemini_role = "user" if role == "user" else "model"
            contents.append({"role": gemini_role, "parts": [{"text": msg["content"]}]})

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {
                "temperature": 1.0,
                "maxOutputTokens": 16000,
            },
        }

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash:streamGenerateContent"
            f"?alt=sse&key={GEMINI_API_KEY}"
        )

        resp = _http.post(
            url,
            headers={"Content-Type": "application/json"},
            json=payload,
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
        logger.warning(f"⚠️ [call_gemini_stream] network error: {e}")
        return None, _client_safe_error(e, "call_gemini_stream")
    except Exception as e:
        _log_unexpected("call_gemini_stream", e)
        return None, _client_safe_error(e, "call_gemini_stream")


def _build_gemini_contents(messages) -> list:
    """OpenAI-style messages -> Gemini `contents`.

    - drops system messages (sent via system_instruction)
    - strips <think> blocks from assistant turns
    - skips empty turns (Gemini rejects empty text parts with a 400)
    - merges consecutive same-role turns and makes sure it starts with 'user'
    """
    contents = []
    for msg in messages:
        role = msg.get("role")
        if role == "system":
            continue
        text = msg.get("content")
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        if role != "user":
            text = _strip_think(text)
        if not text.strip():
            continue
        g_role = "user" if role == "user" else "model"
        if contents and contents[-1]["role"] == g_role:
            contents[-1]["parts"][0]["text"] += "\n\n" + text
        else:
            contents.append({"role": g_role, "parts": [{"text": text}]})
    while contents and contents[0]["role"] != "user":
        contents.pop(0)
    return contents


# ── Adaptive thinking level for Gemini 4 Hydrogen ───────────────────────────
# `thinkingLevel` is THE latency dial. Hydrogen's own default is "high";
# "xhigh" is documented by Google as being for the very hardest multi-step
# problems and can "overthink" simple prompts, burning minutes of tokens for
# no better answer. Hard-coding xhigh for every message is what made "hi"
# take minutes. Default is now "auto": pick the level from the message.
_G4_LEVELS = ("low", "medium", "high", "xhigh")


_G4_STEP_DOWN = {"xhigh": "high", "high": "medium", "medium": "low", "low": None}


_G4_STRONG_RE = re.compile(
    r"```|\b(debug|traceback|stack ?trace|algorithm|refactor|optimi[sz]e|"
    r"architecture|prove|proof|derive|derivation|integral|differential|"
    r"theorem|time complexity|race condition|step[- ]by[- ]step)\b",
    re.IGNORECASE,
)


def _pick_gemini4_thinking_level(messages) -> str:
    cfg = GEMINI_HYDROGEN_THINKING_LEVEL
    if cfg in _G4_LEVELS:  # explicit env override always wins
        return cfg
    last_user = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            last_user = c if isinstance(c, str) else ""
            break
    has_file = "=== ATTACHED FILE" in last_user
    typed = last_user.split("=== ATTACHED FILE", 1)[0].strip()
    n = len(typed)
    if has_file or n > 800 or _G4_STRONG_RE.search(typed):
        return "high"
    if n <= 25:  # "hi", "thanks", "who are you", "what's 2+2" ...
        return "low"
    return "medium"


# ============================================================
# ✅ HELPER: Call Google Gemini / Gemma via Google AI Studio (same key)
# ============================================================
def call_gemma_google_stream(messages, system_prompt, model_id, thinking_level=None):
    """
    Opens a streaming generateContent call. Returns (resp, err).
    Used for Gemma 4, Gemini 3.5 Flash Lite and Gemini 4 Hydrogen.
    """
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY not set in environment variables"
    try:
        contents = _build_gemini_contents(messages)
        if not contents:
            return None, "Empty conversation"

        # NOTE: thinkingConfig is Gemini-only. Gemma 4 gets constant 500s if it
        # is sent, so it is omitted for Gemma.
        is_gemma_model = "gemma" in model_id.lower()
        is_gemini4_model = model_id.lower().startswith("gemini-4")

        generation_config = {"temperature": 1.0, "maxOutputTokens": 16000}
        level = None
        if is_gemini4_model:
            # temperature/top_p/top_k are ignored by Gemini 4 — omit them.
            generation_config.pop("temperature", None)
            # Thinking + answer share this cap. 65536 let a runaway reasoning
            # pass run for many minutes; 32768 is plenty for real answers.
            generation_config["maxOutputTokens"] = GEMINI_HYDROGEN_MAX_OUTPUT_TOKENS
            level = thinking_level or _pick_gemini4_thinking_level(messages)
            if level not in _G4_LEVELS:
                level = "medium"
            generation_config["thinkingConfig"] = {
                "includeThoughts": True,
                "thinkingLevel": level,
            }
            logger.info(f"🧠 [Gemini4] thinkingLevel={level} for {model_id}")
        elif not is_gemma_model:
            if thinking_level in _G35_LEVELS:
                # Gemini 3.5 uses thinkingLevel (thinkingBudget is deprecated)
                generation_config["thinkingConfig"] = {
                    "includeThoughts": True,
                    "thinkingLevel": thinking_level,
                }
            else:
                generation_config["thinkingConfig"] = {
                    "includeThoughts": True,
                    "thinkingBudget": -1,
                }

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": generation_config,
        }
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_id}:streamGenerateContent?alt=sse&key={GEMINI_API_KEY}"
        )

        # Read timeout is per socket read (time-to-first-byte / gap between
        # chunks), not total. 90s for Gemini 4 (was 300s x 5 retries = up to
        # 25 minutes of silent waiting before a failure was reported).
        timeout = (10, 90 if is_gemini4_model else 120)
        last_err = "Internal error encountered."
        attempt = 0
        max_attempts = 4
        while attempt < max_attempts:
            attempt += 1
            try:
                resp = _http.post(
                    url,
                    headers={"Content-Type": "application/json"},
                    json=payload,
                    stream=True,
                    timeout=timeout,
                )
            except requests.exceptions.Timeout:
                last_err = "The model took too long to start responding."
                time.sleep(min(1.5 * attempt, 4))
                continue
            except requests.exceptions.RequestException as e:
                logger.warning(
                    f"⚠️ [call_gemma_google_stream] network error (attempt {attempt}): {e}"
                )
                last_err = _client_safe_error(e, "call_gemma_google_stream")
                time.sleep(min(1.5 * attempt, 4))
                continue

            if resp.status_code == 200:
                return resp, None

            try:
                last_err = (
                    resp.json()
                    .get("error", {})
                    .get("message", f"HTTP {resp.status_code}")
                )
            except (ValueError, KeyError, AttributeError):
                last_err = f"HTTP {resp.status_code}"
            try:
                resp.close()
            except Exception as e:
                logger.debug(f"resp.close() failed (non-fatal): {e}")

            # Level rejected -> step down one level and retry immediately.
            if (
                resp.status_code == 400
                and is_gemini4_model
                and "think" in last_err.lower()
            ):
                tc = generation_config["thinkingConfig"]
                nxt = _G4_STEP_DOWN.get(tc.get("thinkingLevel"))
                logger.warning(
                    f"⚠️ [call_gemma_google_stream] thinkingLevel={tc.get('thinkingLevel')} "
                    f"rejected ({last_err}) — retrying with {nxt or 'default'}"
                )
                if nxt:
                    tc["thinkingLevel"] = nxt
                else:
                    tc.pop("thinkingLevel", None)
                continue

            # 429 / 500 / 503 are transient (503 = "model overloaded" is common
            # right after a model launch). Everything else won't fix itself.
            if resp.status_code not in (429, 500, 503):
                return None, last_err
            if resp.status_code == 429 and attempt >= 2:
                return None, last_err  # real quota limit — don't hammer it
            time.sleep(min(1.5 * attempt, 5))

        return None, last_err
    except requests.exceptions.RequestException as e:
        logger.warning(f"⚠️ [call_gemma_google_stream] network error: {e}")
        return None, _client_safe_error(e, "call_gemma_google_stream")
    except Exception as e:
        _log_unexpected("call_gemma_google_stream", e)
        return None, _client_safe_error(e, "call_gemma_google_stream")


def _parse_google_sse_chunk(chunk: dict) -> list:
    """One decoded SSE JSON chunk -> list of (kind, value) events."""
    events = []
    err = chunk.get("error")
    if isinstance(err, dict):  # error object delivered mid-stream
        events.append(("stream_error", err.get("message") or "Model error"))
        return events
    cands = chunk.get("candidates") or []
    if not cands:
        block = (chunk.get("promptFeedback") or {}).get("blockReason")
        if block:
            events.append(("stream_error", f"Request was blocked ({block})."))
        return events
    cand = cands[0]
    for part in (cand.get("content") or {}).get("parts") or []:
        token = part.get("text") or ""
        if token:
            events.append(("thought" if part.get("thought") else "text", token))
    fr = cand.get("finishReason")
    if fr:
        events.append(("finish", fr))
    return events


def _google_stream_once(messages, system_prompt, model_id, thinking_level=None):
    """
    Runs the whole Google call (connect + retries + SSE read) in a worker
    thread and yields events from a queue, emitting ("hb", None) every few
    seconds while the model is silent (long thinking pass, retries, ...).

    Why: reverse proxies (Render / Cloudflare / duckdns) drop a connection
    that carries no bytes for ~60-100s. A thinking model can easily be silent
    that long, and the old code only yielded AFTER the first token, so the
    browser saw a dead connection -> "sometimes fails to reply".
    """
    q = _g_queue.Queue()
    cancel = _g_threading.Event()
    holder = {"resp": None}

    def worker():
        try:
            resp, err = call_gemma_google_stream(
                messages, system_prompt, model_id, thinking_level
            )
            if resp is None:
                q.put(("error", err or "unknown error"))
                return
            holder["resp"] = resp
            for line in resp.iter_lines():
                if cancel.is_set():
                    return
                if not line:
                    continue
                decoded = line.decode("utf-8", errors="replace")
                if not decoded.startswith("data:"):
                    continue
                payload = decoded[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                for ev in _parse_google_sse_chunk(chunk):
                    q.put(ev)
                    if ev[0] == "stream_error":
                        return
        except (requests.exceptions.RequestException, ConnectionError, OSError) as e:
            if not cancel.is_set():
                logger.warning(f"⚠️ [Google stream] network error: {e}")
                q.put(("stream_error", "Connection to the model was interrupted."))
        except Exception as e:
            _log_unexpected("Google stream worker", e)
            q.put(("stream_error", "Unexpected error while streaming."))
        finally:
            q.put(("done", None))

    _g_threading.Thread(target=worker, daemon=True).start()
    try:
        while True:
            try:
                kind, val = q.get(timeout=8.0)
            except _g_queue.Empty:
                yield ("hb", None)
                continue
            if kind == "done":
                return
            yield (kind, val)
    finally:
        cancel.set()  # client disconnected / stopped -> stop paying for tokens
        r = holder["resp"]
        if r is not None:
            try:
                r.close()
            except Exception as e:
                logger.debug(f"upstream close() failed (non-fatal): {e}")


def _google_stream_events(messages, system_prompt, model_id, thinking_level=None):
    """
    Public event stream used by both /chat handlers. Yields:
      ("hb", None) | ("thought", str) | ("text", str) | ("error", str)

    Guarantees the user never gets a silent empty reply: if a Gemini 4 run
    ends with thoughts but no answer (token budget burned on thinking, or
    stream cut), it is retried ONCE at thinkingLevel="low"; if that also
    fails a clear error is emitted.
    """
    is_g4 = model_id.lower().startswith("gemini-4")
    max_runs = 2 if is_g4 else 1
    err = None
    finish = None
    for run in range(max_runs):
        got_text = False
        connect_failed = False
        err = None
        finish = None
        for kind, val in _google_stream_once(
            messages, system_prompt, model_id, "low" if run else thinking_level
        ):
            if kind == "hb":
                yield (kind, val)
            elif kind == "error":
                err, connect_failed = val, True
            elif kind == "stream_error":
                err = val
            elif kind == "finish":
                finish = val
            else:
                if kind == "text":
                    got_text = True
                yield (kind, val)
        if got_text:
            return
        if connect_failed or (err and "blocked" in err.lower()):
            break
        if run + 1 < max_runs:
            logger.warning(
                f"⚠️ [{model_id}] no answer produced (finish={finish}, err={err}) "
                f"— retrying once with thinkingLevel=low"
            )
            yield ("hb", None)

    if finish == "MAX_TOKENS":
        msg = "The model used up its token budget while thinking. Please try again."
    elif err:
        msg = err
    elif finish and finish != "STOP":
        msg = f"The model stopped without answering ({finish}). Please rephrase."
    else:
        msg = "The model returned an empty response. Please try again."
    yield ("error", msg)
