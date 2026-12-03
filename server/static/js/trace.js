// Trace Analysis tab: renders hotel trace distributions from /api/booking/trace_series.
(function () {
  const { escHtml, fmtNum, fmtPct, fmtVal, renderChart, registerTab, getPrecomputed } = window.BookSim;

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
        <span class="badge badge-primary">Requests: ${fmtVal(hotelData.n_requests)}</span>
        <span class="badge badge-outline">Total Capacity: ${fmtVal(hotelData.total_capacity)} rooms</span>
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
          lineStyle: { width: 2, color: "#1e40af" },
          areaStyle: { color: "rgba(30, 64, 175, 0.12)" },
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
          itemStyle: { color: "#15803d" },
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
          itemStyle: { color: "#a16207" },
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
          itemStyle: { color: "#57534e" },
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
          itemStyle: { color: "#0f766e" },
        },
      ],
    });
    const wdCap = document.getElementById("trace-waitdays-caption");
    if (wdCap) {
      wdCap.textContent = `Requests with wait_days > 0: n = ${fmtVal(wd.n)} (${fmtPct(wd.share_gt_0, 2)} of ${fmtVal(hotelData.n_requests)}).`;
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
          lineStyle: { width: 2, color: "#b91c1c" },
          areaStyle: { color: "rgba(185, 28, 28, 0.12)" },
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
