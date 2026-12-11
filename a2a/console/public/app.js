"use strict";

(function () {
  const STORAGE_KEY = "a2a_console_prefs_v1";
  const PAGES = ["mailbox", "sessions", "activity", "search", "requests", "system"];
  const MAX_PAYLOAD_DEPTH = 8;
  const MAX_PAYLOAD_CHARS = 16384;

  // First entry is the default; any other stored value falls back to it.
  const THEMES = ["timerd", "classic"];

  const DEFAULT_PREFS = {
    theme: THEMES[0],
    density: "comfortable",
    poll: 10,
    effects: true,
    music: false,
    autoscroll: true,
    timeMode: "relative",
    idMode: "short",
  };

  const state = {
    authed: false,
    page: "mailbox",
    mailboxId: null,
    mailboxListCursor: null,
    mailboxListPages: 1,
    thread: null,
    activityCursor: null,
    requestsCursor: null,
    pollTimer: null,
    lastMsgCount: null,
    pendingG: false,
    pendingGTimer: null,
    selectedRowIdx: -1,
    dead: { count: 0, ids: [] },
    pruneTarget: null,
    threadBox: null,
    prefs: Object.assign({}, DEFAULT_PREFS),
  };

  const audio = {
    ctx: null,
    timer: null,
    step: 0,
    notes: [261.63, 329.63, 392.0, 523.25, 392.0, 329.63, 293.66, 349.23],
  };

  function $(id) {
    return document.getElementById(id);
  }

  function cloneTemplate(id) {
    const tpl = $(id);
    return tpl.content.cloneNode(true);
  }

  function clearNode(node) {
    if (node) {
      node.replaceChildren();
    }
  }

  function appendKv(dl, key, value) {
    const frag = cloneTemplate("tpl-kv");
    frag.querySelector("dt").textContent = key;
    frag.querySelector("dd").textContent = value;
    dl.appendChild(frag);
  }

  function appendKvNode(dl, key, node) {
    const frag = cloneTemplate("tpl-kv");
    frag.querySelector("dt").textContent = key;
    frag.querySelector("dd").appendChild(node);
    dl.appendChild(frag);
  }

  // ---- ID links: every session or mailbox ID shown is a link ------------------

  function sessionHref(id) {
    return "#/activity?session=" + encodeURIComponent(id);
  }

  function sessionLink(id, text) {
    const a = cloneTemplate("tpl-session-link").querySelector("a");
    a.textContent = text || id;
    a.title = id;
    a.href = sessionHref(id);
    return a;
  }

  function mailboxLink(id, text) {
    const a = cloneTemplate("tpl-mailbox-id-link").querySelector("a");
    a.textContent = text || shortId(id);
    a.title = id;
    a.href = "#/mailbox/" + encodeURIComponent(id);
    return a;
  }

  // Fills node with links for ids, comma separated, or "--" when there are none.
  function fillSessionLinks(node, ids) {
    clearNode(node);
    if (ids.length === 0) {
      node.textContent = "--";
      return;
    }
    ids.forEach(function (id, i) {
      if (i > 0) {
        node.append(", ");
      }
      node.appendChild(sessionLink(id));
    });
  }

  // Audit targets: a session for these actions, a mailbox for the mailbox and channel routes.
  const SESSION_TARGETS = ["invite", "enroll", "register", "prune_session"];
  const MAILBOX_TARGETS = ["open", "read", "send", "ack", "close", "create_channel", "join", "leave"];

  function appendNotice(container, title, text) {
    const frag = cloneTemplate("tpl-notice");
    frag.querySelector(".notice-title").textContent = title;
    frag.querySelector(".notice-text").textContent = text;
    container.appendChild(frag);
  }

  // ---- Hostile text & payload safety ----------------------------------------

  function isHostileCodePoint(cp) {
    if (cp === 0x09 || cp === 0x0a) {
      return false;
    }
    if (cp <= 0x1f || (cp >= 0x7f && cp <= 0x9f)) {
      return "CTRL";
    }
    if (
      (cp >= 0x202a && cp <= 0x202e) ||
      (cp >= 0x2066 && cp <= 0x2069) ||
      cp === 0x200e ||
      cp === 0x200f
    ) {
      return "BIDI";
    }
    if ((cp >= 0x200b && cp <= 0x200d) || cp === 0xfeff) {
      return "ZW";
    }
    return false;
  }

  function sanitizeHostileText(input) {
    const str = input == null ? "" : String(input);
    const out = [];
    const seen = new Map();
    for (const ch of str) {
      const cp = ch.codePointAt(0);
      const kind = isHostileCodePoint(cp);
      if (kind) {
        const hex = cp.toString(16).toUpperCase().padStart(4, "0");
        const token = "\u27E8U+" + hex + "\u27E9";
        out.push(token);
        if (!seen.has(token)) {
          seen.set(token, kind);
        }
      } else {
        out.push(ch);
      }
    }
    const flags = [];
    seen.forEach(function (label, token) {
      flags.push({ token: token, label: label });
    });
    return { text: out.join(""), flags: flags };
  }

  function pruneDepth(val, depth) {
    if (val === null || typeof val !== "object") {
      return val;
    }
    if (depth >= MAX_PAYLOAD_DEPTH) {
      return "[max depth]";
    }
    if (Array.isArray(val)) {
      return val.map(function (item) {
        return pruneDepth(item, depth + 1);
      });
    }
    const copy = {};
    const keys = Object.keys(val);
    for (let i = 0; i < keys.length; i += 1) {
      copy[keys[i]] = pruneDepth(val[keys[i]], depth + 1);
    }
    return copy;
  }

  function formatPayload(data) {
    if (data == null) {
      return "";
    }
    let text;
    try {
      text = JSON.stringify(pruneDepth(data, 0), null, 2);
    } catch {
      text = String(data);
    }
    if (text.length > MAX_PAYLOAD_CHARS) {
      text = text.slice(0, MAX_PAYLOAD_CHARS) + "\n...[truncated]";
    }
    return sanitizeHostileText(text).text;
  }

  function shortId(id) {
    if (!id) {
      return "--";
    }
    const s = String(id);
    if (state.prefs.idMode === "full" || s.length <= 12) {
      return s;
    }
    return s.slice(0, 8) + "\u2026" + s.slice(-4);
  }

  function formatTime(ms) {
    if (ms == null) {
      return "--";
    }
    const d = new Date(Number(ms));
    if (Number.isNaN(d.getTime())) {
      return "--";
    }
    if (state.prefs.timeMode === "utc") {
      return d.toISOString().replace("T", " ").slice(0, 19) + "Z";
    }
    if (state.prefs.timeMode === "local") {
      return d.toLocaleString();
    }
    const diffS = Math.round((Date.now() - d.getTime()) / 1000);
    if (Math.abs(diffS) < 60) {
      return diffS >= 0 ? diffS + "s ago" : "in " + Math.abs(diffS) + "s";
    }
    const diffM = Math.round(diffS / 60);
    if (Math.abs(diffM) < 60) {
      return diffM >= 0 ? diffM + "m ago" : "in " + Math.abs(diffM) + "m";
    }
    const diffH = Math.round(diffM / 60);
    if (Math.abs(diffH) < 48) {
      return diffH >= 0 ? diffH + "h ago" : "in " + Math.abs(diffH) + "h";
    }
    return d.toISOString().slice(0, 16).replace("T", " ");
  }

  function setTimeEl(el, ms) {
    if (!el) {
      return;
    }
    el.textContent = formatTime(ms);
    if (ms != null) {
      const d = new Date(Number(ms));
      if (!Number.isNaN(d.getTime())) {
        el.setAttribute("datetime", d.toISOString());
        el.title = d.toISOString();
      }
    }
  }

  function formatBytes(n) {
    if (n == null) {
      return "--";
    }
    if (n < 1024) {
      return n + " B";
    }
    if (n < 1024 * 1024) {
      return (n / 1024).toFixed(1) + " KiB";
    }
    return (n / (1024 * 1024)).toFixed(2) + " MiB";
  }

  // ---- Preferences (localStorage + ?view=) ----------------------------------

  function decodeViewParam() {
    try {
      const params = new URLSearchParams(window.location.search);
      const raw = params.get("view");
      if (!raw) {
        return null;
      }
      const b64 = raw.replace(/-/g, "+").replace(/_/g, "/");
      const pad = b64.length % 4 === 0 ? "" : "=".repeat(4 - (b64.length % 4));
      return JSON.parse(atob(b64 + pad));
    } catch {
      return null;
    }
  }

  // Only known keys survive, so stale prefs (e.g. marquee) are dropped; an
  // unknown theme value (e.g. the retired crackware) is reset in loadPrefs.
  function knownPrefs(obj) {
    const out = {};
    if (obj && typeof obj === "object") {
      Object.keys(DEFAULT_PREFS).forEach(function (k) {
        if (Object.prototype.hasOwnProperty.call(obj, k)) {
          out[k] = obj[k];
        }
      });
    }
    return out;
  }

  function loadPrefs(serverDefaults) {
    const merged = Object.assign({}, DEFAULT_PREFS);
    if (serverDefaults && typeof serverDefaults === "object") {
      if (serverDefaults.density) {
        merged.density = serverDefaults.density;
      }
      if (typeof serverDefaults.poll_s === "number") {
        merged.poll = serverDefaults.poll_s;
      }
      if (typeof serverDefaults.effects === "boolean") {
        merged.effects = serverDefaults.effects;
      }
      if (typeof serverDefaults.music === "boolean") {
        merged.music = serverDefaults.music;
      }
    }
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved) {
        Object.assign(merged, knownPrefs(JSON.parse(saved)));
      }
    } catch {
      // ignore storage errors
    }
    const overlay = decodeViewParam();
    Object.assign(merged, knownPrefs(overlay));
    if (THEMES.indexOf(merged.theme) === -1) {
      merged.theme = THEMES[0];
    }
    state.prefs = merged;
    applyPrefs();
  }

  function savePrefs() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state.prefs));
    } catch {
      // ignore storage errors
    }
  }

  function applyPrefs() {
    const root = document.documentElement;
    root.setAttribute("data-theme", state.prefs.theme);
    root.setAttribute("data-density", state.prefs.density || "comfortable");
    root.setAttribute("data-effects", state.prefs.effects ? "on" : "off");

    const themeEl = $("set-theme");
    if (themeEl) {
      themeEl.value = state.prefs.theme;
    }
    const densityEl = $("set-density");
    if (densityEl) {
      densityEl.value = state.prefs.density;
    }
    const pollEl = $("set-poll");
    if (pollEl) {
      pollEl.value = String(state.prefs.poll);
    }
    const fxEl = $("set-effects");
    if (fxEl) {
      fxEl.checked = Boolean(state.prefs.effects);
    }
    const musicEl = $("set-music");
    if (musicEl) {
      musicEl.checked = Boolean(state.prefs.music);
    }
    const autoscrollEl = $("set-autoscroll");
    if (autoscrollEl) {
      autoscrollEl.checked = Boolean(state.prefs.autoscroll);
    }
    updateFollowControls();

    if (state.prefs.music && state.authed) {
      startAudio();
    } else {
      stopAudio();
    }
  }

  // ---- WebAudio procedural chiptune -----------------------------------------

  function playTone(freq, durationS, type, gainVal) {
    if (!audio.ctx) {
      return;
    }
    const now = audio.ctx.currentTime;
    const osc = audio.ctx.createOscillator();
    const gain = audio.ctx.createGain();
    osc.type = type || "square";
    osc.frequency.setValueAtTime(freq, now);
    gain.gain.setValueAtTime(gainVal || 0.03, now);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + durationS);
    osc.connect(gain);
    gain.connect(audio.ctx.destination);
    osc.start(now);
    osc.stop(now + durationS);
  }

  function startAudio() {
    if (audio.timer) {
      return;
    }
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) {
      return;
    }
    try {
      if (!audio.ctx) {
        audio.ctx = new Ctx();
      }
      if (audio.ctx.state === "suspended") {
        audio.ctx.resume();
      }
      audio.timer = window.setInterval(function () {
        if (document.hidden || !state.prefs.music) {
          return;
        }
        const freq = audio.notes[audio.step % audio.notes.length];
        audio.step += 1;
        playTone(freq, 0.14, "square", 0.02);
      }, 220);
    } catch {
      // audio blocked until user gesture
    }
  }

  function stopAudio() {
    if (audio.timer) {
      window.clearInterval(audio.timer);
      audio.timer = null;
    }
  }

  function playBlip() {
    if (state.prefs.music && audio.ctx && !document.hidden) {
      playTone(880, 0.09, "triangle", 0.05);
    }
  }

  // ---- API helper -----------------------------------------------------------

  async function apiGet(path) {
    const resp = await fetch(path, {
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (resp.status === 401) {
      showLogin();
      return null;
    }
    if (!resp.ok) {
      throw new Error("HTTP " + resp.status);
    }
    return resp.json();
  }

  function showLogin() {
    state.authed = false;
    stopPolling();
    stopAudio();
    $("app-view").hidden = true;
    $("login-view").hidden = false;
    const tok = $("login-token");
    if (tok) {
      tok.focus();
    }
  }

  function showApp() {
    state.authed = true;
    $("login-view").hidden = true;
    $("app-view").hidden = false;
    startPolling();
    if (state.prefs.music) {
      startAudio();
    }
  }

  // ---- Status bar -----------------------------------------------------------

  function updateStatusBar(data) {
    $("status-api").textContent = "OK";
    if (typeof data.live_count === "number") {
      $("status-mailboxes").textContent = String(data.live_count);
    }
    if (typeof data.unacked_total === "number") {
      $("status-messages").textContent = data.unacked_total + " unacked";
    }
    if (typeof data.audit_available === "boolean") {
      $("status-audit").textContent = data.audit_available ? "ON" : "OFF";
    }
    setTimeEl($("status-updated"), Date.now());
  }

  // ---- Renderers ------------------------------------------------------------

  // A channel shows as #name (a pruned one keeps its former name); other mailboxes by short id.
  function boxLabel(box) {
    return box.type === "channel" && box.name ? "#" + box.name : shortId(box.id);
  }

  function ownerNode(box) {
    return box.owner ? sessionLink(box.owner) : document.createTextNode("none");
  }

  function renderMailboxRow(box) {
    const frag = cloneTemplate("tpl-mailbox-row");
    const link = frag.querySelector(".mailbox-link");
    link.textContent = boxLabel(box);
    link.title = box.id;
    frag.querySelector(".mailbox-type").textContent = box.type || "--";
    frag.querySelector(".mailbox-owner").appendChild(ownerNode(box));
    link.href = "#/mailbox/" + encodeURIComponent(box.id);
    const stateCell = frag.querySelector(".mailbox-state");
    stateCell.textContent = box.state || "--";
    if (box.state) {
      stateCell.dataset.state = box.state;
    }
    const names = (box.participants || []).map(function (p) {
      return p.session;
    });
    fillSessionLinks(frag.querySelector(".mailbox-participants"), names);
    frag.querySelector(".mailbox-count").textContent =
      String(box.messages || 0) + (box.unacked ? " (" + box.unacked + " unacked)" : "");
    setTimeEl(frag.querySelector(".mailbox-last"), box.last_activity_at || box.created_at);
    return frag;
  }

  // Credential-based session state: any live credential wins over revoked ones.
  function sessionState(s) {
    if (s.active_credentials > 0) {
      return "active";
    }
    return s.revoked_credentials > 0 ? "revoked" : "none";
  }

  // Alerts strip at the top of the Mailboxes list; /api/overview also feeds the status bar.
  async function loadAlerts() {
    const data = await apiGet("/api/overview");
    if (!data) {
      return;
    }
    if (data.defaults && !localStorage.getItem(STORAGE_KEY)) {
      loadPrefs(data.defaults);
    }
    updateStatusBar(data);

    const totalMsgs = (data.mailboxes || []).reduce(function (acc, b) {
      return acc + (b.messages || 0);
    }, 0);
    if (state.lastMsgCount !== null && totalMsgs > state.lastMsgCount) {
      playBlip();
    }
    state.lastMsgCount = totalMsgs;

    const alertsEl = $("mailbox-alerts");
    clearNode(alertsEl);
    (data.alerts || []).forEach(function (al) {
      const frag = cloneTemplate("tpl-alert-row");
      frag.querySelector(".alert-level").textContent = String(al.kind || "ALERT").toUpperCase();
      frag.querySelector(".alert-text").textContent =
        al.message || al.detail || al.kind || "Attention required";
      if (al.session) {
        frag.querySelector(".alert-session").appendChild(sessionLink(al.session));
      }
      const link = frag.querySelector(".alert-link");
      if (al.mailbox) {
        link.textContent = shortId(al.mailbox);
        link.href = "#/mailbox/" + encodeURIComponent(al.mailbox);
      } else {
        link.hidden = true;
      }
      alertsEl.appendChild(frag);
    });
  }

  // ---- Mailbox list (paged; a refresh reloads every page already shown) ----

  async function loadMailboxList(more) {
    const st = $("mailbox-state").value;
    const base = "/api/mailboxes?" + (st ? "state=" + encodeURIComponent(st) + "&" : "");
    const tbody = $("mailbox-list");
    if (more) {
      if (!state.mailboxListCursor) {
        return;
      }
      const data = await apiGet(base + "after=" + encodeURIComponent(state.mailboxListCursor));
      if (!data) {
        return;
      }
      (data.items || []).forEach(function (box) {
        tbody.appendChild(renderMailboxRow(box));
      });
      state.mailboxListPages += 1;
      state.mailboxListCursor = data.next_cursor || null;
    } else {
      const boxes = [];
      let cursor = null;
      for (let i = 0; i < state.mailboxListPages; i += 1) {
        const data = await apiGet(base + (cursor ? "after=" + encodeURIComponent(cursor) : ""));
        if (!data) {
          return;
        }
        boxes.push.apply(boxes, data.items || []);
        cursor = data.next_cursor || null;
        if (!cursor) {
          break;
        }
      }
      clearNode(tbody);
      boxes.forEach(function (box) {
        tbody.appendChild(renderMailboxRow(box));
      });
      state.mailboxListCursor = cursor;
    }
    const shown = tbody.querySelectorAll("tr").length;
    $("mailbox-list-count").textContent = shown + (state.mailboxListCursor ? "+ shown" : " total");
    $("mailbox-list-more").hidden = !state.mailboxListCursor;
  }

  function renderMessageCard(msg) {
    const frag = cloneTemplate("tpl-message-card");
    frag.querySelector(".message-card").dataset.msgId = msg.id;
    frag.querySelector(".message-seq").textContent = "#" + msg.seq;
    const senderEl = frag.querySelector(".message-sender");
    if (msg.sender) {
      senderEl.appendChild(sessionLink(msg.sender));
    } else {
      senderEl.textContent = "--";
    }
    setTimeEl(frag.querySelector(".message-time"), msg.created_at);

    const safe = sanitizeHostileText(msg.text || "");
    frag.querySelector(".message-body").textContent = safe.text;

    const badgesEl = frag.querySelector(".message-badges");
    safe.flags.forEach(function (flag) {
      const b = cloneTemplate("tpl-hostile-badge");
      b.querySelector(".hostile-char").textContent = flag.token;
      b.querySelector(".hostile-label").textContent = flag.label;
      badgesEl.appendChild(b);
    });

    const payloadDetails = frag.querySelector(".message-payload");
    if (msg.data != null) {
      frag.querySelector(".message-payload-body").textContent = formatPayload(msg.data);
    } else {
      payloadDetails.hidden = true;
    }

    renderReceipts(frag.querySelector(".message-receipts"), msg);
    return frag;
  }

  function renderReceipts(container, msg) {
    clearNode(container);
    (msg.receipts || []).forEach(function (r) {
      const pill = cloneTemplate("tpl-receipt-pill");
      pill.querySelector(".receipt-session").appendChild(sessionLink(r.session));
      pill.querySelector(".receipt-state").textContent =
        r.received_at ? "ack " + formatTime(r.received_at) : "unacked";
      container.appendChild(pill);
    });
  }

  // ---- Mailbox thread: newest page first, live tail, retro autoscroll ----------

  function threadUrl(mailboxId, query) {
    return "/api/mailboxes/" + encodeURIComponent(mailboxId) + "/messages?" + query;
  }

  function renderThreadHeader(box) {
    state.threadBox = box;
    const channel = box.type === "channel";
    $("mailbox-crumb").textContent = boxLabel(box);
    $("mailbox-crumb").title = box.id;
    $("mailbox-title").textContent = (channel ? "" : "Mailbox ") + boxLabel(box) + " [" + box.state + "]";
    $("mailbox-title").title = box.id;
    const exportLink = $("mailbox-export");
    exportLink.href = "/api/mailboxes/" + encodeURIComponent(box.id) + "/export";
    exportLink.setAttribute("download", "mailbox-" + box.id + ".ndjson");

    const headerEl = $("mailbox-header");
    clearNode(headerEl);
    appendKv(headerEl, "ID", box.id);
    appendKv(headerEl, "Type", box.type);
    if (channel) {
      appendKv(headerEl, "Name", "#" + box.name);
    }
    if (box.pruned_at) {
      const pruned = document.createElement("time");
      setTimeEl(pruned, box.pruned_at);
      appendKvNode(headerEl, "Pruned", pruned);
    }
    appendKvNode(headerEl, "Owner", ownerNode(box));
    appendKv(headerEl, "Messages", String(box.messages) + (box.unacked ? "  (" + box.unacked + " unacked)" : ""));

    const partsEl = $("mailbox-participants");
    clearNode(partsEl);
    (box.participants || []).forEach(function (p) {
      const pill = cloneTemplate("tpl-receipt-pill");
      const who = pill.querySelector(".receipt-session");
      who.appendChild(sessionLink(p.session));
      who.append(" (" + p.role + ")");
      pill.querySelector(".receipt-state").textContent = p.agent + " creds:" + p.active_credentials;
      partsEl.appendChild(pill);
    });
  }

  // Adds unseen messages in seq order and refreshes receipts on ones already shown.
  function mergeThreadItems(items, opts) {
    const t = state.thread;
    const msgsEl = $("mailbox-messages");
    const fresh = document.createDocumentFragment();
    let added = 0;
    items.forEach(function (msg) {
      const existing = t.cards.get(msg.id);
      if (existing) {
        renderReceipts(existing.querySelector(".message-receipts"), msg);
        return;
      }
      const frag = renderMessageCard(msg);
      const card = frag.querySelector(".message-card");
      if (opts.animate) {
        card.classList.add("is-new");
      }
      t.cards.set(msg.id, card);
      fresh.appendChild(frag);
      t.lastSeq = Math.max(t.lastSeq, msg.seq);
      added += 1;
    });
    if (opts.prepend) {
      msgsEl.insertBefore(fresh, msgsEl.firstChild);
    } else {
      msgsEl.appendChild(fresh);
    }
    return added;
  }

  function setOlderCursor(cursor) {
    state.thread.olderCursor = cursor || null;
    $("mailbox-older").hidden = !state.thread.olderCursor;
  }

  async function openThread(mailboxId) {
    const data = await apiGet(threadUrl(mailboxId, "tail=1"));
    if (!data) {
      return;
    }
    stopRetroScroll();
    state.thread = { id: mailboxId, cards: new Map(), lastSeq: 0, olderCursor: null, unseen: 0, lastTop: 0 };
    clearNode($("mailbox-messages"));
    renderThreadHeader(data.mailbox);
    mergeThreadItems(data.items || [], { animate: false, prepend: false });
    setOlderCursor(data.older_cursor);
    updateFollowControls();
    jumpToBottom();
  }

  async function pollThread() {
    const t = state.thread;
    const data = await apiGet(threadUrl(t.id, "tail=1"));
    if (!data || state.thread !== t) {
      return;
    }
    const items = data.items || [];
    if (data.older_cursor && items.length && items[0].seq > t.lastSeq) {
      // More arrived than one page holds; reload rather than leave a gap.
      await openThread(t.id);
      return;
    }
    renderThreadHeader(data.mailbox);
    const added = mergeThreadItems(items, { animate: true, prepend: false });
    if (added === 0) {
      return;
    }
    playBlip();
    if (state.prefs.autoscroll) {
      retroScrollToBottom();
    } else {
      t.unseen += added;
      updateFollowControls();
    }
  }

  async function loadOlderMessages() {
    const t = state.thread;
    if (!t || !t.olderCursor) {
      return;
    }
    const data = await apiGet(threadUrl(t.id, "before=" + encodeURIComponent(t.olderCursor)));
    if (!data || state.thread !== t) {
      return;
    }
    const pane = $("mailbox-log");
    const before = pane.scrollHeight;
    mergeThreadItems(data.items || [], { animate: false, prepend: true });
    setOlderCursor(data.older_cursor);
    setPaneTop(pane.scrollTop + pane.scrollHeight - before);
  }

  // ---- Autoscroll: steady line-feed steps, like a teleprinter -------------------

  const retro = { raf: 0 };

  function reducedMotion() {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function setPaneTop(top) {
    const pane = $("mailbox-log");
    pane.scrollTop = top;
    if (state.thread) {
      state.thread.lastTop = pane.scrollTop;
    }
  }

  function jumpToBottom() {
    const pane = $("mailbox-log");
    setPaneTop(pane.scrollHeight);
  }

  function stopRetroScroll() {
    if (retro.raf) {
      window.cancelAnimationFrame(retro.raf);
      retro.raf = 0;
    }
  }

  function retroScrollToBottom() {
    const pane = $("mailbox-log");
    stopRetroScroll();
    if (reducedMotion()) {
      jumpToBottom();
      return;
    }
    const LINE_PX = 6;
    const STEP_MS = 45;
    let last = 0;
    function tick(ts) {
      if (!state.prefs.autoscroll || !state.thread) {
        retro.raf = 0;
        return;
      }
      const goal = pane.scrollHeight - pane.clientHeight;
      if (ts - last >= STEP_MS) {
        last = ts;
        const remaining = goal - pane.scrollTop;
        // One "line" per step, faster only when far behind so it never lags minutes.
        setPaneTop(pane.scrollTop + Math.max(LINE_PX, Math.ceil(remaining / 40)));
      }
      if (pane.scrollTop >= goal - 1) {
        retro.raf = 0;
        return;
      }
      retro.raf = window.requestAnimationFrame(tick);
    }
    retro.raf = window.requestAnimationFrame(tick);
  }

  function setAutoscroll(on) {
    state.prefs.autoscroll = on;
    savePrefs();
    applyPrefs();
    if (on && state.thread) {
      state.thread.unseen = 0;
      updateFollowControls();
      retroScrollToBottom();
    } else {
      stopRetroScroll();
    }
  }

  function updateFollowControls() {
    const btn = $("mailbox-follow");
    if (!btn) {
      return;
    }
    const on = Boolean(state.prefs.autoscroll);
    btn.textContent = on ? "[ || PAUSE AUTOSCROLL ]" : "[ > PLAY AUTOSCROLL ]";
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.classList.toggle("is-active", on);
    const unseen = state.thread ? state.thread.unseen : 0;
    $("mailbox-follow-note").textContent = on
      ? "following new messages"
      : unseen > 0
        ? unseen + " new below"
        : "paused";
  }

  // Scrolling up by hand pauses autoscroll; the animation only ever scrolls down.
  function onLogScroll() {
    const t = state.thread;
    const pane = $("mailbox-log");
    if (!t) {
      return;
    }
    if (pane.scrollTop < t.lastTop - 2 && state.prefs.autoscroll) {
      setAutoscroll(false);
    }
    t.lastTop = pane.scrollTop;
    if (!state.prefs.autoscroll && t.unseen > 0 && pane.scrollTop >= pane.scrollHeight - pane.clientHeight - 2) {
      t.unseen = 0;
      updateFollowControls();
    }
  }

  async function loadMailboxPage() {
    const inThread = Boolean(state.mailboxId);
    $("mailbox-list-view").hidden = inThread;
    $("mailbox-thread-view").hidden = !inThread;
    if (!inThread) {
      stopRetroScroll();
      state.thread = null;
      await Promise.all([loadAlerts(), loadMailboxList(false)]);
      return;
    }
    try {
      if (state.thread && state.thread.id === state.mailboxId) {
        await pollThread();
      } else {
        await openThread(state.mailboxId);
      }
    } catch (err) {
      if (!state.thread || state.thread.id !== state.mailboxId) {
        state.thread = null;
        clearNode($("mailbox-messages"));
        clearNode($("mailbox-header"));
        clearNode($("mailbox-participants"));
        $("mailbox-crumb").textContent = shortId(state.mailboxId);
        $("mailbox-title").textContent = "Channel not found";
        appendNotice($("mailbox-header"), "ERROR:", "No channel or mailbox " + state.mailboxId + " (" + err.message + ")");
      }
      throw err;
    }
  }

  async function loadSessions() {
    const [sessData, grantData] = await Promise.all([
      apiGet("/api/sessions"),
      apiGet("/api/grants"),
    ]);
    if (!sessData || !grantData) {
      return;
    }
    $("status-sessions").textContent = String((sessData.items || []).length);

    const tbody = $("sessions-list");
    clearNode(tbody);
    (sessData.items || []).forEach(function (s) {
      const frag = cloneTemplate("tpl-session-row");
      const nameCell = frag.querySelector(".session-name");
      nameCell.appendChild(sessionLink(s.id));
      nameCell.append(" (" + s.agent + ")");
      nameCell.title = s.id;
      const statusCell = frag.querySelector(".session-status");
      statusCell.dataset.state = sessionState(s);
      statusCell.textContent =
        "creds:" + s.active_credentials + " boxes:" + s.live_mailboxes + " sent:" + s.messages_sent +
        (s.pending_invite ? " invite:pending" : "");
      const stickyCell = frag.querySelector(".session-created");
      if (s.sticky_mailbox) {
        stickyCell.appendChild(mailboxLink(s.sticky_mailbox));
      } else {
        stickyCell.textContent = "--";
      }
      setTimeEl(frag.querySelector(".session-seen"), s.last_seen_at);
      const prune = frag.querySelector(".session-prune");
      // Same rule as the mailbox: no active credential and no pending invite.
      prune.hidden = s.active_credentials !== 0 || Boolean(s.pending_invite);
      prune.addEventListener("click", function () {
        openPrune({ id: s.id });
      });
      tbody.appendChild(frag);
    });
    state.dead = sessData.dead || { count: 0, ids: [] };
    $("prune-dead").disabled = state.dead.count === 0;
    $("prune-dead-note").textContent = state.dead.count + " dead (no active credential or pending invite)";

    const gHead = $("grants-head");
    const gBody = $("grants-list");
    clearNode(gHead);
    clearNode(gBody);

    const sessions = grantData.sessions || [];
    const grantMap = new Set();
    (grantData.grants || []).forEach(function (g) {
      grantMap.add(g.owner + "->" + g.peer + ":" + (g.used ? "used" : "grant"));
    });

    if (sessions.length > 0) {
      const headRowFrag = cloneTemplate("tpl-system-stat-row");
      const headRow = headRowFrag.querySelector("tr");
      headRow.replaceChildren();
      const corner = cloneTemplate("tpl-grant-cell");
      corner.querySelector(".grant-mark").textContent = "owner \\ peer";
      headRow.appendChild(corner);
      sessions.forEach(function (peer) {
        const cell = cloneTemplate("tpl-grant-cell");
        cell.querySelector(".grant-mark").appendChild(sessionLink(peer.id));
        headRow.appendChild(cell);
      });
      gHead.appendChild(headRowFrag);

      sessions.forEach(function (owner) {
        const rowFrag = cloneTemplate("tpl-system-stat-row");
        const tr = rowFrag.querySelector("tr");
        tr.replaceChildren();
        const labelCell = cloneTemplate("tpl-grant-cell");
        labelCell.querySelector(".grant-mark").appendChild(sessionLink(owner.id));
        tr.appendChild(labelCell);
        sessions.forEach(function (peer) {
          const cell = cloneTemplate("tpl-grant-cell");
          let mark = ".";
          if (grantMap.has(owner.id + "->" + peer.id + ":used")) {
            mark = "ACTIVE";
          } else if (grantMap.has(owner.id + "->" + peer.id + ":grant")) {
            mark = "ALLOW";
          }
          cell.querySelector(".grant-mark").textContent = mark;
          tr.appendChild(cell);
        });
        gBody.appendChild(rowFrag);
      });
    }
  }

  async function loadActivity(append) {
    const params = new URLSearchParams();
    const kind = $("activity-kind").value.trim();
    const sess = $("activity-session").value.trim();
    if (kind) {
      params.set("kind", kind);
    }
    if (sess) {
      params.set("session", sess);
    }
    if (append && state.activityCursor) {
      params.set("before", state.activityCursor);
    }
    const qs = params.toString();
    const data = await apiGet("/api/activity" + (qs ? "?" + qs : ""));
    if (!data) {
      return;
    }
    const tbody = $("activity-list");
    if (!append) {
      clearNode(tbody);
    }
    (data.items || []).forEach(function (item) {
      const frag = cloneTemplate("tpl-activity-row");
      setTimeEl(frag.querySelector(".activity-time"), item.ts);
      const sessCell = frag.querySelector(".activity-session");
      if (item.session) {
        sessCell.appendChild(sessionLink(item.session));
      } else {
        sessCell.textContent = "--";
      }
      frag.querySelector(".activity-kind").textContent = item.kind || "--";
      const detail = frag.querySelector(".activity-detail");
      detail.append("box=");
      if (item.mailbox) {
        detail.appendChild(mailboxLink(item.mailbox));
      } else {
        detail.append("--");
      }
      if (item.message) {
        detail.append(" msg=" + shortId(item.message));
      }
      tbody.appendChild(frag);
    });
    state.activityCursor = data.next_cursor || null;
    $("activity-more").hidden = !state.activityCursor;
  }

  async function loadSearch() {
    const q = $("search-q").value.trim();
    const resultsEl = $("search-results");
    clearNode(resultsEl);
    if (!q) {
      appendNotice(resultsEl, "SEARCH", "Enter a query to search recent message bodies.");
      return;
    }
    const data = await apiGet("/api/search?q=" + encodeURIComponent(q));
    if (!data) {
      return;
    }
    appendNotice(
      resultsEl,
      "WINDOW:",
      "Scanned newest " + data.scanned + " of " + data.window + " messages; " +
        (data.items || []).length + " hit(s)."
    );
    (data.items || []).forEach(function (hit) {
      const frag = cloneTemplate("tpl-search-hit");
      const link = frag.querySelector(".hit-mailbox");
      link.textContent = shortId(hit.mailbox);
      link.title = hit.mailbox;
      link.href = "#/mailbox/" + encodeURIComponent(hit.mailbox);
      if (hit.sender) {
        frag.querySelector(".hit-sender").appendChild(sessionLink(hit.sender));
      }
      setTimeEl(frag.querySelector(".hit-time"), hit.created_at);
      frag.querySelector(".hit-snippet").textContent = sanitizeHostileText(hit.text || "").text;
      resultsEl.appendChild(frag);
    });
  }

  async function loadRequests(append) {
    const params = new URLSearchParams();
    const st = $("requests-status").value.trim();
    const route = $("requests-route").value.trim();
    if (st) {
      params.set("status_class", st);
    }
    if (route) {
      params.set("action", route);
    }
    if (append && state.requestsCursor) {
      params.set("before", state.requestsCursor);
    }
    const qs = params.toString();
    const data = await apiGet("/api/requests" + (qs ? "?" + qs : ""));
    if (!data) {
      return;
    }
    const sparkEl = $("requests-spark");
    const tbody = $("requests-list");
    if (!append) {
      clearNode(sparkEl);
      clearNode(tbody);
    }
    if (!data.available) {
      sparkEl.appendChild(cloneTemplate("tpl-audit-missing"));
      $("requests-more").hidden = true;
      return;
    }
    if (!append) {
      const buckets = data.buckets || [];
      const maxTotal = buckets.reduce(function (m, b) {
        return Math.max(m, b.total || 0);
      }, 1);
      buckets.forEach(function (b) {
        const frag = cloneTemplate("tpl-spark-bar");
        const bar = frag.querySelector(".spark-bar");
        const lvl = b.total ? Math.max(1, Math.min(7, Math.ceil((b.total / maxTotal) * 7))) : 0;
        bar.classList.add("spark-h-" + lvl);
        const errLvl = b.errors ? Math.max(1, Math.min(7, Math.ceil((b.errors / b.total) * 7))) : 0;
        bar.querySelector(".spark-err").classList.add("spark-h-" + errLvl);
        bar.title = b.total + " req (" + b.errors + " err)";
        sparkEl.appendChild(frag);
      });
    }
    (data.items || []).forEach(function (req) {
      const frag = cloneTemplate("tpl-request-row");
      setTimeEl(frag.querySelector(".request-time"), req.at);
      frag.querySelector(".request-method").textContent = req.replayed ? "REPLAY" : "API";
      const routeCell = frag.querySelector(".request-route");
      routeCell.textContent = req.action;
      if (req.target) {
        routeCell.append(" ");
        if (SESSION_TARGETS.includes(req.action)) {
          routeCell.appendChild(sessionLink(req.target));
        } else if (MAILBOX_TARGETS.includes(req.action)) {
          routeCell.appendChild(mailboxLink(req.target));
        } else {
          routeCell.append(shortId(req.target));
        }
      }
      const statusCell = frag.querySelector(".request-status");
      statusCell.textContent = String(req.status);
      if (Number.isInteger(req.status)) {
        statusCell.dataset.code = String(Math.floor(req.status / 100));
      }
      const actorCell = frag.querySelector(".request-session");
      if (req.actor) {
        actorCell.appendChild(sessionLink(req.actor));
      } else {
        actorCell.textContent = "--";
      }
      frag.querySelector(".request-ms").textContent = String(req.duration_ms);
      tbody.appendChild(frag);
    });
    state.requestsCursor = data.next_cursor || null;
    $("requests-more").hidden = !state.requestsCursor;
  }

  async function loadSystem() {
    const data = await apiGet("/api/system");
    if (!data) {
      return;
    }
    const tbody = $("system-stats");
    clearNode(tbody);
    const rows = [
      ["Build", data.build || "--"],
      ["Audit level", data.audit_level || "--"],
      ["Database size", formatBytes(data.size_bytes)],
      ["Journal mode", data.journal_mode || "--"],
      ["Pages (free)", String(data.page_count) + " (" + String(data.freelist_count) + ")"],
      ["Cursor key present", data.cursor_key_present ? "yes" : "no"],
      ["Mailboxes awaiting prune", String(data.prune ? data.prune.awaiting_prune : 0)],
      ["Oldest message", formatTime(data.oldest_message_at)],
      ["Newest message", formatTime(data.newest_message_at)],
    ];
    if (data.rows) {
      Object.keys(data.rows).forEach(function (tbl) {
        rows.push(["Rows: " + tbl, String(data.rows[tbl])]);
      });
    }
    if (data.audit) {
      rows.push(["Audit size", formatBytes(data.audit.size_bytes)]);
      rows.push(["Audit rows", String(data.audit.rows)]);
    } else {
      rows.push(["Audit database", "not created yet"]);
    }
    rows.forEach(function (pair) {
      const frag = cloneTemplate("tpl-system-stat-row");
      frag.querySelector(".stat-label").textContent = pair[0];
      frag.querySelector(".stat-value").textContent = pair[1];
      tbody.appendChild(frag);
    });
  }

  async function refreshActivePage() {
    if (!state.authed) {
      return;
    }
    try {
      if (state.page === "mailbox") {
        await loadMailboxPage();
      } else if (state.page === "sessions") {
        await loadSessions();
      } else if (state.page === "activity") {
        await loadActivity(false);
      } else if (state.page === "search") {
        await loadSearch();
      } else if (state.page === "requests") {
        await loadRequests(false);
      } else if (state.page === "system") {
        await loadSystem();
      }
    } catch {
      $("status-api").textContent = "ERR";
    }
  }

  // ---- Routing & polling ----------------------------------------------------

  // #/page[/id][?key=value...]; the query carries filters, e.g. #/activity?session=x.
  function parseHash() {
    const raw = (window.location.hash || "#/mailbox").replace(/^#\/?/, "");
    const q = raw.indexOf("?");
    const parts = (q >= 0 ? raw.slice(0, q) : raw).split("/").filter(Boolean);
    const params = new URLSearchParams(q >= 0 ? raw.slice(q + 1) : "");
    const page = PAGES.includes(parts[0]) ? parts[0] : "mailbox";
    const mailboxId = page === "mailbox" && parts[1] ? decodeURIComponent(parts[1]) : null;
    return { page: page, mailboxId: mailboxId, params: params };
  }

  function navigateFromHash() {
    const route = parseHash();
    state.page = route.page;
    state.mailboxId = route.mailboxId;
    state.selectedRowIdx = -1;
    if (state.page === "activity" && (route.params.has("session") || route.params.has("kind"))) {
      $("activity-session").value = route.params.get("session") || "";
      $("activity-kind").value = route.params.get("kind") || "";
      state.activityCursor = null;
    }

    document.querySelectorAll(".tab").forEach(function (tab) {
      const active = tab.getAttribute("data-page") === state.page;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-current", active ? "page" : "false");
    });
    document.querySelectorAll(".page").forEach(function (sec) {
      sec.hidden = sec.getAttribute("data-page") !== state.page;
    });
    if (state.authed) {
      refreshActivePage();
    }
  }

  function stopPolling() {
    if (state.pollTimer) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    const intervalS = Number(state.prefs.poll);
    if (!intervalS || intervalS < 2) {
      return;
    }
    state.pollTimer = window.setInterval(function () {
      if (!document.hidden && state.authed) {
        refreshActivePage();
      }
    }, intervalS * 1000);
  }

  // ---- Keyboard shortcuts ---------------------------------------------------

  function visibleRows(section) {
    return Array.from(section.querySelectorAll("tbody tr")).filter(function (r) {
      return r.offsetParent !== null;
    });
  }

  function moveRowSelection(delta) {
    const activeSec = $("page-" + state.page);
    if (!activeSec) {
      return;
    }
    const rows = visibleRows(activeSec);
    if (rows.length === 0) {
      return;
    }
    rows.forEach(function (r) {
      r.classList.remove("is-selected");
    });
    state.selectedRowIdx = Math.max(0, Math.min(rows.length - 1, state.selectedRowIdx + delta));
    const row = rows[state.selectedRowIdx];
    row.classList.add("is-selected");
    row.scrollIntoView({ block: "nearest" });
  }

  function handleKeydown(ev) {
    if (!state.authed) {
      return;
    }
    // An open dialog owns the keyboard (Enter must not follow a selected row behind it).
    if (document.querySelector("dialog[open]")) {
      return;
    }
    const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
      if (ev.key === "Escape") {
        ev.target.blur();
      }
      return;
    }
    if (state.pendingG) {
      state.pendingG = false;
      window.clearTimeout(state.pendingGTimer);
      const map = { m: "mailbox", s: "sessions", a: "activity", r: "requests", y: "system" };
      if (map[ev.key]) {
        ev.preventDefault();
        window.location.hash = "#/" + map[ev.key];
        return;
      }
    }
    if (ev.key === "g") {
      state.pendingG = true;
      state.pendingGTimer = window.setTimeout(function () {
        state.pendingG = false;
      }, 800);
      return;
    }
    if (ev.key >= "1" && ev.key <= String(PAGES.length)) {
      window.location.hash = "#/" + PAGES[Number(ev.key) - 1];
      return;
    }
    if (ev.key === "/") {
      ev.preventDefault();
      window.location.hash = "#/search";
      window.setTimeout(function () {
        $("search-q").focus();
      }, 20);
      return;
    }
    if (ev.key === "r") {
      refreshActivePage();
      return;
    }
    if (ev.key === "s") {
      const drawer = $("settings-drawer");
      drawer.hidden = !drawer.hidden;
      return;
    }
    if (ev.key === "d") {
      const order = ["compact", "comfortable", "spacious"];
      const idx = (order.indexOf(state.prefs.density) + 1) % order.length;
      state.prefs.density = order[idx];
      savePrefs();
      applyPrefs();
      return;
    }
    if (ev.key === "?") {
      $("shortcuts-dialog").showModal();
      return;
    }
    if (ev.key === "j") {
      moveRowSelection(1);
      return;
    }
    if (ev.key === "k") {
      moveRowSelection(-1);
      return;
    }
    if (ev.key === "Enter" && state.selectedRowIdx >= 0) {
      const activeSec = $("page-" + state.page);
      const rows = activeSec ? visibleRows(activeSec) : [];
      const row = rows[state.selectedRowIdx];
      const link = row ? row.querySelector("a") : null;
      if (link) {
        link.click();
      }
      return;
    }
    if (ev.key === "p" && state.page === "mailbox" && state.thread) {
      setAutoscroll(!state.prefs.autoscroll);
      return;
    }
    if (ev.key === "Escape") {
      const overlayOpen = !$("settings-drawer").hidden || $("shortcuts-dialog").open || $("about-dialog").open;
      if (!overlayOpen && state.page === "mailbox" && state.mailboxId) {
        window.location.hash = "#/mailbox";
        return;
      }
      $("settings-drawer").hidden = true;
      if ($("shortcuts-dialog").open) {
        $("shortcuts-dialog").close();
      }
      if ($("about-dialog").open) {
        $("about-dialog").close();
      }
    }
  }

  // ---- Prune dead sessions ---------------------------------------------------
  // The confirm is a <dialog> outside the table, so a poll re-render cannot wipe it.

  function openPrune(target) {
    state.pruneTarget = target;
    let text;
    if (target.id) {
      text = "Prune session " + target.id + "?";
    } else {
      const dead = state.dead;
      const more = dead.count - dead.ids.length;
      text = "Prune " + dead.count + " dead session" + (dead.count === 1 ? "" : "s") + ": " +
        dead.ids.join(", ") + (more > 0 ? " and " + more + " more" : "") + "?";
    }
    $("prune-text").textContent = text;
    $("prune-dialog").showModal();
    $("prune-cancel").focus();
  }

  async function submitPrune() {
    const target = state.pruneTarget;
    const errEl = $("prune-error");
    const button = $("prune-confirm");
    if (!target) {
      return;
    }
    const path = target.id
      ? "/api/sessions/" + encodeURIComponent(target.id) + "/prune"
      : "/api/sessions/prune-dead";
    button.disabled = true;
    errEl.hidden = true;
    try {
      const resp = await fetch(path, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: "{}",
      });
      let data = {};
      try {
        data = await resp.json();
      } catch {
        data = {};
      }
      if (resp.status === 401) {
        showLogin();
        return;
      }
      if (!resp.ok) {
        errEl.textContent = "Prune failed: " + (data.code || "HTTP " + resp.status);
        errEl.hidden = false;
      }
    } catch {
      errEl.textContent = "Prune failed: network error";
      errEl.hidden = false;
    } finally {
      button.disabled = false;
      state.pruneTarget = null;
      $("prune-dialog").close();
      loadSessions().catch(function () {});
    }
  }

  // ---- Delete one mailbox or channel (thread view) -----------------------------

  function openDeleteMailbox() {
    const box = state.threadBox;
    if (!box) {
      return;
    }
    $("delete-title").textContent = box.type === "channel" ? "Delete channel" : "Delete mailbox";
    $("delete-text").textContent = "Delete " + boxLabel(box) + " (" + box.type + ", " + box.id + ")?";
    $("mailbox-delete-error").hidden = true;
    $("delete-dialog").showModal();
    $("delete-cancel").focus();
  }

  async function submitDeleteMailbox() {
    const box = state.threadBox;
    const errEl = $("mailbox-delete-error");
    const button = $("delete-confirm");
    if (!box) {
      return;
    }
    button.disabled = true;
    let ok = false;
    try {
      const resp = await fetch("/api/mailboxes/" + encodeURIComponent(box.id) + "/delete", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: "{}",
      });
      let data = {};
      try {
        data = await resp.json();
      } catch {
        data = {};
      }
      if (resp.status === 401) {
        showLogin();
        return;
      }
      ok = resp.ok;
      if (!ok) {
        errEl.textContent = "Delete failed: " + (data.code || "HTTP " + resp.status);
        errEl.hidden = false;
      }
    } catch {
      errEl.textContent = "Delete failed: network error";
      errEl.hidden = false;
    } finally {
      button.disabled = false;
      $("delete-dialog").close();
    }
    if (ok) {
      window.location.hash = "#/mailbox";
    }
  }

  // ---- Flush database (Settings drawer) ---------------------------------------
  // Typed confirm: the button stays disabled until the operator types FLUSH.

  function openFlush() {
    $("flush-typed").value = "";
    $("flush-confirm").disabled = true;
    $("flush-error").hidden = true;
    $("flush-ask").hidden = false;
    $("flush-result").hidden = true;
    $("flush-dialog").showModal();
    $("flush-typed").focus();
  }

  async function submitFlush() {
    const errEl = $("flush-error");
    const button = $("flush-confirm");
    if ($("flush-typed").value !== "FLUSH") {
      return;
    }
    button.disabled = true;
    errEl.hidden = true;
    try {
      const resp = await fetch("/api/flush", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ confirm: "FLUSH" }),
      });
      let data = {};
      try {
        data = await resp.json();
      } catch {
        data = {};
      }
      if (resp.status === 401) {
        $("flush-dialog").close();
        showLogin();
        return;
      }
      if (resp.status === 502) {
        // The console lost the mailbox mid-call: the flush may or may not have committed.
        errEl.textContent = "Flush outcome not confirmed (" + (data.code || "HTTP 502") +
          ") \u2014 reload Sessions to check";
        errEl.hidden = false;
        button.disabled = false;
        return;
      }
      if (!resp.ok) {
        errEl.textContent = "Flush failed: " + (data.code || "HTTP " + resp.status);
        errEl.hidden = false;
        button.disabled = false;
        return;
      }
      $("flush-counts").textContent = "Flushed: " + data.sessions + " sessions, " + data.mailboxes +
        " mailboxes, " + data.messages + " messages.";
      $("flush-ask").hidden = true;
      $("flush-result").hidden = false;
      $("flush-close").focus();
      refreshActivePage();
    } catch {
      errEl.textContent = "Flush failed: network error";
      errEl.hidden = false;
      button.disabled = false;
    }
  }

  // ---- Wire DOM events & boot -----------------------------------------------

  function wireEvents() {
    $("login-form").addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const errEl = $("login-error");
      const okEl = $("login-ok");
      errEl.hidden = true;
      okEl.hidden = true;
      const token = $("login-token").value;
      try {
        const resp = await fetch("/login", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: token }),
        });
        if (!resp.ok) {
          errEl.textContent = resp.status === 429 ? "Rate limited. Wait a minute." : "Access denied.";
          errEl.hidden = false;
          return;
        }
        $("login-token").value = "";
        okEl.hidden = false;
        showApp();
        navigateFromHash();
      } catch {
        errEl.textContent = "Network error.";
        errEl.hidden = false;
      }
    });

    $("logout").addEventListener("click", async function () {
      try {
        await fetch("/logout", { method: "POST", credentials: "same-origin" });
      } catch {
        // ignore
      }
      showLogin();
    });

    $("open-settings").addEventListener("click", function () {
      $("settings-drawer").hidden = !$("settings-drawer").hidden;
    });
    $("close-settings").addEventListener("click", function () {
      $("settings-drawer").hidden = true;
    });
    $("open-shortcuts").addEventListener("click", function () {
      $("shortcuts-dialog").showModal();
    });
    $("open-about").addEventListener("click", function () {
      $("about-dialog").showModal();
    });

    $("settings-form").addEventListener("change", function () {
      state.prefs.theme = $("set-theme").value;
      state.prefs.density = $("set-density").value;
      state.prefs.poll = Number($("set-poll").value) || 10;
      state.prefs.effects = $("set-effects").checked;
      state.prefs.music = $("set-music").checked;
      const autoscroll = $("set-autoscroll").checked;
      if (autoscroll !== state.prefs.autoscroll) {
        setAutoscroll(autoscroll);
      }
      savePrefs();
      applyPrefs();
      startPolling();
    });

    $("mailbox-state").addEventListener("change", function () {
      state.mailboxListPages = 1;
      loadMailboxList(false);
    });
    $("mailbox-list-more").addEventListener("click", function () {
      loadMailboxList(true);
    });
    $("mailbox-older").addEventListener("click", function () {
      loadOlderMessages();
    });
    $("mailbox-follow").addEventListener("click", function () {
      setAutoscroll(!state.prefs.autoscroll);
    });
    $("mailbox-log").addEventListener("scroll", onLogScroll, { passive: true });
    $("activity-filters").addEventListener("submit", function (ev) {
      ev.preventDefault();
      state.activityCursor = null;
      loadActivity(false);
    });
    $("activity-more").addEventListener("click", function () {
      loadActivity(true);
    });
    $("open-flush").addEventListener("click", openFlush);
    $("flush-typed").addEventListener("input", function () {
      $("flush-confirm").disabled = $("flush-typed").value !== "FLUSH";
    });
    $("flush-confirm").addEventListener("click", submitFlush);
    $("flush-cancel").addEventListener("click", function () {
      $("flush-dialog").close();
    });
    $("flush-close").addEventListener("click", function () {
      $("flush-dialog").close();
    });
    $("prune-dead").addEventListener("click", function () {
      openPrune({ all: true });
    });
    $("prune-cancel").addEventListener("click", function () {
      $("prune-dialog").close();
    });
    $("prune-confirm").addEventListener("click", submitPrune);
    $("prune-dialog").addEventListener("close", function () {
      state.pruneTarget = null;
    });
    $("mailbox-delete").addEventListener("click", openDeleteMailbox);
    $("delete-cancel").addEventListener("click", function () {
      $("delete-dialog").close();
    });
    $("delete-confirm").addEventListener("click", submitDeleteMailbox);
    $("search-form").addEventListener("submit", function (ev) {
      ev.preventDefault();
      loadSearch();
    });
    $("requests-filters").addEventListener("submit", function (ev) {
      ev.preventDefault();
      state.requestsCursor = null;
      loadRequests(false);
    });
    $("requests-more").addEventListener("click", function () {
      loadRequests(true);
    });

    document.addEventListener("click", function (ev) {
      // Only mailbox rows navigate on a click anywhere; other rows hold several ID links.
      const row = ev.target.closest("table.data tbody tr.mailbox-row");
      if (!row || ev.target.closest("a, button, input, select, summary") || String(window.getSelection())) {
        return;
      }
      const link = row.querySelector("a[href]");
      if (link) {
        link.click();
      }
    });
    window.addEventListener("hashchange", navigateFromHash);
    document.addEventListener("keydown", handleKeydown);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && state.authed) {
        refreshActivePage();
      }
    });
  }

  function wireDevReload() {
    if (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost") {
      try {
        const es = new EventSource("/__reload");
        es.onerror = function () {
          es.close();
        };
      } catch {
        // ignore if dev reload disabled
      }
    }
  }

  async function boot() {
    loadPrefs(null);
    wireEvents();
    wireDevReload();
    try {
      const data = await apiGet("/api/overview");
      if (data) {
        if (data.defaults && !localStorage.getItem(STORAGE_KEY)) {
          loadPrefs(data.defaults);
        }
        showApp();
        updateStatusBar(data);
        navigateFromHash();
      }
    } catch {
      showLogin();
    }
  }

  boot();
})();
