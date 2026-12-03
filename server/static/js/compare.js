/* Compare page: live replays per mode + DES prediction, per demand regime. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const short = { baseline_race: "Race", virtual_queue: "VQ (ST1)", payment_queue: "PQ (ST2)", leaky_bucket: "LB (ST3)" };
  const f = (v, d = 1) => (v == null ? "–" : RT.fmt(v, d));
  const pct = (v) => (v == null ? "–" : (v >= 0 ? "+" : "") + (100 * v).toFixed(1) + "%");

  function regimeCard(key, r, idx) {
    const rows = r.rows;
    const t = r.trace, p = r.params;
    const v = (x) => x.audit_violations + x.engine_violations;
    const tbl = `<table class="tbl compact"><thead><tr><th>Mode</th><th>Sale</th><th class="r">Confirmed<br>live / DES</th>
      <th class="r">Sold out (s)<br>live / DES</th><th class="r">p50 wait (s)<br>live / DES</th><th class="r">p95 wait (s)<br>live / DES</th>
      <th class="r">Rejects<br>live / DES</th><th class="r">Expired<br>live / DES</th><th class="r">Max<br>queue</th>
      <th class="r">Gateway<br>util. (%)</th><th class="r">Jain</th><th class="r">Same<br>outcome (%)</th><th class="r">Join p95<br>(ms)</th>
      <th>Invariants</th></tr></thead><tbody>` +
      rows.map((x) => `<tr><td><span class="dot" style="background:${RT.MODE_COLOR[x.mode]};margin-right:6px"></span>${short[x.mode]}</td>
        <td class="mono"><a href="analysis.html?sale=${x.sale_id}">${x.sale_id}</a></td>
        <td class="r">${x.live_confirmed} / ${x.des_confirmed}</td>
        <td class="r">${f(x.live_fill_time_s)} / ${f(x.des_fill_time_s)}</td>
        <td class="r">${f(x.live_wait_p50_s)} / ${f(x.des_wait_p50_s)}</td>
        <td class="r">${f(x.live_wait_p95_s)} / ${f(x.des_wait_p95_s)}</td>
        <td class="r">${x.live_rejects} / ${x.des_rejects}</td>
        <td class="r">${x.live_expired} / ${x.des_timed_out}</td>
        <td class="r">${x.live_max_queue}</td><td class="r">${f(100 * x.gateway_utilisation, 0)}</td><td class="r">${f(x.jain_live, 3)}</td>
        <td class="r">${f(100 * x.per_request_agreement, 1)}</td><td class="r">${f(x.client_join_p95_ms, 0)}</td>
        <td class="status"><span class="dot ${v(x) ? "bad" : "ok"}" style="margin-right:6px"></span>${v(x) ? v(x) + " violations" : "OK"}</td></tr>`).join("") +
      "</tbody></table>";
    return `<section class="panel">
      <h2 class="panel-title">${RT.esc(r.label)}</h2>
      <p class="small muted">${t.n} real requests (${t.paying} paid, cancel rate ${f(100 * t.cancel_rate, 1)}%), created ${RT.esc(t.created_date)};
        compressed to ${p.compress_s} s (κ = ${f(p.kappa, 0)}); C = ${p.seats} seats, G = ${p.gateways} gateways,
        hold ${p.hold_timeout_s} s, leaky k = ${p.leak_k}, Δt = ${f(p.leak_dt_s, 2)} s, 1 payment attempt (as in the DES).</p>
      <div class="alert info">${RT.esc(r.headline)}</div>
      <div class="grid3" style="margin-top:12px">
        <figure class="fig"><h3>Confirmed rooms</h3><div class="chart" id="c-conf-${idx}"></div></figure>
        <figure class="fig"><h3>Time to sell out (s)</h3><div class="chart" id="c-fill-${idx}"></div></figure>
        <figure class="fig"><h3>p95 wait (s)</h3><div class="chart" id="c-wait-${idx}"></div></figure>
      </div>
      <p class="xsmall muted" style="margin-top:4px">Solid bars: live replay; light bars: DES prediction. Each mode keeps its colour on every page.
        Source: results/live/compare.json.</p>
      <div class="scroll-x" style="margin-top:12px">${tbl}</div></section>`;
  }

  function bars(id, rows, liveKey, desKey) {
    const cats = rows.map((x) => short[x.mode]);
    RT.chart(id, {
      animation: false, grid: { left: 48, right: 10, top: 16, bottom: 28 }, tooltip: { trigger: "axis" },
      xAxis: Object.assign({ type: "category", data: cats }, RT.baseAxis), yAxis: Object.assign({ type: "value" }, RT.baseAxis),
      series: [{ name: "live", type: "bar", data: rows.map((x) => ({ value: x[liveKey], itemStyle: { color: RT.MODE_COLOR[x.mode] } })) },
        { name: "DES", type: "bar", data: rows.map((x) => ({ value: x[desKey], itemStyle: { color: RT.MODE_COLOR[x.mode], opacity: 0.4 } })) }],
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    let cmp, val;
    try {
      cmp = await RT.api("/api/live/results/compare");
      val = await RT.api("/api/live/results/validation");
    } catch (e) {
      $("load-state").className = "state-msg err";
      $("load-state").textContent = "Could not load the results: " + e.message;
      return;
    }
    $("load-state").classList.add("hidden");
    if (cmp.available === false) { $("empty").classList.remove("hidden"); return; }
    const keys = Object.keys(cmp.regimes);
    $("regimes").innerHTML = keys.map((k, i) => regimeCard(k, cmp.regimes[k], i)).join("");
    keys.forEach((k, i) => {
      const rows = cmp.regimes[k].rows;
      bars(`c-conf-${i}`, rows, "live_confirmed", "des_confirmed");
      bars(`c-fill-${i}`, rows, "live_fill_time_s", "des_fill_time_s");
      bars(`c-wait-${i}`, rows, "live_wait_p95_s", "des_wait_p95_s");
    });
    if (val.available === false) return;
    const s = val.summary || {};
    $("val-summary").innerHTML = [
      ["Runs", s.n_runs], ["Mean |Δ| fill time", pct(s.mean_abs_rel_diff_fill_time).replace("+", "")],
      ["Mean |Δ| p95 wait", pct(s.mean_abs_rel_diff_wait_p95).replace("+", "")],
      ["Mean |Δ| rejects", pct(s.mean_abs_rel_diff_rejects).replace("+", "")],
      ["Same outcome per request", f(100 * (s.mean_per_request_agreement || 0), 1) + "%"],
    ].map(([l, v]) => `<div class="kpi"><div class="v">${v}</div><div class="l">${l}</div></div>`).join("");
    $("val-table").innerHTML = `<table class="tbl"><thead><tr><th>Regime</th><th>Mode</th><th class="r">Fill time Δ</th><th class="r">p95 wait Δ</th><th class="r">Rejects Δ</th><th class="r">Confirmed live / DES</th><th class="r">Same outcome (%)</th></tr></thead><tbody>` +
      val.runs.map((r) => `<tr><td>${r.regime}</td><td><span class="dot" style="background:${RT.MODE_COLOR[r.mode]};margin-right:6px"></span>${short[r.mode]}</td><td class="r">${pct(r.fill_time.rel_diff)}</td>
        <td class="r">${pct(r.wait_p95.rel_diff)}</td><td class="r">${pct(r.rejects.rel_diff)}</td><td class="r">${r.confirmed.live} / ${r.confirmed.des}</td>
        <td class="r">${f(100 * (r.per_request_agreement || 0), 1)}</td></tr>`).join("") + "</tbody></table>" +
      `<p class="small muted" style="margin-top:8px">${RT.esc(s.virtual_time_equivalence || "")}. Remaining live-vs-DES gaps come from real system effects: HTTP round trips, event-loop scheduling and timer jitter, all absent from the DES.</p>`;
  });
})();
