// Shootout tab: renders strategy comparisons per rho from /api/booking/shootout.
(function () {
  const {
    STRATEGY_ORDER,
    STRATEGY_LABELS,
    STRATEGY_COLORS,
    escHtml,
    fmtNum,
    fmtPct,
    renderChart,
    registerTab,
    getPrecomputed,
  } = window.BookSim;

  function renderShootoutForRho(data, rhoKey) {
    const bucket = (data.by_rho || {})[rhoKey];
    if (!bucket) return;

    const badges = document.getElementById("shootout-context-badges");
    if (badges) {
      badges.innerHTML = `
        <span class="badge badge-primary">${escHtml(data.hotel)} Room ${escHtml(data.room_type)}</span>
        <span class="badge badge-outline">Window ${data.window_created_day_start}..${data.window_created_day_end}</span>
        <span class="badge badge-outline">R=${data.demand_R}, S=${data.paying_demand_S}, C=${data.seats_C}, G=${data.gateways_G}</span>
        <span class="badge badge-secondary">rho_analytic=${fmtNum(bucket.rho_analytic, 3)}, kappa=${fmtNum(bucket.kappa, 1)}</span>
      `;
    }

    const stratsMap = bucket.strategies || {};
    const stratKeys = STRATEGY_ORDER.filter((s) => stratsMap[s]).concat(
      Object.keys(stratsMap).filter((s) => !STRATEGY_ORDER.includes(s))
    );

    // Table
    const rows = stratKeys
      .map((s) => {
        const m = stratsMap[s] || {};
        const w = m.wait_s || {};
        return `
          <tr>
            <td><strong style="color:${STRATEGY_COLORS[s] || "#f8fafc"}">${escHtml(STRATEGY_LABELS[s] || s)}</strong></td>
            <td>${fmtPct(m.fill_ratio, 1)}</td>
            <td>${fmtPct(m.success_rate, 1)}</td>
            <td>${m.time_to_fill_s == null ? "unfilled" : fmtNum(m.time_to_fill_s, 2) + " s"}</td>
            <td>${fmtNum(w.p50, 2)} / ${fmtNum(w.p95, 2)} / ${fmtNum(w.p99, 2)}</td>
            <td>${fmtPct(m.eligible_reject_rate, 2)}</td>
            <td>${fmtPct(m.reject_rate, 2)}</td>
            <td>${m.max_queue != null ? m.max_queue : 0}</td>
            <td>${fmtNum(m.jain_customer_type_success, 4)}</td>
          </tr>
        `;
      })
      .join("");

    document.getElementById("shootout-table-container").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>Strategy</th>
            <th>Fill Ratio</th>
            <th>Success Rate</th>
            <th>Time to Fill</th>
            <th>Wait p50/p95/p99 (s)</th>
            <th>Eligible Reject</th>
            <th>Total Reject</th>
            <th>Max Queue</th>
            <th>Jain</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;

    const labels = stratKeys.map((s) => STRATEGY_LABELS[s] || s);
    function makeBar(domId, yName, values, formatter) {
      renderChart(domId, {
        tooltip: {
          trigger: "axis",
          valueFormatter: formatter,
        },
        xAxis: { type: "category", data: labels, axisLabel: { rotate: 15 } },
        yAxis: { type: "value", name: yName },
        series: [
          {
            type: "bar",
            data: values.map((v, i) => ({
              value: v,
              itemStyle: { color: STRATEGY_COLORS[stratKeys[i]] || "#3b82f6" },
            })),
          },
        ],
      });
    }

    makeBar(
      "shootout-ttf-chart",
      "Time to Fill (s)",
      stratKeys.map((s) => (stratsMap[s].time_to_fill_s == null ? 0 : stratsMap[s].time_to_fill_s)),
      (v) => `${fmtNum(v, 2)} s`
    );
    makeBar(
      "shootout-waitp99-chart",
      "Wait p99 (s)",
      stratKeys.map((s) => ((stratsMap[s].wait_s || {}).p99 != null ? stratsMap[s].wait_s.p99 : 0)),
      (v) => `${fmtNum(v, 2)} s`
    );
    makeBar(
      "shootout-reject-chart",
      "Eligible Reject Rate",
      stratKeys.map((s) => stratsMap[s].eligible_reject_rate || 0),
      (v) => fmtPct(v, 2)
    );
    makeBar(
      "shootout-fill-chart",
      "Fill Ratio",
      stratKeys.map((s) => stratsMap[s].fill_ratio || 0),
      (v) => fmtPct(v, 1)
    );
  }

  async function initShootoutTab() {
    const sel = document.getElementById("shootout-rho-select");
    const data = await getPrecomputed("shootout");
    if (!data || !data.by_rho) return;

    const rhoKeys = Object.keys(data.by_rho).sort((a, b) => Number(a) - Number(b));
    if (!window.BookSim.state.loadedTabs["shootout-tab"]) {
      sel.innerHTML = rhoKeys
        .map((k) => `<option value="${escHtml(k)}">rho = ${escHtml(k)}</option>`)
        .join("");
      if (rhoKeys.includes("2")) sel.value = "2";
      else if (rhoKeys.includes("2.0")) sel.value = "2.0";
      sel.addEventListener("change", () => renderShootoutForRho(data, sel.value));
      window.BookSim.state.loadedTabs["shootout-tab"] = true;
    }
    renderShootoutForRho(data, sel.value || rhoKeys[0]);
  }

  registerTab("shootout-tab", initShootoutTab);
})();
