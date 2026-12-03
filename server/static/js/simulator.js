// Simulator tab: interactive booking DES via POST /api/booking/simulate.
(function () {
  const {
    STRATEGY_ORDER,
    STRATEGY_LABELS,
    escHtml,
    fmtNum,
    fmtPct,
    fmtVal,
    fetchJson,
    renderChart,
    registerTab,
    activateTab,
    populateHotelRoomSelectors,
  } = window.BookSim;

  function optFloat(id) {
    const raw = document.getElementById(id).value.trim();
    return raw === "" ? null : Number(raw);
  }

  function optInt(id) {
    const raw = document.getElementById(id).value.trim();
    return raw === "" ? null : parseInt(raw, 10);
  }

  function initSimulatorForm() {
    if (window.BookSim.state.loadedTabs["simulator-tab"]) return;
    const meta = window.BookSim.state.meta || {};
    const defaults = meta.defaults || {};

    populateHotelRoomSelectors(
      "sim-hotel",
      "sim-room-type",
      defaults.hotel || "City Hotel",
      defaults.room_type || "A"
    );

    const stratSel = document.getElementById("sim-strategy");
    const strategies = Array.isArray(meta.strategies) && meta.strategies.length
      ? meta.strategies
      : STRATEGY_ORDER.filter((s) => s !== "custom");
    const selectable = strategies.filter((s) => s !== "custom");
    stratSel.innerHTML = selectable
      .map((s) => `<option value="${escHtml(s)}">${escHtml(STRATEGY_LABELS[s] || s)}</option>`)
      .join("");
    if (selectable.includes("virtual_queue")) {
      stratSel.value = "virtual_queue";
    }

    if (defaults.scarcity != null) document.getElementById("sim-scarcity").value = defaults.scarcity;
    if (defaults.G != null) document.getElementById("sim-gateways").value = defaults.G;
    if (defaults.pay_mean_s != null) document.getElementById("sim-pay-mean").value = defaults.pay_mean_s;
    if (defaults.pay_cv != null) document.getElementById("sim-pay-cv").value = defaults.pay_cv;

    const form = document.getElementById("booking-sim-form");
    form.addEventListener("submit", handleSimSubmit);

    const loadPreBtn = document.getElementById("btn-load-precomputed-shootout");
    if (loadPreBtn) {
      loadPreBtn.addEventListener("click", () => activateTab("shootout-tab"));
    }

    window.BookSim.state.loadedTabs["simulator-tab"] = true;
  }

  function renderSimMetrics(data) {
    const m = data.metrics || {};
    const w = m.wait_s || {};
    const cfg = data.config || {};

    const badge = document.getElementById("sim-config-badge");
    if (badge) {
      badge.textContent = `${cfg.hotel || ""} Room ${cfg.room_type || ""} | ${cfg.strategy || ""} | ${data.cached ? "Cached" : "Fresh"}`;
      badge.className = data.cached ? "badge badge-primary" : "badge badge-success";
    }

    const cards = [
      { label: "Success Rate", val: fmtPct(m.success_rate, 2), sub: `${fmtVal(m.confirmed)} / ${fmtVal(m.demand_R)} reqs` },
      { label: "Fill Ratio", val: fmtPct(m.fill_ratio, 2), sub: `${fmtVal(m.confirmed)} / ${fmtVal(m.seats_C)} seats` },
      { label: "Time to Fill", val: m.time_to_fill_s == null ? "unfilled" : `${fmtNum(m.time_to_fill_s, 2)} s`, sub: `rho = ${fmtNum(m.rho_analytic, 3)}` },
      { label: "Wait p50 / p95 / p99", val: `${fmtNum(w.p50, 2)} / ${fmtNum(w.p95, 2)} / ${fmtNum(w.p99, 2)} s`, sub: "admission + payment wait" },
      { label: "Max Queue", val: fmtVal(m.max_queue), sub: `mean ${fmtNum(m.queue_len_mean, 2)}` },
      { label: "Reject Rate", val: fmtPct(m.reject_rate, 2), sub: `eligible reject ${fmtPct(m.eligible_reject_rate, 2)}` },
      { label: "Timeout Rate", val: fmtPct(m.timeout_rate, 2), sub: `${fmtVal(m.timed_out)} timed out` },
      { label: "Jain Fairness", val: fmtNum(m.jain_customer_type_success, 4), sub: "by customer_type" },
    ];

    document.getElementById("sim-metrics-grid").innerHTML = cards
      .map(
        (c) => `
        <div class="metric-box">
          <div class="label">${escHtml(c.label)}</div>
          <div class="val">${escHtml(c.val)}</div>
          <div class="sub">${escHtml(c.sub)}</div>
        </div>
      `
      )
      .join("");

    const note = document.getElementById("sim-runtime-note");
    if (note) {
      note.textContent = `Window ${cfg.window || ""} | R=${fmtVal(cfg.R)}, S=${fmtVal(cfg.S)}, C=${fmtVal(cfg.C)}, kappa=${fmtNum(cfg.kappa, 1)} | pay_fail_rate=${fmtPct(m.pay_fail_rate, 1)}`;
      note.classList.remove("hidden");
    }

    document.getElementById("sim-charts-section").classList.remove("hidden");

    // 1. queue_len_series line chart
    const qSeries = data.queue_len_series || [];
    renderChart("sim-queue-chart", {
      tooltip: { trigger: "axis" },
      xAxis: {
        type: "category",
        data: qSeries.map((_, idx) => `${idx + 1}%`),
        name: "Window Progress",
      },
      yAxis: { type: "value", name: "Queue Length" },
      series: [
        {
          name: "Queue Length",
          type: "line",
          showSymbol: false,
          data: qSeries,
          lineStyle: { width: 2, color: "#1e40af" },
          areaStyle: { color: "rgba(30, 64, 175, 0.12)" },
        },
      ],
    });

    // 2. Outcome counts bar chart
    const out = data.outcomes || {};
    const outKeys = Object.keys(out);
    renderChart("sim-outcomes-chart", {
      tooltip: { trigger: "axis" },
      xAxis: { type: "category", data: outKeys, axisLabel: { rotate: 20 } },
      yAxis: { type: "value", name: "Requests" },
      series: [
        {
          name: "Outcomes",
          type: "bar",
          data: outKeys.map((k) => out[k]),
          itemStyle: { color: "#15803d" },
        },
      ],
    });

    // 3. Cohort success bars (customer_type + repeated guest)
    const cohort = data.cohort_success || {};
    const byCust = cohort.by_customer_type || {};
    const byRep = cohort.by_is_repeated_guest || {};
    const labels = [];
    const vals = [];
    Object.entries(byCust).forEach(([k, v]) => {
      labels.push(`cust:${k}`);
      vals.push(v);
    });
    Object.entries(byRep).forEach(([k, v]) => {
      labels.push(k === "1" ? "repeated:yes" : "repeated:no");
      vals.push(v);
    });
    renderChart("sim-cohort-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      xAxis: { type: "category", data: labels, axisLabel: { rotate: 20 } },
      yAxis: {
        type: "value",
        name: "Success Rate",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: [
        {
          name: "Cohort Success",
          type: "bar",
          data: vals,
          itemStyle: { color: "#57534e" },
        },
      ],
    });
  }

  async function handleSimSubmit(e) {
    e.preventDefault();
    const btn = document.getElementById("btn-run-booking-sim");
    const alert503 = document.getElementById("sim-503-alert");
    const alertErr = document.getElementById("sim-error-alert");
    alert503.classList.add("hidden");
    alertErr.classList.add("hidden");

    const payload = {
      hotel: document.getElementById("sim-hotel").value,
      room_type: document.getElementById("sim-room-type").value,
      strategy: document.getElementById("sim-strategy").value,
      scarcity: Number(document.getElementById("sim-scarcity").value),
      gateways: parseInt(document.getElementById("sim-gateways").value, 10),
      pay_mean_s: Number(document.getElementById("sim-pay-mean").value),
      pay_cv: Number(document.getElementById("sim-pay-cv").value),
      rho: optFloat("sim-rho"),
      leak_k: optInt("sim-leak-k"),
      leak_dt_s: optFloat("sim-leak-dt"),
      pay_deadline_s: optFloat("sim-pay-deadline"),
      seed: parseInt(document.getElementById("sim-seed").value, 10),
    };

    btn.disabled = true;
    btn.textContent = "Running simulation...";
    try {
      const { ok, status, data } = await fetchJson("/api/booking/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (status === 503) {
        document.getElementById("sim-503-msg").textContent =
          (data && (data.error || data.detail)) ||
          "Dataset not on this server; use precomputed endpoints.";
        alert503.classList.remove("hidden");
        return;
      }
      if (!ok || !data) {
        alertErr.textContent =
          (data && (data.error || JSON.stringify(data.detail || data))) ||
          `Simulation error (HTTP ${status})`;
        alertErr.classList.remove("hidden");
        return;
      }
      renderSimMetrics(data);
    } catch (err) {
      alertErr.textContent = `Request failed: ${err.message}`;
      alertErr.classList.remove("hidden");
    } finally {
      btn.disabled = false;
      btn.textContent = "Run Booking Simulation";
    }
  }

  registerTab("simulator-tab", initSimulatorForm);
})();
