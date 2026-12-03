// Surge Sweep tab: renders rho_analytic curves & markers from /api/booking/sweep.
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

  function findYAtRho(points, targetRho, accessor) {
    if (!points || !points.length || targetRho == null) return null;
    let bestPt = points[0];
    let bestDiff = Math.abs(points[0].rho_analytic - targetRho);
    for (const pt of points) {
      const diff = Math.abs(pt.rho_analytic - targetRho);
      if (diff < bestDiff) {
        bestDiff = diff;
        bestPt = pt;
      }
    }
    return accessor(bestPt);
  }

  function buildSweepSeries(stratKeys, strategiesObj, accessor, includeMarkers) {
    return stratKeys.map((strat) => {
      const sObj = strategiesObj[strat] || {};
      const pts = sObj.points || [];
      const color = STRATEGY_COLORS[strat] || "#3b82f6";
      const seriesItem = {
        name: STRATEGY_LABELS[strat] || strat,
        type: "line",
        smooth: false,
        symbolSize: 5,
        data: pts.map((p) => [p.rho_analytic, accessor(p)]),
        lineStyle: { width: 2.2, color },
        itemStyle: { color },
      };

      if (includeMarkers) {
        const det = sObj.detections || {};
        const markPts = [];
        // Never add a fake knee marker when knee_status is "undefined" or rho is null.
        if (det.knee && det.knee.knee_status !== "undefined" && det.knee.rho != null) {
          const yVal = det.knee.wait_p99_s != null ? det.knee.wait_p99_s : findYAtRho(pts, det.knee.rho, accessor);
          if (yVal != null) {
            markPts.push({ name: "Knee", coord: [det.knee.rho, yVal], itemStyle: { color: "#34d399" } });
          }
        }
        if (det.inflection && det.inflection.rho != null) {
          const yVal =
            det.inflection.wait_p99_s != null && accessor(pts[0]) === ((pts[0].wait_s || {}).p99 || 0)
              ? det.inflection.wait_p99_s
              : findYAtRho(pts, det.inflection.rho, accessor);
          if (yVal != null) {
            markPts.push({
              name: "Inflection",
              coord: [det.inflection.rho, yVal],
              symbol: "diamond",
              symbolSize: 12,
              itemStyle: { color: "#fbbf24" },
            });
          }
        }
        if (det.breaking && det.breaking.rho != null) {
          const yVal = findYAtRho(pts, det.breaking.rho, accessor);
          if (yVal != null) {
            markPts.push({
              name: "Breaking",
              coord: [det.breaking.rho, yVal],
              symbol: "triangle",
              symbolSize: 12,
              itemStyle: { color: "#f87171" },
            });
          }
        }
        if (markPts.length) {
          seriesItem.markPoint = {
            data: markPts,
            label: { formatter: "{b}", fontSize: 10, position: "top" },
          };
        }
      }
      return seriesItem;
    });
  }

  function renderDetectionCard(strat, sObj) {
    const det = sObj.detections || {};
    const knee = det.knee || {};
    const infl = det.inflection || {};
    const brk = det.breaking || {};

    const kneeUndefined = knee.knee_status === "undefined" || knee.rho == null;
    const kneeBadge = kneeUndefined
      ? `<span class="badge badge-warning">undefined</span>`
      : `<span class="badge badge-success">rho = ${fmtNum(knee.rho, 4)}</span>`;

    const inflBadge =
      infl.rho == null
        ? `<span class="badge badge-secondary">null</span>`
        : `<span class="badge badge-warning">rho = ${fmtNum(infl.rho, 4)}</span>`;

    const brkBadge =
      brk.rho == null
        ? `<span class="badge badge-secondary">null</span>`
        : `<span class="badge badge-danger">rho = ${fmtNum(brk.rho, 4)}</span>`;

    return `
      <div class="card" style="background:var(--bg-input);">
        <h4 style="font-size:0.95rem;color:${STRATEGY_COLORS[strat] || "#38bdf8"};">${escHtml(STRATEGY_LABELS[strat] || strat)}</h4>
        <div class="mt-2" style="font-size:0.82rem;">
          <strong>Knee:</strong> ${kneeBadge}
          <div class="text-muted" style="font-size:0.76rem;margin-top:2px;">${escHtml(knee.reason || "")}</div>
        </div>
        <div class="mt-2" style="font-size:0.82rem;">
          <strong>Inflection:</strong> ${inflBadge}
          <div class="text-muted" style="font-size:0.76rem;margin-top:2px;">${escHtml(infl.reason || "")}</div>
        </div>
        <div class="mt-2" style="font-size:0.82rem;">
          <strong>Breaking:</strong> ${brkBadge}
          <div class="text-muted" style="font-size:0.76rem;margin-top:2px;">${escHtml(brk.reason || "")}</div>
        </div>
      </div>
    `;
  }

  async function initSweepTab() {
    if (window.BookSim.state.loadedTabs["sweep-tab"]) return;
    const data = await getPrecomputed("sweep");
    if (!data || !data.strategies) return;

    const sloBadge = document.getElementById("sweep-slo-badge");
    if (sloBadge) {
      sloBadge.textContent = `SLO wait_p99 <= ${fmtNum(data.slo_wait_s, 1)} s`;
    }

    const strategiesObj = data.strategies;
    const stratKeys = STRATEGY_ORDER.filter((s) => strategiesObj[s]).concat(
      Object.keys(strategiesObj).filter((s) => !STRATEGY_ORDER.includes(s))
    );

    renderChart("sweep-waitp99-chart", {
      tooltip: { trigger: "axis" },
      legend: { data: stratKeys.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      xAxis: { type: "log", name: "rho_analytic (log)" },
      yAxis: { type: "value", name: "Wait p99 (s)" },
      series: buildSweepSeries(
        stratKeys,
        strategiesObj,
        (p) => (p.wait_s && p.wait_s.p99 != null ? p.wait_s.p99 : 0),
        true
      ),
    });

    renderChart("sweep-reject-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 2),
      },
      legend: { data: stratKeys.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      xAxis: { type: "log", name: "rho_analytic (log)" },
      yAxis: {
        type: "value",
        name: "Eligible Reject Rate",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: buildSweepSeries(
        stratKeys,
        strategiesObj,
        (p) => p.eligible_reject_rate || 0,
        true
      ),
    });

    renderChart("sweep-fill-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      legend: { data: stratKeys.map((s) => STRATEGY_LABELS[s] || s), top: 4 },
      xAxis: { type: "log", name: "rho_analytic (log)" },
      yAxis: {
        type: "value",
        name: "Fill Ratio",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: buildSweepSeries(stratKeys, strategiesObj, (p) => p.fill_ratio || 0, true),
    });

    document.getElementById("sweep-detections-grid").innerHTML = stratKeys
      .map((s) => renderDetectionCard(s, strategiesObj[s]))
      .join("");

    window.BookSim.state.loadedTabs["sweep-tab"] = true;
  }

  registerTab("sweep-tab", initSweepTab);
})();
