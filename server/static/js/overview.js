// Overview tab: renders headline findings from /api/booking/headline.
(function () {
  const { STRATEGY_ORDER, STRATEGY_LABELS, escHtml, fmtNum, registerTab, getPrecomputed } = window.BookSim;

  function formatStrategyList(val) {
    if (Array.isArray(val)) {
      return val.map((s) => STRATEGY_LABELS[s] || s).join(", ");
    }
    return STRATEGY_LABELS[val] || String(val || "");
  }

  function renderPointLine(label, obj) {
    if (!obj) return "";
    const isUndefined = obj.knee_status === "undefined" || obj.rho === null || obj.rho === undefined;
    const valText =
      obj.knee_status === "undefined"
        ? "undefined"
        : obj.rho === null || obj.rho === undefined
          ? "null"
          : `rho = ${fmtNum(obj.rho, 4)}`;
    const badgeClass = isUndefined ? "badge-warning" : "badge-primary";
    return `
      <div class="mt-2" style="font-size:0.82rem;">
        <strong>${escHtml(label)}:</strong>
        <span class="badge ${badgeClass}">${escHtml(valText)}</span>
        <div class="text-muted" style="font-size:0.76rem;margin-top:2px;">${escHtml(obj.reason || "")}</div>
      </div>
    `;
  }

  function renderBestWorstBlock(rhoKey, bw) {
    if (!bw) return "";
    const rows = Object.entries(bw)
      .map(([metric, entry]) => {
        const bestVal = entry.best_val == null ? "null" : fmtNum(entry.best_val, 4);
        const worstVal = entry.worst_val == null ? "null" : fmtNum(entry.worst_val, 4);
        return `
          <tr>
            <td><code>${escHtml(metric)}</code></td>
            <td>${escHtml(formatStrategyList(entry.best))} <span class="text-muted">(${escHtml(bestVal)})</span></td>
            <td>${escHtml(formatStrategyList(entry.worst))} <span class="text-muted">(${escHtml(worstVal)})</span></td>
          </tr>
        `;
      })
      .join("");
    return `
      <div class="card" style="background:var(--bg-input);">
        <h4 class="mb-2" style="font-size:0.95rem;">Best / Worst at &rho; = ${escHtml(rhoKey)}</h4>
        <div class="table-responsive">
          <table>
            <thead>
              <tr><th>Metric</th><th>Best</th><th>Worst</th></tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  function renderVqVsPq(vqVsPq) {
    if (!vqVsPq) return "";
    const ds = vqVsPq.deadline_sensitivity_rho_2 || {};
    const rows = Object.entries(ds)
      .map(
        ([k, v]) => `
        <tr>
          <td><code>${escHtml(k)}</code></td>
          <td>${fmtNum(v.vq_fill, 3)}</td>
          <td>${fmtNum(v.pq_fill, 3)}</td>
          <td>${v.pq_timed_out}</td>
          <td>${fmtNum(v.pq_p99, 2)} s</td>
        </tr>
      `
      )
      .join("");
    return `
      <div class="card mt-4" style="background:var(--bg-input);">
        <h4 class="mb-2" style="font-size:0.95rem;">Virtual Queue vs Payment Queue</h4>
        <div class="alert alert-info mb-3">${escHtml(vqVsPq.statement || "")}</div>
        <div class="table-responsive">
          <table>
            <thead>
              <tr>
                <th>pay_deadline_s (&rho;=2.0)</th>
                <th>VQ Fill Ratio</th>
                <th>PQ Fill Ratio</th>
                <th>PQ Timed Out</th>
                <th>PQ Wait p99</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  async function renderOverview() {
    if (window.BookSim.state.loadedTabs["overview-tab"]) return;
    const container = document.getElementById("overview-headline-content");
    const cfgBadge = document.getElementById("overview-default-config");
    const data = await getPrecomputed("headline");
    if (!data) {
      container.innerHTML = `<div class="alert alert-danger">Failed to load /api/booking/headline</div>`;
      return;
    }

    const dc = data.default_config || {};
    if (cfgBadge) {
      cfgBadge.textContent = `${dc.hotel || ""} Room ${dc.room_type || ""} (${dc.window || ""}) | R=${dc.R}, S=${dc.S}, C=${dc.C}, G=${dc.G}`;
    }

    const wb = data.window_burstiness || {};
    const wbHtml = `
      <div class="alert alert-warning mb-4">
        <strong>Window Burstiness:</strong>
        PMR (day) = <code>${fmtNum(wb.pmr_day, 4)}</code>
        (max/day = ${wb.max_per_day}, mean/day = ${fmtNum(wb.mean_per_day, 2)}) &mdash;
        ${escHtml(wb.note || "")}
      </div>
    `;

    const dets = data.detections || {};
    const stratKeys = STRATEGY_ORDER.filter((s) => dets[s]).concat(
      Object.keys(dets).filter((s) => !STRATEGY_ORDER.includes(s))
    );
    const detCards = stratKeys
      .map((strat) => {
        const d = dets[strat] || {};
        return `
          <div class="card" style="background:var(--bg-input);">
            <h4 style="font-size:0.95rem;color:#38bdf8;">${escHtml(STRATEGY_LABELS[strat] || strat)}</h4>
            ${renderPointLine("Knee", d.knee)}
            ${renderPointLine("Inflection", d.inflection)}
            ${renderPointLine("Breaking", d.breaking)}
          </div>
        `;
      })
      .join("");

    const bw = data.best_worst || {};
    const bwKeys = Object.keys(bw);
    const bwHtml = `
      <div class="grid-2-col mt-4">
        ${bwKeys.map((rk) => renderBestWorstBlock(rk, bw[rk])).join("")}
      </div>
    `;

    container.innerHTML = `
      ${wbHtml}
      <h4 class="mb-2" style="font-size:0.95rem;">Strategy Stability Detections (Knee / Inflection / Breaking &rho;)</h4>
      <div class="grid-3-col">${detCards}</div>
      ${bwHtml}
      ${renderVqVsPq(data.vq_vs_pq)}
    `;
    window.BookSim.state.loadedTabs["overview-tab"] = true;
  }

  registerTab("overview-tab", renderOverview);
})();
