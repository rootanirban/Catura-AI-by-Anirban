/* Catura — Autonomous Agent Tasks panel (frontend).
 * Self-contained: injects a floating button + slide-over panel.
 * Talks to /api/tasks (REST + SSE). Auth via the existing Supabase session
 * (reuses window._authHeaders from logic.js when present). */
(function () {
  "use strict";
  if (window.__caturaAgentTasksLoaded) return;
  window.__caturaAgentTasksLoaded = true;

  var LS_KEY = "catura_agent_tasks_v1";

  // ── auth ──────────────────────────────────────────────────────────────
  async function authHeaders() {
    try {
      if (typeof window._authHeaders === "function") {
        var h = await window._authHeaders();
        if (h) return h;
      }
      if (window.supabaseClient) {
        var s = (await window.supabaseClient.auth.getSession()).data?.session;
        if (s?.access_token) return { Authorization: "Bearer " + s.access_token };
      }
    } catch (e) { /* logged out */ }
    return null;
  }

  // ── API client ────────────────────────────────────────────────────────
  async function api(path, opts) {
    var h = await authHeaders();
    if (!h) throw new Error("not_authenticated");
    var resp = await fetch("/api/tasks" + path, Object.assign({ method: "POST" }, opts || {}));
    if (!resp.ok && resp.status !== 202) {
      var body = await resp.json().catch(function () { return {}; });
      var e = new Error(body.detail || ("HTTP " + resp.status));
      e.status = resp.status;
      throw e;
    }
    return resp;
  }
  function apiGet(path) {
    return (async function () {
      var h = await authHeaders();
      if (!h) throw new Error("not_authenticated");
      var resp = await fetch("/api/tasks" + path, { headers: h });
      if (resp.status === 404) return null;
      if (!resp.ok) {
        var e = new Error((await resp.json().catch(function () { return {}; })).detail || "HTTP " + resp.status);
        e.status = resp.status;
        throw e;
      }
      return resp.json();
    })();
  }

  // ── SSE reader (fetch-stream; EventSource can't send auth headers) ──
  async function streamTask(id, onEvent) {
    var h = await authHeaders();
    if (!h) return;
    try {
      var resp = await fetch("/api/tasks/" + id + "/stream", { headers: h });
      if (!resp.ok || !resp.body) return;
      var reader = resp.body.getReader();
      var dec = new TextDecoder();
      var buf = "";
      while (true) {
        var chunk = await reader.read();
        if (chunk.done) break;
        buf += dec.decode(chunk.value, { stream: true });
        var idx;
        while ((idx = buf.indexOf("\n\n")) !== -1) {
          var raw = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          var line = raw.split("\n").find(function (l) { return l.indexOf("data: ") === 0; });
          if (!line) continue; // heartbeat comment
          try { onEvent(JSON.parse(line.slice(6))); } catch (e) { /* skip */ }
        }
      }
    } catch (e) { /* stream dropped; panel survives */ }
  }

  // ── persisted task ids (survive reload -> re-attach to streams) ──────
  function remember(id) {
    try {
      var ids = JSON.parse(localStorage.getItem(LS_KEY) || "[]");
      if (ids.indexOf(id) === -1) ids.unshift(id);
      localStorage.setItem(LS_KEY, JSON.stringify(ids.slice(0, 30)));
    } catch (e) { /* private mode */ }
  }
  function savedIds() {
    try { return JSON.parse(localStorage.getItem(LS_KEY) || "[]"); } catch (e) { return []; }
  }
  function forgetIfDone(id, done) {
    if (done) {
      try {
        var ids = savedIds().filter(function (x) { return x !== id; });
        localStorage.setItem(LS_KEY, JSON.stringify(ids));
      } catch (e) { /* noop */ }
    }
  }

  // Re-export for part 2 (UI) — appended below.
  window.__caturaAgentTasksCore = {
    api: api,
    apiGet: apiGet,
    streamTask: streamTask,
    remember: remember,
    savedIds: savedIds,
    forgetIfDone: forgetIfDone,
    authHeaders: authHeaders,
  };
})();
