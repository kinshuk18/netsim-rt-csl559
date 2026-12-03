// Custom Strategy tab: sandboxed select_next(queue, now, state) runner & comparison vs virtual_queue.
(function () {
  const {
    escHtml,
    fmtNum,
    fmtPct,
    fmtVal,
    fetchJson,
    registerTab,
    getPrecomputed,
    populateHotelRoomSelectors,
  } = window.BookSim;

  const TEMPLATES = {
    repeat: `def select_next(queue, now, state):
    # Prioritize repeated guests, falling back to FIFO head
    for idx, req in enumerate(queue):
        if req.is_repeated_guest == 1:
            return idx
    return 0
`,
    fcfs: `def select_next(queue, now, state):
    # Pure First-Come First-Served
    return 0
`,
  };

  function findNearestShootoutRhoKey(shootout, targetRho) {
    if (!shootout || !shootout.by_rho) return null;
    const keys = Object.keys(shootout.by_rho);
    if (!keys.length) return null;
    if (targetRho == null) {
      if (keys.includes("2")) return "2";
      if (keys.includes("2.0")) return "2.0";
      return keys[0];
    }
    let bestKey = keys[0];
    let bestDiff = Math.abs(Number(keys[0]) - Number(targetRho));
    for (const k of keys) {
      const diff = Math.abs(Number(k) - Number(targetRho));
      if (diff < bestDiff) {
        bestDiff = diff;
        bestKey = k;
      }
    }
    return bestKey;
  }

  function renderComparisonTable(customMetrics, shootout, targetRho) {
    const tableBox = document.getElementById("custom-compare-table");
    const rhoBadge = document.getElementById("custom-compare-rho-badge");
    if (!shootout || !shootout.by_rho) {
      tableBox.innerHTML = `<p class="text-muted">Precomputed shootout.json unavailable.</p>`;
      return;
    }
    const rhoKey = findNearestShootoutRhoKey(shootout, targetRho);
    const vq = (((shootout.by_rho[rhoKey] || {}).strategies) || {}).virtual_queue;
    if (rhoBadge) {
      rhoBadge.textContent = `shootout rho: ${rhoKey}`;
    }
    if (!vq) {
      tableBox.innerHTML = `<p class="text-muted">virtual_queue baseline missing in shootout.json.</p>`;
      return;
    }

    const cw = customMetrics.wait_s || {};
    const vw = vq.wait_s || {};
    // "–" when either side is missing: a delta against an absent value would be invented.
    const delta = (a, b, fmt, unit = "") => (a == null || b == null ? "–" : fmt(a - b) + unit);
    const pct = (v) => fmtPct(v, 2), num = (v) => fmtNum(v, 2);
    const rows = [
      {
        label: "Fill Ratio",
        cVal: fmtPct(customMetrics.fill_ratio, 2),
        vVal: fmtPct(vq.fill_ratio, 2),
        delta: delta(customMetrics.fill_ratio, vq.fill_ratio, pct),
      },
      {
        label: "Success Rate",
        cVal: fmtPct(customMetrics.success_rate, 2),
        vVal: fmtPct(vq.success_rate, 2),
        delta: delta(customMetrics.success_rate, vq.success_rate, pct),
      },
      {
        label: "Time to Fill (s)",
        cVal: customMetrics.time_to_fill_s == null ? "unfilled" : fmtNum(customMetrics.time_to_fill_s, 2),
        vVal: vq.time_to_fill_s == null ? "unfilled" : fmtNum(vq.time_to_fill_s, 2),
        delta: delta(customMetrics.time_to_fill_s, vq.time_to_fill_s, num, " s"),
      },
      {
        label: "Wait p50 (s)",
        cVal: fmtNum(cw.p50, 2),
        vVal: fmtNum(vw.p50, 2),
        delta: delta(cw.p50, vw.p50, num, " s"),
      },
      {
        label: "Wait p99 (s)",
        cVal: fmtNum(cw.p99, 2),
        vVal: fmtNum(vw.p99, 2),
        delta: delta(cw.p99, vw.p99, num, " s"),
      },
      {
        label: "Eligible Reject Rate",
        cVal: fmtPct(customMetrics.eligible_reject_rate, 2),
        vVal: fmtPct(vq.eligible_reject_rate, 2),
        delta: delta(customMetrics.eligible_reject_rate, vq.eligible_reject_rate, pct),
      },
      {
        label: "Max Queue",
        cVal: fmtVal(customMetrics.max_queue),
        vVal: fmtVal(vq.max_queue),
        delta: delta(customMetrics.max_queue, vq.max_queue, String),
      },
      {
        label: "Jain Fairness",
        cVal: fmtNum(customMetrics.jain_customer_type_success, 4),
        vVal: fmtNum(vq.jain_customer_type_success, 4),
        delta: delta(customMetrics.jain_customer_type_success, vq.jain_customer_type_success, (v) => fmtNum(v, 4)),
      },
    ];

    tableBox.innerHTML = `
      <table>
        <thead>
          <tr>
            <th>Metric</th>
            <th>Custom Strategy</th>
            <th>Virtual Queue (shootout &rho;=${escHtml(rhoKey)})</th>
            <th>Delta (Custom - VQ)</th>
          </tr>
        </thead>
        <tbody>
          ${rows
            .map(
              (r) => `
            <tr>
              <td><strong>${escHtml(r.label)}</strong></td>
              <td>${escHtml(r.cVal)}</td>
              <td>${escHtml(r.vVal)}</td>
              <td><code>${escHtml(r.delta)}</code></td>
            </tr>
          `
            )
            .join("")}
        </tbody>
      </table>
    `;
  }

  function renderCustomMetrics(data, shootout, targetRho) {
    const m = data.metrics || {};
    const w = m.wait_s || {};
    const fallbackUsed = Boolean(data.fallback_used);

    const fbBadge = document.getElementById("custom-fallback-badge");
    if (fbBadge) {
      fbBadge.textContent = `fallback_used: ${fallbackUsed}`;
      fbBadge.className = fallbackUsed ? "badge badge-warning" : "badge badge-success";
    }

    const statusNote = document.getElementById("custom-status-note");
    if (statusNote) {
      if (m.custom_error) {
        statusNote.textContent = `Sandbox fallback reason: ${m.custom_error}`;
        statusNote.className = "alert alert-warning mb-3";
        statusNote.classList.remove("hidden");
      } else {
        statusNote.textContent = `Custom selector executed cleanly (${data.cached ? "cached" : "fresh"}).`;
        statusNote.className = "alert alert-info mb-3";
        statusNote.classList.remove("hidden");
      }
    }

    const cards = [
      { label: "Success Rate", val: fmtPct(m.success_rate, 2), sub: `${fmtVal(m.confirmed)} / ${fmtVal(m.demand_R)}` },
      { label: "Fill Ratio", val: fmtPct(m.fill_ratio, 2), sub: `${fmtVal(m.confirmed)} / ${fmtVal(m.seats_C)}` },
      { label: "Time to Fill", val: m.time_to_fill_s == null ? "unfilled" : `${fmtNum(m.time_to_fill_s, 2)} s`, sub: `rho = ${fmtNum(m.rho_analytic, 3)}` },
      { label: "Wait p50 / p95 / p99", val: `${fmtNum(w.p50, 2)} / ${fmtNum(w.p95, 2)} / ${fmtNum(w.p99, 2)} s`, sub: "wait_s quantiles" },
      { label: "Max Queue", val: fmtVal(m.max_queue), sub: `mean ${fmtNum(m.queue_len_mean, 2)}` },
      { label: "Eligible Reject", val: fmtPct(m.eligible_reject_rate, 2), sub: `total reject ${fmtPct(m.reject_rate, 2)}` },
      { label: "Jain Fairness", val: fmtNum(m.jain_customer_type_success, 4), sub: "by customer_type" },
    ];

    document.getElementById("custom-metrics-grid").innerHTML = cards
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

    renderComparisonTable(m, shootout, targetRho);
  }

  async function handleRunCustom() {
    const btn = document.getElementById("btn-run-custom");
    const alert503 = document.getElementById("custom-503-alert");
    const alertErr = document.getElementById("custom-error-alert");
    alert503.classList.add("hidden");
    alertErr.classList.add("hidden");

    const metaDefaults = (window.BookSim.state.meta && window.BookSim.state.meta.defaults) || {};
    const rhoRaw = document.getElementById("custom-rho").value.trim();
    const targetRho = rhoRaw === "" ? null : Number(rhoRaw);

    const payload = {
      hotel: document.getElementById("custom-hotel").value,
      room_type: document.getElementById("custom-room-type").value,
      strategy: "custom",
      scarcity: metaDefaults.scarcity != null ? Number(metaDefaults.scarcity) : 2.0,
      gateways: metaDefaults.G != null ? parseInt(metaDefaults.G, 10) : 8,
      pay_mean_s: metaDefaults.pay_mean_s != null ? Number(metaDefaults.pay_mean_s) : 1.0,
      pay_cv: metaDefaults.pay_cv != null ? Number(metaDefaults.pay_cv) : 0.5,
      rho: targetRho,
      seed: parseInt(document.getElementById("custom-seed").value, 10),
      code: document.getElementById("custom-code-editor").value,
    };

    btn.disabled = true;
    btn.textContent = "Running in sandbox...";
    try {
      const [simRes, shootout] = await Promise.all([
        fetchJson("/api/booking/custom", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }),
        getPrecomputed("shootout"),
      ]);

      if (simRes.status === 503) {
        alert503.textContent =
          (simRes.data && (simRes.data.error || simRes.data.detail)) ||
          "Dataset not on this server; use precomputed endpoints.";
        alert503.classList.remove("hidden");
        return;
      }
      if (!simRes.ok || !simRes.data) {
        alertErr.textContent =
          (simRes.data && (simRes.data.error || JSON.stringify(simRes.data.detail || simRes.data))) ||
          `Custom execution error (HTTP ${simRes.status})`;
        alertErr.classList.remove("hidden");
        return;
      }
      renderCustomMetrics(simRes.data, shootout, targetRho);
    } catch (err) {
      alertErr.textContent = `Request failed: ${err.message}`;
      alertErr.classList.remove("hidden");
    } finally {
      btn.disabled = false;
      btn.textContent = "Run Custom Strategy";
    }
  }

  async function initCustomTab() {
    if (!window.BookSim.state.loadedTabs["custom-tab"]) {
      const defaults = (window.BookSim.state.meta && window.BookSim.state.meta.defaults) || {};
      populateHotelRoomSelectors(
        "custom-hotel",
        "custom-room-type",
        defaults.hotel || "City Hotel",
        defaults.room_type || "A"
      );

      const editor = document.getElementById("custom-code-editor");
      editor.value = TEMPLATES.repeat;

      document.getElementById("btn-custom-template-repeat").addEventListener("click", () => {
        editor.value = TEMPLATES.repeat;
      });
      document.getElementById("btn-custom-template-fcfs").addEventListener("click", () => {
        editor.value = TEMPLATES.fcfs;
      });
      document.getElementById("btn-run-custom").addEventListener("click", handleRunCustom);

      window.BookSim.state.loadedTabs["custom-tab"] = true;
    }

    const shootout = await getPrecomputed("shootout");
    if (shootout && document.getElementById("custom-compare-table").innerHTML.trim() === "") {
      const rhoKey = findNearestShootoutRhoKey(shootout, 2.0);
      const badge = document.getElementById("custom-compare-rho-badge");
      if (badge) badge.textContent = `shootout rho: ${rhoKey}`;
      document.getElementById("custom-compare-table").innerHTML =
        `<p class="text-muted">Run your custom strategy to compare against <code>virtual_queue</code> at &rho; = ${escHtml(rhoKey)}.</p>`;
    }
  }

  registerTab("custom-tab", initCustomTab);
})();
