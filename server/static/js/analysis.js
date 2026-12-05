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
    legend: { top: 0 },
  });
  const ax = (o) => Object.assign({}, RT.baseAxis, o);

  async function loadList(pref) {
    const d = await RT.api("/api/live/sales");
    const sel = $("sale-select");
    const when = (s) => {
      const t = s.started_wall || s.created_wall;
      return t ? new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "not started";
    };
    const title = (s) => {
      const name = RT.saleName(s.name), mode = RT.MODE_LABEL[s.mode] || s.mode;
      // replay names already carry the mode (last, or just before the surge or custom compression)
      return name.endsWith(mode) || / · (\d+x surge|custom [\d.]+ s)$/.test(name) ? name : `${name} · ${mode}`;
    };
    sel.innerHTML = d.sales.map((s) =>
      `<option value="${s.sale_id}">${RT.esc(title(s))} · ${when(s)} (${s.sale_id})</option>`).join("");
    const want = pref || (d.sales[0] && d.sales[0].sale_id);   // list is newest first
    if (want) sel.value = want;
    return sel.value;
  }

  /* Explicit empty state in every figure panel (msg = null restores the charts). */
  function setEmpty(msg) {
    document.querySelectorAll("figure.fig").forEach((fig) => {
      let p = fig.querySelector(".fig-empty");
      if (!p) { p = document.createElement("p"); p.className = "state-msg fig-empty"; fig.querySelector("h3").after(p); }
      p.textContent = msg || "";
      p.classList.toggle("hidden", !msg);
      fig.querySelectorAll(".chart, .scroll-x").forEach((c) => c.classList.toggle("hidden", !!msg));
    });
    if (!msg) window.dispatchEvent(new Event("resize"));
  }

  async function show(saleId) {
    if (!saleId) return;
    history.replaceState(null, "", "?sale=" + saleId);
    $("dl-events").href = `/api/live/sales/${saleId}/events.csv`;
    $("dl-requests").href = `/api/live/sales/${saleId}/requests.csv`;
    $("dl-events").classList.remove("hidden"); $("dl-requests").classList.remove("hidden");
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
    $("audit").innerHTML = Object.keys(AUDIT_LABEL).map((k) => {
      const na = au[k] === null;
      return `<tr class="inv${au[k] ? " bad" : ""}${na ? " na" : ""}"><td>${AUDIT_LABEL[k]}</td><td class="r">${na ? "–" : (au[k] || 0)}</td>
        <td class="status"><span class="dot ${na ? "" : (au[k] ? "bad" : "ok")}"></span>${na ? "checked when the sale ends" : (au[k] ? "VIOLATION" : "OK")}</td></tr>`;
    }).join("");
    document.querySelectorAll(".src-cap").forEach((el) => { el.textContent = `Source: event log of sale ${saleId} (${a.source}).`; });
    $("load-state").classList.toggle("hidden", !!a.n_requests);
    if (!a.n_requests) {
      $("load-state").className = "state-msg"; $("load-state").textContent = "This sale has no requests yet, so there is nothing to plot.";
      setEmpty("No requests in this sale yet, so there is nothing to plot.");
      return;
    }
    setEmpty(null);

    const rq = a.requests_over_time;
    RT.chart("ch-req", Object.assign(base(), {
      xAxis: ax({ type: "category", data: rq.t, name: "t (s)" }), yAxis: ax({ type: "value", name: `per ${rq.bin_s} s` }),
      series: [{ type: "bar", data: rq.count, itemStyle: { color: RT.C.brand } }] }));
    const s = a.series;
    const pts = (k) => s.t.map((t, i) => [t, s[k][i]]);
    RT.chart("ch-queue", Object.assign(base(), {
      xAxis: ax({ type: "value", name: "t (s)" }), yAxis: ax({ type: "value" }),
      series: [
        { name: "queue", type: "line", step: "end", showSymbol: false, data: pts("queue"), areaStyle: { opacity: 0.12 }, color: RT.C.brand },
        { name: "held", type: "line", step: "end", showSymbol: false, data: pts("held"), color: RT.C.held },
        { name: "sold", type: "line", step: "end", showSymbol: false, data: pts("sold"), color: RT.C.ok }] }));
    const pkeys = ["ok", "fail", "refund", "expired", "abandon"];
    RT.chart("ch-pay", Object.assign(base(), {
      tooltip: { trigger: "item" }, xAxis: ax({ type: "category", data: pkeys }), yAxis: ax({ type: "value" }),
      series: [{ type: "bar", data: pkeys.map((k) => pay[k] || 0),
        itemStyle: { color: (p) => [RT.C.ok, RT.C.bad, RT.MODE_COLOR.payment_queue, RT.C.held, RT.C.na][p.dataIndex] } }] }));
    const fc = al.fill_curve || { t: [], sold: [] };
    RT.chart("ch-fill", Object.assign(base(), {
      xAxis: ax({ type: "value", name: "t (s)" }), yAxis: ax({ type: "value", max: al.seats }),
      series: [{ name: "confirmed seats", type: "line", step: "end", showSymbol: false,
        data: fc.t.map((t, i) => [t, fc.sold[i]]), color: RT.C.ok, areaStyle: { opacity: 0.12 } }] }));
    const alloc = al.requested_vs_assigned || [];
    $("tbl-alloc").innerHTML = `<table class="tbl"><thead><tr><th>Requested type</th><th>Assigned type</th><th class="r">Confirmed (bookings)</th></tr></thead><tbody>` +
      alloc.map((r) => `<tr><td>${RT.esc(r.tier_requested)}</td><td>${RT.esc(r.tier_assigned)}</td><td class="r">${r.n}</td></tr>`).join("") + "</tbody></table>";
    $("alloc-note").textContent = `Tier mismatch rate among confirmed: ${RT.fmt(100 * (al.tier_mismatch_rate || 0), 1)}% (seat goes to the requested type first, else any free type).`;
    const bc = (a.waits || {}).by_cohort || {};
    const cohorts = Object.keys(bc);
    RT.chart("ch-wait", Object.assign(base(), {
      xAxis: ax({ type: "category", data: cohorts, axisLabel: { color: RT.C.muted, rotate: 20 } }), yAxis: ax({ type: "value", name: "wait (s)" }),
      series: ["p50", "p95", "p99"].map((q, i) => ({ name: q, type: "bar", data: cohorts.map((c) => bc[c][q]),
        color: [RT.C.brand, RT.MODE_COLOR.leaky_bucket, RT.C.bad][i] })) }));
    const sc = fr.success_by_cohort || {};
    const sk = Object.keys(sc);
    RT.chart("ch-fair", Object.assign(base(), {
      xAxis: ax({ type: "category", data: sk, axisLabel: { color: RT.C.muted, rotate: 20 } }), yAxis: ax({ type: "value", max: 1, name: "success rate" }),
      series: [{ type: "bar", data: sk.map((k) => sc[k].success), color: RT.C.brand,
        label: { show: true, position: "top", color: RT.C.muted, formatter: (p) => "n=" + sc[sk[p.dataIndex]].n } }] }));
    $("fair-note").textContent = `Jain index over cohort success rates: ${RT.fmt(fr.jain_cohort_success, 3)} (1 = equal). FIFO inversions: ${fr.fifo_inversions}. Cohorts are real customer types from the dataset (live humans form their own cohort). Lower success for a cohort mostly reflects its real cancellation (non-payment) rate.`;
    const pv = fr.position_vs_outcome || [];
    RT.chart("ch-pos", Object.assign(base(), {
      grid: { left: 48, right: 14, top: 28, bottom: 62 },
      xAxis: ax({ type: "category", data: pv.map((x) => x.queue_ahead), name: "ahead at arrival", nameLocation: "middle", nameGap: 46,
        axisLabel: { color: RT.C.muted, interval: 0, rotate: 35 } }),   // every queue-position bin is labelled
      yAxis: ax({ type: "value", max: 1, name: "P(confirmed)" }),
      series: [{ type: "bar", data: pv.map((x) => x.success), color: RT.C.brand }] }));
    RT.chart("ch-gw", Object.assign(base(), {
      xAxis: ax({ type: "value", name: "t (s)" }), yAxis: ax({ type: "value", max: (a.params || {}).gateways }),
      series: [{ name: "busy gateways", type: "line", step: "end", showSymbol: false, data: pts("busy"), color: RT.MODE_COLOR.payment_queue, areaStyle: { opacity: 0.12 } }] }));
  }

  function fail(e) {
    const el = $("load-state");
    el.className = "state-msg err"; el.textContent = "Could not load the analysis: " + (e && e.message ? e.message : "network error");
  }
  document.addEventListener("DOMContentLoaded", async () => {
    const pref = new URLSearchParams(location.search).get("sale");
    let id = null;
    try { id = await loadList(pref); } catch (e) { fail(e); return; }
    $("sale-select").onchange = (e) => { $("load-state").className = "state-msg"; $("load-state").textContent = "Loading..."; show(e.target.value).catch(fail); };
    if (!id) {
      const unknown = !!pref;   // ?sale= named a sale that is not in this server's list
      if (unknown) {
        $("load-state").innerHTML = "This sale is not in this server's database; the committed runs were recorded on the " +
          'build machine. Their results are on the <a href="compare.html">Compare page</a>.';
      } else {
        $("load-state").textContent = "No sales yet. Create one in the Control Room or run a replay.";
      }
      $("kpis").innerHTML = `<p class="state-msg">No sale to summarise${unknown ? "" : " yet"}.</p>`;
      $("audit").innerHTML = `<tr><td colspan="3" class="muted">No sale to audit${unknown ? "" : " yet"}.</td></tr>`;
      $("dl-events").classList.add("hidden"); $("dl-requests").classList.add("hidden");
      setEmpty(unknown ? "No data for this sale on this server."
        : "No sale yet. Start a demo sale or a replay in the Control Room, then come back here.");
      return;
    }
    $("load-state").textContent = "Loading the analysis...";
    show(id).catch(fail);
  });
})();
