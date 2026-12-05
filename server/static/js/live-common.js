/* Shared helpers for the Real-Time Booking System pages (no external CDNs). */
(function () {
  "use strict";

  const PAGES = [
    ["twin.html", "Twin Stage"],
    ["index.html", "Book"],
    ["control.html", "Control Room"],
    ["analysis.html", "Trace Analysis"],
    ["compare.html", "Compare"],
    ["lab.html", "Simulator Lab"],
    ["help.html", "How to use"],
  ];

  const REPO_URL = "https://github.com/kinshuk18/netsim-rt-csl559";

  function renderNav() {
    const host = document.getElementById("site-nav");
    if (!host) return;
    const here = (location.pathname.split("/").pop() || "index.html").toLowerCase();
    host.innerHTML =
      '<div class="bar-inner">' +
      '<a class="wordmark" href="index.html">BookSim Live</a>' +
      '<nav class="tabs" aria-label="Main">' +
      PAGES.map(([href, label]) =>
        `<a class="nav-link${here === href ? " active" : ""}" href="${href}"${here === href ? ' aria-current="page"' : ""}>${label}</a>`).join("") +
      "</nav>" +
      '<span class="sale-status" id="hdr-sale-status" title="Status of the current sale (from /api/live/current)">' +
      '<span class="dot"></span><span class="txt">Sale: loading</span></span></div>';
    refreshStatus();
    setInterval(refreshStatus, 5000);
  }

  /* Header label from the API: Not started / Open / Sold out / Ended (or No sale). */
  function saleStatusLabel(s) {
    if (!s || !s.sale_id) return ["No sale", ""];
    if (s.status === "created") return ["Not started", "held"];
    if (s.status === "ended") return ["Ended", ""];
    if (s.kpi && s.kpi.sold >= s.kpi.seats) return ["Sold out", "bad"];
    return ["Open", "ok"];
  }
  async function refreshStatus() {
    const el = document.getElementById("hdr-sale-status");
    if (!el) return;
    try {
      const r = await fetch("/api/live/current");
      const s = await r.json();
      const [label, cls] = saleStatusLabel(s);
      el.querySelector(".dot").className = "dot " + cls;
      el.querySelector(".txt").textContent = "Sale: " + label;
    } catch (e) {
      el.querySelector(".dot").className = "dot";
      el.querySelector(".txt").textContent = "Sale: unavailable";
    }
  }

  function renderFooter() {
    const host = document.getElementById("site-footer");
    if (!host) return;
    const src = host.querySelector(".src");
    const srcHtml = src ? src.outerHTML : "";
    host.innerHTML = '<div class="inner">' +
      "<div>CSL559 Computer Systems Design, IIT Bhilai &middot; " +
      `<a href="${REPO_URL}">Source repository</a></div>` +
      "<div>Data: Hotel Booking Demand dataset (Antonio et al., 2019)</div>" +
      srcHtml + '<div class="consent-line"></div></div>';
    fetch("/api/live/config").then((r) => r.json()).then((c) => {
      const el = host.querySelector(".consent-line");
      if (el && c && c.consent) el.textContent = c.consent;
    }).catch(() => {});
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function fmt(v, d = 1) {
    if (v == null || Number.isNaN(Number(v))) return "–";
    return Number(v).toFixed(d);
  }

  function storeGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function storeSet(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } }

  function userId() {
    let id = storeGet("rtbs_user_id");
    if (!id) {
      const a = new Uint8Array(12);
      (window.crypto || window.msCrypto).getRandomValues(a);
      id = "u-" + Array.from(a, (b) => b.toString(16).padStart(2, "0")).join("");
      storeSet("rtbs_user_id", id);
    }
    return id;
  }

  function newKey() {
    const a = new Uint8Array(8);
    window.crypto.getRandomValues(a);
    return Array.from(a, (b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    const res = await fetch(path, Object.assign({}, opts, { headers }));
    let body = null;
    try { body = await res.json(); } catch (e) { body = null; }
    if (!res.ok) {
      const err = new Error((body && (body.detail || body.error)) || res.statusText);
      err.status = res.status; err.body = body;
      throw err;
    }
    return body;
  }

  /* SSE with automatic polling fallback. onData(obj) is called with each message. */
  function liveSource(url, eventName, onData, pollUrl, pollMs = 1000) {
    let es = null, timer = null, closed = false, failures = 0;
    function poll() {
      if (closed) return;
      fetch(pollUrl).then((r) => r.json()).then((d) => onData(d, true)).catch(() => {})
        .finally(() => { if (!closed) timer = setTimeout(poll, pollMs); });
    }
    function startSse() {
      if (!window.EventSource) { poll(); return; }
      es = new EventSource(url);
      es.addEventListener(eventName, (ev) => { failures = 0; onData(JSON.parse(ev.data), false); });
      es.onerror = () => {
        failures += 1;
        if (failures >= 3 && es) { es.close(); es = null; poll(); }
      };
    }
    startSse();
    return { close() { closed = true; if (es) es.close(); if (timer) clearTimeout(timer); } };
  }

  function chart(id, option) {
    const el = document.getElementById(id);
    if (!el || !window.echarts) return null;
    let c = echarts.getInstanceByDom(el);
    if (!c) c = echarts.init(el, THEME, { renderer: "canvas" });
    c.setOption(option, true);
    return c;
  }
  window.addEventListener("resize", () => {
    document.querySelectorAll(".chart").forEach((el) => {
      const c = window.echarts && echarts.getInstanceByDom(el);
      if (c) c.resize();
    });
  });

  const MODE_LABEL = {
    baseline_race: "Race (no queue)",
    virtual_queue: "Virtual queue (ST1)",
    payment_queue: "Payment queue (ST2)",
    leaky_bucket: "Leaky bucket (ST3)",
  };

  /* Replay sales are named "Replay <source> · <mode>", plus " · <n>x surge" when n is not 1 or " · custom <N> s"
     for a custom compression; show readable labels. */
  const SOURCE_LABEL = { peak_day: "real peak day", default_window: "real 7-day window" };
  function saleName(name) {
    const m = /^Replay (.+) · (\w+)( · (?:\d+x surge|custom [\d.]+ s))?$/.exec(name || "");
    if (!m) return name;
    const src = SOURCE_LABEL[m[1]] || (m[1].startsWith("captured:") ? "captured trace" : m[1]);
    return `Replay: ${src} · ${MODE_LABEL[m[2]] || m[2]}` + (m[3] || "");
  }

  /* One colour per mode on every page (matches --m-* in css/site.css). */
  const MODE_COLOR = {
    baseline_race: "#6b7280", virtual_queue: "#1e40af", payment_queue: "#0f766e", leaky_bucket: "#a16207",
    custom: "#57534e",
  };
  const C = { ink: "#111827", muted: "#4b5563", grid: "#e5e7eb", axis: "#9ca3af", brand: "#1e40af",
    ok: "#15803d", held: "#b45309", bad: "#b91c1c", na: "#9ca3af" };
  const FONT = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';

  const baseAxis = {
    axisLine: { lineStyle: { color: C.axis } },
    axisTick: { lineStyle: { color: C.axis } },
    axisLabel: { color: C.muted, fontFamily: FONT },
    nameTextStyle: { color: C.muted, fontFamily: FONT },
    splitLine: { lineStyle: { color: C.grid } },
  };

  /* Shared ECharts theme (light, system font, gray gridlines, muted palette). */
  const THEME = "booksim";
  if (window.echarts) {
    echarts.registerTheme(THEME, {
      color: [C.brand, MODE_COLOR.payment_queue, MODE_COLOR.leaky_bucket, MODE_COLOR.baseline_race, C.ok, C.bad, C.held],
      backgroundColor: "transparent",
      textStyle: { fontFamily: FONT, color: C.ink },
      title: { textStyle: { color: C.ink, fontFamily: FONT, fontWeight: 600, fontSize: 13 } },
      legend: { textStyle: { color: C.muted, fontFamily: FONT } },
      tooltip: { backgroundColor: "#ffffff", borderColor: C.grid, textStyle: { color: C.ink, fontFamily: FONT } },
      categoryAxis: baseAxis, valueAxis: baseAxis, logAxis: baseAxis, timeAxis: baseAxis,
    });
  }

  window.RT = { renderNav, esc, fmt, userId, newKey, api, liveSource, chart, MODE_LABEL, baseAxis,
    storeGet, storeSet, MODE_COLOR, C, THEME, FONT, saleStatusLabel, saleName };
  document.addEventListener("DOMContentLoaded", () => { renderNav(); renderFooter(); });
})();
