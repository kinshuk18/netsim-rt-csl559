// Shared helpers, state, navigation, and ECharts management for BookSim UI.
(function () {
  const STRATEGY_ORDER = [
    "baseline_race",
    "virtual_queue",
    "payment_queue",
    "leaky_bucket",
    "custom",
  ];

  const STRATEGY_LABELS = {
    baseline_race: "Baseline Race",
    virtual_queue: "Virtual Queue",
    payment_queue: "Payment Queue",
    leaky_bucket: "Leaky Bucket",
    custom: "Custom Strategy",
  };

  const STRATEGY_COLORS = {
    baseline_race: "#6b7280",
    virtual_queue: "#1e40af",
    payment_queue: "#0f766e",
    leaky_bucket: "#a16207",
    custom: "#57534e",
  };

  const state = {
    meta: null,
    headline: null,
    traceSeries: null,
    shootout: null,
    sweep: null,
    sensitivity: null,
    charts: {},
    tabHandlers: {},
    loadedTabs: {},
  };

  function escHtml(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtNum(val, digits = 2) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) {
      return "–";
    }
    return Number(val).toFixed(digits);
  }

  function fmtPct(val, digits = 1) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) {
      return "–";
    }
    return (Number(val) * 100).toFixed(digits) + "%";
  }

  /* A raw API value, or "–" when it is missing. */
  function fmtVal(val) {
    return val === null || val === undefined ? "–" : String(val);
  }

  async function fetchJson(url, options) {
    const res = await fetch(url, options);
    let data = null;
    try {
      data = await res.json();
    } catch (_) {
      data = null;
    }
    return { ok: res.ok, status: res.status, data };
  }

  function renderChart(domId, option) {
    const dom = document.getElementById(domId);
    if (!dom || typeof echarts === "undefined") return null;
    if (state.charts[domId]) {
      state.charts[domId].dispose();
    }
    const chart = echarts.init(dom, (window.RT && RT.THEME) || null);
    // An x-axis name at the default position (right end) is clipped: centre it under the tick labels instead.
    const x = option.xAxis;
    const named = x && x.name
      ? { xAxis: Object.assign({ nameLocation: "middle", nameGap: x.axisLabel && x.axisLabel.rotate ? 46 : 28 }, x) }
      : {};
    chart.setOption(
      Object.assign(
        {
          backgroundColor: "transparent",
          grid: { left: 55, right: 24, top: 44, bottom: 42, containLabel: true },
        },
        option,
        named
      )
    );
    state.charts[domId] = chart;
    return chart;
  }

  function resizeCharts() {
    Object.values(state.charts).forEach((c) => {
      if (c && typeof c.resize === "function") {
        c.resize();
      }
    });
  }

  function registerTab(tabId, handler) {
    state.tabHandlers[tabId] = handler;
  }

  async function activateTab(tabId) {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabId);
    });
    document.querySelectorAll(".tab-content").forEach((sec) => {
      sec.classList.toggle("active", sec.id === tabId);
    });
    const handler = state.tabHandlers[tabId];
    if (typeof handler === "function") {
      await handler();
    }
    setTimeout(resizeCharts, 80);
  }

  function initTabs() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        activateTab(btn.dataset.tab);
      });
    });
    window.addEventListener("resize", resizeCharts);
  }

  async function checkHealth() {
    const badge = document.getElementById("server-status");
    try {
      const { ok, data } = await fetchJson("/api/health");
      if (ok && data) {
        badge.textContent = `Online (${data.version || "ok"})`;
        badge.className = "badge badge-success";
      } else {
        badge.textContent = "Degraded";
        badge.className = "badge badge-warning";
      }
    } catch (_) {
      badge.textContent = "Offline";
      badge.className = "badge badge-danger";
    }
  }

  async function loadMeta() {
    const dsBadge = document.getElementById("dataset-status");
    const { ok, data } = await fetchJson("/api/booking/meta");
    if (ok && data) {
      state.meta = data;
      if (dsBadge) {
        if (data.dataset_available) {
          dsBadge.textContent = "Dataset: Available";
          dsBadge.className = "badge badge-success";
        } else {
          dsBadge.textContent = "Dataset: Precomputed Only";
          dsBadge.className = "badge badge-warning";
        }
      }
    }
    return state.meta;
  }

  function populateHotelRoomSelectors(hotelSelectId, roomSelectId, defaultHotel, defaultRoom) {
    const hotelSel = document.getElementById(hotelSelectId);
    const roomSel = document.getElementById(roomSelectId);
    if (!hotelSel || !roomSel || !state.meta || !state.meta.hotels) return;

    const hotels = state.meta.hotels;
    const hotelNames = Object.keys(hotels);
    hotelSel.innerHTML = hotelNames
      .map((h) => `<option value="${escHtml(h)}">${escHtml(h)}</option>`)
      .join("");
    if (defaultHotel && hotels[defaultHotel]) {
      hotelSel.value = defaultHotel;
    }

    function refreshRooms() {
      const h = hotelSel.value;
      const rooms = hotels[h] || {};
      const rKeys = Object.keys(rooms);
      roomSel.innerHTML = rKeys
        .map((r) => `<option value="${escHtml(r)}">${escHtml(r)} (cap ${rooms[r]})</option>`)
        .join("");
      if (defaultRoom && rooms[defaultRoom] !== undefined) {
        roomSel.value = defaultRoom;
      }
    }

    hotelSel.addEventListener("change", refreshRooms);
    refreshRooms();
  }

  async function getPrecomputed(key) {
    const stateMap = {
      headline: "headline",
      trace_series: "traceSeries",
      shootout: "shootout",
      sweep: "sweep",
      sensitivity: "sensitivity",
    };
    const prop = stateMap[key];
    if (prop && state[prop]) return state[prop];
    const { ok, data } = await fetchJson(`/api/booking/${key}`);
    if (ok && data && prop) {
      state[prop] = data;
    }
    return data;
  }

  document.addEventListener("DOMContentLoaded", async () => {
    initTabs();
    await Promise.all([checkHealth(), loadMeta()]);
    await activateTab("overview-tab");
  });

  window.BookSim = {
    STRATEGY_ORDER,
    STRATEGY_LABELS,
    STRATEGY_COLORS,
    state,
    escHtml,
    fmtNum,
    fmtPct,
    fmtVal,
    fetchJson,
    renderChart,
    resizeCharts,
    registerTab,
    activateTab,
    getPrecomputed,
    populateHotelRoomSelectors,
  };
})();
