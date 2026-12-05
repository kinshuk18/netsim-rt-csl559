/* Twin Stage: run controls, live stream, charts, timeline, chaos, inspector, phones QR. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => RT.esc(v);
  const disp = (id) => TwinView.disp(id);
  const nice = (text) => String(text || "").replace(/\bapp(\d+)\b/g, (_, n) => "app-" + (Number(n) + 1));

  const USERS = { refresh_s: 1.0, refresh_max: 20 };
  const PRESETS = {
    naive: { app: { servers: 1 }, lb: { algorithm: "round_robin" }, admission: { mode: "none" },
      inventory: { mode: "actor" }, gateway: { retry: "immediate", retry_max: 3, breaker: "off" },
      edge: { rate_limiter: "off" } },
    ours: { app: { servers: 3 }, lb: { algorithm: "p2c" }, admission: { mode: "st1" },
      inventory: { mode: "actor" }, gateway: { retry: "exp_jitter", breaker: "on" }, edge: { rate_limiter: "off" } },
  };
  const PRESET_LABEL = { naive: "Naive", ours: "Our design", custom: "Custom" };
  const ACTIVE = ["created", "running", "paused"];
  const REASON_COL = { server_queue_full: "#b91c1c", request_timeout: "#b45309", server_down: "#7f1d1d",
    payment_timeout: "#a16207", circuit_open: "#0f766e", rejected_busy: "#6b7280", rate_limited: "#1e40af",
    shed: "#0f1b3d", db_unavailable: "#4b5563", lb_down: "#991b1b", no_healthy_backend: "#92400e" };
  const MARK_CLASS = { kill_server: "bad", kill_lb: "bad", kill_db: "bad", gateway_outage: "bad", lb_remove: "bad",
    breaker_open: "warn", gateway_slowdown: "warn", traffic_spike: "warn", decline_payment: "warn",
    restore_server: "ok", restore_lb: "ok", restore_db: "ok", lb_restore: "ok", gateway_recovered: "ok",
    breaker_closed: "ok", sold_out: "brand", finished: "brand" };
  const INV_LABEL = { oversell: "oversell", double_booking: "double booking", confirm_without_payment: "confirm w/o pay",
    confirm_after_expiry: "confirm after expiry", unrefunded_late_payment: "unrefunded late pay",
    multiple_terminal: "multiple terminal", gateway_over_limit: "gateway over limit", leak_over_release: "leak over release",
    fifo_inversion: "FIFO inversion", db_unique_violation: "DB unique violation" };

  let token = RT.storeGet("rtbs_admin") || "";
  let isAdmin = false;
  let mode = "stage";
  let runId = null;
  let info = null;
  let es = null;
  let pollTimer = null;
  let state = "idle";
  let speed = 1;
  let last = null;
  let ended = false;
  let hist = null;
  let selNode = null;
  let selDot = null;
  let series = null;
  let lastChart = 0;
  let lastTl = 0;
  const timeline = new Map();
  const feedSeen = new Set();

  const view = TwinView.create($("tw-stage"), { onNode: openNode, onDot: openDot });
  window.__twinView = view;
  const empty = document.createElement("div");
  empty.className = "tw-empty";
  $("tw-stage").appendChild(empty);
  const insp = document.createElement("aside");
  insp.className = "tw-inspector hidden";
  insp.id = "tw-inspector";
  $("tw-stage").appendChild(insp);

  function msg(text, err) { const m = $("tw-msg"); m.textContent = text || ""; m.classList.toggle("err", !!err); }
  function errText(e) {
    const d = e && e.body && e.body.detail;
    if (Array.isArray(d)) return d.map((x) => `${(x.loc || []).filter((p) => p !== "body").join(".")}: ${x.msg}`).join("; ");
    return (e && e.message) || String(e);
  }
  function hdr() { return mode === "stage" ? { "X-Admin-Token": token } : { "X-User-Id": RT.userId() }; }
  function canControl() { return mode === "stage" ? isAdmin : !!(info && info.kind === "sandbox" && RT.storeGet("twin_sandbox") === runId); }

  // ------------------------------------------------------------------ config
  function buildConfig() {
    const p = $("tw-preset").value;
    let cfg;
    if (PRESETS[p]) cfg = JSON.parse(JSON.stringify(PRESETS[p]));
    else {
      cfg = { app: { servers: Number($("c-servers").value), shedding: $("c-shed").value },
        lb: { algorithm: $("c-lb").value }, admission: { mode: $("c-adm").value },
        inventory: { mode: $("c-inv").value }, gateway: { retry: $("c-retry").value, breaker: $("c-breaker").value },
        edge: { rate_limiter: $("c-rl").value } };
    }
    cfg.client = Object.assign({}, USERS);
    cfg.traffic = { source: $("tw-trace").value, surge: Number($("tw-surge").value) };
    return cfg;
  }
  function label() {
    const tr = $("tw-trace").value === "peak_day" ? "peak day" : "7-day window";
    return `${PRESET_LABEL[$("tw-preset").value]}, ${tr}, surge ${$("tw-surge").value}x`;
  }
  function applyPreset(cfg, src, surge) {
    // used by challenges: put a config into the Custom fields
    $("tw-preset").value = "custom";
    $("c-servers").value = String(cfg.app.servers);
    $("c-lb").value = cfg.lb.algorithm; $("c-adm").value = cfg.admission.mode; $("c-inv").value = cfg.inventory.mode;
    $("c-retry").value = cfg.gateway.retry; $("c-breaker").value = cfg.gateway.breaker;
    $("c-shed").value = (cfg.app.shedding || "off"); $("c-rl").value = (cfg.edge && cfg.edge.rate_limiter) || "off";
    if (src) $("tw-trace").value = src;
    if (surge) $("tw-surge").value = String(surge);
    syncCustom();
  }
  function syncCustom() { $("tw-custom").classList.toggle("hidden", $("tw-preset").value !== "custom"); }

  // ------------------------------------------------------------------ controls
  async function ctl(action, value) {
    const body = { action };
    if (value != null) body.value = value;
    return RT.api(`/api/twin/runs/${runId}/control`, { method: "POST", headers: hdr(), body: JSON.stringify(body) });
  }
  async function start() {
    if (!canStart()) {
      msg(mode === "stage" ? "Unlock with the admin token below to start the stage run." : "Cannot start.", true);
      return;
    }
    try {
      if (runId && ACTIVE.includes(state) && canControl()) { try { await ctl("stop"); } catch (e) { /* already over */ } }
      msg("Building the twin from the real trace ...");
      const body = { kind: mode, clock: "realtime", autostart: true, label: label(), config: buildConfig() };
      const r = await RT.api("/api/twin/runs", { method: "POST", headers: hdr(), body: JSON.stringify(body) });
      if (mode === "sandbox") RT.storeSet("twin_sandbox", r.run_id);
      const want = speed;                       // attach() resets speed to the new run's (1x)
      await attach(r.run_id);
      if (want !== 1) {
        try { await ctl("speed", want); speed = want; updateButtons(); } catch (e) { /* ignore */ }
      }
      msg(`Started: ${label()}. ${r.requests} real requests, ${r.seats} rooms.`);
    } catch (e) { msg("Error: " + errText(e), true); }
  }
  function canStart() { return mode === "stage" ? isAdmin : true; }
  async function control(action, value) {
    if (!runId) return;
    try { const c = await ctl(action, value); state = c.state; updateButtons(); }
    catch (e) { msg("Error: " + errText(e), true); }
  }

  function updateButtons() {
    const cc = canControl();
    const act = ACTIVE.includes(state);
    $("tw-start").disabled = !canStart();
    $("tw-start").textContent = runId && act ? "Restart" : "Start";
    $("tw-pause").disabled = !(cc && state === "running");
    $("tw-resume").disabled = !(cc && state === "paused");
    $("tw-step").disabled = !(cc && (state === "paused" || state === "created"));
    document.querySelectorAll("#tw-speed button").forEach((b) => {
      b.disabled = !!runId && act && !cc;
      b.classList.toggle("on", Number(b.dataset.speed) === speed);
    });
    document.querySelectorAll("#tw-chaos [data-chaos]").forEach((b) => { b.disabled = !(cc && act); });
    const a = $("tw-auth");
    if (mode === "stage") { a.textContent = isAdmin ? "presenter" : "viewer"; a.className = "tag " + (isAdmin ? "ok" : ""); }
    else { a.textContent = cc ? "owner" : "sandbox"; a.className = "tag " + (cc ? "ok" : ""); }
    $("tw-token-row").classList.toggle("hidden", mode !== "stage" || isAdmin);
    const p = $("tw-status");
    p.textContent = state;
    p.className = "pill " + (state === "running" ? "running" : state === "paused" ? "paused" : state === "failed" ? "bad" : "");
  }

  async function checkToken() {
    if (!token) { isAdmin = false; updateButtons(); return; }
    try { await RT.api("/api/live/admin/check", { method: "POST", headers: { "X-Admin-Token": token } }); isAdmin = true; }
    catch (e) { isAdmin = false; if (e.status === 403) msg("Wrong admin token.", true); }
    updateButtons();
  }

  // ------------------------------------------------------------------ attach / stream
  function resetSeries() {
    series = { t: [], offered: [], good: [], p99: [], err: {}, conf: [], left: [] };
    timeline.clear(); feedSeen.clear(); $("tw-feed").innerHTML = "";
    hist = null; ended = false; last = null; lastChart = 0;
    $("tw-scrub").classList.add("hidden"); $("tw-cursor").style.display = "none"; $("tw-readout").textContent = "";
  }
  function detach() {
    if (es) { es.close(); es = null; }
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  }
  async function attach(id) {
    detach();
    runId = id;
    resetSeries();
    view.clear();
    closeInsp();
    empty.style.display = "none";
    try {
      info = await RT.api(`/api/twin/runs/${id}`);
    } catch (e) { msg("Run not found: " + errText(e), true); runId = null; showEmpty(); return; }
    speed = info.clock.speed || 1;
    state = info.clock.state;
    buildServerChaos(info.config.app.servers);
    renderQr();
    try {
      const h = await RT.api(`/api/twin/runs/${id}/history`);
      backfill(h);
    } catch (e) { /* first seconds: nothing yet */ }
    updateButtons();
    openStream(id);
  }
  function openStream(id) {
    let fails = 0;
    if (!window.EventSource) { poll(id); return; }
    es = new EventSource(`/api/twin/runs/${id}/stream`);
    es.addEventListener("snapshot", (ev) => { fails = 0; if (runId === id) onSnap(JSON.parse(ev.data)); });
    es.addEventListener("end", () => { if (es) es.close(); es = null; if (runId === id) onEnd(); });
    es.onerror = () => {
      fails += 1;
      if (fails >= 4 && es) { es.close(); es = null; poll(id); }
    };
  }
  function poll(id) {
    if (runId !== id) return;
    fetch(`/api/twin/runs/${id}/snapshot`).then((r) => (r.ok ? r.json() : null)).then((s) => {
      if (!s || runId !== id) return;
      onSnap(s);
      if (!ACTIVE.includes(s.clock.state)) { onEnd(); return; }
      pollTimer = setTimeout(() => poll(id), 500);
    }).catch(() => { pollTimer = setTimeout(() => poll(id), 2000); });
  }

  function onSnap(s) {
    last = s;
    state = s.clock.state || state;
    speed = s.clock.speed || speed;
    view.update(s);
    view.setSpeed(speed);
    const c = s.clock;
    $("tw-clock").textContent = `t = ${c.t.toFixed(1)} s`;
    $("tw-clock").title = `${c.arrived} of ${c.total} real requests arrived; tick mean ${c.ticks && c.ticks.mean_ms} ms`;
    const h = s.humans || {};
    $("h-joined").textContent = h.joined || 0; $("h-conf").textContent = h.confirmed || 0; $("h-fail").textContent = h.failed || 0;
    renderInv(s.metrics.invariants);
    for (const e of s.timeline || []) if (!timeline.has(e.i)) { timeline.set(e.i, e); feed(e.t, nice(e.text), MARK_CLASS[e.kind] === "bad" ? "bad" : MARK_CLASS[e.kind] === "ok" ? "ok" : "warn", "tl" + e.i); }
    for (const e of s.ends || []) {
      const [t, rid, outcome, node, tag] = e;
      if (!tag) continue;
      const ok = outcome === "confirmed";
      feed(t, ok ? `${tag} confirmed` : `${tag} failed at ${disp(node)}: ${outcome}`, ok ? "ok" : "bad", "end" + rid);
    }
    pushSeries(s);
    const now = performance.now();
    if (now - lastTl > 500) { renderTimeline(); lastTl = now; }
    if (now - lastChart > 1000) { renderCharts(); lastChart = now; }
    if (selNode) renderNode();
    updateButtons();
  }
  function onEnd() {
    if (ended) return;
    ended = true;
    state = last ? last.clock.state : state;
    RT.api(`/api/twin/runs/${runId}`).then((i) => { state = i.clock.state; updateButtons(); }).catch(() => {});
    RT.api(`/api/twin/runs/${runId}/history`).then((h) => { hist = h; for (const e of h.timeline) timeline.set(e.i, e); setupScrub(); renderTimeline(); })
      .catch(() => {});
    updateButtons();
    if (window.TwinChallenges) window.TwinChallenges.onRunEnd(runId);
  }

  // ------------------------------------------------------------------ series and charts
  function pushSeries(s) {
    const t = Math.floor(s.clock.t);
    if (series.t.length && series.t[series.t.length - 1] >= t) return;
    const m = s.metrics;
    const cl = s.nodes.find((n) => n.id === "clients");
    series.t.push(t);
    series.offered.push(+m.offered_rps.toFixed(2));
    series.good.push(+m.goodput_calls_per_s.toFixed(2));
    series.p99.push(cl && cl.p99 != null ? +cl.p99.toFixed(3) : null);
    const idx = series.t.length - 1;
    for (const [r, v] of Object.entries(m.error_pct || {})) {
      if (!series.err[r]) series.err[r] = new Array(idx).fill(0);
    }
    for (const r of Object.keys(series.err)) series.err[r].push((m.error_pct || {})[r] || 0);
    series.conf.push(m.confirmed);
    series.left.push(m.seats_left);
  }
  function backfill(h) {
    if (!h || !h.t) return;
    for (const e of h.timeline || []) timeline.set(e.i, e);
    const n = h.t.length;
    let conf = 0;
    for (let i = 0; i < n; i++) {
      const lo = Math.max(0, i - 9);
      let off = 0, ok = 0, errs = {};
      for (let j = lo; j <= i; j++) {
        off += h.offered[j]; ok += h.ok_calls[j];
        for (const [r, v] of Object.entries(h.errors[j])) errs[r] = (errs[r] || 0) + v;
      }
      const span = i - lo + 1;
      const calls = ok + Object.values(errs).reduce((a, b) => a + b, 0);
      series.t.push(h.t[i] + 1);
      series.offered.push(+(off / span).toFixed(2));
      series.good.push(+(ok / span).toFixed(2));
      series.p99.push(h.p99[i]);
      for (const r of Object.keys(errs)) if (!series.err[r]) series.err[r] = new Array(i).fill(0);
      for (const r of Object.keys(series.err)) series.err[r].push(calls ? +(100 * (errs[r] || 0) / calls).toFixed(3) : 0);
      conf += h.confirmed[i];
      series.conf.push(conf);
      series.left.push(h.seats_left[i]);
    }
  }
  const grid = { left: 40, right: 10, top: 22, bottom: 22 };
  const xa = () => ({ type: "value", min: "dataMin", axisLabel: { fontSize: 10 }, splitLine: { show: false } });
  function cursorLine(x) { return x == null ? undefined : { silent: true, symbol: "none", lineStyle: { color: "#111827", type: "solid" }, label: { show: false }, data: [{ xAxis: x }] }; }
  function renderCharts(cursor) {
    if (!series || !series.t.length) return;
    const zip = (a) => series.t.map((t, i) => [t, a[i]]);
    const base = { animation: false, grid, tooltip: { trigger: "axis" }, legend: { top: 0, right: 0, itemWidth: 10, itemHeight: 6, textStyle: { fontSize: 10 } } };
    RT.chart("ch-load", Object.assign({}, base, { xAxis: xa(), yAxis: { type: "value", axisLabel: { fontSize: 10 } },
      series: [{ name: "offered", type: "line", showSymbol: false, data: zip(series.offered), color: "#6b7280", markLine: cursorLine(cursor) },
        { name: "goodput", type: "line", showSymbol: false, data: zip(series.good), color: "#15803d" }] }));
    RT.chart("ch-p99", Object.assign({}, base, { legend: { show: false }, xAxis: xa(), yAxis: { type: "value", axisLabel: { fontSize: 10, formatter: (v) => v + " s" } },
      series: [{ name: "p99", type: "line", showSymbol: false, data: zip(series.p99), color: "#1e40af",
        markLine: { silent: true, symbol: "none", lineStyle: { color: "#b91c1c", type: "dashed" }, label: { formatter: "goal 2 s", fontSize: 10 },
          data: [{ yAxis: 2 }].concat(cursor != null ? [{ xAxis: cursor, lineStyle: { color: "#111827", type: "solid" }, label: { show: false } }] : []) } }] }));
    const reasons = Object.keys(series.err).filter((r) => series.err[r].some((v) => v > 0)).slice(0, 6);
    RT.chart("ch-err", Object.assign({}, base, { xAxis: xa(), yAxis: { type: "value", axisLabel: { fontSize: 10, formatter: (v) => v + "%" } },
      series: (reasons.length ? reasons : ["no errors"]).map((r, i) => ({ name: r, type: "line", showSymbol: false,
        color: REASON_COL[r] || "#6b7280", data: reasons.length ? zip(series.err[r]) : zip(series.t.map(() => 0)),
        markLine: i === 0 ? { silent: true, symbol: "none", lineStyle: { color: "#b91c1c", type: "dashed" }, label: { formatter: "goal 1 %", fontSize: 10 },
          data: [{ yAxis: 1 }].concat(cursor != null ? [{ xAxis: cursor, lineStyle: { color: "#111827", type: "solid" }, label: { show: false } }] : []) } : undefined })) }));
    RT.chart("ch-seats", Object.assign({}, base, { xAxis: xa(), yAxis: { type: "value", axisLabel: { fontSize: 10 } },
      series: [{ name: "confirmed", type: "line", showSymbol: false, data: zip(series.conf), color: "#15803d", markLine: cursorLine(cursor) },
        { name: "left", type: "line", showSymbol: false, data: zip(series.left), color: "#1e40af" }] }));
    renderBusy(cursor);
  }
  function renderBusy(cursorIdx) {
    let rows;
    if (hist && cursorIdx != null) {
      const i = hist.t.indexOf(cursorIdx - 1);
      rows = Object.entries(hist.util).map(([k, v]) => [k, i >= 0 ? v[i] : 0]);
    } else if (last) rows = last.nodes.filter((n) => n.util > 0).map((n) => [n.id, n.util]);
    else rows = [];
    rows = rows.filter((r) => r[1] > 0).sort((a, b) => b[1] - a[1]).slice(0, 6).reverse();
    RT.chart("ch-busy", { animation: false, grid: { left: 92, right: 30, top: 4, bottom: 18 },
      xAxis: { type: "value", max: 1, axisLabel: { fontSize: 10, formatter: (v) => Math.round(v * 100) + "%" } },
      yAxis: { type: "category", data: rows.map((r) => disp(r[0])), axisLabel: { fontSize: 10 } },
      series: [{ type: "bar", barWidth: 10, label: { show: true, position: "right", fontSize: 10, formatter: (p) => Math.round(p.value * 100) + "%" },
        data: rows.map((r) => ({ value: Math.min(1, +r[1].toFixed(3)), itemStyle: { color: r[1] >= 0.95 ? "#b91c1c" : r[1] >= 0.8 ? "#b45309" : "#15803d" } })) }] });
  }
  function renderInv(inv) {
    const host = $("tw-inv");
    const keys = Object.keys(inv || {});
    if (host.children.length !== keys.length) {
      host.innerHTML = keys.map((k) => `<div data-inv="${k}"><span>${esc(INV_LABEL[k] || k)}</span><b>0</b></div>`).join("");
    }
    for (const k of keys) {
      const el = host.querySelector(`[data-inv="${k}"]`);
      el.classList.toggle("bad", inv[k] > 0);
      el.querySelector("b").textContent = inv[k];
    }
  }

  // ------------------------------------------------------------------ timeline and feed
  function tEnd() {
    if (hist && hist.t.length) return hist.t[hist.t.length - 1] + 1;
    return Math.max(10, last ? last.clock.t : 10);
  }
  function renderTimeline() {
    const T = tEnd();
    const track = $("tw-track");
    track.querySelectorAll(".tw-mark").forEach((el) => el.remove());
    $("tw-prog").style.width = Math.min(100, (last ? last.clock.t : 0) / T * 100) + "%";
    for (const e of timeline.values()) {
      const el = document.createElement("div");
      el.className = "tw-mark " + (MARK_CLASS[e.kind] || "");
      el.dataset.kind = e.kind;
      el.style.left = Math.min(100, (e.t / T) * 100) + "%";
      el.title = `t = ${e.t.toFixed(1)} s: ${nice(e.text)}`;
      track.appendChild(el);
    }
    $("tw-tl-end").textContent = `${T.toFixed(0)} s` + (ended ? " (finished: drag to scrub)" : "");
  }
  function feed(t, text, cls, key) {
    if (feedSeen.has(key)) return;
    feedSeen.add(key);
    const li = document.createElement("li");
    li.className = cls || "";
    li.innerHTML = `<span class="t">${Number(t).toFixed(1)} s</span><span class="x">${esc(text)}</span>`;
    const ul = $("tw-feed");
    ul.insertBefore(li, ul.firstChild);
    while (ul.children.length > 80) ul.removeChild(ul.lastChild);
  }
  function setupScrub() {
    if (!hist || !hist.t.length) return;
    // rebuild the charts from the per-second history (10 s window, same as live)
    series = { t: [], offered: [], good: [], p99: [], err: {}, conf: [], left: [] };
    backfill(hist);
    const sc = $("tw-scrub");
    sc.min = String(series.t[0]); sc.max = String(series.t[series.t.length - 1]); sc.value = sc.max;
    sc.classList.remove("hidden");
    renderCharts();
  }
  function scrubTo(x) {
    const i = series.t.indexOf(x);
    if (i < 0) return;
    const T = tEnd();
    const cur = $("tw-cursor");
    cur.style.display = "block";
    cur.style.left = (x / T * 100) + "%";
    const errs = Object.entries(series.err).map(([r, v]) => [r, v[i]]).filter((r) => r[1] > 0).sort((a, b) => b[1] - a[1]);
    $("tw-readout").textContent = `t = ${x} s: offered ${series.offered[i]}/s, goodput ${series.good[i]}/s, ` +
      `p99 ${series.p99[i] == null ? "–" : series.p99[i] + " s"}, errors ${errs.length ? errs.map((r) => r[0] + " " + r[1].toFixed(1) + "%").join(", ") : "0 %"}, ` +
      `rooms left ${series.left[i]}`;
    renderCharts(x);
  }

  // ------------------------------------------------------------------ chaos
  function buildServerChaos(n) {
    const host = $("tw-chaos-servers");
    let html = "";
    for (let i = 0; i < n; i++) {
      html += `<button class="btn danger" data-chaos="kill_server" data-i="${i}">Kill app-${i + 1}</button>` +
        `<button class="btn secondary" data-chaos="restore_server" data-i="${i}">Restore app-${i + 1}</button>`;
    }
    host.innerHTML = html;
    host.querySelectorAll("[data-chaos]").forEach(bindChaos);
    updateButtons();
  }
  function num(id, lo, hi) { const v = Number($(id).value); return Math.max(lo, Math.min(hi, Number.isFinite(v) ? v : lo)); }
  function chaosArgs(b) {
    const a = b.dataset.chaos;
    if (a === "kill_server" || a === "restore_server") return { i: Number(b.dataset.i) };
    if (a === "gateway_outage") return { duration_s: num("ch-out-s", 1, 600) };
    if (a === "gateway_slowdown") return { factor: num("ch-slow-f", 1, 100), duration_s: num("ch-slow-s", 1, 600) };
    if (a === "traffic_spike") return { factor: num("ch-spike-f", 1, 10), duration_s: num("ch-spike-s", 1, 600) };
    return {};
  }
  async function chaos(action, args) {
    try {
      const r = await RT.api(`/api/twin/runs/${runId}/chaos`, { method: "POST", headers: hdr(), body: JSON.stringify({ action, args }) });
      msg(`Chaos at t = ${r.at_s.toFixed(1)} s: ${action}`);
    } catch (e) { msg("Error: " + errText(e), true); }
  }
  function bindChaos(b) { b.onclick = () => chaos(b.dataset.chaos, chaosArgs(b)); }

  // ------------------------------------------------------------------ inspector
  function closeInsp() { insp.classList.add("hidden"); selNode = null; selDot = null; view.select(null); }
  function openNode(id) { selNode = id; selDot = null; view.select(id); renderNode(); }
  const row = (k, v) => `<tr><td>${esc(k)}</td><td class="r">${esc(v)}</td></tr>`;
  function cfgRows(id) {
    if (!info) return "";
    const c = info.config;
    if (/^app/.test(id)) return row("worker slots", c.app.slots) + row("queue capacity", c.app.queue_cap) +
      row("service time (modelled)", `${c.app.service_dist} mean ${c.app.service_mean_ms} ms, cv ${c.app.service_cv}`) +
      row("request timeout", c.app.request_timeout_s + " s") + row("load shedding", c.app.shedding);
    if (id === "lb") return row("algorithm", c.lb.algorithm) + row("health check every", c.lb.health_interval_s + " s") + row("removed after", c.lb.unhealthy_after + " missed checks");
    if (id === "edge") return row("rate limiter", c.edge.rate_limiter) + row("burst / refill", `${c.edge.burst} / ${c.edge.refill_per_s} per s`);
    if (id === "sale") return row("admission", c.admission.mode) + row("rooms", info.seats) + row("hold", c.sale.hold_s + " s") +
      row("payment sessions G", c.gateway.G) + row("inventory", c.inventory.mode);
    if (id === "gateway") return row("latency (modelled)", `lognormal mean ${c.gateway.latency_mean_s} s, cv ${c.gateway.latency_cv}`) +
      row("timeout", c.gateway.timeout_s + " s") + row("provider slots", c.gateway.provider_slots == null ? "unlimited" : c.gateway.provider_slots) +
      row("retries", `${c.gateway.retry} (max ${c.gateway.retry_max})`) + row("circuit breaker", c.gateway.breaker);
    if (id === "db") return row("write latency (modelled)", c.db.write_mean_ms + " ms") + row("read latency (modelled)", c.db.read_mean_ms + " ms");
    if (id === "clients") return row("trace (real)", c.traffic.source) + row("surge", c.traffic.surge + "x") + row("requests", info.requests) +
      row("refresh when turned away (modelled)", c.client.refresh_s ? `every ~${c.client.refresh_s} s, at most ${c.client.refresh_max}` : "off");
    if (id === "audit") return row("checks", "10 invariants") + row("source", "ledger independent of the sale");
    return "";
  }
  function renderNode() {
    if (!last || !selNode) return;
    const n = last.nodes.find((x) => x.id === selNode);
    if (!n) return;
    const drops = Object.entries(n.drops || {}).map(([r, v]) => `${r} ${v}`).join(", ") || "none";
    let live = row("arrivals", `${n.arrivals_per_s}/s`) + row("completions", `${n.completions_per_s}/s`) +
      row("queue", n.queue_cap ? `${n.queue}/${n.queue_cap}` : n.queue) + row("busy", n.slots ? `${n.busy}/${n.slots}` : n.busy) +
      row("utilisation", Math.round((n.util || 0) * 100) + "%") +
      row("latency p50 / p95 / p99", [n.p50, n.p95, n.p99].map((v) => (v == null ? "–" : (v * 1000).toFixed(1))).join(" / ") + " ms") +
      row("dropped (10 s)", drops);
    if (n.id === "audit") live = Object.entries(last.metrics.invariants).map(([k, v]) => row(INV_LABEL[k] || k, v)).join("");
    let little = "";
    if (n.little) {
      const lw = n.little.lambda * n.little.W;
      const err = n.little.L > 0 ? Math.abs(n.little.L - lw) / n.little.L * 100 : 0;
      little = `<h4>Little's law (since start)</h4><table>${row("L, mean requests in server", n.little.L.toFixed(3))}` +
        `${row("lambda, completions/s", n.little.lambda.toFixed(2))}${row("W, mean time in server", (n.little.W * 1000).toFixed(2) + " ms")}` +
        `${row("lambda x W", lw.toFixed(3))}${row("difference", err.toFixed(2) + " %")}</table>`;
    }
    insp.innerHTML = `<h3><span>${esc(disp(n.id))} <span class="tag ${n.status === "Healthy" ? "ok" : n.status === "Degraded" ? "held" : "bad"}">${esc(n.status)}</span></span>` +
      `<button class="x" id="insp-close" aria-label="Close">Close</button></h3>` +
      `<div class="muted">${esc(TwinView.subtitle(n))}</div>` +
      `<h4>Configuration</h4><table>${cfgRows(n.id)}</table><h4>Live (10 s window)</h4><table>${live}</table>${little}`;
    insp.classList.remove("hidden");
    $("insp-close").onclick = closeInsp;
  }
  async function openDot(d) {
    selNode = null; view.select(null);
    selDot = d;
    try {
      const r = await RT.api(`/api/twin/runs/${runId}/request/${d.id}`);
      const name = r.tag ? `Phone ${r.tag}` : `Request ${r.id}`;
      const path = (r.trace || []).slice(-40).map((x) => `<li><span class="mono">${Number(x[0]).toFixed(3)}</span> ${esc(disp(x[1]))}: ${esc(nice(x[2]))}</li>`).join("");
      const alive = !r.outcome;
      const decl = alive && canControl() ? `<button class="btn danger" id="dot-decline">Decline this payment</button>` : "";
      insp.innerHTML = `<h3><span>${esc(name)}</span><button class="x" id="insp-close">Close</button></h3>` +
        `<table>${row("source", r.human ? "phone (person in the room)" : "real trace request")}` +
        `${row("arrived", r.t0.toFixed(2) + " s")}${row("phase", r.phase)}${row("outcome", r.outcome || "in progress")}` +
        `${r.outcome && r.outcome !== "confirmed" ? row("failed at", disp(r.fail_node || "")) : ""}` +
        `${row("payment in trace", r.pay_ok_in_trace ? "pays" : "cancels (declined)")}${row("routed to", r.route ? disp(r.route) : "–")}</table>` +
        `${decl}<h4>Path (sim seconds)</h4><ol>${path || "<li>not sampled</li>"}</ol>`;
      insp.classList.remove("hidden");
      $("insp-close").onclick = closeInsp;
      const b = $("dot-decline");
      if (b) b.onclick = async () => { await chaos("decline_payment", { rid: r.id }); b.disabled = true; b.textContent = "Will be declined"; };
    } catch (e) { msg("Error: " + errText(e), true); }
  }

  // ------------------------------------------------------------------ QR
  function joinUrl() { return `${location.origin}/twin-join.html?run=${runId}`; }
  function renderQr() {
    const small = $("tw-qr-small");
    if (mode !== "stage" || !runId || !window.QR) { small.classList.add("hidden"); return; }
    small.innerHTML = QR.svg(joinUrl(), 76);
    small.classList.remove("hidden");
  }
  function toggleBigQr() {
    const old = document.querySelector(".tw-qr-big");
    if (old) { old.remove(); return; }
    if (!runId || mode !== "stage") return;
    const d = document.createElement("div");
    d.className = "tw-qr-big";
    d.innerHTML = `<div style="font-size:22px;font-weight:700">Join the twin from your phone</div>` +
      `<div class="qr-box">${QR.svg(joinUrl(), Math.min(360, $("tw-stage").clientHeight - 140))}</div>` +
      `<div class="u">${esc(joinUrl())}</div><div>Campus network only. Click to close.</div>`;
    d.onclick = toggleBigQr;
    $("tw-stage").appendChild(d);
  }

  // ------------------------------------------------------------------ mode
  function showEmpty() {
    empty.style.display = "flex";
    empty.innerHTML = mode === "stage"
      ? "<p>No stage run yet. The presenter unlocks with the admin token, picks a design and presses Start. Or choose <b>Start my own sandbox</b> to run the twin yourself.</p>"
      : "<p>Your sandbox: pick a design, trace and surge, then press Start. Only this browser controls it.</p>";
    $("tw-clock").textContent = "t = 0.0 s";
    state = "idle";
    updateButtons();
  }
  async function enterMode(m) {
    mode = m;
    detach(); runId = null; info = null; view.clear(); closeInsp(); resetSeries();
    const old = document.querySelector(".tw-qr-big"); if (old) old.remove();
    renderQr();
    if (m === "stage") {
      try {
        const s = await RT.api("/api/twin/stage");
        if (s.run_id) { await attach(s.run_id); return; }
      } catch (e) { /* ignore */ }
    } else {
      const sid = RT.storeGet("twin_sandbox");
      if (sid) {
        try { await RT.api(`/api/twin/runs/${sid}`); await attach(sid); return; } catch (e) { /* expired */ }
      }
    }
    showEmpty();
  }
  async function watchStage() {
    if (mode === "stage") {
      try {
        const s = await RT.api("/api/twin/stage");
        if (s.run_id && s.run_id !== runId && (!runId || !ACTIVE.includes(state) || s.state !== "finished")) await attach(s.run_id);
      } catch (e) { /* ignore */ }
    }
    setTimeout(watchStage, 4000);
  }

  // ------------------------------------------------------------------ wire up
  $("tw-run").onchange = () => enterMode($("tw-run").value);
  $("tw-preset").onchange = syncCustom;
  $("tw-start").onclick = start;
  $("tw-pause").onclick = () => control("pause");
  $("tw-resume").onclick = () => control("resume");
  $("tw-step").onclick = () => control("step", 1);
  document.querySelectorAll("#tw-speed button").forEach((b) => {
    b.onclick = () => {
      speed = Number(b.dataset.speed);
      updateButtons();
      if (runId && ACTIVE.includes(state)) control("speed", speed);
    };
  });
  document.querySelectorAll("#tw-chaos .tw-chaos-grid [data-chaos], #tw-chaos .tw-chaos-row [data-chaos]").forEach(bindChaos);
  $("tw-token").value = token;
  $("tw-token-btn").onclick = () => { token = $("tw-token").value.trim(); RT.storeSet("rtbs_admin", token); checkToken(); };
  $("tw-qr-small").onclick = toggleBigQr;
  $("tw-scrub").oninput = () => scrubTo(Number($("tw-scrub").value));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeInsp(); const q = document.querySelector(".tw-qr-big"); if (q) q.remove(); }
  });
  const qp = new URLSearchParams(location.search);
  if (qp.get("mode") === "sandbox") $("tw-run").value = "sandbox";

  window.TwinStage = { buildConfig, applyPreset, label, PRESETS, USERS, get runId() { return runId; }, get mode() { return mode; },
    get canControl() { return canControl(); }, hdr, attach, start, setMode: (m) => { $("tw-run").value = m; return enterMode(m); } };

  syncCustom();
  checkToken().then(() => enterMode($("tw-run").value)).then(watchStage);
})();
