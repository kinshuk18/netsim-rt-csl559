/* Book page: join -> queue -> held seat -> pay -> confirmed ticket. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const uid = RT.userId();
  let sale = null;           // latest sale snapshot
  let seats = new Map();     // seat_id -> [tier, state]
  let seatVersionSale = null;
  let selTier = null;
  let ticket = null;         // latest ticket view
  let ticketSrc = null;
  let saleSrc = null;
  let countdownTimer = null;
  let failNext = false;

  function ticketKey(saleId) { return "rtbs_ticket_" + saleId; }

  /* ---------------------------------------------------------- sale stream */
  function onSale(s) {
    if (!s || !s.sale_id) {
      sale = null;
      $("no-sale").classList.remove("hidden");
      $("join-card").classList.add("hidden");
      $("ev-title").textContent = "Waiting for a sale…";
      $("ev-kicker").textContent = "Real-Time Booking System";
      $("ev-sub").textContent = "";
      $("tiers").innerHTML = "";
      return;
    }
    $("no-sale").classList.add("hidden");
    const changedSale = !sale || sale.sale_id !== s.sale_id;
    sale = s;
    if (changedSale || s.full || s.seats) {
      seats = new Map();
      (s.seats || []).forEach(([id, tier, st]) => seats.set(id, [tier, st]));
      seatVersionSale = s.sale_id;
      if (changedSale) resumeTicket();
    }
    (s.seat_diff || []).forEach(([id, st]) => { const v = seats.get(id); if (v) v[1] = st; });
    renderEvent();
    renderMap();
    if (!ticket || ticket.outcome) renderJoin();
    $("footer-src").textContent = "Data source: " + s.data_source +
      " Payment latency is modelled (lognormal mean " + s.params.pay_mean_s + " s, cv " + s.params.pay_cv + "), not measured.";
  }

  function renderEvent() {
    const s = sale;
    $("ev-kicker").textContent = (RT.MODE_LABEL[s.mode] || s.mode) + " · " + s.status;
    $("ev-title").textContent = "Flash sale: " + s.hotel + " rooms";
    const k = s.kpi;
    $("ev-sub").textContent = `${s.name} · ${k.available} of ${k.seats} rooms available · ${k.queue} in queue · ${k.held} being paid for`;
    if (!selTier && s.tiers.length) selTier = s.tiers[0].code;
    $("tiers").innerHTML = s.tiers.map((t) => `
      <div class="tier${t.code === selTier ? " sel" : ""}" data-tier="${RT.esc(t.code)}">
        <div class="small muted">${RT.esc(t.name)}</div>
        <div class="price">€${RT.fmt(t.price_eur, 0)}</div>
        <div class="left">${t.available} / ${t.count} left · median real ADR</div>
      </div>`).join("");
    document.querySelectorAll(".tier").forEach((el) => el.addEventListener("click", () => {
      selTier = el.dataset.tier; renderEvent();
    }));
  }

  function renderMap() {
    const mine = ticket && !ticket.outcome ? ticket.seat_id : (ticket && ticket.outcome === "confirmed" ? ticket.seat_id : null);
    const pick = sale && sale.mode === "baseline_race" && sale.status === "running" && (!ticket || ticket.outcome);
    let avail = 0;
    const html = [];
    seats.forEach(([tier, st], id) => {
      if (st === "available") avail += 1;
      const cls = "seat" + (st !== "available" ? " " + st : "") + (id === mine ? " mine" : "") +
        (pick && st === "available" ? " pickable" : "");
      html.push(`<button class="${cls}" data-seat="${id}" title="${id} · ${st}" aria-label="seat ${id} ${st}">${id.replace(/^([A-Z])0*/, "$1")}</button>`);
    });
    $("seatmap").innerHTML = html.join("");
    $("map-count").textContent = `${avail} available`;
    if (pick) {
      document.querySelectorAll(".seat.pickable").forEach((el) =>
        el.addEventListener("click", () => join(el.dataset.seat)));
    }
  }

  function renderJoin() {
    if (!sale) return;
    const running = sale.status === "running";
    $("join-card").classList.toggle("hidden", !running);
    $("consent").textContent = "Your booking actions are logged anonymously for a CSL559 course project.";
    const race = sale.mode === "baseline_race";
    $("race-hint").textContent = race
      ? "Race mode: there is no queue. Tap a free seat on the map; the first hold wins, everyone else is rejected."
      : "Pick a room type above, then join. You are served first-come, first-served.";
    $("join-btn").classList.toggle("hidden", race);
    $("join-btn").disabled = !running;
  }

  /* ------------------------------------------------------------- ticket */
  function resumeTicket() {
    if (ticketSrc) { ticketSrc.close(); ticketSrc = null; }
    ticket = null;
    $("state-card").classList.add("hidden");
    const tid = RT.storeGet(ticketKey(sale.sale_id));
    if (tid) follow(tid);
  }

  async function join(seatId) {
    if (!sale) return;
    $("join-btn").disabled = true;
    try {
      const body = { user_id: uid, tier: selTier };
      if (seatId) body.seat_id = seatId;
      const res = await RT.api(`/api/live/sales/${sale.sale_id}/join`, {
        method: "POST", body: JSON.stringify(body), headers: { "Idempotency-Key": RT.newKey() },
      });
      const nick = $("nick").value.trim();
      if (nick) RT.storeSet("rtbs_nick", nick);
      RT.storeSet(ticketKey(sale.sale_id), res.ticket.ticket_id);
      onTicket(res.ticket);
      follow(res.ticket.ticket_id);
    } catch (e) {
      showError(e.status === 429 ? "Slow down a little — too many requests." : e.message);
    } finally {
      $("join-btn").disabled = false;
    }
  }

  function follow(tid) {
    if (ticketSrc) ticketSrc.close();
    ticketSrc = RT.liveSource(`/api/live/tickets/${tid}/stream`, "ticket", onTicket,
      `/api/live/tickets/${tid}`, 1000);
  }

  async function pay() {
    if (!ticket) return;
    const btn = $("pay-btn");
    if (btn) btn.disabled = true;
    try {
      const res = await RT.api(`/api/live/tickets/${ticket.ticket_id}/pay`, {
        method: "POST", body: JSON.stringify({ user_id: uid, force_fail: failNext }),
        headers: { "Idempotency-Key": RT.newKey() },
      });
      failNext = false;
      onTicket(res.ticket);
    } catch (e) {
      if (e.body && e.body.ticket) onTicket(e.body.ticket);
      else showError(e.message);
    }
  }

  async function leave() {
    if (!ticket) return;
    try {
      const res = await RT.api(`/api/live/tickets/${ticket.ticket_id}/abandon`, {
        method: "POST", body: JSON.stringify({ user_id: uid }) });
      onTicket(res.ticket);
    } catch (e) { showError(e.message); }
  }

  function again() {
    if (sale) RT.storeSet(ticketKey(sale.sale_id), "");
    if (ticketSrc) { ticketSrc.close(); ticketSrc = null; }
    ticket = null;
    $("state-card").classList.add("hidden");
    renderJoin(); renderMap();
  }

  function showError(msg) {
    const c = $("state-card");
    c.classList.remove("hidden");
    c.innerHTML = `<p class="err">${RT.esc(msg)}</p>`;
  }

  const OUTCOME_TEXT = {
    reject_sold_out: ["Sold out", "Every room has been confirmed. Thanks for trying!"],
    reject_busy: ["Not this time", "In race mode a seat and a payment gateway must both be free at the instant you click. Someone else got there first."],
    expired: ["Hold expired", "Your seat was released because payment did not complete in time. If a payment succeeded late it is refunded automatically."],
    pay_failed: ["Payment failed", "All payment attempts failed, so the seat went back to the pool. Your card was not charged."],
    abandoned: ["You left the sale", "Your place was released."],
  };

  function onTicket(t) {
    if (!t || !t.ticket_id) return;
    ticket = t;
    const c = $("state-card");
    c.classList.remove("hidden");
    $("join-card").classList.add("hidden");
    clearInterval(countdownTimer);
    const nick = RT.storeGet("rtbs_nick") || "";
    if (t.status === "waiting") {
      c.innerHTML = `
        <span class="status-pill warn">In the queue</span>
        <div class="big" style="margin-top:8px" id="ahead">${t.ahead ?? "…"}</div>
        <div class="muted">people ahead of you</div>
        <p style="margin-top:8px">Estimated wait: <b>${t.eta_s != null ? RT.fmt(t.eta_s, 0) + " s" : "…"}</b>
          <span class="small muted">(from the live confirmation rate)</span></p>
        <p class="small muted">Keep this page open. Your seat is held for you when you reach the front.</p>
        <button class="btn secondary" id="leave-btn" style="margin-top:10px">Leave queue</button>`;
      $("leave-btn").onclick = leave;
    } else if (t.status === "held" || t.status === "paying") {
      const paying = t.paying;
      c.innerHTML = `
        <span class="status-pill ok">Seat held for you</span>
        <h2 style="margin-top:8px">Seat ${RT.esc(t.seat_id)} · Room type ${RT.esc(t.tier_assigned)}
          ${t.tier_assigned !== t.tier_req ? '<span class="small muted">(requested ' + RT.esc(t.tier_req) + ")</span>" : ""}</h2>
        <p class="muted">€${RT.fmt(t.price_eur, 2)} per night (median real ADR)</p>
        <div style="margin:10px 0"><span class="countdown" id="cd">–</span> s left to pay</div>
        <div class="bar"><div id="cdbar" style="width:100%"></div></div>
        <label class="toggle" style="margin-top:12px"><input type="checkbox" id="failtoggle" ${failNext ? "checked" : ""}> Demo: make this payment fail</label>
        <button class="btn block" id="pay-btn" style="margin-top:12px" ${paying ? "disabled" : ""}>
          ${paying ? "Processing payment… (modelled gateway latency)" : "Pay €" + RT.fmt(t.price_eur, 2)}</button>
        <p class="small muted" style="margin-top:6px">Attempts left: <b>${t.attempts_left}</b>. A seat is confirmed only after a successful payment.</p>
        <button class="btn secondary" id="leave-btn" style="margin-top:10px">Release seat</button>`;
      $("failtoggle").onchange = (e) => { failNext = e.target.checked; };
      $("pay-btn").onclick = pay;
      $("leave-btn").onclick = leave;
      const total = sale ? sale.params.hold_timeout_s : 60;
      const t0 = performance.now();
      const left0 = t.hold_left_s || 0;
      const tick = () => {
        const left = Math.max(0, left0 - (performance.now() - t0) / 1000);
        const cd = $("cd"), bar = $("cdbar");
        if (cd) cd.textContent = left.toFixed(1);
        if (bar) bar.style.width = (100 * left / total) + "%";
      };
      tick();
      countdownTimer = setInterval(tick, 100);
    } else if (t.outcome === "confirmed") {
      c.innerHTML = `
        <div class="ticket">
          <span class="status-pill ok">Confirmed</span>
          <h2 style="margin-top:8px">${nick ? RT.esc(nick) + ", you're booked!" : "You're booked!"}</h2>
          <p>Seat <b>${RT.esc(t.seat_id)}</b> · Room type ${RT.esc(t.tier_assigned)} · €${RT.fmt(t.price_eur, 2)}</p>
          <p class="small muted" style="margin-top:8px">Booking id</p>
          <div class="bid">${RT.esc(t.booking_id)}</div>
          <p class="small muted" style="margin-top:8px">Paid in ${t.attempts} attempt(s). Joined at t=${RT.fmt(t.t_join, 1)} s, confirmed at t=${RT.fmt(t.t_end, 1)} s.</p>
        </div>`;
    } else {
      const [title, text] = OUTCOME_TEXT[t.outcome] || ["Finished", t.outcome];
      c.innerHTML = `
        <span class="status-pill bad">${RT.esc(title)}</span>
        <h2 style="margin-top:8px">${RT.esc(title)}</h2>
        <p class="muted">${RT.esc(text)}</p>
        <button class="btn" id="again-btn" style="margin-top:12px">Try again</button>`;
      $("again-btn").onclick = again;
    }
    if (t.outcome && ticketSrc) { /* keep stream: it slows itself down */ }
    renderMap();
  }

  /* -------------------------------------------------------------- boot */
  document.addEventListener("DOMContentLoaded", () => {
    $("join-btn").addEventListener("click", () => join(null));
    const nick = RT.storeGet("rtbs_nick");
    if (nick) $("nick").value = nick;
    saleSrc = RT.liveSource("/api/live/stream", "sale", onSale, "/api/live/current", 1000);
    // also listen to 'idle' events (no sale)
    fetch("/api/live/current").then((r) => r.json()).then(onSale).catch(() => {});
  });
})();
