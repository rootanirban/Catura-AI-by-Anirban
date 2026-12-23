/* ==========================================================================
   home-ui.js — Freebuff-style home UI for Catura AI
   Loaded AFTER logic.js. It only hooks into existing globals, so it can be
   removed without breaking the chat itself.

   Features
   - Code / Chat mode switch (heading, composer layout, Build/Plan/Mission)
   - Top bar with the current chat title + Rename / Share / Archive / Delete
   - "/" command menu with keyboard navigation
   - Mic dictation (Web Speech API, hidden when unsupported)
   - Mascot that follows the cursor
   - Always-visible chat list with search toggle
   - "Messages left" counter from the server's rate-limit headers
   - "Working for Ns" status and a start-of-chat time divider
   ========================================================================== */
/* global currentSessionId, chatTitle, currentUser, ghostChatEnabled, displayGreeting, closeAllModelMenus */
/* global selectedModel:writable */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const reduceMotion = window.matchMedia(
    "(prefers-reduced-motion: reduce)",
  ).matches;

  const store = {
    get(key, fallback) {
      try {
        const v = localStorage.getItem(key);
        return v === null ? fallback : v;
      } catch {
        return fallback;
      }
    },
    set(key, value) {
      try {
        localStorage.setItem(key, value);
      } catch {
        /* storage unavailable (private mode) — preference just won't persist */
      }
    },
  };

  const toast = (msg, ms) => {
    if (typeof window.showToast === "function") window.showToast(msg, ms);
  };
  const call = (name, ...args) => {
    const fn = window[name];
    return typeof fn === "function" ? fn(...args) : undefined;
  };
  const isHome = () =>
    !!$("app") && $("app").classList.contains("greeting-mode");

  const state = {
    mode: store.get("catura_ui_mode", "code") === "chat" ? "chat" : "code",
    pill: "build", // build | plan | mission
  };

  /* ───────────────────────── One model in Chat mode ─────────────────────────
     Code mode: every model is shown and selectable (the normal picker).
     Chat mode: the picker is hidden and the app always talks to ONE model.
     Change CHAT_MODEL to pick a different one (id = the key used in
     selectModel('<id>', '<name>') in index.html). */

  const CHAT_MODEL = { id: "dagr", name: "Dagr" };
  let savedCodeModel = null; // the model the user had in Code mode

  // Same effect as selectModel() in logic.js, minus the toast, the "recent
  // models" entry and the Puter info popup — this is an automatic switch.
  function silentSelectModel(id, name) {
    if (typeof selectedModel === "undefined") return;
    selectedModel = id;
    const nameEl = $("modelName");
    if (nameEl) nameEl.textContent = name;
    document
      .querySelectorAll(".model-option")
      .forEach((o) => o.classList.remove("active"));
    const opt = document.querySelector(`[data-model="${id}"]`);
    if (opt) opt.classList.add("active");
    if (typeof window.renderEffortPanel === "function")
      window.renderEffortPanel();
    if (typeof closeAllModelMenus === "function") closeAllModelMenus();
  }

  function syncModelToMode(mode) {
    if (typeof selectedModel === "undefined") return;
    if (mode === "chat") {
      if (selectedModel !== CHAT_MODEL.id) {
        const nameEl = $("modelName");
        savedCodeModel = {
          id: selectedModel,
          name: nameEl ? nameEl.textContent.trim() : selectedModel,
        };
        silentSelectModel(CHAT_MODEL.id, CHAT_MODEL.name);
      } else if (typeof closeAllModelMenus === "function") {
        closeAllModelMenus();
      }
    } else if (savedCodeModel) {
      silentSelectModel(savedCodeModel.id, savedCodeModel.name);
      savedCodeModel = null;
    }
  }

  /* ───────────────────────── Mode + pills ───────────────────────── */

  function updatePlaceholder() {
    const input = $("input");
    if (!input) return;
    let text;
    if (!isHome()) text = "Follow up";
    else if (state.mode === "chat") text = "Ask Catura anything…";
    else if (state.pill === "plan") text = "Describe what you want to plan…";
    else if (state.pill === "mission") text = "Describe your mission…";
    else text = "Ask Catura… Use / for commands";
    if (input.placeholder !== text) input.placeholder = text;
  }

  function setPill(pill) {
    state.pill = pill;
    document.querySelectorAll("#modePills .mode-pill").forEach((b) => {
      const on = b.dataset.pill === pill;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
    updatePlaceholder();
  }

  function applyMode(mode, opts = {}) {
    const { animate = true, persist = true } = opts;
    const run = () => {
      state.mode = mode;
      document.body.dataset.mode = mode;
      syncModelToMode(mode);
      if (mode === "chat") setPill("build");
      document.querySelectorAll("#modeToggle .mode-toggle-btn").forEach((b) => {
        b.setAttribute("aria-selected", String(b.dataset.mode === mode));
      });
      updatePlaceholder();
      // Re-render the heading ("What can I help build?" / "How can I help?")
      if (isHome() && typeof displayGreeting === "function") displayGreeting();
    };
    if (persist) store.set("catura_ui_mode", mode);
    if (animate && !reduceMotion && document.startViewTransition) {
      document.startViewTransition(run);
    } else {
      run();
    }
  }

  // Heading used by displayGreeting() in logic.js
  window.caturaUI = {
    heading() {
      return state.mode === "chat"
        ? "How can I help?"
        : "What can I help build?";
    },
  };

  function initModeUI() {
    $("modeToggle")?.addEventListener("click", (e) => {
      const b = e.target.closest(".mode-toggle-btn");
      if (b && b.dataset.mode !== state.mode) applyMode(b.dataset.mode);
    });
    $("modePills")?.addEventListener("click", (e) => {
      const b = e.target.closest(".mode-pill");
      if (!b) return;
      if (b.dataset.pill === "skills") call("openSkillsPanel");
      else setPill(b.dataset.pill);
      $("input")?.focus();
    });
    applyMode(state.mode, { animate: false, persist: false });
  }

  /* ───────── Send hook: mode hint + rate-limit counter ─────────
     Wraps fetch for POST /chat only. The hint is whitelisted server-side. */

  const quotas = Object.create(null);
  let lastModel = null;

  function renderQuota() {
    const item = $("quotaItem");
    const badge = $("quotaBadge");
    const q = quotas[lastModel];
    if (!item || !badge) return;
    if (!q) {
      item.hidden = true;
      return;
    }
    item.hidden = false;
    badge.textContent = `${q.rem}/${q.lim}`;
    badge.classList.toggle("low", q.rem > 0 && q.rem <= 3);
    badge.classList.toggle("empty", q.rem === 0);
  }

  function readQuota(res, model) {
    const rem = parseInt(res.headers.get("X-RateLimit-Remaining"), 10);
    if (Number.isNaN(rem)) return;
    const lim = parseInt(res.headers.get("X-RateLimit-Limit"), 10);
    const reset = parseInt(res.headers.get("X-RateLimit-Reset"), 10);
    quotas[model] = {
      rem,
      lim: Number.isNaN(lim) ? Math.max(rem, 15) : lim,
      reset: Number.isNaN(reset) ? 0 : reset,
    };
    lastModel = model;
    renderQuota();
  }

  function initQuotaClick() {
    const item = $("quotaItem");
    if (!item) return;
    const show = () => {
      const q = quotas[lastModel];
      if (!q) return;
      const mins = q.reset
        ? Math.max(1, Math.ceil((q.reset * 1000 - Date.now()) / 60000))
        : 0;
      toast(
        q.rem === 0
          ? `⏳ No messages left for this model. Next one frees up in ~${mins} min.`
          : `${q.rem} of ${q.lim} messages left for this model (rolling 20 min window).`,
        3200,
      );
    };
    item.addEventListener("click", show);
    item.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        show();
      }
    });
  }

  function initFetchHook() {
    const nativeFetch = window.fetch.bind(window);
    window.fetch = function (input, init) {
      try {
        const url = typeof input === "string" ? input : input && input.url;
        if (
          url === "/chat" &&
          init &&
          init.method === "POST" &&
          typeof init.body === "string"
        ) {
          const body = JSON.parse(init.body);
          const model = String(body.model || "default");
          if (
            state.mode === "code" &&
            (state.pill === "plan" || state.pill === "mission")
          ) {
            body.mode_hint = state.pill;
            init = { ...init, body: JSON.stringify(body) };
          }
          const p = nativeFetch(input, init);
          p.then((res) => readQuota(res, model)).catch(() => {});
          return p;
        }
      } catch {
        /* never let the hook break sending — fall through to the real fetch */
      }
      return nativeFetch(input, init);
    };
  }

  /* ───────────────────────── Slash commands ───────────────────────── */

  const ensureCode = () => {
    if (state.mode !== "code") applyMode("code");
  };
  const COMMANDS = [
    {
      name: "build",
      desc: "Answer normally",
      run: () => {
        ensureCode();
        setPill("build");
      },
    },
    {
      name: "plan",
      desc: "Outline the steps before writing code",
      run: () => {
        ensureCode();
        setPill("plan");
      },
    },
    {
      name: "mission",
      desc: "Work through a multi-step task",
      run: () => {
        ensureCode();
        setPill("mission");
      },
    },
    {
      name: "search",
      desc: "Toggle forced web search",
      run: () => call("toggleWebSearch"),
    },
    {
      name: "skills",
      desc: "Manage skills",
      run: () => call("openSkillsPanel"),
    },
    {
      name: "connectors",
      desc: "Connect apps",
      run: () => call("openConnectorsPanel"),
    },
    {
      name: "ghost",
      desc: "Toggle ghost chat (nothing is saved)",
      run: () => call("toggleGhostChat"),
    },
    { name: "new", desc: "Start a new chat", run: () => call("newChat") },
    { name: "share", desc: "Share this chat", run: () => call("shareChat") },
    { name: "code", desc: "Switch to Code mode", run: () => applyMode("code") },
    { name: "chat", desc: "Switch to Chat mode", run: () => applyMode("chat") },
  ];

  function initSlashMenu() {
    const input = $("input");
    const host = $("inputArea");
    if (!input || !host) return;

    const menu = document.createElement("div");
    menu.className = "slash-menu";
    menu.id = "slashMenu";
    menu.setAttribute("role", "listbox");
    menu.hidden = true;
    host.appendChild(menu);

    let items = [];
    let active = 0;

    const close = () => {
      menu.hidden = true;
      items = [];
    };
    const paint = () => {
      menu.querySelectorAll(".slash-item").forEach((el, i) => {
        el.classList.toggle("active", i === active);
        el.setAttribute("aria-selected", String(i === active));
        if (i === active) el.scrollIntoView({ block: "nearest" });
      });
    };
    const choose = (cmd) => {
      input.value = "";
      input.dispatchEvent(new Event("input", { bubbles: true }));
      close();
      cmd.run();
      input.focus();
    };
    const open = (query) => {
      items = COMMANDS.filter((c) => c.name.startsWith(query));
      if (!items.length) return close();
      active = 0;
      menu.innerHTML = "";
      items.forEach((cmd, i) => {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "slash-item";
        row.setAttribute("role", "option");
        const name = document.createElement("span");
        name.className = "slash-name";
        name.textContent = "/" + cmd.name;
        const desc = document.createElement("span");
        desc.className = "slash-desc";
        desc.textContent = cmd.desc;
        row.append(name, desc);
        // mousedown (not click) so the textarea keeps focus
        row.addEventListener("mousedown", (e) => {
          e.preventDefault();
          choose(cmd);
        });
        row.addEventListener("mousemove", () => {
          active = i;
          paint();
        });
        menu.appendChild(row);
      });
      menu.hidden = false;
      paint();
    };

    input.addEventListener("input", () => {
      const m = /^\/([a-z]*)$/i.exec(input.value);
      if (m) open(m[1].toLowerCase());
      else close();
    });
    input.addEventListener("blur", () => setTimeout(close, 120));
    // Capture phase: runs before logic.js's Enter-to-send handler
    input.addEventListener(
      "keydown",
      (e) => {
        if (menu.hidden || !items.length) return;
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          e.preventDefault();
          active =
            (active + (e.key === "ArrowDown" ? 1 : -1) + items.length) %
            items.length;
          paint();
        } else if (e.key === "Enter" || e.key === "Tab") {
          e.preventDefault();
          e.stopImmediatePropagation();
          choose(items[active]);
        } else if (e.key === "Escape") {
          e.preventDefault();
          close();
        }
      },
      true,
    );
  }

  /* ───────────────────────── Mic dictation ───────────────────────── */

  function initMic() {
    const btn = $("micBtn");
    const input = $("input");
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!btn || !input || !SR) return; // button stays hidden when unsupported
    btn.hidden = false;

    let rec = null;
    let listening = false;
    let base = "";

    const stop = () => {
      try {
        if (rec) rec.stop();
      } catch {
        /* already stopped */
      }
    };
    const start = () => {
      rec = new SR();
      rec.lang = navigator.language || "en-US";
      rec.interimResults = true;
      rec.continuous = true;
      base = input.value;
      rec.onstart = () => {
        listening = true;
        btn.classList.add("listening");
        btn.setAttribute("aria-pressed", "true");
      };
      rec.onresult = (e) => {
        let text = "";
        for (let i = 0; i < e.results.length; i++)
          text += e.results[i][0].transcript;
        const sep = base && !/\s$/.test(base) ? " " : "";
        input.value = base + sep + text.trimStart();
        input.dispatchEvent(new Event("input", { bubbles: true }));
      };
      rec.onerror = (e) => {
        if (e.error === "not-allowed" || e.error === "service-not-allowed") {
          toast("🎙️ Microphone access is blocked for this site");
        } else if (e.error !== "no-speech" && e.error !== "aborted") {
          toast("🎙️ Voice input error: " + e.error);
        }
      };
      rec.onend = () => {
        listening = false;
        btn.classList.remove("listening");
        btn.setAttribute("aria-pressed", "false");
        input.focus();
      };
      try {
        rec.start();
      } catch {
        /* start() throws if already running — ignore */
      }
    };

    btn.addEventListener("click", () => (listening ? stop() : start()));
    // Sending the message ends dictation
    document.addEventListener(
      "click",
      (e) => {
        if (listening && e.target.closest("#sendBtn")) stop();
      },
      true,
    );
  }

  /* ───────────────────────── Mascot ───────────────────────── */

  function initMascot() {
    const box = $("mascot");
    const svg = $("mascotSvg");
    const input = $("input");
    if (!box || !svg) return;
    const looks = [...svg.querySelectorAll(".m-look")];
    let raf = 0;
    let lx = 0;
    let ly = 0;
    const paint = () => {
      raf = 0;
      looks.forEach((l) => (l.style.transform = `translate(${lx}px, ${ly}px)`));
    };
    const look = (x, y) => {
      lx = x;
      ly = y;
      if (!raf) raf = requestAnimationFrame(paint);
    };

    if (reduceMotion) return; // static mascot

    window.addEventListener(
      "pointermove",
      (e) => {
        const r = svg.getBoundingClientRect();
        if (!r.width) return; // hidden (not on the home screen)
        const dx = e.clientX - (r.left + r.width / 2);
        const dy = e.clientY - (r.top + r.height * 0.55);
        const d = Math.hypot(dx, dy) || 1;
        const k = Math.min(1, d / 160);
        look((dx / d) * 3.2 * k, (dy / d) * 3.2 * k);
      },
      { passive: true },
    );

    // Typing → look down at what's being written
    input?.addEventListener("input", () => {
      if (input.value) look(0, 3.2);
    });

    // Random blinks
    const blink = () => {
      svg.classList.add("blink");
      setTimeout(() => svg.classList.remove("blink"), 130);
      setTimeout(blink, 2500 + Math.random() * 3500);
    };
    setTimeout(blink, 2000);

    box.addEventListener("pointerenter", () => box.classList.add("wave"));
    box.addEventListener("animationend", () => box.classList.remove("wave"));
  }

  /* ───────────────────────── Top bar (title + menu) ───────────────────────── */

  function activeHistoryTitle() {
    const el = document.querySelector(
      "#historyAccordionList .history-item.active .history-title",
    );
    return el ? el.textContent.trim() : "";
  }

  function currentTitle() {
    if (isHome()) return "New chat";
    const fromList = activeHistoryTitle();
    if (fromList) return fromList;
    if (
      typeof chatTitle === "string" &&
      chatTitle &&
      chatTitle !== "New Chat"
    ) {
      return chatTitle;
    }
    return "New chat";
  }

  function syncTitle() {
    const textEl = $("topbarTitleText");
    const btn = $("topbarTitle");
    if (!textEl || !btn) return;
    const title = currentTitle();
    if (textEl.textContent !== title) {
      textEl.textContent = title;
      textEl.classList.remove("swap");
      void textEl.offsetWidth; // restart the fade animation
      textEl.classList.add("swap");
    }
    const ghost = typeof ghostChatEnabled !== "undefined" && ghostChatEnabled;
    btn.classList.toggle("is-static", isHome() || ghost);
  }

  function initTopbar() {
    const btn = $("topbarTitle");
    const menu = $("topbarMenu");
    if (!btn || !menu) return;

    const close = () => {
      menu.classList.remove("open");
      btn.setAttribute("aria-expanded", "false");
    };
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (btn.classList.contains("is-static")) return;
      const open = !menu.classList.contains("open");
      menu.classList.toggle("open", open);
      btn.setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".topbar-title-wrap")) close();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") close();
    });
    menu.addEventListener("click", (e) => {
      const item = e.target.closest("[data-action]");
      if (!item) return;
      close();
      const id = currentSessionId;
      switch (item.dataset.action) {
        case "rename":
          call("renameChat", id, currentTitle(), null);
          break;
        case "share":
          call("shareChat");
          break;
        case "archive":
          call("archiveSingleChat", id);
          break;
        case "delete":
          call("deleteSingleChat", id);
          break;
      }
    });
    setInterval(syncTitle, 400);
    syncTitle();
  }

  /* ───────────────────────── Sidebar ───────────────────────── */

  let openingHistory = false;
  function ensureHistoryOpen() {
    const trigger = $("historyAccordionTrigger");
    if (!trigger || trigger.classList.contains("open") || openingHistory)
      return;
    if (typeof currentUser === "undefined" || !currentUser) return;
    openingHistory = true;
    Promise.resolve(call("showHistory")).finally(() => {
      openingHistory = false;
    });
  }

  function toggleSearch(force) {
    const wrap = $("historySearchWrap");
    const input = $("historySearchInput");
    if (!wrap) return;
    const show =
      typeof force === "boolean"
        ? force
        : !wrap.classList.contains("show-search");
    wrap.classList.toggle("show-search", show);
    if (show) {
      input?.focus();
    } else if (input && input.value) {
      input.value = "";
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }

  function initSidebar() {
    $("sidebarSearchBtn")?.addEventListener("click", () => toggleSearch());
    setInterval(ensureHistoryOpen, 1500);
    ensureHistoryOpen();

    document.addEventListener("keydown", (e) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        toggleSearch(true);
      } else if (e.key === "/" && !mod) {
        const t = e.target;
        const typing =
          t &&
          (t.tagName === "INPUT" ||
            t.tagName === "TEXTAREA" ||
            t.isContentEditable);
        if (!typing) {
          e.preventDefault();
          const input = $("input");
          if (input) {
            input.focus();
            input.value = "/";
            input.dispatchEvent(new Event("input", { bubbles: true }));
          }
        }
      }
    });
  }

  /* ───────────────────────── Working status + time divider ───────────────────────── */

  let workTimer = 0;
  let workStart = 0;

  function ensureStatusEl() {
    let el = $("workingStatus");
    if (!el) {
      el = document.createElement("div");
      el.id = "workingStatus";
      el.className = "working-status";
      el.setAttribute("role", "status");
      el.setAttribute("aria-live", "polite");
      el.innerHTML =
        '<span class="working-dot"></span><span class="working-text"></span>';
      $("inputArea")?.appendChild(el);
    }
    return el;
  }

  function addTimeDivider() {
    const box = $("chatbox");
    if (!box || box.querySelector(".chat-time-divider")) return;
    if (box.querySelectorAll(".user-msg-wrapper").length !== 1) return; // only at the start of a brand-new chat
    const d = document.createElement("div");
    d.className = "chat-time-divider";
    const time = new Date().toLocaleTimeString([], {
      hour: "numeric",
      minute: "2-digit",
    });
    d.textContent = `Today ${time}`;
    box.insertBefore(d, box.firstChild);
  }

  function setWorking(on) {
    document.body.classList.toggle("is-working", on);
    const el = ensureStatusEl();
    clearInterval(workTimer);
    if (on) {
      addTimeDivider();
      workStart = Date.now();
      const text = el.querySelector(".working-text");
      const tick = () => {
        text.textContent = `Working for ${Math.floor((Date.now() - workStart) / 1000)}s`;
      };
      tick();
      workTimer = setInterval(tick, 1000);
      el.classList.add("show");
    } else {
      el.classList.remove("show");
    }
  }

  function initWorking() {
    const btn = $("sendBtn");
    if (!btn) return;
    let last = btn.classList.contains("is-stopping");
    new MutationObserver(() => {
      const now = btn.classList.contains("is-stopping");
      if (now !== last) {
        last = now;
        setWorking(now);
      }
    }).observe(btn, { attributes: true, attributeFilter: ["class"] });
  }

  /* ───────────────────────── Boot ───────────────────────── */

  function init() {
    initFetchHook();
    initModeUI();
    initSlashMenu();
    initMic();
    initMascot();
    initTopbar();
    initSidebar();
    initQuotaClick();
    initWorking();
    // Keep the placeholder right when logic.js flips between home and chat
    const app = $("app");
    if (app) {
      new MutationObserver(updatePlaceholder).observe(app, {
        attributes: true,
        attributeFilter: ["class"],
      });
    }
    updatePlaceholder();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
