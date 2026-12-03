/* Trace Analysis page for one sale (any source: human drive, replay, capture). */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const AUDIT_LABEL = {
    oversell: "Oversold seats", double_booking: "Double bookings",
    confirm_without_payment: "Confirm without exactly 1 payment", confirm_after_expiry: "Confirm after hold expiry",
    unrefunded_late_payment: "Late payment not refunded", multiple_terminal: "Ticket with 2 outcomes",
    missing_terminal: "Ticket without outcome", gateway_over_limit: "Gateways over limit G",
    leak_over_release: "Leaky bucket over release", fifo_inversion: "FIFO inversions",
  };
  const base = () => ({
    animation: false, grid: { left: 48, right: 14, top: 28, bottom: 34 }, tooltip: { trigger: "axis" },
    legend: { textStyle: { color: "#9fb0cc" }, top: 0 },
  });
  const ax = (o) => Object.assign({}, RT.baseAxis, o);

  async function loadList(pref) {
    const d = await RT.api("/api/live/sales");
    const sel = $("sale-select");
    sel.innerHTML = d.sales.map((s) =>
      `<option value="${s.sale_id}">${s.sale_id} · ${RT.esc(s.name)} · ${s.mode} · ${s.status}</option>`).join("");
    const want = pref || d.current || (d.sales[0] && d.sales[0].sale_id);
    if (want) sel.value = want;
    return sel.value;
  }

  async function show(saleId) {
    if (!saleId) return;
    history.replaceState(null, "", "?sale=" + saleId);
    $("dl-events").href = `/api/live/sales/${saleId}/events.csv`;
    $("dl-requests").href = `/api/live/sales/${saleId}/requests.csv`;
    const a = await RT.api(`/api/live/sales/${saleId}/analysis`);
    const al = a.allocation || {}, w = (a.waits || {}).admit_wait_s || {}, pay = a.payments || {};
    const fr = a.fairness || {}, th = a.throughput || {};
    $("kpis").innerHTML = [
      ["Mode", RT.MODE_LABEL[a.mode] || a.mode], ["Source", a.source], ["Requests", a.n_requests || 0],
      ["Events", a.n_events], ["Confirmed", `${al.confirmed || 0}/${al.seats || "–"}`],
      ["Sold out at (s)", al.time_to_sell_out_s != null ? RT.fmt(al.time_to_sell_out_s, 1) : "not sold out"],
      ["Wait p50 / p95 / p99 (s)", `${RT.fmt(w.p50)} / ${RT.fmt(w.p95)} / ${RT.fmt(w.p99)}`],
      ["Jain (cohorts)", RT.fmt(fr.jain_cohort_success, 3)], ["Max queue", th.max_queue],
      ["Gateway utilisation", RT.fmt(100 * (th.gateway_utilisation || 0), 0) + "%"],
      ["Confirms/s while selling", RT.fmt(th.confirms_per_s_while_selling, 2)],
    ].map(([l, v]) => `<div class="kpi"><div class="v" style="font-size:18px">${RT.esc(v)}</div><div class="l">${l}</div></div>`).join("");
    const au = a.audit || {};
    $("audit").innerHTML = Object.keys(AUDIT_LABEL).map((k) =>
      `<div class="inv${au[k] ? " bad" : ""}"><span>${AUDIT_LABEL[k]}</span><b>${au[k] === null ? "– (sale running)" : (au[k] || 0)}</b></div>`).join("");
    if (!a.n_requests) return;

    const rq = a.requests_over_time;
    RT.chart("ch-req", Object.assign(base(), {
      xAxis: ax({ type: "category", data: rq.t, name: "t (s)" }), yAxis: ax({ type: "value", name: `per ${rq.bin_s} s` }),
      series: [{ type: "bar", data: rq.count, itemStyle: { color: "#2f6fed" } }] }));
    const s = a.series;
    const pts = (k) => s.t.map((t, i) => [t, s[k][i]]);
    RT.chart("ch-queue", Object.assign(base(), {
      xAxis: ax({ type: "value", name: "t (s)" }), yAxis: ax({ type: "value" }),
      series: [
        { name: "queue", type: "line", step: "end", showSymbol: false, data: pts("queue"), areaStyle: { opacity: 0.15 }, color: "#f5a524" },
        { name: "held", type: "line", step: "end", showSymbol: false, data: pts("held"), color: "#ffd27a" },
        { name: "sold", type: "line", step: "end", showSymbol: false, data: pts("sold"), color: "#e5484d" }] }));
    const pkeys = ["ok", "fail", "refund", "expired", "abandon"];
    RT.chart("ch-pay", Object.assign(base(), {
      tooltip: { trigger: "item" }, xAxis: ax({ type: "category", data: pkeys }), yAxis: ax({ type: "value" }),
      series: [{ type: "bar", data: pkeys.map((k) => pay[k] || 0),
        itemStyle: { color: (p) => ["#22c08a", "#e5484d", "#a78bfa", "#f5a524", "#64748b"][p.dataIndex] } }] }));
    const fc = al.fill_curve || { t: [], sold: [] };
    RT.chart("ch-fill", Object.assign(base(), {
      xAxis: ax({ type: "value", name: "t (s)" }), yAxis: ax({ type: "value", max: al.seats }),
      series: [{ name: "confirmed seats", type: "line", step: "end", showSymbol: false,
        data: fc.t.map((t, i) => [t, fc.sold[i]]), color: "#22c08a", areaStyle: { opacity: 0.15 } }] }));
    const alloc = al.requested_vs_assigned || [];
    $("tbl-alloc").innerHTML = `<table class="tbl"><tr><th>Requested</th><th>Assigned</th><th>Confirmed</th></tr>` +
      alloc.map((r) => `<tr><td>${RT.esc(r.tier_requested)}</td><td>${RT.esc(r.tier_assigned)}</td><td>${r.n}</td></tr>`).join("") + "</table>";
    $("alloc-note").textContent = `Tier mismatch rate among confirmed: ${RT.fmt(100 * (al.tier_mismatch_rate || 0), 1)}% (seat goes to the requested type first, else any free type).`;
    const bc = (a.waits || {}).by_cohort || {};
    const cohorts = Object.keys(bc);
    RT.chart("ch-wait", Object.assign(base(), {
      xAxis: ax({ type: "category", data: cohorts, axisLabel: { color: "#9fb0cc", rotate: 20 } }), yAxis: ax({ type: "value", name: "s" }),
      series: ["p50", "p95", "p99"].map((q, i) => ({ name: q, type: "bar", data: cohorts.map((c) => bc[c][q]),
        color: ["#2f6fed", "#f5a524", "#e5484d"][i] })) }));
    const sc = fr.success_by_cohort || {};
    const sk = Object.keys(sc);
    RT.chart("ch-fair", Object.assign(base(), {
      xAxis: ax({ type: "category", data: sk, axisLabel: { color: "#9fb0cc", rotate: 20 } }), yAxis: ax({ type: "value", max: 1 }),
      series: [{ type: "bar", data: sk.map((k) => sc[k].success), color: "#22c08a",
        label: { show: true, position: "top", color: "#9fb0cc", formatter: (p) => "n=" + sc[sk[p.dataIndex]].n } }] }));
    $("fair-note").textContent = `Jain index over cohort success rates: ${RT.fmt(fr.jain_cohort_success, 3)} (1 = equal). FIFO inversions: ${fr.fifo_inversions}. Cohorts are real customer types from the dataset (live humans form their own cohort). Lower success for a cohort mostly reflects its real cancellation (non-payment) rate.`;
    const pv = fr.position_vs_outcome || [];
    RT.chart("ch-pos", Object.assign(base(), {
      xAxis: ax({ type: "category", data: pv.map((x) => x.queue_ahead), name: "ahead at arrival" }), yAxis: ax({ type: "value", max: 1, name: "P(confirmed)" }),
      series: [{ type: "bar", data: pv.map((x) => x.success), color: "#a78bfa" }] }));
    RT.chart("ch-gw", Object.assign(base(), {
      xAxis: ax({ type: "value", name: "t (s)" }), yAxis: ax({ type: "value", max: (a.params || {}).gateways }),
      series: [{ name: "busy gateways", type: "line", step: "end", showSymbol: false, data: pts("busy"), color: "#a78bfa", areaStyle: { opacity: 0.15 } }] }));
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const pref = new URLSearchParams(location.search).get("sale");
    const id = await loadList(pref);
    $("sale-select").onchange = (e) => show(e.target.value);
    show(id);
  });
})();
