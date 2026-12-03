/* Shared helpers for the Real-Time Booking System pages (no external CDNs). */
(function () {
  "use strict";

  const PAGES = [
    ["index.html", "Book"],
    ["control.html", "Control Room"],
    ["analysis.html", "Trace Analysis"],
    ["compare.html", "Compare"],
    ["lab.html", "Simulator Lab"],
  ];

  function renderNav() {
    const host = document.getElementById("site-nav");
    if (!host) return;
    const here = (location.pathname.split("/").pop() || "index.html").toLowerCase();
    host.innerHTML =
      '<a class="brand" href="index.html">RTBS<span>CSL559</span></a>' +
      PAGES.map(([href, label]) =>
        `<a class="nav-link${here === href ? " active" : ""}" href="${href}">${label}</a>`).join("");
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
    if (!c) c = echarts.init(el, null, { renderer: "canvas" });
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

  const baseAxis = {
    axisLine: { lineStyle: { color: "#3a4a6b" } },
    axisLabel: { color: "#9fb0cc" },
    splitLine: { lineStyle: { color: "#1f2a44" } },
  };

  window.RT = { renderNav, esc, fmt, userId, newKey, api, liveSource, chart, MODE_LABEL, baseAxis,
    storeGet, storeSet };
  document.addEventListener("DOMContentLoaded", renderNav);
})();
