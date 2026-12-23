import ast, json, os, sys, textwrap, time, threading
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app.services.answering import answer_engine as ae, self_improve as si
import requests

import glob

src = "\n\n".join(
    open(p, encoding="utf-8").read().replace("\r\n", "\n")
    for p in sorted(glob.glob(os.path.join(ROOT, "app", "**", "*.py"), recursive=True))
)
tree = ast.parse(src)


def grab(name):
    for n in tree.body:
        if getattr(n, "name", "") == name:
            n.decorator_list = []
            return ast.unparse(n)
    raise SystemExit("missing " + name)


class LRUDict(dict):
    def get_touch(self, k, d=None):
        return self.get(k, d)

    def __init__(self, maxsize=0):
        super().__init__()


log = MagicMock()
ns = dict(
    os=os,
    json=json,
    threading=threading,
    requests=requests,
    ae=ae,
    si=si,
    logger=log,
    LRUDict=LRUDict,
    _rl_threading=threading,
    _rl_time=time,
    _sanitize=lambda s: s.replace("a@b.com", "[email]"),
    _log_unexpected=lambda *a, **k: None,
)
# module-level config block (ENGINE_MODE etc.) is plain statements: exec them by slicing the real source
a = src.index('ENGINE_MODE = os.getenv("ENGINE_MODE"')
b = src.index("def _engine_budget_ok")
cfg = src[a:b]


def load(env):
    for k in ("ENGINE_MODE", "ENGINE_ALLOW_USERS", "ENGINE_DEEP_PER_HOUR"):
        os.environ.pop(k, None)
    os.environ.update(env)
    exec(cfg, ns)
    for f in (
        "_engine_budget_ok",
        "_engine_side_text",
        "_engine_side_json",
        "_engine_correct",
        "_engine_trace_writer",
        "_make_engine",
    ):
        exec(grab(f), ns)


# ── budgets ───────────────────────────────────────────────────────────────────
load({"ENGINE_MODE": "on", "ENGINE_DEEP_PER_HOUR": "3"})
assert all(ns["_engine_budget_ok"]("u1", 2) for _ in range(3)) and not ns[
    "_engine_budget_ok"
]("u1", 2), "4th deep run blocked"
assert ns["_engine_budget_ok"]("u2", 2) and ns["_engine_budget_ok"](
    "u1", 1
), "other users / light depth unaffected"
print("1. per-user hourly budget for Standard/Deep runs: OK")

# ── side-model failover + JSON parsing ───────────────────────────────────────
os.environ.update(GROQ_API_KEY="g", OPENROUTER_API_KEY="o")


class R:
    def __init__(s, code, content=""):
        s.status_code = code
        s._c = content

    def json(s):
        return {"choices": [{"message": {"content": s._c}}]}


seq = [R(429), R(200, '```json\n{"intent": "x"}\n```')]
urls = []
ns["_http"] = MagicMock()
ns["_http"].post.side_effect = lambda url, **k: (
    urls.append(k["json"]["model"]) or seq.pop(0)
)
assert ns["_engine_side_json"]("p") == {"intent": "x"}
assert urls == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"], urls
ns["_http"].post.side_effect = requests.exceptions.ConnectTimeout("t")
assert (
    ns["_engine_side_json"]("p") is None
), "all candidates failing -> None (fail-open)"
ns["_http"].post.side_effect = lambda url, **k: R(200, "not json at all")
assert ns["_engine_side_json"]("p") is None
print(
    "2. side model: 429 -> fallback model, fenced JSON parsed, timeouts/garbage -> None: OK"
)

# ── engine gating ─────────────────────────────────────────────────────────────
for n in (
    "BANSOS_TOOL_SPECS",
    "build_tool_context",
    "_neutralize_untrusted",
    "_mcp_router_call",
    "_bansos_run_tool",
):
    ns[n] = MagicMock()
base = dict(
    user_id="u1",
    prompt="fix this python error in my function please",
    effort="high",
    mode_hint="",
    intent="general",
    ghost_mode=False,
    file_urls=[],
    learning=True,
)
load({"ENGINE_MODE": "off"})
assert ns["_make_engine"](**base) is None
load({"ENGINE_MODE": "on"})
e = ns["_make_engine"](**base)
assert e and e.depth == 2 and not e.shadow and e.on_trace
load({"ENGINE_MODE": "shadow"})
assert ns["_make_engine"](**base).shadow is True
load({"ENGINE_MODE": "on", "ENGINE_ALLOW_USERS": "owner"})
assert ns["_make_engine"](**base) is None and ns["_make_engine"](
    **{**base, "user_id": "owner"}
)
load({"ENGINE_MODE": "on"})
assert (
    ns["_make_engine"](**{**base, "file_urls": ["x"]}) is None
), "attachments keep old path"
assert (
    ns["_make_engine"](**{**base, "prompt": "hi"}) is None
    and ns["_make_engine"](**{**base, "effort": "low"}) is None
)
assert (
    ns["_make_engine"](**{**base, "ghost_mode": True}).on_trace is None
    and ns["_make_engine"](**{**base, "learning": False}).on_trace is None
), "no trace for ghost / not opted-in"
assert ns["_make_engine"](**{**base, "intent": "weather"}).keyword_intent_fired is True
ns["_engine_breaker"].open_until = time.time() + 99
assert ns["_make_engine"](**base) is None, "breaker open -> off"
print(
    "3. gating: off/shadow/on, allow-list, files, trivial, low effort, ghost, not-opted-in, breaker: OK"
)

# ── real mcp_stream_wrapper + real _with_mcp composition, end to end ─────────
ns["_log_unexpected"] = lambda *a, **k: None
ns["mcp_agent_stage"] = lambda *a, **k: iter(())
exec(grab("mcp_stream_wrapper"), ns)
wm = next(n for n in ast.walk(tree) if getattr(n, "name", "") == "_with_mcp")
exec(textwrap.dedent(ast.unparse(wm)), ns)  # the REAL nested function from chat_post

UJ = {
    "intent": "debug_code",
    "language": "en",
    "needs": ["code"],
    "constraints": [],
    "ambiguity": {"blocking": False},
    "complexity": 3,
    "plan": ["fix"],
    "rubric": ["code compiles"],
}
BROKEN = "Try:\n```python\ndef add(a, b)\n    return a+b\n```\n"
seen_ctx = {}


def model_gen():  # stands in for any of the 10 branches: reads ctx lazily, then streams
    seen_ctx["v"] = holder["ctx"]
    for i in range(0, len(BROKEN), 9):
        yield f'data: {json.dumps({"token": BROKEN[i:i+9]})}\n\n'
    yield "data: [DONE]\n\n"


def run(engine):
    global holder
    holder = {"ctx": ""}
    sb = MagicMock()
    mem = [{"role": "assistant", "content": BROKEN}]
    ns.update(
        mcp_holder=holder,
        auth={"user_id": "u1"},
        prompt="write an add function in python",
        _mcp_history=[],
        file_urls=[],
        _engine=engine,
        active_memory=mem,
        body={"learning_opt_in": True},
        ghost_mode=False,
        session_id="s",
        model_key="cohere_plus",
        intent="general",
        matched_skills=[],
        _supabase_admin=sb,
    )
    out = list(ns["_with_mcp"](model_gen()))
    time.sleep(0.2)
    return out, sb, mem


out0, sb0, _ = run(None)
BASE = [c for c in out0 if "interaction_id" not in c]
assert (
    "".join(json.loads(c[6:]).get("token", "") for c in BASE if c.startswith("data: {"))
    == BROKEN
    and BASE[-1] == "data: [DONE]\n\n"
)
assert seen_ctx["v"] == "" and not any(
    "Self-check" in c for c in out0
), "engine None = exactly the old behaviour"
eng = ae.Engine(
    prompt="write an add function in python",
    depth=2,
    side_json=lambda q: UJ,
    judge_json=lambda q: None,
    correct_fn=lambda p: "```python\ndef add(a, b):\n    return a + b\n```",
)
traces = []
eng.on_trace = traces.append
out1, sb1, mem1 = run(eng)
assert (
    "engine_briefing" in seen_ctx["v"] and "code compiles" in seen_ctx["v"]
), "model saw the briefing BEFORE generating"
text = "".join(
    json.loads(c[6:]).get("token", "")
    for c in out1
    if c.startswith("data: {") and "token" in c
)
assert "Self-check" in text and "def add(a, b):" in text
assert (
    out1[-1] == "data: [DONE]\n\n" and "interaction_id" in out1[-2]
), "tee still emits the id, DONE is last"
logged = sb1.table.return_value.insert.call_args[0][0]
assert "Self-check" in logged["response"], "logged answer includes the correction"
assert "Self-check" in mem1[-1]["content"] and traces and traces[0]["corrected"]
print(
    "4. real _with_mcp: model saw briefing first; broken code corrected; correction logged + saved to history; DONE last: OK"
)

sh = ae.Engine(
    prompt="write an add function in python",
    depth=2,
    side_json=lambda q: UJ,
    shadow=True,
    correct_fn=lambda p: "FIX",
)
sh_traces = []
sh.on_trace = sh_traces.append
out2, sb2, _ = run(sh)
SH = [c for c in out2 if "interaction_id" not in c]
assert SH == BASE, "shadow user-visible stream must equal the no-engine stream"
assert (
    "FIX" not in sb2.table.return_value.insert.call_args[0][0]["response"]
), "shadow: nothing changes for the user"
assert seen_ctx["v"] == "", "shadow must not inject a briefing into the model prompt"
assert (
    sh_traces and sh_traces[0]["verdict"]["needs_fix"] and not sh_traces[0]["corrected"]
), "but the verdict is recorded"
print(
    "5. shadow mode: stream byte-identical (incl. thinking panel), prompt untouched, verdict recorded: OK"
)


def boom_pre(h, hist=None):
    raise RuntimeError("pre-stage exploded")
    yield


bad = ae.Engine(prompt="x", depth=2, side_json=lambda q: UJ)
bad.pre_stage = boom_pre
out3, _, _ = run(bad)
assert any('"token"' in c for c in out3), "chat still works if the pre-stage crashes"
print("6. pre-stage crash is non-fatal: OK")
print("ALL ENGINE INTEGRATION TESTS PASSED")
