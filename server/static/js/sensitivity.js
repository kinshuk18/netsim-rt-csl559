// Sensitivity tab: pay_deadline_s, leak_k, and top-5 windows from /api/booking/sensitivity.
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

  function renderPayDeadline(items) {
    if (!Array.isArray(items) || !items.length) return;
    const xLabels = items.map((x) => (x.pay_deadline_s == null ? "None" : `${x.pay_deadline_s}s`));
    const strats = Object.keys(items[0].strategies || {});

    renderChart("sens-deadline-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      legend: { data: strats.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      xAxis: { type: "category", data: xLabels, name: "pay_deadline_s" },
      yAxis: {
        type: "value",
        name: "Fill Ratio",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: strats.map((s) => ({
        name: STRATEGY_LABELS[s] || s,
        type: "bar",
        data: items.map((it) => ((it.strategies || {})[s] || {}).fill_ratio || 0),
        itemStyle: { color: STRATEGY_COLORS[s] || "#1e40af" },
      })),
    });

    const rows = [];
    items.forEach((it) => {
      const label = it.pay_deadline_s == null ? "None" : `${it.pay_deadline_s} s`;
      strats.forEach((s) => {
        const m = (it.strategies || {})[s] || {};
        const w = m.wait_s || {};
        rows.push(`
          <tr>
            <td><code>${escHtml(label)}</code></td>
            <td>${escHtml(STRATEGY_LABELS[s] || s)}</td>
            <td>${fmtPct(m.fill_ratio, 1)}</td>
            <td>${m.timed_out != null ? m.timed_out : 0}</td>
            <td>${fmtPct(m.timeout_rate, 2)}</td>
            <td>${fmtNum(w.p99, 2)} s</td>
            <td>${m.time_to_fill_s == null ? "unfilled" : fmtNum(m.time_to_fill_s, 2) + " s"}</td>
          </tr>
        `);
      });
    });

    document.getElementById("sens-deadline-table").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>pay_deadline_s</th>
            <th>Strategy</th>
            <th>Fill Ratio</th>
            <th>Timed Out</th>
            <th>Timeout Rate</th>
            <th>Wait p99</th>
            <th>Time to Fill</th>
          </tr>
        </thead>
        <tbody>${rows.join("")}</tbody>
      </table>
    `;
  }

  function renderLeakK(items) {
    if (!Array.isArray(items) || !items.length) return;
    const xLabels = items.map((x) => `k=${x.leak_k} (${x.multiplier}x)`);
    const strats = Object.keys(items[0].strategies || {});

    renderChart("sens-leakk-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => `${fmtNum(v, 2)} s`,
      },
      legend: { data: strats.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      xAxis: { type: "category", data: xLabels, name: "leak_k" },
      yAxis: { type: "value", name: "Wait p99 (s)" },
      series: strats.map((s) => ({
        name: STRATEGY_LABELS[s] || s,
        type: "line",
        symbolSize: 7,
        data: items.map((it) => ((((it.strategies || {})[s] || {}).wait_s || {}).p99 || 0)),
        lineStyle: { width: 2.2, color: STRATEGY_COLORS[s] || "#1e40af" },
        itemStyle: { color: STRATEGY_COLORS[s] || "#1e40af" },
      })),
    });

    const rows = [];
    items.forEach((it) => {
      strats.forEach((s) => {
        const m = (it.strategies || {})[s] || {};
        const w = m.wait_s || {};
        rows.push(`
          <tr>
            <td><code>${it.leak_k}</code> (${it.multiplier}x)</td>
            <td>${escHtml(STRATEGY_LABELS[s] || s)}</td>
            <td>${fmtPct(m.fill_ratio, 1)}</td>
            <td>${fmtNum(w.p99, 2)} s</td>
            <td>${fmtNum(m.queue_len_mean, 1)}</td>
            <td>${m.max_queue != null ? m.max_queue : 0}</td>
            <td>${m.time_to_fill_s == null ? "unfilled" : fmtNum(m.time_to_fill_s, 2) + " s"}</td>
          </tr>
        `);
      });
    });

    document.getElementById("sens-leakk-table").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>leak_k</th>
            <th>Strategy</th>
            <th>Fill Ratio</th>
            <th>Wait p99</th>
            <th>Mean Queue</th>
            <th>Max Queue</th>
            <th>Time to Fill</th>
          </tr>
        </thead>
        <tbody>${rows.join("")}</tbody>
      </table>
    `;
  }

  function renderTop5Windows(windows) {
    if (!Array.isArray(windows) || !windows.length) return;
    const xLabels = windows.map((w) => `${w.window} (R=${w.R})`);
    const firstStrats = windows[0].strategies || {};
    const strats = STRATEGY_ORDER.filter((s) => firstStrats[s]).concat(
      Object.keys(firstStrats).filter((s) => !STRATEGY_ORDER.includes(s))
    );

    renderChart("sens-windows-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => `${fmtNum(v, 2)} s`,
      },
      legend: { data: strats.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      xAxis: { type: "category", data: xLabels, name: "Surge Window" },
      yAxis: { type: "value", name: "Wait p99 (s)" },
      series: strats.map((s) => ({
        name: STRATEGY_LABELS[s] || s,
        type: "bar",
        data: windows.map((win) => ((win.strategies || {})[s] || {}).wait_p99_s || 0),
        itemStyle: { color: STRATEGY_COLORS[s] || "#1e40af" },
      })),
    });

    const stratHeaders = strats
      .map((s) => `<th>${escHtml(STRATEGY_LABELS[s] || s)} (fill / p99)</th>`)
      .join("");
    const rows = windows
      .map((win) => {
        const stratCols = strats
          .map((s) => {
            const m = (win.strategies || {})[s] || {};
            return `<td>${fmtPct(m.fill_ratio, 1)} / ${fmtNum(m.wait_p99_s, 2)}s</td>`;
          })
          .join("");
        return `
          <tr>
            <td><code>${escHtml(win.window)}</code></td>
            <td>${win.R}</td>
            <td>${win.S}</td>
            <td>${win.seats_C}</td>
            <td>${fmtPct(win.cancel_rate, 1)}</td>
            ${stratCols}
          </tr>
        `;
      })
      .join("");

    document.getElementById("sens-windows-table").innerHTML = `
      <table>
        <thead>
          <tr>
            <th>Window</th>
            <th>R</th>
            <th>S</th>
            <th>C</th>
            <th>Cancel Rate</th>
            ${stratHeaders}
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
  }

  async function initSensitivityTab() {
    if (window.BookSim.state.loadedTabs["sensitivity-tab"]) return;
    const data = await getPrecomputed("sensitivity");
    if (!data) return;
    renderPayDeadline(data.pay_deadline_s);
    renderLeakK(data.leak_k);
    renderTop5Windows(data.top5_windows);
    window.BookSim.state.loadedTabs["sensitivity-tab"] = true;
  }

  registerTab("sensitivity-tab", initSensitivityTab);
})();
