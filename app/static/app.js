(() => {
  const $ = (id) => document.getElementById(id);
  const H = { "Content-Type": "application/json", "X-Sauna": "1" };
  let me = null, status = null, busy = false;
  let wheelValues = [];      // °F values, one per whole °C
  let wheelIndex = 0;        // currently shown
  let pendingTarget = null;  // °F the user picked, waiting to send
  let sendTimer = null, userScrolling = false, scrollTimer = null;
  // True only while a finger, pen, or mouse wheel is moving #wheel.
  // Programmatic scrollTo (cached paint, a live refresh, snap) also emits
  // scroll/scrollend. Treating those as a user gesture left userScrolling
  // stuck true when the scroll settled during the stale startup paint, so
  // the wheel never followed a newer /api/status target — or, if status
  // won the race, posted the cached temperature back.
  let wheelGesture = false, gestureRelease = null;
  let clockSkew = 0;
  let refreshTries = 0;
  let editingId = null;
  let sessions = [];
  let boards = null;
  let boardPeriod = "week";
  const VAULT_KEY = "saunaVault";
  const SCREEN_KEY = "saunaLast";

  const cToF = (c) => Math.round(c * 9 / 5 + 32);
  const fToC = (f) => Math.round((f - 32) * 5 / 9);
  const prefersStill = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  if ("serviceWorker" in navigator) {
    let hadController = !!navigator.serviceWorker.controller;
    navigator.serviceWorker.addEventListener("controllerchange", () => {
      if (hadController) location.reload();
    });
    navigator.serviceWorker.addEventListener("message", (event) => {
      if (!event.data || (event.data.type !== "shell-updated" && event.data.type !== "shell-reset")) return;
      const k = "saunaShellReload";
      const last = Number(sessionStorage.getItem(k) || 0);
      if (Date.now() - last < 10000) return;
      sessionStorage.setItem(k, String(Date.now()));
      location.reload();
    });
    navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" }).catch(() => {});
  }

  function keyboardInset() {
    const vv = window.visualViewport;
    if (!vv) return 0;
    return Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
  }
  function revealField(el) {
    const scroller = el.closest(".scroll, .screen");
    if (!scroller) return;
    const vv = window.visualViewport;
    const limit = (vv ? vv.offsetTop + vv.height : window.innerHeight) - 12;
    const topLimit = (vv ? vv.offsetTop : 0) + 8;
    const r = el.getBoundingClientRect();
    if (r.bottom > limit) scroller.scrollTop += r.bottom - limit + 8;
    else if (r.top < topLimit) scroller.scrollTop += r.top - topLimit;
  }
  function syncKeyboard() {
    document.documentElement.style.setProperty("--kb", keyboardInset() + "px");
    const el = document.activeElement;
    if (el && /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) revealField(el);
  }
  document.addEventListener("focusin", (e) => {
    if (!e.target || !/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
    setTimeout(syncKeyboard, 40);
    setTimeout(syncKeyboard, 320);
  });
  if (window.visualViewport) {
    visualViewport.addEventListener("resize", syncKeyboard);
    visualViewport.addEventListener("scroll", syncKeyboard);
  }

  async function api(path, opts = {}) {
    let r;
    try {
      r = await fetch(path, { credentials: "same-origin", ...opts });
    } catch (e) {
      return { ok: false, status: 0, data: {} };
    }
    let data = {};
    try { data = await r.json(); } catch (e) {}
    if (r.status === 401 && path !== "/api/login") { show("login"); }
    return { ok: r.ok, status: r.status, data };
  }

  function setUpdating(on) {
    $("main").classList.toggle("stale", !!on);
    $("updating").classList.toggle("hidden", !on);
    if (on) $("updating").textContent = "Updating...";
  }

  function show(id) {
    for (const s of ["login", "who", "main"]) $(s).classList.toggle("hidden", s !== id);
    $("booting").classList.add("hidden");
    if (id === "login") {
      setUpdating(false);
      setTimeout(() => $("pin").focus(), 50);
    }
  }

  function msg(text) { $("msg").textContent = text || ""; }

  function greeting(name) {
    const h = new Date().getHours();
    const part = h < 5 ? "Night" : h < 12 ? "Morning" : h < 17 ? "Afternoon" : h < 22 ? "Evening" : "Night";
    return name ? part + ", " + name : part;
  }

  function readJson(key) {
    try { return JSON.parse(localStorage.getItem(key) || "null"); } catch (e) { return null; }
  }
  function writeJson(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
  }

  function rememberScreen() {
    if (!me || !status || $("main").classList.contains("stale")) return;
    writeJson(SCREEN_KEY, {
      me: {
        signed_in: true, name: me.name, names: me.names, demo: me.demo, prompt: me.prompt,
        per_person_pins: me.per_person_pins, push_enabled: me.push_enabled,
        vapid_public: me.vapid_public, configured: me.configured, harvia_configured: me.harvia_configured,
      },
      status, schedules, at: Date.now(),
    });
  }

  function paintCache() {
    const cached = readJson(SCREEN_KEY);
    if (!cached || !cached.status || !cached.me || !cached.me.signed_in) return;
    if (cached.at && Date.now() - cached.at > 14 * 864e5) return;
    me = cached.me;
    status = cached.status;
    schedules = cached.schedules || null;
    show("main");
    $("whoami").textContent = greeting(me.name || "");
    $("whoami").classList.toggle("locked", !!(me && me.per_person_pins));
    $("demoTag").classList.toggle("hidden", !me.demo);
    setUpdating(true);
    render();
    if (schedules) renderSchedules();
  }

  // ---------------- boot
  async function boot() {
    const r = await api("/api/me");
    if (r.status === 0) {
      if ($("main").classList.contains("hidden")) $("booting").classList.remove("hidden");
      setTimeout(boot, 3000);
      return;
    }
    me = r.data;
    if (!me.signed_in) {
      applyPrompt();
      show("login");
      if (me.configured === false) $("loginMsg").textContent = "Not set up yet: no PIN has been added on the server.";
      return;
    }
    if (!me.name && !me.per_person_pins) {
      let saved = "";
      try { saved = localStorage.getItem("saunaName") || ""; } catch (e) {}
      if (saved) { await pickName(saved); if (me.name) return; }
      buildWho(); show("who"); return;
    }
    if (me.name) { try { localStorage.setItem("saunaName", me.name); } catch (e) {} }
    enterMain();
  }

  // ---------------- login
  function applyPrompt() {
    if (!me.prompt) return;
    const pin = $("pin");
    $("loginPrompt").textContent = me.prompt;
    $("loginPrompt").classList.add("prompt");
    pin.removeAttribute("inputmode");
    pin.setAttribute("autocomplete", "off");
    pin.setAttribute("autocapitalize", "none");
    pin.setAttribute("maxlength", "200");
    pin.setAttribute("aria-label", "Answer");
    pin.placeholder = "Answer";
    pin.classList.add("answer");
    $("eyeBtn").classList.remove("hidden");
  }
  $("eyeBtn").onclick = () => {
    const pin = $("pin");
    const showIt = pin.type === "password";
    pin.type = showIt ? "text" : "password";
    $("eyeBtn").setAttribute("aria-pressed", showIt ? "true" : "false");
    $("eyeBtn").setAttribute("aria-label", showIt ? "Hide answer" : "Show answer");
    pin.focus();
  };
  async function doLogin() {
    $("loginMsg").textContent = "";
    const pin = $("pin").value.trim();
    if (!pin) return;
    const r = await api("/api/login", { method: "POST", headers: H, body: JSON.stringify({ pin }) });
    $("pin").value = "";
    if (!r.ok) { $("loginMsg").textContent = r.data.error || "Wrong PIN"; return; }
    if (r.data.ui === "legacy") { location.replace("/"); return; }
    await boot();
  }
  $("pinBtn").onclick = doLogin;
  $("pin").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });

  // ---------------- who
  function buildWho() {
    const list = $("whoList");
    list.innerHTML = "";
    for (const n of me.names || []) {
      const b = document.createElement("button");
      b.textContent = n;
      b.onclick = () => pickName(n);
      list.appendChild(b);
    }
  }
  async function pickName(name) {
    const r = await api("/api/name", { method: "POST", headers: H, body: JSON.stringify({ name }) });
    if (r.ok) {
      me.name = r.data.name;
      try { localStorage.setItem("saunaName", me.name); } catch (e) {}
      if (r.data.ui === "legacy") { location.replace("/"); return; }
      $("switchWho").classList.add("hidden");
      enterMain();
      maybeWelcome();
    }
  }
  $("whoOtherBtn").onclick = () => { const v = $("whoOther").value.trim(); if (v) pickName(v); };
  function buildSwitch() {
    const list = $("switchList");
    list.innerHTML = "";
    for (const n of me.names || []) {
      const b = document.createElement("button");
      b.textContent = n;
      b.onclick = () => pickName(n);
      list.appendChild(b);
    }
  }
  $("whoami").onclick = () => {
    if (!me || me.per_person_pins || $("main").classList.contains("stale")) return;
    buildSwitch();
    $("switchWho").classList.remove("hidden");
  };
  $("switchOtherBtn").onclick = () => { const v = $("switchOther").value.trim(); if (v) pickName(v); };
  $("switchWho").addEventListener("click", (e) => { if (e.target === $("switchWho")) $("switchWho").classList.add("hidden"); });

  // ---------------- vault (phone copy of schedules, history, favorites)
  async function syncVault() {
    const r = await api("/api/vault", { method: "POST", headers: H, body: JSON.stringify({ vault: readJson(VAULT_KEY) || {} }) });
    if (r.ok && r.data.vault) writeJson(VAULT_KEY, r.data.vault);
  }
  async function pullVault() {
    const r = await api("/api/vault");
    if (r.ok && r.data.vault) writeJson(VAULT_KEY, r.data.vault);
  }

  // ---------------- main
  function enterMain() {
    show("main");
    maybeWelcome();
    showTab("sauna");
    $("whoami").textContent = greeting(me.name || "");
    $("whoami").classList.toggle("locked", !!(me && me.per_person_pins));
    $("demoTag").classList.toggle("hidden", !me.demo);
    setUpdating(true);
    (async () => {
      await syncVault();
      await refresh();
      await loadSchedules();
      setupPush();
      showInstall();
      loadSessions();
    })();
  }

  async function refresh() {
    if ($("main").classList.contains("hidden")) return;
    const r = await api("/api/status");
    if (r.ok) {
      status = r.data;
      refreshTries = 0;
      setUpdating(false);
      render();
      rememberScreen();
    } else if (r.status === 401) {
      return;
    } else if (r.status === 0 || status) {
      setUpdating(true);
      refreshTries += 1;
      const wait = Math.min(10000, refreshTries * 2000);
      setTimeout(() => { if (!busy) refresh(); }, wait);
      if (r.data && r.data.error && r.status && r.status !== 0) msg(r.data.error);
    } else {
      msg(r.data.error || "Can't reach the sauna right now.");
    }
  }
  setInterval(() => { if (!busy && !$("main").classList.contains("hidden")) refresh(); }, 15000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    // A drag cannot still be in progress after the page was hidden. If no
    // settle timer is running, drop the gesture so a remote target can land.
    if (!scrollTimer) {
      wheelGesture = false;
      userScrolling = false;
      clearTimeout(gestureRelease);
      gestureRelease = null;
    }
    refresh();
  });

  function fmtTime(epoch) {
    return new Date(epoch * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function render() {
    if (!status) return;
    clockSkew = (status.server_now || Date.now() / 1000) - Date.now() / 1000;
    $("whoami").textContent = greeting((me && me.name) || status.you || "");
    $("whoami").classList.toggle("locked", !!(me && me.per_person_pins));
    $("curTemp").textContent = status.current_f == null ? "--" : status.current_f;
    const pill = $("pill");
    if (!status.on) { pill.textContent = "Off"; pill.className = "pill off"; }
    else if (status.hot) { pill.textContent = "Hot"; pill.className = "pill hot"; }
    else { pill.textContent = "Heating"; pill.className = "pill heating"; }

    const ready = $("ready");
    if (!status.on) ready.textContent = "";
    else if (status.hot) ready.textContent = "Hot now";
    else if (status.hot_by) {
      const now = Date.now() / 1000 + clockSkew;
      ready.textContent = status.hot_by > now + 60 ? "Hot by " + fmtTime(status.hot_by) : "Almost ready";
    } else ready.textContent = "Heating";

    const by = $("byline");
    if (status.on && (status.by || status.off_at)) {
      const who = status.by ? status.by + " turned it on" : "Turned on";
      by.textContent = status.off_at ? who + " - turns off about " + fmtTime(status.off_at) : who;
    } else by.textContent = "";

    const bar = $("heatBar");
    if (status.on && !status.hot && status.progress != null) {
      bar.classList.remove("hidden");
      const pct = Math.max(0, Math.min(100, Math.round(status.progress * 100)));
      $("heatFill").style.width = pct + "%";
      bar.setAttribute("aria-valuenow", String(pct));
    } else bar.classList.add("hidden");

    const cold = $("coldCard");
    const coldKey = status.cold ? "coldDismiss:" + status.cold.at : "";
    let coldHide = !status.cold;
    try { if (coldKey && sessionStorage.getItem(coldKey) === "1") coldHide = true; } catch (e) {}
    cold.classList.toggle("hidden", coldHide);

    const p = $("power");
    p.classList.toggle("on", !!status.on);
    p.setAttribute("aria-pressed", status.on ? "true" : "false");
    $("powerLabel").textContent = status.on ? "Turn off" : "Turn on";

    const use = $("favUse");
    if (status.favorite_f) {
      use.classList.remove("hidden");
      use.textContent = "Usual " + status.favorite_f + "°";
    } else use.classList.add("hidden");

    buildWheel(status.min_f, status.max_f);
    if (pendingTarget == null && !userScrolling && status.target_f != null) {
      scrollToValue(status.target_f, false);
    }
    if (status.door_open && !status.on) msg("Door / safety switch is open. The sauna can't start until it's closed.");

    const stale = $("main").classList.contains("stale");
    if (!stale && status.on && status.hot && status.session_id) {
      const key = "hotPlayed:" + status.session_id;
      try {
        if (sessionStorage.getItem(key) !== "1") {
          sessionStorage.setItem(key, "1");
          playHot(false);
        }
      } catch (e) {}
    }
  }

  // ---------------- wheel
  function buildWheel(minF, maxF) {
    const minC = fToC(minF), maxC = fToC(maxF);
    const vals = [];
    for (let c = minC; c <= maxC; c++) vals.push(cToF(c));
    if (vals.length === wheelValues.length && vals[0] === wheelValues[0]) return;
    wheelValues = vals;
    const w = $("wheel");
    w.innerHTML = "";
    vals.forEach((v, i) => {
      const d = document.createElement("div");
      d.className = "it"; d.textContent = v + "°"; d.dataset.i = i;
      d.setAttribute("role", "option");
      w.appendChild(d);
    });
  }

  function itemH() { return $("wheel").querySelector(".it")?.getBoundingClientRect().height || 36; }

  function nearestIndex() {
    const w = $("wheel");
    const h = itemH();
    if (!h) return 0;
    const i = Math.round(w.scrollTop / h);
    return Math.max(0, Math.min(wheelValues.length - 1, i));
  }

  function snapWheel() {
    const w = $("wheel");
    const h = itemH();
    if (!h) return nearestIndex();
    const i = nearestIndex();
    const top = i * h;
    if (Math.abs(w.scrollTop - top) > 1) w.scrollTo({ top, behavior: "auto" });
    return i;
  }

  function markSel(i) {
    const items = $("wheel").children;
    if (items[wheelIndex]) items[wheelIndex].classList.remove("sel");
    if (items[i]) items[i].classList.add("sel");
    wheelIndex = i;
  }

  function armGesture() {
    if ($("main").classList.contains("stale")) return false;
    clearTimeout(gestureRelease);
    gestureRelease = null;
    wheelGesture = true;
    userScrolling = true;
    return true;
  }

  function disarmGestureSoon() {
    clearTimeout(gestureRelease);
    // Long enough for a tap's click to re-arm, short enough that a press
    // with no scroll does not pin userScrolling.
    gestureRelease = setTimeout(() => {
      gestureRelease = null;
      if (scrollTimer || !wheelGesture) return;
      wheelGesture = false;
      userScrolling = false;
    }, 200);
  }

  function scrollToValue(f, smooth) {
    if (!wheelValues.length) return;
    let best = 0;
    wheelValues.forEach((v, i) => { if (Math.abs(v - f) < Math.abs(wheelValues[best] - f)) best = i; });
    // Not a user gesture. Clear the flag before scrollTo so the scroll and
    // scrollend it emits cannot post this value or stick userScrolling.
    wheelGesture = false;
    userScrolling = false;
    clearTimeout(scrollTimer);
    scrollTimer = null;
    clearTimeout(gestureRelease);
    gestureRelease = null;
    $("wheel").scrollTo({ top: best * itemH(), behavior: smooth ? "smooth" : "auto" });
    markSel(best);
  }

  function onScrollEnd() {
    if (!wheelGesture && !userScrolling) return;
    const prev = wheelIndex;
    wheelGesture = false;
    userScrolling = false;
    clearTimeout(scrollTimer);
    scrollTimer = null;
    clearTimeout(gestureRelease);
    gestureRelease = null;
    const i = snapWheel();
    markSel(i);
    // Settled during the cached "Updating..." paint: do not POST that value.
    if ($("main").classList.contains("stale")) return;
    if (i !== prev) buzz(12);
    const f = wheelValues[i];
    if (f == null) return;
    if (status && status.target_f != null && Math.abs(f - status.target_f) < 1) return;
    pendingTarget = f;
    clearTimeout(sendTimer);
    sendTimer = setTimeout(sendTarget, 700);
  }

  $("wheel").addEventListener("pointerdown", () => { armGesture(); });
  window.addEventListener("pointerup", () => { if (wheelGesture) disarmGestureSoon(); });
  window.addEventListener("pointercancel", () => { if (wheelGesture) disarmGestureSoon(); });
  $("wheel").addEventListener("wheel", (e) => { if (e.deltaY) armGesture(); }, { passive: true });
  $("wheel").addEventListener("scroll", () => {
    markSel(nearestIndex());
    if (!wheelGesture) return;
    clearTimeout(gestureRelease);
    gestureRelease = null;
    userScrolling = true;
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(onScrollEnd, 140);
  }, { passive: true });
  $("wheel").addEventListener("scrollend", () => {
    if (!wheelGesture && !userScrolling) return;
    onScrollEnd();
  });
  $("wheel").addEventListener("click", (e) => {
    const it = e.target.closest(".it");
    if (!it || $("main").classList.contains("stale")) return;
    const top = Number(it.dataset.i) * itemH();
    const w = $("wheel");
    if (Math.abs(w.scrollTop - top) <= 1) return;
    if (!armGesture()) return;
    w.scrollTo({ top, behavior: "smooth" });
  });

  async function sendTarget() {
    if (pendingTarget == null) return;
    // A real gesture already chose this value. If the screen is briefly stale
    // or a command is in flight, retry — dropping it left pendingTarget set,
    // which blocked every later remote update of the wheel.
    if ($("main").classList.contains("stale") || busy) {
      clearTimeout(sendTimer);
      sendTimer = setTimeout(sendTarget, busy ? 500 : 400);
      return;
    }
    const f = pendingTarget;
    busy = true;
    msg("");
    const r = await api("/api/target", { method: "POST", headers: H, body: JSON.stringify({ temp_f: f }) });
    busy = false;
    pendingTarget = null;
    if (r.ok) { status = r.data; render(); rememberScreen(); }
    else { msg(r.data.error || r.data.detail || "Couldn't change the temperature."); refresh(); }
  }

  $("favUse").onclick = () => {
    if (!status || !status.favorite_f || $("main").classList.contains("stale")) return;
    scrollToValue(status.favorite_f, true);
    pendingTarget = status.favorite_f;
    clearTimeout(sendTimer);
    sendTimer = setTimeout(sendTarget, 200);
  };
  $("favSave").onclick = async () => {
    if ($("main").classList.contains("stale")) return;
    const f = pendingTarget ?? (status && status.target_f);
    if (f == null) return;
    const r = await api("/api/favorite", { method: "POST", headers: H, body: JSON.stringify({ temp_f: f }) });
    if (r.ok) { if (status) status.favorite_f = r.data.favorite_f; render(); pullVault(); }
  };

  // ---------------- tabs, history, family
  function showTab(name) {
    $("panelSauna").classList.toggle("hidden", name !== "sauna");
    $("panelWho").classList.toggle("hidden", name !== "who");
    $("panelFamily").classList.toggle("hidden", name !== "family");
    document.querySelectorAll(".tabs button").forEach((b) => {
      const on = b.dataset.tab === name;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    const scroller = $("scroll");
    if (scroller) scroller.scrollTop = 0;
    if (name !== "sauna") loadSessions();
  }
  document.querySelectorAll(".tabs button").forEach((b) => { b.onclick = () => showTab(b.dataset.tab); });

  async function loadSessions() {
    const r = await api("/api/sessions");
    if (!r.ok) return;
    sessions = r.data.sessions || [];
    boards = r.data.leaderboard || null;
    renderSessions();
    renderFamily();
  }
  function renderSessions() {
    const ul = $("sessionList");
    ul.innerHTML = "";
    $("sessionEmpty").classList.toggle("hidden", sessions.length > 0);
    for (const s of sessions) {
      const li = document.createElement("li");
      const who = document.createElement("div");
      who.className = "who";
      who.textContent = s.by || "Someone";
      const sub = document.createElement("div");
      sub.className = "sub";
      sub.textContent = dayTime(s.at) + (s.target_f ? " · " + s.target_f + "°F" : "");
      li.append(who, sub);
      ul.appendChild(li);
    }
  }
  const TONES = ["#3a3a3c", "#3d2a22", "#243044", "#2c3330", "#3a2c38", "#2f2a24"];
  function tone(name) {
    let h = 0;
    for (const ch of name) h = (h + ch.charCodeAt(0)) % TONES.length;
    return TONES[h];
  }
  function formatMinutes(mins) {
    const n = Math.round(Number(mins) || 0);
    if (n <= 0) return "";
    if (n < 60) return n + "m";
    const h = Math.floor(n / 60);
    const m = n % 60;
    return m ? h + "h " + m + "m" : h + "h";
  }
  function sessionWord(n) {
    return n === 1 ? "1 session" : n + " sessions";
  }
  function rowStats(row) {
    if (!row.count) return "No sessions yet";
    const bits = [sessionWord(row.count), row.time_label || formatMinutes(row.minutes)];
    if (row.count) bits.push(row.hottest ? row.hottest + "°" : "–");
    if (row.avg_target) bits.push("set " + row.avg_target + "°");
    return bits.filter(Boolean).join(" · ");
  }
  function fillBar(el, progress) {
    const span = document.createElement("span");
    span.style.width = Math.max(0, Math.min(100, Number(progress) || 0)) + "%";
    el.appendChild(span);
  }
  function makeAvatar(row) {
    const avatar = document.createElement("div");
    avatar.className = "avatar";
    avatar.textContent = (row.name || "?").slice(0, 1).toUpperCase();
    if (!row.you) avatar.style.background = tone(row.name || "");
    return avatar;
  }
  function appendName(parent, row) {
    parent.appendChild(document.createTextNode(row.name || "Someone"));
    if (row.you) {
      const tag = document.createElement("span");
      tag.className = "youTag";
      tag.textContent = "You";
      parent.appendChild(tag);
    }
  }
  function renderHighlights(board) {
    const box = $("boardHighlights");
    box.innerHTML = "";
    if (!board || board.quiet) return;
    for (const item of board.highlights || []) {
      const card = document.createElement("div");
      card.className = "hi";
      const k = document.createElement("span");
      k.className = "k";
      k.textContent = item.label || "";
      const v = document.createElement("span");
      v.className = "v";
      v.textContent = item.name || "";
      const d = document.createElement("span");
      d.className = "d";
      d.textContent = item.detail || "";
      card.append(k, v, d);
      box.appendChild(card);
    }
  }
  function renderPodium(rows) {
    const box = $("boardPodium");
    box.innerHTML = "";
    const top = (rows || []).filter((r) => r.count > 0).slice(0, 3);
    box.classList.toggle("hidden", top.length === 0);
    box.classList.toggle("one", top.length === 1);
    box.classList.toggle("two", top.length === 2);
    if (!top.length) return [];
    const unique = new Set(top.map((r) => r.rank)).size === top.length;
    const order = unique && top.length === 3 ? [top[1], top[0], top[2]]
      : unique && top.length === 2 ? [top[1], top[0]]
      : top;
    for (const row of order) {
      const card = document.createElement("div");
      card.className = "pod" + (row.medal ? " " + row.medal : "") + (row.rank === 1 ? " first" : "") + (row.you ? " you" : "");
      const place = document.createElement("div");
      place.className = "place";
      const medalWord = row.medal === "gold" ? "1st" : row.medal === "silver" ? "2nd" : row.medal === "bronze" ? "3rd" : String(row.rank);
      place.textContent = (row.tied ? medalWord + " · tie" : medalWord) + (row.you ? " · You" : "");
      const who = document.createElement("div");
      who.className = "who";
      who.textContent = row.name || "Someone";
      const sessions = document.createElement("div");
      sessions.className = "stat lead";
      sessions.textContent = sessionWord(row.count);
      const stat = document.createElement("div");
      stat.className = "stat";
      const peak = row.hottest ? row.hottest + "°" : "–";
      stat.textContent = (row.time_label || formatMinutes(row.minutes) || "0m") + " · " + peak;
      card.append(place, makeAvatar(row), who, sessions, stat);
      if (row.avg_target || row.streak >= 2) {
        const extra = document.createElement("div");
        extra.className = "stat";
        extra.textContent = [
          row.avg_target ? "set " + row.avg_target + "°" : "",
          row.streak >= 2 ? row.streak + "d" : "",
        ].filter(Boolean).join(" · ");
        card.appendChild(extra);
      }
      const bar = document.createElement("div");
      bar.className = "bar";
      fillBar(bar, row.progress);
      card.appendChild(bar);
      box.appendChild(card);
    }
    return top.map((r) => r.name);
  }
  function renderFamily() {
    const board = boards && boards[boardPeriod];
    const note = $("boardNote");
    const list = $("boardList");
    document.querySelectorAll("#boardSeg button").forEach((b) => {
      const on = b.dataset.range === boardPeriod;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    if (!board) {
      note.textContent = "";
      $("boardHighlights").innerHTML = "";
      $("boardPodium").innerHTML = "";
      $("boardPodium").classList.add("hidden");
      list.innerHTML = "";
      return;
    }
    note.textContent = board.quiet ? (board.note || "") : "";
    renderHighlights(board);
    const podiumNames = board.quiet ? [] : renderPodium(board.rows || []);
    if (board.quiet) {
      $("boardPodium").innerHTML = "";
      $("boardPodium").classList.add("hidden");
    }
    list.innerHTML = "";
    const rest = (board.rows || []).filter((row) => podiumNames.indexOf(row.name) < 0);
    for (const row of rest) {
      const li = document.createElement("li");
      li.className = "lb" + (row.you ? " you" : "") + (row.count ? "" : " zero");
      const rank = document.createElement("div");
      rank.className = "rank" + (row.medal ? " " + row.medal : "");
      rank.textContent = row.count ? String(row.rank) : "–";
      const mid = document.createElement("div");
      mid.className = "mid";
      const who = document.createElement("div");
      who.className = "who";
      appendName(who, row);
      if (row.streak >= 2) {
        const streak = document.createElement("span");
        streak.className = "streak";
        streak.textContent = row.streak + "d";
        who.appendChild(streak);
      }
      mid.appendChild(who);
      const sub = document.createElement("div");
      sub.className = "sub";
      sub.textContent = rowStats(row);
      mid.appendChild(sub);
      if (row.count) {
        const bar = document.createElement("div");
        bar.className = "bar";
        fillBar(bar, row.progress);
        mid.appendChild(bar);
      }
      const count = document.createElement("div");
      count.className = "count";
      count.textContent = row.count ? String(row.count) : "0";
      li.append(rank, makeAvatar(row), mid, count);
      list.appendChild(li);
    }
  }
  document.querySelectorAll("#boardSeg button").forEach((b) => {
    b.onclick = () => {
      boardPeriod = b.dataset.range;
      buzz(8);
      renderFamily();
    };
  });

  // ---------------- schedule
  let schedules = null;
  const pad = (n) => String(n).padStart(2, "0");
  const pick = { dayOffset: 0, date: null, h12: 7, min: 0, ap: "PM" };
  const tw = {};

  function fmtClock(d) {
    return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  function sameDay(a, b) { return a.toDateString() === b.toDateString(); }
  function dayWord(d, now) {
    const today = now || new Date();
    const tomorrow = new Date(today.getTime() + 864e5);
    if (sameDay(d, today)) return "Today";
    if (sameDay(d, tomorrow)) return "Tomorrow";
    return d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  }
  function dayTime(epoch) {
    const d = new Date(epoch * 1000);
    const w = dayWord(d);
    return (w === "Today" ? "" : w + " ") + fmtClock(d);
  }
  function serverNow() { return new Date(Date.now() + clockSkew * 1000); }

  function pickedDate() {
    const base = serverNow();
    let d;
    if (pick.date) {
      const [y, m, dd] = pick.date.split("-").map(Number);
      d = new Date(y, m - 1, dd);
    } else {
      d = new Date(base.getFullYear(), base.getMonth(), base.getDate() + pick.dayOffset);
    }
    let h = pick.h12 % 12;
    if (pick.ap === "PM") h += 12;
    d.setHours(h, pick.min, 0, 0);
    if ($("schedWeekly").classList.contains("on")) {
      const now = serverNow();
      while (d.getTime() < now.getTime() + 5 * 60 * 1000) d.setDate(d.getDate() + 7);
    }
    return d;
  }

  // Same rule as the server, plus a nudge from real sessions when we have them.
  function heatupMin(curF, targetF) {
    if (targetF == null) return 60;
    if (curF == null) return 60;
    const full = Math.max(targetF - 70, 20);
    const gap = targetF - curF;
    if (gap <= 0) return 0;
    let est = Math.max(0, Math.min(90, 60 * gap / full));
    const n = status && status.heat_samples || 0;
    const rate = status && status.heat_rate;
    if (n > 0 && rate) {
      const learned = Math.max(0, Math.min(90, rate * gap));
      const w = Math.min(n, 3) / 3;
      est = (1 - w) * est + w * learned;
    }
    return est;
  }

  function buildTimeWheel(id, values, fmt) {
    const w = $(id);
    w.innerHTML = "";
    values.forEach((v, i) => {
      const d = document.createElement("div");
      d.className = "it"; d.textContent = fmt(v); d.dataset.i = i;
      w.appendChild(d);
    });
    tw[id] = { values, index: 0 };
    let timer = null;
    const h = () => w.querySelector(".it")?.offsetHeight || 44;
    const mark = (i) => {
      const items = w.children;
      if (items[tw[id].index]) items[tw[id].index].classList.remove("sel");
      if (items[i]) items[i].classList.add("sel");
      tw[id].index = i;
    };
    const settle = () => {
      const i = Math.max(0, Math.min(values.length - 1, Math.round(w.scrollTop / h())));
      const top = i * h();
      if (Math.abs(w.scrollTop - top) > 1) w.scrollTo({ top, behavior: "auto" });
      mark(i);
      readTimeWheels();
      updateSchedPreview();
    };
    w.addEventListener("scroll", () => {
      mark(Math.max(0, Math.min(values.length - 1, Math.round(w.scrollTop / h()))));
      clearTimeout(timer);
      timer = setTimeout(settle, 140);
    }, { passive: true });
    w.addEventListener("scrollend", () => { clearTimeout(timer); settle(); });
    w.addEventListener("click", (e) => {
      const it = e.target.closest(".it");
      if (it) w.scrollTo({ top: Number(it.dataset.i) * h(), behavior: "smooth" });
    });
    tw[id].set = (v) => {
      const i = Math.max(0, values.indexOf(v));
      w.scrollTop = i * h();
      mark(i);
    };
  }
  function readTimeWheels() {
    pick.h12 = tw.twHour.values[tw.twHour.index];
    pick.min = tw.twMin.values[tw.twMin.index];
    pick.ap = tw.twAp.values[tw.twAp.index];
  }
  function initTimeWheels() {
    if (tw.twHour) return;
    buildTimeWheel("twHour", [12, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11], (v) => String(v));
    buildTimeWheel("twMin", Array.from({ length: 12 }, (_, i) => i * 5), pad);
    buildTimeWheel("twAp", ["AM", "PM"], (v) => v);
  }

  function renderDayChips() {
    const now = serverNow();
    document.querySelectorAll("#schedDays .chip[data-day]").forEach((c) => {
      c.classList.toggle("on", !pick.date && Number(c.dataset.day) === pick.dayOffset);
    });
    const chip = $("schedDateChip");
    chip.classList.toggle("on", !!pick.date);
    if (pick.date) {
      const [y, m, d] = pick.date.split("-").map(Number);
      $("schedDateLabel").textContent = dayWord(new Date(y, m - 1, d), now);
    } else $("schedDateLabel").textContent = "Pick date";
  }

  function updateSchedPreview() {
    renderDayChips();
    const d = pickedDate();
    const now = serverNow();
    const weekly = $("schedWeekly").classList.contains("on");
    $("schedBig").textContent = (weekly ? "Every week · " : "") + dayWord(d, now) + " " + fmtClock(d);
    const ready = d.getTime() / 1000;
    const target = Number($("schedTemp").value) || (status && status.target_f) || 171;
    const cur = (schedules && schedules.current_f != null) ? schedules.current_f : (status ? status.current_f : null);
    const start = new Date((ready - heatupMin(cur, target) * 60) * 1000);
    const sum = $("schedSummary");
    const note = $("schedMsg");
    if (!weekly && ready < now.getTime() / 1000 + 5 * 60) {
      sum.textContent = "";
      note.textContent = "That time has passed. Pick a later time.";
      $("schedSaveBtn").disabled = true;
      return;
    }
    $("schedSaveBtn").disabled = false;
    note.textContent = "";
    const startTxt = start <= now ? "starts now" : "starts about " + (sameDay(start, d) ? "" : dayWord(start, now) + " ") + fmtClock(start);
    const when = (dayWord(d, now) === "Today" ? "" : dayWord(d, now) + " ") + fmtClock(d);
    sum.textContent = (weekly ? "Every week · " : "") + "Hot by " + when + " · " + startTxt;
  }

  function fillSchedTemps() {
    const sel = $("schedTemp");
    if (!wheelValues.length || sel.options.length === wheelValues.length) return;
    const cur = (status && status.target_f) || 171;
    sel.innerHTML = "";
    wheelValues.forEach((v) => {
      const o = document.createElement("option");
      o.value = v; o.textContent = v + "°F";
      sel.appendChild(o);
    });
    let best = wheelValues[0];
    wheelValues.forEach((v) => { if (Math.abs(v - cur) < Math.abs(best - cur)) best = v; });
    sel.value = best;
  }
  function setSchedTemp(f) {
    fillSchedTemps();
    if (!wheelValues.length || f == null) return;
    let best = wheelValues[0];
    wheelValues.forEach((v) => { if (Math.abs(v - f) < Math.abs(best - f)) best = v; });
    $("schedTemp").value = best;
  }
  async function loadSchedules() {
    const r = await api("/api/schedules");
    if (r.ok) { schedules = r.data; renderSchedules(); rememberScreen(); }
  }
  function renderSchedules() {
    if (!schedules) return;
    const alerts = $("schedAlerts");
    alerts.innerHTML = "";
    const flagged = [...(schedules.upcoming || []), ...(schedules.recent || [])].filter((x) => x.alert === "missed" || x.alert === "failed");
    for (const x of flagged) {
      const row = document.createElement("div");
      row.className = "alert";
      const text = document.createElement("div");
      const kind = x.alert === "failed" ? "Failed" : "Missed";
      const why = x.alert_note || x.note || "";
      text.textContent = kind + ": Hot by " + dayTime(x.ready_at) + (why ? ". " + why : "");
      const ok = document.createElement("button");
      ok.className = "linkbtn"; ok.type = "button"; ok.textContent = "OK";
      ok.onclick = async () => {
        ok.disabled = true;
        await api("/api/schedules/" + x.id + "/ack", { method: "POST", headers: H });
        loadSchedules();
        pullVault();
      };
      row.append(text, ok);
      alerts.appendChild(row);
    }
    const ul = $("schedList");
    ul.innerHTML = "";
    for (const x of schedules.upcoming) {
      const li = document.createElement("li");
      const left = document.createElement("div");
      left.innerHTML = "<div class=\"big\"><span class=\"lbl\">Hot by</span> <b></b></div><span class=\"sub\"></span>";
      left.querySelector("b").textContent = dayTime(x.ready_at);
      const weekly = x.repeat === "weekly" ? " · every week" : "";
      left.querySelector(".sub").textContent = x.target_f + "°F · starts about " + fmtTime(x.start_at) + (x.by ? " · " + x.by : "") + weekly;
      const actions = document.createElement("div");
      actions.className = "acts";
      const edit = document.createElement("button");
      edit.className = "linkbtn"; edit.type = "button"; edit.textContent = "Edit";
      edit.onclick = () => openSchedForm(x);
      const b = document.createElement("button");
      b.className = "linkbtn danger"; b.type = "button"; b.textContent = "Cancel";
      b.onclick = async () => {
        b.disabled = true;
        await api("/api/schedules/" + x.id + "/cancel", { method: "POST", headers: H });
        loadSchedules();
        pullVault();
      };
      actions.append(edit, b);
      li.append(left, actions);
      ul.appendChild(li);
    }
    for (const x of schedules.recent || []) {
      if (x.status === "started" || x.status === "cancelled" || x.status === "missed" || x.status === "failed") continue;
      const li = document.createElement("li");
      li.className = "muted";
      li.textContent = dayTime(x.ready_at) + ": " + (x.note || x.status);
      ul.appendChild(li);
    }
  }
  document.querySelectorAll("#schedDays .chip[data-day]").forEach((c) => {
    c.onclick = () => { pick.date = null; pick.dayOffset = Number(c.dataset.day); updateSchedPreview(); };
  });
  $("schedDate").onchange = () => {
    const v = $("schedDate").value;
    if (!v) return;
    const now = serverNow();
    const [y, m, d] = v.split("-").map(Number);
    const chosen = new Date(y, m - 1, d);
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const diff = Math.round((chosen - today) / 864e5);
    if (diff === 0 || diff === 1) { pick.date = null; pick.dayOffset = diff; }
    else pick.date = v;
    updateSchedPreview();
  };
  $("schedTemp").onchange = updateSchedPreview;
  $("schedWeekly").onclick = () => {
    const on = !$("schedWeekly").classList.contains("on");
    $("schedWeekly").classList.toggle("on", on);
    $("schedWeekly").setAttribute("aria-pressed", on ? "true" : "false");
    updateSchedPreview();
  };

  function applyPickFromDate(d) {
    const now = serverNow();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const day = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    const diff = Math.round((day - today) / 864e5);
    if (diff === 0 || diff === 1) { pick.date = null; pick.dayOffset = diff; }
    else pick.date = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    const h = d.getHours();
    pick.ap = h >= 12 ? "PM" : "AM";
    pick.h12 = h % 12 === 0 ? 12 : h % 12;
    pick.min = Math.round(d.getMinutes() / 5) * 5 % 60;
  }

  function openSchedForm(existing) {
    fillSchedTemps();
    $("schedForm").classList.remove("hidden");
    initTimeWheels();
    editingId = existing ? existing.id : null;
    const now = serverNow();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    let d;
    if (existing) {
      d = new Date(existing.ready_at * 1000);
      $("schedWeekly").classList.toggle("on", existing.repeat === "weekly");
      setSchedTemp(existing.target_f);
    } else {
      d = new Date(serverNow().getTime() + 2 * 3600e3);
      d.setMinutes(Math.ceil(d.getMinutes() / 5) * 5, 0, 0);
      $("schedWeekly").classList.remove("on");
    }
    $("schedWeekly").setAttribute("aria-pressed", $("schedWeekly").classList.contains("on") ? "true" : "false");
    applyPickFromDate(d);
    tw.twHour.set(pick.h12); tw.twMin.set(pick.min); tw.twAp.set(pick.ap);
    const iso = (x) => x.getFullYear() + "-" + pad(x.getMonth() + 1) + "-" + pad(x.getDate());
    $("schedDate").min = iso(today);
    $("schedDate").max = iso(new Date(today.getTime() + 7 * 864e5));
    $("schedDate").value = pick.date || "";
    $("schedMsg").textContent = "";
    updateSchedPreview();
    const form = $("schedForm");
    setTimeout(() => form.scrollIntoView({ block: "start" }), 40);
  }

  $("schedAddBtn").onclick = () => openSchedForm(null);
  $("schedCancelBtn").onclick = () => { editingId = null; $("schedForm").classList.add("hidden"); };
  $("schedSaveBtn").onclick = async () => {
    readTimeWheels();
    const ready = pickedDate().getTime() / 1000;
    const body = {
      ready_at: ready,
      target_f: Number($("schedTemp").value),
      repeat: $("schedWeekly").classList.contains("on") ? "weekly" : "",
    };
    $("schedSaveBtn").disabled = true;
    const path = editingId ? "/api/schedules/" + editingId + "/edit" : "/api/schedules";
    const r = await api(path, { method: "POST", headers: H, body: JSON.stringify(body) });
    $("schedSaveBtn").disabled = false;
    if (!r.ok) { $("schedMsg").textContent = r.data.error || r.data.detail || "Couldn't save."; return; }
    editingId = null;
    $("schedForm").classList.add("hidden");
    loadSchedules();
    pullVault();
  };
  setInterval(() => { if (!$("main").classList.contains("hidden")) loadSchedules(); }, 60000);

  // ---------------- power
  $("power").onclick = () => {
    if (!status || busy || $("main").classList.contains("stale")) return;
    if (status.on) { setPower(false); return; }
    const t = pendingTarget ?? status.target_f;
    $("confirmText").textContent = (t ? "Target " + t + "°F. " : "") + "Make sure nothing is on or near the heater and the sauna door is closed.";
    $("confirm").classList.remove("hidden");
  };
  $("cancelOn").onclick = () => $("confirm").classList.add("hidden");
  $("yesOn").onclick = () => { $("confirm").classList.add("hidden"); setPower(true); };

  async function setPower(on) {
    busy = true;
    $("power").disabled = true;
    msg(on ? "Turning on…" : "Turning off…");
    const r = await api("/api/power", { method: "POST", headers: H, body: JSON.stringify({ on, confirm: on ? true : undefined }) });
    busy = false;
    $("power").disabled = false;
    if (r.ok) {
      status = r.data;
      setUpdating(false);
      render();
      rememberScreen();
      msg(r.data.warning || "");
      if (on && !r.data.warning && !r.data.hot) playPuff();
      buzz(on ? 20 : 12);
      pullVault();
      loadSessions();
    } else msg(r.data.error || r.data.detail || "Something went wrong.");
  }

  // ---------------- moments (never on the login or loading screens)
  let hotTimer = null;
  function playHot(force) {
    if ($("login") && !$("login").classList.contains("hidden")) return;
    if ($("main").classList.contains("hidden")) return;
    if ($("main").classList.contains("stale") && !force) return;
    const el = $("hotMoment");
    el.classList.remove("hidden");
    el.classList.toggle("play", !prefersStill());
    clearTimeout(hotTimer);
    hotTimer = setTimeout(() => {
      el.classList.add("hidden");
      el.classList.remove("play");
    }, prefersStill() ? 1600 : 2200);
  }
  function playPuff() {
    if (prefersStill()) return;
    if ($("main").classList.contains("hidden") || $("main").classList.contains("stale")) return;
    const el = $("puff");
    el.classList.remove("show");
    void el.offsetWidth;
    el.classList.add("show");
  }
  function openCold() {
    const el = $("coldMoment");
    el.classList.remove("hidden");
    el.classList.toggle("play", !prefersStill());
  }
  $("coldOpen").onclick = openCold;
  $("coldClose").onclick = () => {
    $("coldMoment").classList.add("hidden");
    $("coldMoment").classList.remove("play");
  };
  $("coldDismiss").onclick = async () => {
    if (status && status.cold) {
      try { sessionStorage.setItem("coldDismiss:" + status.cold.at, "1"); } catch (e) {}
    }
    $("coldCard").classList.add("hidden");
    await api("/api/cold/dismiss", { method: "POST", headers: H, body: "{}" });
    if (status) status.cold = null;
  };

  window.addEventListener("sauna-preview", (ev) => {
    if (!me || !me.demo) return;
    if (ev.detail === "hot") playHot(true);
    if (ev.detail === "cold") openCold();
  });

  function buzz(ms) {
    try { if (navigator.vibrate) navigator.vibrate(ms || 10); } catch (e) {}
  }

  // ---------------- install + push
  const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);
  let deferredInstall = null;
  function isStandalone() {
    return window.navigator.standalone === true || window.matchMedia("(display-mode: standalone)").matches;
  }
  function showInstall() {
    const box = $("installBox");
    const btn = $("installBtn");
    const text = $("installText");
    if (!$("main") || $("main").classList.contains("hidden") || isStandalone()) {
      box.classList.add("hidden");
      return;
    }
    if (isIOS) {
      text.textContent = "For notices: Share, then Add to Home Screen.";
      btn.classList.add("hidden");
      box.classList.remove("hidden");
      return;
    }
    if (deferredInstall) {
      text.textContent = "Add Sauna to your home screen.";
      btn.classList.remove("hidden");
      box.classList.remove("hidden");
      return;
    }
    box.classList.add("hidden");
  }
  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    deferredInstall = e;
    showInstall();
  });
  window.addEventListener("appinstalled", () => {
    deferredInstall = null;
    $("installBox").classList.add("hidden");
  });
  $("installBtn").onclick = async () => {
    if (!deferredInstall) return;
    deferredInstall.prompt();
    try { await deferredInstall.userChoice; } catch (e) {}
    deferredInstall = null;
    showInstall();
  };

  function b64ToU8(b64) {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
  }

  async function setupPush() {
    const box = $("pushBox"), text = $("pushText"), btn = $("pushBtn");
    box.classList.add("hidden");
    showInstall();
    if (!me.push_enabled) return;
    const standalone = isStandalone();
    if (isIOS && !standalone) return;
    if (!("Notification" in window) || !("serviceWorker" in navigator) || !("PushManager" in window)) return;
    if (Notification.permission === "denied") return;
    const reg = await navigator.serviceWorker.ready;
    const existing = await reg.pushManager.getSubscription();
    if (existing && Notification.permission === "granted") { saveSub(existing); return; }
    text.textContent = "Get a notice when someone turns the sauna on.";
    btn.classList.remove("hidden");
    box.classList.remove("hidden");
  }

  $("pushBtn").onclick = async () => {
    try {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") { $("pushBox").classList.add("hidden"); return; }
      const reg = await navigator.serviceWorker.ready;
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToU8(me.vapid_public) });
      await saveSub(sub);
      $("pushBox").classList.add("hidden");
    } catch (e) { $("pushText").textContent = "Couldn't turn on notifications."; }
  };

  async function saveSub(sub) {
    await api("/api/push/subscribe", { method: "POST", headers: H, body: JSON.stringify({ subscription: sub.toJSON() }) });
  }

  function maybeWelcome() {
    const el = $("xmas");
    if (!el || !me || !me.revealed || !me.name) return;
    const key = "saunaXmas:" + me.name.toLowerCase();
    try { if (localStorage.getItem(key) === "1") return; } catch (e) { return; }
    el.classList.remove("hidden");
  }
  $("xmasOk").onclick = () => {
    const name = (me && me.name) || "";
    try { if (name) localStorage.setItem("saunaXmas:" + name.toLowerCase(), "1"); } catch (e) {}
    $("xmas").classList.add("hidden");
  };

  paintCache();
  boot();
})();
