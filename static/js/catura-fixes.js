/* ============================================================
   CATURA HOTFIX LAYER  v1.0
   Drop-in, additive, non-destructive.
   Load AFTER every other script:
     <script src="static/js/catura-fixes.js?v=0.0.524"></script>
   Fixes: BUG-002, 003, 004(partial), 007, 009, 013, 014,
          017, 020, 033, 036
   ============================================================ */
(function () {
  "use strict";

  var TAG = "[catura-fix]";
  function log(){ try{ console.info.apply(console,[TAG].concat([].slice.call(arguments))); }catch(e){} }
  function warn(){ try{ console.warn.apply(console,[TAG].concat([].slice.call(arguments))); }catch(e){} }

  /* ----------------------------------------------------------
     BUG-002 — XSS: escape user data before it reaches innerHTML
     ---------------------------------------------------------- */
  function escHtml(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
  window.__caturaEscHtml = escHtml;

  function patchShowModal() {
    if (typeof window.showModal !== "function" || window.showModal.__caturaPatched) return false;
    var orig = window.showModal;
    var wrapped = function (opts) {
      if (opts && typeof opts === "object" && opts.allowHtml !== true) {
        var o = {};
        for (var k in opts) o[k] = opts[k];
        // title / subtitle are the real user-data paths (chat titles, emails).
        // Always escaped.
        if (typeof o.title === "string") o.title = escHtml(o.title);
        if (typeof o.subtitle === "string") o.subtitle = escHtml(o.subtitle);
        if (typeof o.confirmLabel === "string") o.confirmLabel = escHtml(o.confirmLabel);
        if (typeof o.cancelLabel === "string") o.cancelLabel = escHtml(o.cancelLabel);
        if (typeof o.placeholder === "string") o.placeholder = escHtml(o.placeholder);
        if (typeof o.defaultValue === "string") o.defaultValue = escHtml(o.defaultValue);
        // message: only escaped when it is plain text. Developer-authored
        // templates that legitimately contain markup (MFA QR, delete-account,
        // share) are left alone. Pass allowHtml:true to be explicit.
        if (typeof o.message === "string" && o.message.indexOf("<") === -1) {
          o.message = escHtml(o.message);
        }
        opts = o;
      }
      return orig.apply(this, [opts].concat([].slice.call(arguments, 1)));
    };
    wrapped.__caturaPatched = true;
    window.showModal = wrapped;
    log("showModal hardened");
    return true;
  }
  if (!patchShowModal()) {
    // showModal may be defined later / as a non-global const.
    var tries = 0;
    var t = setInterval(function () {
      if (patchShowModal() || ++tries > 50) clearInterval(t);
      if (tries > 50) warn("showModal not patchable — it is not on window. Apply escHtml() inside its own definition in logic.js.");
    }, 200);
  }

  /* ----------------------------------------------------------
     BUG-007 — repairTruncated corrupted blocks containing
     literal ``` examples. Replace the naive count with a
     stateful line parser.
     ---------------------------------------------------------- */
  function repairTruncatedFixed(text) {
    if (typeof text !== "string" || !text) return text;
    var open = false;
    var lines = text.split("\n");
    for (var i = 0; i < lines.length; i++) {
      // Only a fence at the START of a line toggles state.
      if (/^\s{0,3}```/.test(lines[i])) open = !open;
    }
    return open ? text.replace(/\s+$/, "") + "\n```" : text;
  }
  try {
    if (typeof window.repairTruncated === "function") {
      window.repairTruncated = repairTruncatedFixed;
      log("repairTruncated replaced");
    } else {
      warn("repairTruncated is not global — paste repairTruncatedFixed over it in logic.js");
    }
  } catch (e) { warn("repairTruncated patch failed:", e); }
  window.repairTruncatedFixed = repairTruncatedFixed;

  /* ----------------------------------------------------------
     BUG-004 — userKey() race: data written under "__anon__"
     before auth resolves, then never read back.
     Partial fix: warn on early use, and migrate orphaned
     __anon__ keys onto the real uid the moment it appears.
     ---------------------------------------------------------- */
  (function userKeyRepair() {
    var ANON = "___anon__";
    var migrated = false;

    if (typeof window.userKey === "function" && !window.userKey.__caturaPatched) {
      var origUserKey = window.userKey;
      var patched = function (key) {
        var uid = (window.currentUser && window.currentUser.id) || null;
        if (!uid) warn("userKey('" + key + "') called before currentUser was set");
        return origUserKey.apply(this, arguments);
      };
      patched.__caturaPatched = true;
      window.userKey = patched;
    }

    function migrate() {
      if (migrated) return;
      var uid = window.currentUser && window.currentUser.id;
      if (!uid) return;
      migrated = true;
      var moved = 0;
      try {
        for (var i = localStorage.length - 1; i >= 0; i--) {
          var k = localStorage.key(i);
          if (!k || k.slice(-ANON.length) !== ANON) continue;
          var base = k.slice(0, -ANON.length);
          var target = base + "_" + uid;
          if (localStorage.getItem(target) === null) {
            localStorage.setItem(target, localStorage.getItem(k));
            moved++;
          }
          localStorage.removeItem(k);
        }
      } catch (e) { warn("anon-key migration failed:", e); }
      if (moved) {
        log("migrated " + moved + " orphaned __anon__ key(s) to " + uid.slice(0, 8));
        try {
          if (typeof window.loadSettingsFromCloud === "function") window.loadSettingsFromCloud();
          if (typeof window.applySavedTheme === "function") window.applySavedTheme();
        } catch (e) {}
      }
    }

    var waited = 0;
    var iv = setInterval(function () {
      if (window.currentUser && window.currentUser.id) { migrate(); clearInterval(iv); }
      else if ((waited += 250) > 20000) clearInterval(iv);
    }, 250);
  })();

  /* ----------------------------------------------------------
     BUG-013 — zip / download path traversal in filenames
     ---------------------------------------------------------- */
  function sanitizeFilename(name) {
    var s = String(name || "file.txt");
    s = s.replace(/[\u0000-\u001f\u007f]/g, "");
    s = s.replace(/[\/\\]/g, "_");
    s = s.replace(/\.\.+/g, ".");
    s = s.replace(/[:*?"<>|]/g, "_");
    s = s.replace(/^[.\s]+/, "");
    if (!s) s = "file.txt";
    return s.slice(0, 120);
  }
  window.__caturaSanitizeFilename = sanitizeFilename;

  if (typeof window.pickArtifactFilename === "function" && !window.pickArtifactFilename.__caturaPatched) {
    var origPick = window.pickArtifactFilename;
    var pickPatched = function () {
      return sanitizeFilename(origPick.apply(this, arguments));
    };
    pickPatched.__caturaPatched = true;
    window.pickArtifactFilename = pickPatched;
    log("pickArtifactFilename sanitised");
  }

  // Belt-and-braces: sanitise again at download time.
  if (typeof window.downloadCodeArtifactFile === "function" && !window.downloadCodeArtifactFile.__caturaPatched) {
    var origDl = window.downloadCodeArtifactFile;
    var dlPatched = function (id) {
      var e = window.__codeArtifacts && window.__codeArtifacts[id];
      if (e && e.filename) e.filename = sanitizeFilename(e.filename);
      return origDl.apply(this, arguments);
    };
    dlPatched.__caturaPatched = true;
    window.downloadCodeArtifactFile = dlPatched;
  }

  /* ----------------------------------------------------------
     BUG-009 / BUG-036 — unbounded artifact maps + blob churn.
     Keep only artifacts whose DOM node still exists.
     ---------------------------------------------------------- */
  function pruneCodeArtifacts() {
    try {
      var store = window.__codeArtifacts;
      if (!store) return;
      var ids = Object.keys(store);
      if (ids.length < 60) return; // cheap: only run when it actually grows
      var removed = 0;
      for (var i = 0; i < ids.length; i++) {
        var id = ids[i];
        if (store[id] && store[id].streaming) continue;
        if (!document.getElementById(id)) { delete store[id]; removed++; }
      }
      if (window.__codeGroups) {
        for (var g in window.__codeGroups) {
          if (!document.getElementById(g)) delete window.__codeGroups[g];
        }
      }
      if (removed) log("pruned " + removed + " stale code artifact(s)");
    } catch (e) { warn("prune failed:", e); }
  }
  window.pruneCodeArtifacts = pruneCodeArtifacts;
  setInterval(pruneCodeArtifacts, 30000);

  /* ----------------------------------------------------------
     BUG-003 — Ctrl+A hijacked native Select All.
     Capture-phase guard: stop the old handler, keep the native
     behaviour, and move Settings onto Ctrl+,  (and Ctrl+Shift+S)
     ---------------------------------------------------------- */
  function isEditable(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable === true;
  }
  window.addEventListener("keydown", function (e) {
    var mod = e.ctrlKey || e.metaKey;
    if (!mod) return;
    var key = (e.key || "").toLowerCase();

    if (key === "a") {
      // Let the browser select text. Block Catura's old settings binding.
      e.stopImmediatePropagation();
      return;
    }
    if (key === "," || (e.shiftKey && key === "s")) {
      if (isEditable(e.target) && key === ",") return;
      e.preventDefault();
      e.stopImmediatePropagation();
      try {
        if (typeof window.openSettings === "function") window.openSettings();
        else if (typeof window.toggleSettings === "function") window.toggleSettings();
        else { var b = document.getElementById("settingsBtn"); if (b) b.click(); }
      } catch (err) { warn("settings shortcut failed:", err); }
    }
  }, true);

  /* ----------------------------------------------------------
     BUG-017 — sidebar search button was a dead element
     ---------------------------------------------------------- */
  function wireSidebarSearch() {
    var btn = document.getElementById("sidebarSearchBtn");
    if (!btn || btn.__caturaWired) return;
    btn.__caturaWired = true;
    btn.addEventListener("click", function (e) {
      e.preventDefault();
      e.stopPropagation();
      var wrap = document.getElementById("historySearchWrap");
      var input = document.getElementById("historySearchInput");
      if (wrap) wrap.classList.toggle("visible");
      if (wrap) wrap.classList.toggle("open");
      if (input) { input.style.display = ""; setTimeout(function(){ input.focus(); }, 30); }
    });
    log("sidebarSearchBtn wired");
  }

  /* ----------------------------------------------------------
     BUG-020 — web search chip: empty body + wrong static label
     ---------------------------------------------------------- */
  var SEARCH_ICON =
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<circle cx="11" cy="11" r="7"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>';

  function syncWebSearchChip() {
    var chip = document.getElementById("webSearchChip");
    if (!chip) return;
    if (!chip.querySelector("svg")) {
      chip.innerHTML = SEARCH_ICON + '<span class="web-search-chip-label">Web search</span>';
    }
    var on = chip.style.display !== "none";
    chip.setAttribute("aria-label", on ? "Web search enabled — click to disable" : "Web search disabled — click to enable");
    chip.setAttribute("aria-pressed", on ? "true" : "false");
  }

  /* ----------------------------------------------------------
     BUG-033 — theme-color now follows the active theme
     ---------------------------------------------------------- */
  function syncThemeColor() {
    var theme = document.documentElement.getAttribute("data-theme") || "dark";
    var color = theme === "light" ? "#f7f8fa" : "#000000";
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    if (!metas.length) {
      var m = document.createElement("meta");
      m.setAttribute("name", "theme-color");
      document.head.appendChild(m);
      metas = [m];
    }
    for (var i = 0; i < metas.length; i++) {
      if (metas[i].getAttribute("media")) continue;
      metas[i].setAttribute("content", color);
    }
  }
  new MutationObserver(syncThemeColor).observe(document.documentElement, {
    attributes: true, attributeFilter: ["data-theme"]
  });

  /* ----------------------------------------------------------
     BUG-014 — client-side PII masker was shredding normal text.
     Exposes a context-anchored replacement; wire it in logic.js
     where _PII_PATTERNS is used if that const is not global.
     ---------------------------------------------------------- */
  var SAFE_PII_PATTERNS = [
    { re: /[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}/g, mask: "[email]" },
    { re: /\+?\d[\d\s\-().]{8,}\d/g, mask: "[phone]" },
    { re: /\b(?:\d[ -]*?){13,16}\b/g, mask: "[card]" },
    { re: /(?:api[_-]?key|apikey|token|secret|bearer|access[_-]?key|password|passwd|pwd)\s*[:=]\s*["']?([A-Za-z0-9_\-\.]{12,})["']?/gi, mask: "[redacted]" },
    { re: /\b(?:sk|pk|rk|ghp|gho|github_pat|xox[baprs]|AIza|sb_publishable|sb_secret)[-_][A-Za-z0-9_\-]{10,}\b/g, mask: "[token]" },
    { re: /\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b/g, mask: "[jwt]" }
  ];
  window.sanitizePIISafe = function (text) {
    var out = String(text || "");
    for (var i = 0; i < SAFE_PII_PATTERNS.length; i++) {
      out = out.replace(SAFE_PII_PATTERNS[i].re, SAFE_PII_PATTERNS[i].mask);
    }
    return out;
  };
  if (Array.isArray(window._PII_PATTERNS)) {
    window._PII_PATTERNS.length = 0;
    Array.prototype.push.apply(window._PII_PATTERNS, SAFE_PII_PATTERNS);
    log("_PII_PATTERNS replaced with context-anchored set");
  }

  /* ----------------------------------------------------------
     Orphaned "Thinking…" blocks left behind by an aborted stream
     (BUG-010, best-effort — confirm the class name in logic.js)
     ---------------------------------------------------------- */
  var THINKING_SELECTORS = [".thinking-block", ".thinking-box", ".thinking-shimmer", "[data-thinking]"];
  window.caturaClearThinking = function () {
    THINKING_SELECTORS.forEach(function (sel) {
      document.querySelectorAll(sel).forEach(function (el) {
        if (!el.dataset || el.dataset.streaming !== "true") el.remove();
      });
    });
  };
  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target.closest("#stopBtn, .stop-btn, [data-action='stop']") : null;
    if (t) setTimeout(window.caturaClearThinking, 400);
  }, true);

  /* ----------------------------------------------------------
     Boot
     ---------------------------------------------------------- */
  function boot() {
    wireSidebarSearch();
    syncWebSearchChip();
    syncThemeColor();
    log("hotfix layer active");
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
  setTimeout(boot, 1500); // late-rendered sidebar/chip
})();