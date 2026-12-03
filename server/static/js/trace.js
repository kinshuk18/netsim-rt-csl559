// Trace Analysis tab: renders hotel trace distributions from /api/booking/trace_series.
(function () {
  const { escHtml, fmtNum, fmtPct, renderChart, registerTab, getPrecomputed } = window.BookSim;

  function buildBinLabels(edges) {
    if (!Array.isArray(edges) || edges.length < 2) return [];
    const labels = [];
    for (let i = 0; i < edges.length - 1; i++) {
      labels.push(`${Math.round(edges[i])}-${Math.round(edges[i + 1])}`);
    }
    return labels;
  }

  function renderHotelCharts(hotelName, hotelData) {
    if (!hotelData) return;

    const badges = document.getElementById("trace-summary-badges");
    if (badges) {
      const overallCancel = hotelData.cancellation_rate ? hotelData.cancellation_rate.overall : null;
      badges.innerHTML = `
        <span class="badge badge-primary">Requests: ${hotelData.n_requests}</span>
        <span class="badge badge-outline">Total Capacity: ${hotelData.total_capacity} rooms</span>
        <span class="badge badge-warning">Overall Cancel Rate: ${fmtPct(overallCancel, 1)}</span>
      `;
    }

    // 1. Requests per week (line)
    const weekly = hotelData.requests_per_created_day_weekly || [];
    renderChart("trace-requests-weekly-chart", {
      tooltip: { trigger: "axis" },
      xAxis: { type: "category", data: weekly.map((d) => d.date), name: "Week" },
      yAxis: { type: "value", name: "Requests" },
      series: [
        {
          name: `${hotelName} Requests/Week`,
          type: "line",
          smooth: false,
          showSymbol: false,
          data: weekly.map((d) => d.requests),
          lineStyle: { width: 2, color: "#3b82f6" },
          areaStyle: { color: "rgba(59, 130, 246, 0.15)" },
        },
      ],
    });

    // 2. Lead-time histogram (bar)
    const lt = hotelData.lead_time_histogram || {};
    renderChart("trace-leadtime-chart", {
      tooltip: { trigger: "axis" },
      xAxis: {
        type: "category",
        data: buildBinLabels(lt.bin_edges),
        name: "Lead Time (days)",
        axisLabel: { rotate: 30 },
      },
      yAxis: { type: "value", name: "Count" },
      series: [
        {
          name: "Bookings",
          type: "bar",
          data: lt.counts || [],
          itemStyle: { color: "#10b981" },
        },
      ],
    });

    // 3a. Cancellation rate by deposit_type
    const cancel = hotelData.cancellation_rate || {};
    const depMap = cancel.by_deposit_type || {};
    const depKeys = Object.keys(depMap);
    renderChart("trace-cancel-deposit-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      xAxis: { type: "category", data: depKeys },
      yAxis: {
        type: "value",
        name: "Cancel Rate",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: [
        {
          name: "Cancel Rate",
          type: "bar",
          data: depKeys.map((k) => depMap[k]),
          itemStyle: { color: "#f59e0b" },
        },
      ],
    });

    // 3b. Cancellation rate by customer_type
    const custMap = cancel.by_customer_type || {};
    const custKeys = Object.keys(custMap);
    renderChart("trace-cancel-customer-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtPct(v, 1),
      },
      xAxis: { type: "category", data: custKeys },
      yAxis: {
        type: "value",
        name: "Cancel Rate",
        max: 1.0,
        axisLabel: { formatter: (v) => (v * 100).toFixed(0) + "%" },
      },
      series: [
        {
          name: "Cancel Rate",
          type: "bar",
          data: custKeys.map((k) => custMap[k]),
          itemStyle: { color: "#a855f7" },
        },
      ],
    });

    // 4. Positive wait_days histogram
    const wd = hotelData.positive_wait_days_histogram || {};
    renderChart("trace-waitdays-chart", {
      tooltip: { trigger: "axis" },
      xAxis: {
        type: "category",
        data: buildBinLabels(wd.bin_edges),
        name: "Wait Days (>0)",
        axisLabel: { rotate: 30 },
      },
      yAxis: { type: "value", name: "Count" },
      series: [
        {
          name: "Wait Days > 0",
          type: "bar",
          data: wd.counts || [],
          itemStyle: { color: "#38bdf8" },
        },
      ],
    });
    const wdCap = document.getElementById("trace-waitdays-caption");
    if (wdCap) {
      wdCap.textContent = `Requests with wait_days > 0: n = ${wd.n || 0} (${fmtPct(wd.share_gt_0, 2)} of ${hotelData.n_requests}).`;
    }

    // 5. Weekly occupancy / capacity series
    const occ = hotelData.daily_occupancy_over_capacity_weekly || [];
    renderChart("trace-occupancy-chart", {
      tooltip: {
        trigger: "axis",
        valueFormatter: (v) => fmtNum(v, 3),
      },
      xAxis: { type: "category", data: occ.map((d) => d.date), name: "Week" },
      yAxis: { type: "value", name: "Occupancy / Capacity" },
      series: [
        {
          name: "Occupancy / Capacity",
          type: "line",
          showSymbol: false,
          data: occ.map((d) => d.occupancy_over_capacity),
          lineStyle: { width: 2, color: "#ef4444" },
          areaStyle: { color: "rgba(239, 68, 68, 0.14)" },
        },
      ],
    });
  }

  async function initTraceTab() {
    const sel = document.getElementById("trace-hotel-select");
    const data = await getPrecomputed("trace_series");
    if (!data || !data.hotels) return;

    const hotels = Object.keys(data.hotels);
    if (!window.BookSim.state.loadedTabs["trace-tab"]) {
      sel.innerHTML = hotels
        .map((h) => `<option value="${escHtml(h)}">${escHtml(h)}</option>`)
        .join("");
      sel.addEventListener("change", () => {
        renderHotelCharts(sel.value, data.hotels[sel.value]);
      });
      window.BookSim.state.loadedTabs["trace-tab"] = true;
    }

    const activeHotel = sel.value || hotels[0];
    if (activeHotel) {
      renderHotelCharts(activeHotel, data.hotels[activeHotel]);
    }
  }

  registerTab("trace-tab", initTraceTab);
})();
