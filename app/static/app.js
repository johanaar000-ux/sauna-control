(() => {
  const $ = (id) => document.getElementById(id);
  const H = { "Content-Type": "application/json", "X-Sauna": "1" };
  let me = null, status = null, busy = false;
  let wheelValues = [];      // °F values, one per whole °C
  let wheelIndex = 0;        // currently shown
  let pendingTarget = null;  // °F the user picked, waiting to send
  let sendTimer = null, userScrolling = false, scrollTimer = null;
  let clockSkew = 0;
  let refreshTries = 0;
  let editingId = null;
  let sessions = [];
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
      if (!event.data || event.data.type !== "shell-updated") return;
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
      $("switchWho").classList.add("hidden");
      enterMain();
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
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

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

  function itemH() { return $("wheel").querySelector(".it")?.offsetHeight || 52; }

  function nearestIndex() {
    const w = $("wheel");
    return Math.max(0, Math.min(wheelValues.length - 1, Math.round(w.scrollTop / itemH())));
  }

  function markSel(i) {
    const items = $("wheel").children;
    if (items[wheelIndex]) items[wheelIndex].classList.remove("sel");
    if (items[i]) items[i].classList.add("sel");
    wheelIndex = i;
  }

  function scrollToValue(f, smooth) {
    if (!wheelValues.length) return;
    let best = 0;
    wheelValues.forEach((v, i) => { if (Math.abs(v - f) < Math.abs(wheelValues[best] - f)) best = i; });
    $("wheel").scrollTo({ top: best * itemH(), behavior: smooth ? "smooth" : "auto" });
    markSel(best);
  }

  function onScrollEnd() {
    if ($("main").classList.contains("stale")) return;
    const i = nearestIndex();
    markSel(i);
    userScrolling = false;
    const f = wheelValues[i];
    if (status && status.target_f != null && Math.abs(f - status.target_f) < 1) return;
    pendingTarget = f;
    clearTimeout(sendTimer);
    sendTimer = setTimeout(sendTarget, 700);
  }

  $("wheel").addEventListener("scroll", () => {
    userScrolling = true;
    markSel(nearestIndex());
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(onScrollEnd, 180);
  }, { passive: true });
  $("wheel").addEventListener("click", (e) => {
    const it = e.target.closest(".it");
    if (it) $("wheel").scrollTo({ top: Number(it.dataset.i) * itemH(), behavior: "smooth" });
  });

  async function sendTarget() {
    if ($("main").classList.contains("stale")) return;
    if (pendingTarget == null || busy) { if (busy) sendTimer = setTimeout(sendTarget, 500); return; }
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
  function dayKey(ms) {
    const d = new Date(ms);
    return d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate();
  }
  function tally(list) {
    const counts = {};
    for (const s of list) {
      const n = s.by || "Someone";
      counts[n] = (counts[n] || 0) + 1;
    }
    return Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }
  function streak(name) {
    const days = new Set();
    for (const s of sessions) {
      if ((s.by || "Someone") !== name) continue;
      days.add(dayKey(s.at * 1000));
    }
    let cursor = new Date();
    cursor.setHours(0, 0, 0, 0);
    if (!days.has(dayKey(cursor.getTime()))) cursor.setDate(cursor.getDate() - 1);
    let n = 0;
    while (days.has(dayKey(cursor.getTime()))) {
      n += 1;
      cursor.setDate(cursor.getDate() - 1);
    }
    return n;
  }
  function renderFamily() {
    const now = new Date();
    const weekCut = now.getTime() - 7 * 864e5;
    const week = sessions.filter((s) => s.at * 1000 >= weekCut);
    const month = sessions.filter((s) => {
      const d = new Date(s.at * 1000);
      return d.getMonth() === now.getMonth() && d.getFullYear() === now.getFullYear();
    });
    const fmt = (rows) => rows.length ? rows.map(([n, c]) => n + " " + c).join(", ") : "No sessions yet";
    $("boardWeek").textContent = "This week: " + fmt(tally(week));
    $("boardMonth").textContent = "This month: " + fmt(tally(month));
    const names = [...new Set(sessions.map((s) => s.by || "Someone"))];
    const bits = names.map((n) => ({ n, s: streak(n) })).filter((x) => x.s >= 2);
    $("streaks").textContent = bits.length ? bits.map((x) => x.n + " · " + x.s + "-day streak").join("\n") : "";
    const monthName = now.toLocaleDateString([], { month: "long" });
    if (!month.length) {
      $("monthReview").textContent = monthName + " is quiet so far.";
      return;
    }
    const top = tally(month)[0];
    const temps = {};
    for (const s of month) {
      if (s.target_f == null) continue;
      temps[s.target_f] = (temps[s.target_f] || 0) + 1;
    }
    const usual = Object.entries(temps).sort((a, b) => b[1] - a[1])[0];
    let line = monthName + " · " + month.length + " session" + (month.length === 1 ? "" : "s") + ". Most steam: " + top[0] + ".";
    if (usual) line += " Usual target " + usual[0] + "°F.";
    $("monthReview").textContent = line;
  }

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
    w.addEventListener("scroll", () => {
      mark(Math.max(0, Math.min(values.length - 1, Math.round(w.scrollTop / h()))));
      clearTimeout(timer);
      timer = setTimeout(() => { readTimeWheels(); updateSchedPreview(); }, 160);
    }, { passive: true });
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

  // ---------------- push notifications
  const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);
  const standalone = window.navigator.standalone === true || window.matchMedia("(display-mode: standalone)").matches;

  function b64ToU8(b64) {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
  }

  async function setupPush() {
    const box = $("pushBox"), text = $("pushText"), btn = $("pushBtn");
    box.classList.add("hidden");
    if (!me.push_enabled) return;
    if (isIOS && !standalone) {
      text.textContent = "To get a notice when someone turns the sauna on: tap Share, then “Add to Home Screen”, and open Sauna from that icon. Needs iPhone iOS 16.4 or newer.";
      btn.classList.add("hidden");
      box.classList.remove("hidden");
      return;
    }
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

  paintCache();
  boot();
})();
