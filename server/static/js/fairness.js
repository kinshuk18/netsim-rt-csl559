// Fairness tab: cohort success & Jain index per strategy from /api/booking/shootout.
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

  function renderFairnessForRho(data, rhoKey) {
    const bucket = (data.by_rho || {})[rhoKey];
    if (!bucket) return;
    const stratsMap = bucket.strategies || {};
    const stratKeys = STRATEGY_ORDER.filter((s) => stratsMap[s]).concat(
      Object.keys(stratsMap).filter((s) => !STRATEGY_ORDER.includes(s))
    );

    // Collect union of customer_type and is_repeated_guest keys
    const custTypesSet = new Set();
    const repKeysSet = new Set();
    stratKeys.forEach((s) => {
      const m = stratsMap[s] || {};
      Object.keys(m.cohort_success_by_customer_type || {}).forEach((k) => custTypesSet.add(k));
      Object.keys(m.cohort_success_by_is_repeated_guest || {}).forEach((k) => repKeysSet.add(k));
    });
    const custTypes = Array.from(custTypesSet);
    const repKeys = Array.from(repKeysSet).sort();

    // Room above the plot for a legend that wraps to 3 rows on a phone, plus the y-axis name.
    const legendGrid = { left: 55, right: 24, top: 108, bottom: 42, containLabel: true };

    // 1. Cohort success by customer_type
    renderChart("fairness-customer-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      legend: { data: stratKeys.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      grid: legendGrid,
      xAxis: { type: "category", data: custTypes },
      yAxis: {
        type: "value",
        name: "Success Rate",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: stratKeys.map((s) => ({
        name: STRATEGY_LABELS[s] || s,
        type: "bar",
        data: custTypes.map((ct) => ((stratsMap[s] || {}).cohort_success_by_customer_type || {})[ct] ?? null),
        itemStyle: { color: STRATEGY_COLORS[s] || "#1e40af" },
      })),
    });

    // 2. Cohort success by is_repeated_guest
    const repLabels = repKeys.map((k) => (k === "1" ? "Repeated Guest (1)" : "New Guest (0)"));
    renderChart("fairness-repeated-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      legend: { data: stratKeys.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      grid: legendGrid,
      xAxis: { type: "category", data: repLabels },
      yAxis: {
        type: "value",
        name: "Success Rate",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: stratKeys.map((s) => ({
        name: STRATEGY_LABELS[s] || s,
        type: "bar",
        data: repKeys.map((rk) => ((stratsMap[s] || {}).cohort_success_by_is_repeated_guest || {})[rk] ?? null),
        itemStyle: { color: STRATEGY_COLORS[s] || "#1e40af" },
      })),
    });

    // 3. Jain index per strategy
    renderChart("fairness-jain-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtNum(v, 4),
      },
      xAxis: {
        type: "category",
        data: stratKeys.map((s) => STRATEGY_LABELS[s] || s),
        axisLabel: { rotate: 15 },
      },
      yAxis: { type: "value", name: "Jain Index", min: 0, max: 1 },
      series: [
        {
          name: "Jain Fairness",
          type: "bar",
          data: stratKeys.map((s) => ({
            value: (stratsMap[s] || {}).jain_customer_type_success ?? null,
            itemStyle: { color: STRATEGY_COLORS[s] || "#1e40af" },
          })),
        },
      ],
    });

    // 4. Table
    const custHeaders = custTypes.map((ct) => `<th>${escHtml(ct)}</th>`).join("");
    const repHeaders = repLabels.map((rl) => `<th>${escHtml(rl)}</th>`).join("");
    const rows = stratKeys
      .map((s) => {
        const m = stratsMap[s] || {};
        const ctCols = custTypes
          .map((ct) => `<td>${fmtPct((m.cohort_success_by_customer_type || {})[ct], 1)}</td>`)
          .join("");
        const repCols = repKeys
          .map((rk) => `<td>${fmtPct((m.cohort_success_by_is_repeated_guest || {})[rk], 1)}</td>`)
          .join("");
        return `
          <tr>
            <td><strong style="color:${STRATEGY_COLORS[s] || "#111827"}">${escHtml(STRATEGY_LABELS[s] || s)}</strong></td>
            <td><code>${fmtNum(m.jain_customer_type_success, 4)}</code></td>
            ${ctCols}
            ${repCols}
          </tr>
        `;
      })
      .join("");

    document.getElementById("fairness-table-container").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>Strategy</th>
            <th>Jain Index</th>
            ${custHeaders}
            ${repHeaders}
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
  }

  async function initFairnessTab() {
    const sel = document.getElementById("fairness-rho-select");
    const data = await getPrecomputed("shootout");
    if (!data || !data.by_rho) return;

    const rhoKeys = Object.keys(data.by_rho).sort((a, b) => Number(a) - Number(b));
    if (!window.BookSim.state.loadedTabs["fairness-tab"]) {
      sel.innerHTML = rhoKeys
        .map((k) => `<option value="${escHtml(k)}">rho = ${escHtml(k)}</option>`)
        .join("");
      if (rhoKeys.includes("2")) sel.value = "2";
      else if (rhoKeys.includes("2.0")) sel.value = "2.0";
      sel.addEventListener("change", () => renderFairnessForRho(data, sel.value));
      window.BookSim.state.loadedTabs["fairness-tab"] = true;
    }
    renderFairnessForRho(data, sel.value || rhoKeys[0]);
  }

  registerTab("fairness-tab", initFairnessTab);
})();
