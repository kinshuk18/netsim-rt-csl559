/* Control Room: live KPIs, charts (1 Hz), consistency panel, sale admin, replay. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  let token = RT.storeGet("rtbs_admin") || "";
  let saleId = null;     // sale being shown (null = follow current)
  let follow = true;
  let src = null;
  let seats = new Map();
  let series = [];
  let lastSaleId = null;

  const INV_LABEL = {
    oversell: "Oversold seats",
    double_booking: "Double bookings",
    confirm_without_payment: "Confirm without exactly 1 payment",
    confirm_after_expiry: "Confirm after hold expiry",
    unrefunded_late_payment: "Late payment not refunded",
    multiple_terminal: "Ticket with 2 outcomes",
    gateway_over_limit: "Gateways over limit G",
    leak_over_release: "Leaky bucket over release",
    fifo_inversion: "FIFO inversions",
    db_unique_violation: "DB UNIQUE violations",
  };

  function hdr() { return { "X-Admin-Token": token }; }

  /* FastAPI validation errors carry a list in `detail`: show "field: message" for each. */
  function errText(e) {
    const d = e.body && e.body.detail;
    if (!Array.isArray(d)) return e.message;
    return d.map((x) => `${(x.loc || []).filter((p) => p !== "body").join(".") || "request"}: ${x.msg}`).join("; ");
  }

  async function checkToken() {
    if (!token) { setAuth(false); return; }
    try { await RT.api("/api/live/admin/check", { method: "POST", headers: hdr() }); setAuth(true); }
    catch (e) { setAuth(false, e.status === 403 ? "wrong token" : "locked"); }
  }
  function setAuth(ok, msg) {
    $("auth-state").textContent = ok ? "admin unlocked" : (msg || "locked");
    $("auth-state").className = "tag " + (ok ? "ok" : "held");
    document.querySelectorAll(".admin-only button").forEach((b) => { b.disabled = !ok; });
    const wasLocked = document.body.classList.contains("locked");
    document.body.classList.toggle("locked", !ok);
    if (ok && wasLocked) window.dispatchEvent(new Event("resize"));   // charts drawn while hidden
  }

  async function loadSales() {
    try {
      const d = await RT.api("/api/live/sales");
      const opts = ['<option value="">Follow current sale</option>'].concat(
        d.sales.filter((s) => s.loaded).map((s) =>
          `<option value="${s.sale_id}">${s.sale_id} · ${RT.esc(s.name)} · ${s.mode} · ${s.status}</option>`));
      const sel = $("sale-select");
      const v = sel.value;
      sel.innerHTML = opts.join("");
      sel.value = v;
    } catch (e) { /* ignore */ }
  }

  function connect() {
    if (src) src.close();
    const q = follow || !saleId ? "" : "?sale_id=" + encodeURIComponent(saleId);
    const poll = follow || !saleId ? "/api/live/current" : `/api/live/sales/${saleId}`;
    src = RT.liveSource("/api/live/stream" + q, "sale", onSale, poll, 1000);
  }

  async function onSale(s) {
    if (!s || !s.sale_id) { $("sale-title").textContent = "No sale yet — create one below"; return; }
    if (s.sale_id !== lastSaleId) {
      lastSaleId = s.sale_id;
      seats = new Map();
      try { series = (await RT.api(`/api/live/sales/${s.sale_id}/series`)).series || []; } catch (e) { series = []; }
      loadSales();
    }
    if (s.seats) { seats = new Map(); s.seats.forEach(([id, tier, st]) => seats.set(id, st)); }
    (s.seat_diff || []).forEach(([id, st]) => seats.set(id, st));
    if (s.sample && (!series.length || series[series.length - 1].t < s.sample.t)) series.push(s.sample);
    render(s);
  }

  function render(s) {
    const k = s.kpi;
    $("sale-kicker").textContent = `${s.sale_id} · ${RT.MODE_LABEL[s.mode] || s.mode} · ${s.status} · t=${RT.fmt(s.t_rel, 0)} s` +
      (s.source && s.source !== "human" ? " · " + s.source : "");
    $("sale-title").textContent = `${RT.saleName(s.name)} · ${s.hotel}`;
    $("dl-events").href = `/api/live/sales/${s.sale_id}/events.csv`;
    $("dl-requests").href = `/api/live/sales/${s.sale_id}/requests.csv`;
    $("to-analysis").href = `analysis.html?sale=${s.sale_id}`;
    const items = [
      ["Requests", k.requests], ["Queue", k.queue], ["Held", k.held], ["Sold", `${k.sold}/${k.seats}`],
      ["Available", k.available], ["Gateways busy", `${k.gateways_busy}/${k.gateways}`],
      ["Wait p50 (s)", RT.fmt(k.wait_p50, 1)], ["Wait p95 (s)", RT.fmt(k.wait_p95, 1)], ["Wait p99 (s)", RT.fmt(k.wait_p99, 1)],
      ["Confirms/s (10 s)", RT.fmt(k.throughput, 2)], ["Arrivals/s (10 s)", RT.fmt(k.arrival_rate, 2)],
      ["Pay ok / fail", `${k.pay_ok} / ${k.pay_fail}`], ["Expired", k.expired], ["Refunds", k.refunds],
      ["Rejected busy", k.reject_busy], ["Rejected sold-out", k.reject_sold_out],
    ];
    if (s.mode === "leaky_bucket") items.splice(5, 0, ["Released", k.released]);
    $("kpis").innerHTML = items.map(([l, v]) => `<div class="kpi"><div class="v">${v}</div><div class="l">${l}</div></div>`).join("");
    const attempts = (k.pay_ok || 0) + (k.pay_fail || 0);
    const primary = [
      ["Queue length", k.queue, ""], ["Active holds", k.held, ""],
      ["Confirmed / capacity", `${k.sold}<span class="u">/ ${k.seats}</span>`, ""],
      ["Payment success", attempts ? RT.fmt(100 * k.pay_ok / attempts, 0) : "–", attempts ? "%" : ""],
      ["p95 wait", RT.fmt(k.wait_p95, 1), "s"], ["Throughput", RT.fmt(k.throughput, 2), "/s"],
    ];
    $("kpi-primary").innerHTML = primary.map(([l, v, u]) =>
      `<div class="kpi"><div class="v">${v}${u ? `<span class="u">${u}</span>` : ""}</div><div class="l">${l}</div></div>`).join("");
    document.querySelectorAll(".src-cap").forEach((el) => { el.textContent = `Source: live event log, sale ${s.sale_id}. x axis: seconds since the sale opened.`; });
    const v = s.violations || {};
    $("consistency").innerHTML = Object.keys(INV_LABEL).map((key) =>
      `<tr class="inv${v[key] ? " bad" : ""}"><td>${INV_LABEL[key]}</td><td class="r">${v[key] || 0}</td>
        <td class="status"><span class="dot ${v[key] ? "bad" : "ok"}"></span>${v[key] ? "VIOLATION" : "OK"}</td></tr>`).join("");
    renderCharts(s);
    renderMap();
  }

  function renderCharts(s) {
    // The server keeps sampling after a sale ends: stop the lines and the x-axis at its end time (t_rel).
    const end = s.status === "ended" ? s.t_rel : null;
    const shown = end == null ? series : series.filter((x) => x.t <= end);
    const line = (name, key, color, area) => ({ name, type: "line", showSymbol: false, data: shown.map((x) => [x.t, x[key]]),
      lineStyle: { width: 2, color }, itemStyle: { color }, areaStyle: area ? { opacity: 0.12, color } : undefined, step: "end" });
    const base = { animation: false, grid: { left: 52, right: 16, top: 34, bottom: 40 }, tooltip: { trigger: "axis" },
      legend: { top: 0 },
      xAxis: Object.assign({ type: "value", name: "time (s)", nameLocation: "middle", nameGap: 26, min: 0,
        max: end == null ? null : Math.ceil(end) }, RT.baseAxis),
      yAxis: Object.assign({ type: "value", name: "rooms / requests" }, RT.baseAxis) };
    RT.chart("ch-queue", Object.assign({}, base, { series: [
      line("queue", "queue", RT.C.brand, true), line("held", "held", RT.C.held), line("sold", "sold", RT.C.ok),
      line("available", "available", RT.C.na)] }));
    RT.chart("ch-rate", Object.assign({}, base, {
      yAxis: Object.assign({ type: "value", name: "per second" }, RT.baseAxis),
      series: [line("arrivals/s", "arrival_rate", RT.C.brand, true), line("confirms/s", "throughput", RT.C.ok, true)] }));
    RT.chart("ch-gw", Object.assign({}, base, {
      yAxis: Object.assign({ type: "value", name: "gateways", max: s.params.gateways }, RT.baseAxis),
      series: [line(`busy (G=${s.params.gateways})`, "busy", RT.MODE_COLOR.payment_queue, true)] }));
  }

  function renderMap() {
    const html = [];
    seats.forEach((st, id) => html.push(`<div class="seat${st !== "available" ? " " + st : ""}" title="${id}"></div>`));
    $("seatmap").innerHTML = html.join("");
  }

  async function createSale() {
    const num = (id) => { const v = $(id).value; return v === "" ? null : Number(v); };
    const body = {
      name: $("f-name").value || "Live demo", mode: $("f-mode").value, hotel: $("f-hotel").value,
      seats: num("f-seats"), gateways: num("f-g"), leak_dt_s: num("f-dt"), hold_timeout_s: num("f-hold"),
      max_attempts: num("f-att"), pay_mean_s: num("f-pm"), pay_cv: num("f-cv"), fail_rate: num("f-fr") || 0,
      source: "human", autostart: true,
    };
    if (num("f-k")) body.leak_k = num("f-k");
    try {
      const s = await RT.api("/api/live/sales", { method: "POST", headers: hdr(), body: JSON.stringify(body) });
      $("admin-msg").textContent = "Started " + s.sale_id + ". Book page now shows it.";
      $("sale-select").value = ""; follow = true; connect();
    } catch (e) { $("admin-msg").textContent = "Error: " + errText(e); }
  }

  async function stopSale() {
    if (!lastSaleId) return;
    try {
      await RT.api(`/api/live/sales/${lastSaleId}/stop`, { method: "POST", headers: hdr() });
      $("admin-msg").textContent = "Stopped " + lastSaleId;
    } catch (e) { $("admin-msg").textContent = "Error: " + errText(e); }
  }

  const surgeComp = () => 150 / Number($("r-surge").value);
  /* "Compress to (s)" follows the surge; a value typed there replaces the surge. */
  const customComp = () => Number($("r-comp").value) !== surgeComp();

  async function replay() {
    const body = { source: $("r-src").value, mode: $("r-mode").value, gateways: Number($("r-g").value) };
    if (customComp()) body.compress_s = Number($("r-comp").value);
    else body.surge = Number($("r-surge").value);
    if ($("r-seats").value) body.seats = Number($("r-seats").value);
    try {
      await RT.api("/api/live/replay", { method: "POST", headers: hdr(), body: JSON.stringify(body) });
      $("replay-msg").textContent = "Replay started — the new sale becomes current in a moment.";
      setTimeout(() => { $("sale-select").value = ""; follow = true; connect(); }, 2500);
    } catch (e) { $("replay-msg").textContent = "Error: " + errText(e); }
  }

  async function pollReplay() {
    try {
      const d = await RT.api("/api/live/replay/status");
      $("replay-log").textContent = d.log_tail || "";
      if (d.running) $("replay-msg").textContent = "Replay running…";
      const m = (d.log_tail || "").match(/done=(\d+)\/(\d+)(?![\s\S]*done=)/);
      $("replay-meter").classList.toggle("hidden", !m);
      if (m) $("replay-bar").style.width = (100 * Number(m[1]) / Number(m[2])) + "%";
    } catch (e) { /* ignore */ }
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("token").value = token;
    $("token-btn").onclick = () => { token = $("token").value.trim(); RT.storeSet("rtbs_admin", token); checkToken(); };
    $("create-btn").onclick = createSale;
    $("stop-btn").onclick = stopSale;
    $("replay-btn").onclick = () => { $("replay-confirm").classList.add("hidden"); replay(); };
    $("replay-ask").onclick = () => {
      const chosen = (id) => $(id).options[$(id).selectedIndex].text;
      const surge = customComp() ? `custom compression ${$("r-comp").value} s (replaces the surge setting)`
        : `surge ${chosen("r-surge")}`;   // the option label already gives the seconds
      $("replay-confirm-text").textContent = `${chosen("r-src")}, mode ${chosen("r-mode")}, ${surge}. ` +
        "This creates a new live sale that becomes the current sale on the Book page.";
      $("replay-confirm").classList.remove("hidden");
    };
    const hideConfirm = () => $("replay-confirm").classList.add("hidden");   // never show a stale choice
    $("r-src").onchange = () => {
      const peak = $("r-src").value === "peak_day";
      $("replay-ask").textContent = peak ? "Replay real peak day" : "Replay real 7-day window";
      $("replay-note").textContent = `Same ${peak ? "2,509" : "1,796"} real requests; surge compresses the same ` +
        `${peak ? "day" : "7-day window"} into less time. Payment latency is modelled. In ST3 the release interval ` +
        "scales with surge (window / 40); hold time and modelled payment latency stay fixed.";
      hideConfirm();
    };
    $("r-surge").onchange = () => { $("r-comp").value = surgeComp(); hideConfirm(); };
    $("r-mode").onchange = hideConfirm;
    $("r-comp").oninput = hideConfirm;
    $("r-comp").value = surgeComp();
    $("replay-cancel").onclick = () => $("replay-confirm").classList.add("hidden");
    $("sale-select").onchange = (e) => { saleId = e.target.value || null; follow = !saleId; lastSaleId = null; connect(); };
    const q = new URLSearchParams(location.search).get("sale");
    if (q) { saleId = q; follow = false; }
    checkToken();
    loadSales();
    connect();
    setInterval(pollReplay, 2000);
  });
})();
