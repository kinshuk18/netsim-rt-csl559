/* Phone page: join the stage run of the twin and follow one ticket in plain words. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => RT.esc(v);
  const disp = (id) => TwinView.disp(id || "");
  const nice = (text) => String(text || "").replace(/\bapp(\d+)\b/g, (_, n) => "app-" + (Number(n) + 1));

  let runId = new URLSearchParams(location.search).get("run") || "";
  if (!/^tw_[0-9a-f]{12}$/.test(runId)) runId = "";
  let ticket = null;
  let timer = null;

  function failText(v) {
    const n = disp(v.fail_node);
    switch (v.outcome) {
      case "server_queue_full": return `${n} is overloaded: its queue was full (HTTP 503)`;
      case "request_timeout": return `${n} did not answer in time: your request timed out (HTTP 504)`;
      case "server_down": return `${n} is down: it was killed while handling your request (HTTP 502)`;
      case "shed": return `${n} shed load to protect itself (HTTP 503)`;
      case "lb_down": return "The load balancer is down (HTTP 502)";
      case "no_healthy_backend": return "The load balancer had no healthy app server to send you to (HTTP 503)";
      case "rate_limited": return "The edge rate limiter turned you away: too many requests (HTTP 429)";
      case "sold_out": return "Sold out";
      case "rejected_busy": return "Turned away: every room or payment slot was busy at that instant, and this design has no waiting room";
      case "hold_expired": return "Your room hold expired before the payment finished";
      case "payment_declined": return v.forced_decline ? "The presenter declined your payment (simulated card)" : "Payment declined (simulated card)";
      case "payment_timeout": return v.context === "outage" ? "Payment gateway timed out during the outage" : "Payment gateway timed out";
      case "circuit_open": return "The circuit breaker was open: the payment gateway was failing, so your payment was refused at once";
      case "db_unavailable": return "The database primary was unavailable";
      case "cas_conflict_exhausted": return "Too many people updated the room count at once (compare-and-set conflicts)";
      default: return v.outcome;
    }
  }

  function steps(v) {
    const out = [];
    const routed = v.route ? `Routed to ${disp(v.route)}` : "Request sent";
    const sawWait = (v.path || []).some((p) => p[2] === "join") || v.position != null;
    const failed = v.outcome && v.outcome !== "confirmed";
    out.push([routed, v.route ? "done" : "now"]);
    if (v.phase === "waiting") {
      const eta = v.eta_s != null ? `, about ${Math.max(1, Math.round(v.eta_s))} s` : "";
      out.push([`Waiting room #${v.position != null ? v.position : "?"}${eta}`, "now"]);
    } else if (sawWait && (v.phase !== "joining")) out.push(["Waiting room", failed && !v.room ? "" : "done"]);
    if (v.phase === "paying") out.push([`Holding room ${v.room || ""}, paying` + (v.hold_left_s != null ? ` (hold ${Math.round(v.hold_left_s)} s left)` : ""), "now"]);
    else if (v.room && v.phase !== "joining") out.push([`Held room ${v.room}`, "done"]);
    if (v.outcome === "confirmed") out.push(["Confirmed", "ok"]);
    else if (failed) out.push([v.outcome === "sold_out" ? "Sold out" : `Failed at ${disp(v.fail_node) || "the twin"} (details below)`, "fail"]);
    return out;
  }

  function render(v) {
    $("tj-tag").textContent = v.tag; $("tj-tag2").textContent = v.tag;
    $("tj-clock").textContent = `sim t = ${v.t_now.toFixed(1)} s`;
    const st = steps(v);
    $("tj-steps").innerHTML = st.map(([t, c]) => `<li class="${c}">${esc(t)}</li>`).join("");
    const failed = v.outcome && v.outcome !== "confirmed";
    $("tj-head").textContent = v.outcome === "confirmed" ? "Confirmed" : failed ? "Your ticket failed" :
      v.phase === "waiting" ? "In the waiting room" : v.phase === "paying" ? "Paying" : "Working on it";
    $("tj-head").style.color = v.outcome === "confirmed" ? "var(--ok)" : failed ? "var(--bad)" : "";
    const fin = $("tj-final");
    if (v.outcome === "confirmed" && v.twin_ticket) {
      fin.innerHTML = `<div class="alert info"><b>Twin ticket ${esc(v.twin_ticket)}</b>Room ${esc(v.room || "")} in the simulated platform.</div>` +
        `<div class="ph-qr"><div class="box">${window.QR ? QR.svg(v.twin_ticket, 168) : ""}</div>` +
        `<div class="xsmall muted">Twin ticket (simulated platform)</div></div>`;
    } else if (failed) {
      fin.innerHTML = `<div class="alert bad"><b>${esc(disp(v.fail_node) || "Failed")}</b>${esc(failText(v))}</div>`;
    } else fin.innerHTML = "";
    $("tj-again").classList.toggle("hidden", !v.outcome || v.finished_run);
    $("tj-again").textContent = v.outcome === "confirmed" ? "Join again" : "Try again";
    $("tj-path").innerHTML = (v.path || []).map((p) => `<li>${Number(p[0]).toFixed(3)} ${esc(disp(p[1]))}: ${esc(nice(p[2]))}</li>`).join("");
  }

  async function poll() {
    if (!ticket) return;
    try {
      const v = await RT.api(`/api/twin/runs/${runId}/ticket/${ticket}`);
      render(v);
      if (v.outcome) { timer = null; return; }
    } catch (e) {
      if (e.status === 404) { $("tj-err").textContent = "This run has ended or expired."; reset(); return; }
    }
    timer = setTimeout(poll, 1000);
  }

  function reset() {
    ticket = null;
    $("tj-status").classList.add("hidden");
    $("tj-intro").classList.remove("hidden");
  }

  async function join() {
    $("tj-err").textContent = "";
    if (!runId) {
      try { const s = await RT.api("/api/twin/stage"); runId = s.run_id || ""; } catch (e) { /* ignore */ }
    }
    if (!runId) { $("tj-err").textContent = "No stage run is live yet. Wait for the presenter to start one."; return; }
    $("tj-join").disabled = true;
    try {
      const r = await RT.api(`/api/twin/runs/${runId}/join`, { method: "POST", headers: { "X-User-Id": RT.userId() },
        body: JSON.stringify({ decline: $("tj-decline").checked }) });
      ticket = r.ticket_id;
      RT.storeSet("twin_ticket_" + runId, ticket);
      $("tj-decline").checked = false;
      $("tj-intro").classList.add("hidden");
      $("tj-status").classList.remove("hidden");
      $("tj-tag").textContent = r.tag;
      if (timer) clearTimeout(timer);
      poll();
    } catch (e) {
      $("tj-err").textContent = (e.body && e.body.detail) || e.message;
    } finally { $("tj-join").disabled = false; }
  }

  $("tj-join").onclick = join;
  $("tj-again").onclick = () => { reset(); join(); };
  $("tj-run").textContent = runId ? `Stage run ${runId}` : "Joins the current stage run.";
  if (runId) {
    const saved = RT.storeGet("twin_ticket_" + runId);
    if (saved && /^tk_[0-9a-f]{16}$/.test(saved)) {
      ticket = saved;
      $("tj-intro").classList.add("hidden");
      $("tj-status").classList.remove("hidden");
      poll();
    }
  }
})();
