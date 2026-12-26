import os, sys, json
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "aaa.bbb.ccc")
import requests
from app.services import agent_core as ac


def resp(code, headers=None):
    r = requests.Response()
    r.status_code = code
    r.headers.update(headers or {})
    r._content = b""
    r.raw = MagicMock()
    return r


s = ac.RetrySession()
s.sleep = lambda _: None
URL = "https://x.test/v1/chat/completions"
for seq, url, calls, final in [
    ([resp(503), resp(200)], URL, 2, 200),
    ([resp(503)] * 3, URL, 3, 503),
    ([resp(429, {"Retry-After": "60"})], URL, 1, 429),
    ([resp(400)], URL, 1, 400),
    ([requests.exceptions.ConnectionError(), resp(200)], URL, 2, 200),
    ([resp(503)], "https://x.test/rest/v1/skills", 1, 503),
]:
    with patch.object(requests.Session, "request", side_effect=seq) as m:
        assert s.post(url).status_code == final and m.call_count == calls, (seq, url)

assert "CODING" in ac.agent_rules("fix this python bug", [])
assert "CODING" not in ac.agent_rules("hello there", [])
h = ac.clean_history(
    [
        {"role": "system", "content": "x"},
        "junk",
        {"role": "assistant", "content": "<think>a</think>ok"},
    ]
)
assert h == [{"role": "assistant", "content": "ok"}]

# end to end: /chat with a provider that always answers empty
from main import app
from app.api import chat
from app.core.security import require_auth
from fastapi.testclient import TestClient

app.dependency_overrides[require_auth] = lambda: {"user_id": "t"}
seen = []


class Empty:
    def iter_lines(self):
        return [b"data: [DONE]"]


def fake(model, messages, *a, **k):
    seen.append(messages)
    return Empty(), None


async def no_memory(_):
    return []


with patch.object(chat, "call_openrouter_stream", fake), patch.object(
    chat, "get_matching_skills", lambda *a: []
), patch.object(chat.si, "lessons_block", lambda *a: ""), patch.object(
    chat, "mcp_stream_wrapper", lambda inner, *a: inner
):
    out = (
        TestClient(app)
        .post("/chat", json={"prompt": "fix my python code", "model": "dagr"})
        .text
    )
assert (
    len(seen) == 3 and "CODING RULES" in seen[0][0]["content"] and '"error"' in out
), (len(seen), out)
print("ALL AGENT CORE TESTS PASSED")
