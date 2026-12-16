(() => {
  const $ = (id) => document.getElementById(id);
  const H = { "Content-Type": "application/json", "X-Sauna": "1" };
  let me = null, status = null, busy = false;
  let wheelValues = [];      // °F values, one per whole °C
  let wheelIndex = 0;        // currently shown
  let pendingTarget = null;  // °F the user picked, waiting to send
  let sendTimer = null, userScrolling = false, scrollTimer = null;
  let clockSkew = 0;

  const cToF = (c) => Math.round(c * 9 / 5 + 32);
  const fToC = (f) => Math.round((f - 32) * 5 / 9);

  async function api(path, opts = {}) {
    const r = await fetch(path, { credentials: "same-origin", ...opts });
    let data = {};
    try { data = await r.json(); } catch (e) {}
    if (r.status === 401 && path !== "/api/login") { show("login"); }
    return { ok: r.ok, status: r.status, data };
  }

  function show(id) {
    for (const s of ["login", "who", "main"]) $(s).classList.toggle("hidden", s !== id);
    if (id === "login") setTimeout(() => $("pin").focus(), 50);
  }

  function msg(text) { $("msg").textContent = text || ""; }

  // ---------------- boot
  async function boot() {
    const r = await api("/api/me");
    me = r.data;
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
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
    if (r.ok) { me.name = r.data.name; try { localStorage.setItem("saunaName", me.name); } catch (e) {} enterMain(); }
  }
  $("whoOtherBtn").onclick = () => { const v = $("whoOther").value.trim(); if (v) pickName(v); };

  // ---------------- main
  function enterMain() {
    show("main");
    $("whoami").textContent = me.name || "";
    $("demoTag").classList.toggle("hidden", !me.demo);
    refresh();
    loadSchedules();
    setupPush();
  }

  async function refresh() {
    if ($("main").classList.contains("hidden")) return;
    const r = await api("/api/status");
    if (r.ok) { status = r.data; render(); }
    else if (r.status !== 401) { msg(r.data.error || "Can't reach the sauna right now."); }
  }
  setInterval(() => { if (!busy) refresh(); }, 15000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

  function fmtTime(epoch) {
    return new Date(epoch * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function render() {
    if (!status) return;
    clockSkew = status.server_now - Date.now() / 1000;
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

    const p = $("power");
    p.classList.toggle("on", !!status.on);
    p.setAttribute("aria-pressed", status.on ? "true" : "false");
    $("powerLabel").textContent = status.on ? "Turn off" : "Turn on";

    buildWheel(status.min_f, status.max_f);
    if (pendingTarget == null && !userScrolling && status.target_f != null) {
      scrollToValue(status.target_f, false);
    }
    if (status.door_open && !status.on) msg("Door / safety switch is open. The sauna can't start until it's closed.");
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
    if (pendingTarget == null || busy) { if (busy) sendTimer = setTimeout(sendTarget, 500); return; }
    const f = pendingTarget;
    busy = true;
    msg("");
    const r = await api("/api/target", { method: "POST", headers: H, body: JSON.stringify({ temp_f: f }) });
    busy = false;
    pendingTarget = null;
    if (r.ok) { status = r.data; render(); }
    else { msg(r.data.error || r.data.detail || "Couldn't change the temperature."); refresh(); }
  }


  // ---------------- schedule
  let schedules = null;
  const pad = (n) => String(n).padStart(2, "0");
  function localInputValue(d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
  function dayTime(epoch) {
    const d = new Date(epoch * 1000);
    const today = new Date(); const tomorrow = new Date(Date.now() + 864e5);
    const same = (a, b) => a.toDateString() === b.toDateString();
    const day = same(d, today) ? "" : same(d, tomorrow) ? "Tomorrow " : d.toLocaleDateString([], { weekday: "short" }) + " ";
    return day + fmtTime(epoch);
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
  async function loadSchedules() {
    const r = await api("/api/schedules");
    if (r.ok) { schedules = r.data; renderSchedules(); }
  }
  function renderSchedules() {
    if (!schedules) return;
    const ul = $("schedList");
    ul.innerHTML = "";
    for (const x of schedules.upcoming) {
      const li = document.createElement("li");
      const left = document.createElement("div");
      left.innerHTML = "Hot by <b></b><span class=\"sub\"></span>";
      left.querySelector("b").textContent = dayTime(x.ready_at);
      left.querySelector(".sub").textContent = x.target_f + "°F · starts about " + fmtTime(x.start_at) + (x.by ? " · " + x.by : "");
      const b = document.createElement("button");
      b.className = "secondary"; b.type = "button"; b.textContent = "Cancel";
      b.onclick = async () => {
        b.disabled = true;
        await api("/api/schedules/" + x.id + "/cancel", { method: "POST", headers: H });
        loadSchedules();
      };
      li.append(left, b);
      ul.appendChild(li);
    }
    for (const x of schedules.recent || []) {
      if (x.status === "started" || x.status === "cancelled") continue;
      const li = document.createElement("li");
      li.className = "muted";
      li.textContent = dayTime(x.ready_at) + ": " + (x.note || x.status);
      ul.appendChild(li);
    }
    $("schedNote").textContent = schedules.storage === "memory" && schedules.upcoming.length
      ? "" : "";
  }
  $("schedAddBtn").onclick = () => {
    fillSchedTemps();
    const d = new Date(Date.now() + 2 * 3600e3);
    d.setMinutes(Math.ceil(d.getMinutes() / 5) * 5, 0, 0);
    $("schedTime").value = localInputValue(d);
    $("schedTime").min = localInputValue(new Date(Date.now() + 10 * 60e3));
    $("schedMsg").textContent = "";
    $("schedHint").textContent = "The sauna turns on early so it's hot by this time.";
    $("schedForm").classList.remove("hidden");
  };
  $("schedCancelBtn").onclick = () => $("schedForm").classList.add("hidden");
  $("schedSaveBtn").onclick = async () => {
    const v = $("schedTime").value;
    if (!v) { $("schedMsg").textContent = "Pick a time."; return; }
    const ready = new Date(v).getTime() / 1000;
    $("schedSaveBtn").disabled = true;
    const r = await api("/api/schedules", { method: "POST", headers: H,
      body: JSON.stringify({ ready_at: ready, target_f: Number($("schedTemp").value) }) });
    $("schedSaveBtn").disabled = false;
    if (!r.ok) { $("schedMsg").textContent = r.data.error || r.data.detail || "Couldn't save."; return; }
    $("schedForm").classList.add("hidden");
    loadSchedules();
  };
  setInterval(() => { if (!$("main").classList.contains("hidden")) loadSchedules(); }, 60000);

  // ---------------- power
  $("power").onclick = () => {
    if (!status || busy) return;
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
    if (r.ok) { status = r.data; render(); msg(r.data.warning || ""); }
    else msg(r.data.error || r.data.detail || "Something went wrong.");
  }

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

  boot();
})();
