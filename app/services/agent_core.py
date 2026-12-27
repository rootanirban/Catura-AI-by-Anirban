"""Shared agent behaviour for every model: working rules and provider retries.

Ideas adapted from Hermes Agent (MIT, (c) 2025 Nous Research): prompt_builder,
coding_context and retry_utils. Rewritten for a chat app without file tools.
"""

import re
import secrets
import time

import requests

WORK_RULES = """

## HOW TO WORK
- Solve the real request completely. Do not stop at a plan or stub unless asked for one.
- Think through hard problems first, then check the result against every requirement the user stated.
- Never invent facts, APIs, file contents or test results. You cannot run code here unless a tool result shows it, so never claim you did.
- If something is unclear but you can proceed, state the assumption in one line and proceed.
- If the user says it is still broken, find the root cause before changing code. Do not repeat the same fix."""

CODE_RULES = """

## CODING RULES
- Act like a careful senior engineer. Use only code you were shown; ask for a file you need instead of guessing it.
- Name the file path above each code block.
- For a new or small file give the whole file. For a small change to a big file give exact find-and-replace blocks. Never use "rest unchanged" inside a block meant to be copied whole.
- Match the existing style. Change only what the task needs and add every required import or dependency.
- Fix the root cause and check other places with the same flaw.
- Finish with how to run or verify it."""

_CODE = re.compile(
    r"```|Traceback \(most recent|\.(py|js|ts|tsx|html|css|java|cpp|sql)\b|"
    r"\b(code|coding|bug|debug|error|exception|function|script|api|refactor|compile|"
    r"python|javascript|html|css|sql|react|fastapi)\b",
    re.I,
)
_THINK = re.compile(r"<think>.*?(</think>|$)", re.S)


def agent_rules(prompt: str, history: list) -> str:
    recent = [prompt] + [
        m["content"][:4000] for m in history[-4:] if isinstance(m.get("content"), str)
    ]
    return WORK_RULES + (CODE_RULES if any(_CODE.search(t) for t in recent) else "")


def clean_history(history: list) -> list:
    """Drop bad or non-chat roles and remove old thinking text from past replies."""
    out = []
    for m in history:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        c = m.get("content")
        if m["role"] == "assistant" and isinstance(c, str):
            c = _THINK.sub("", c).strip()
            if not c:
                continue
        out.append({**m, "content": c})
    return out


_LLM_URL = re.compile(
    r"/(chat/completions|messages|responses|v2/chat)$|:(stream)?[gG]enerateContent"
)
_RETRY_STATUS = {408, 429, 500, 502, 503, 529}
_MAX_WAIT = 8.0


class RetrySession(requests.Session):
    """Retries brief model-provider failures. All other requests are untouched.
    A read timeout is not retried: the provider may already be generating."""

    retries = 2
    sleep = staticmethod(time.sleep)

    def request(self, method, url, *args, **kwargs):
        if method.upper() != "POST" or not _LLM_URL.search(str(url).split("?")[0]):
            return super().request(method, url, *args, **kwargs)
        for attempt in range(self.retries + 1):
            delay = 2**attempt + secrets.SystemRandom().random()
            try:
                resp = super().request(method, url, *args, **kwargs)
            except requests.exceptions.ConnectionError:  # includes ConnectTimeout
                if attempt == self.retries:
                    raise
            else:
                if resp.status_code not in _RETRY_STATUS or attempt == self.retries:
                    return resp
                try:
                    delay = max(float(resp.headers.get("Retry-After", delay)), 0)
                except ValueError:
                    pass
                if delay > _MAX_WAIT:  # long quota wait: let the caller fall back now
                    return resp
                resp.close()
            self.sleep(delay)
