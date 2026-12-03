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

  /* Rebuild a container only when its key changes, so buttons are not replaced mid-click by live updates.
     The key sits on the rendered node: any other write to the container drops it. */
  function renderOnce(box, key, html) {
    if (box.firstElementChild && box.firstElementChild.renderKey === key) return false;
    box.innerHTML = html;
    if (box.firstElementChild) box.firstElementChild.renderKey = key;
    return true;
  }

  /* ---------------------------------------------------------- sale stream */
  function onSale(s) {
    if (!s || !s.sale_id) {
      sale = null;
      $("no-sale").classList.remove("hidden");
      $("map-card").classList.add("hidden");
      $("join-card").classList.add("hidden");
      $("ev-title").textContent = "Sale not open yet";
      $("ev-kicker").textContent = "BookSim Live";
      $("ev-sub").textContent = "";
      $("ev-avail").textContent = "";
      $("tiers").innerHTML = "";
      return;
    }
    $("no-sale").classList.add("hidden");
    $("map-card").classList.remove("hidden");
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
    const statusLabel = RT.saleStatusLabel(s)[0];
    $("ev-kicker").textContent = (RT.MODE_LABEL[s.mode] || s.mode) + " · " + statusLabel;
    $("ev-title").textContent = s.name;
    const k = s.kpi;
    $("ev-avail").textContent = `${k.available} of ${k.seats} rooms free`;
    $("ev-sub").textContent = `${s.hotel} · ${k.queue} in queue · ${k.held} being paid for`;
    if (!selTier && s.tiers.length) selTier = s.tiers[0].code;
    const box = $("tiers");
    const cards = s.tiers.map((t) => `
      <div class="tier" data-tier="${RT.esc(t.code)}" role="radio" tabindex="0">
        <div class="tname">${RT.esc(t.name)}</div>
        <div class="price">€${RT.fmt(t.price_eur, 2)}</div>
        <div class="left"></div>
        <div class="unit">per night (median ADR)</div>
      </div>`).join("");
    if (renderOnce(box, cards, cards)) {
      box.querySelectorAll(".tier").forEach((el) => {
        const pick = () => { selTier = el.dataset.tier; renderEvent(); };
        el.addEventListener("click", pick);
        el.addEventListener("keydown", (e) => { if (e.key === " " || e.key === "Enter") { e.preventDefault(); pick(); } });
      });
    }
    s.tiers.forEach((t, i) => {
      const el = box.children[i], left = el.querySelector(".left");
      el.classList.toggle("sel", t.code === selTier);
      el.setAttribute("aria-checked", t.code === selTier);
      left.className = "left" + (t.available === 0 ? " none" : (t.available <= Math.max(1, Math.ceil(t.count * 0.1)) ? " low" : ""));
      left.textContent = t.available === 0 ? "None left" : `${t.available} of ${t.count} left`;
    });
  }

  /* Progress indicator: queue -> held -> payment -> confirmed (presentation only). */
  const STEP_ORDER = ["queue", "held", "payment", "confirmed"];
  function setStep(current, stopped) {
    const el = $("steps");
    if (!current) { el.classList.add("hidden"); return; }
    el.classList.remove("hidden");
    const ci = STEP_ORDER.indexOf(current);
    el.querySelectorAll("li").forEach((li, i) => {
      li.className = i < ci || (current === "confirmed" && i === ci) ? "done"
        : (i === ci ? (stopped ? "current stopped" : "current") : "");
      if (i === ci && current !== "confirmed") li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
    });
  }

  function renderMap() {
    const mine = ticket && !ticket.outcome ? ticket.seat_id : (ticket && ticket.outcome === "confirmed" ? ticket.seat_id : null);
    const pick = sale && sale.mode === "baseline_race" && sale.status === "running" && (!ticket || ticket.outcome);
    let avail = 0;
    const box = $("seatmap"), ids = Array.from(seats.keys());
    renderOnce(box, ids.join(), ids.map((id) => `<button data-seat="${id}">${id.replace(/^([A-Z])0*/, "$1")}</button>`).join(""));
    ids.forEach((id, i) => {
      const st = seats.get(id)[1], el = box.children[i], can = pick && st === "available";
      if (st === "available") avail += 1;
      el.className = "seat" + (st !== "available" ? " " + st : "") + (id === mine ? " mine" : "") + (can ? " pickable" : "");
      el.title = `${id} · ${st}`;
      el.setAttribute("aria-label", `room ${id} ${st}`);
      if (can) el.removeAttribute("tabindex"); else el.setAttribute("tabindex", "-1");
      el.onclick = can ? () => join(id) : null;
    });
    $("map-count").textContent = `${avail} of ${seats.size} available`;
  }

  function renderJoin() {
    if (!sale) return;
    const running = sale.status === "running";
    $("join-card").classList.toggle("hidden", !running);
    $("consent").textContent = "Your booking actions are logged anonymously for a CSL559 course project.";
    const race = sale.mode === "baseline_race";
    $("race-hint").textContent = race
      ? "Race mode: there is no queue. Tap a free room on the map below; the first hold wins, everyone else is turned away."
      : "Choose a room type above, then join. Requests are served first come, first served.";
    if (!ticket || ticket.outcome) setStep(null);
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
      showError(e.message, e.status);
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
      const box = $("failtoggle");
      if (box) box.checked = false;
      onTicket(res.ticket);
    } catch (e) {
      if (e.body && e.body.ticket) onTicket(e.body.ticket);
      else showError(e.message, e.status);
    } finally {
      if (btn && btn.isConnected) btn.disabled = !!(ticket && ticket.paying);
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

  function showError(msg, status) {
    const c = $("state-card");
    c.classList.remove("hidden");
    const rate = status === 429;
    const net = status == null;
    const title = rate ? "Too many requests" : (net ? "Connection problem" : "Request not accepted");
    const text = rate ? "The server limits how fast one device can send requests. Wait a few seconds, then try again."
      : (net ? "The server could not be reached. Check your connection, then retry." : msg);
    c.innerHTML = `
      <div class="alert ${rate ? "warn" : "bad"}" role="alert"><b>${RT.esc(title)}</b>${RT.esc(text)}</div>
      <button class="btn block lg" id="err-btn" style="margin-top:12px">${net ? "Retry" : "Try again"}</button>`;
    $("err-btn").onclick = () => { if (ticket && !ticket.outcome) onTicket(ticket); else again(); };
  }

  const OUTCOME_TEXT = {
    reject_sold_out: ["Sold out", "Every room in this sale has been confirmed.", "Back to the sale"],
    reject_busy: ["Not this time", "In race mode a room and a payment gateway must both be free at the moment you tap. Someone else got there first.", "Try again"],
    expired: ["Hold expired", "Your room was released because the payment did not complete in time. If a payment succeeds after the hold expired, it is refunded automatically.", "Join again"],
    pay_failed: ["Payment declined", "All payment attempts were declined, so the room went back to the pool. Nothing was charged.", "Join again"],
    abandoned: ["You left the sale", "Your place was released.", "Join again"],
  };
  const OUTCOME_STEP = { reject_sold_out: "queue", reject_busy: "queue", expired: "held", pay_failed: "payment", abandoned: "queue" };
  let firstAhead = {};       // ticket_id -> people ahead when first seen (for the progress bar)

  function mmss(sec) {
    const s = Math.max(0, Math.ceil(sec));
    return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
  }

  async function copyRef(text) {
    const btn = $("copy-btn");
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = "Copied";
    } catch (e) {
      const sel = window.getSelection(), r = document.createRange();
      r.selectNodeContents($("bid")); sel.removeAllRanges(); sel.addRange(r);
      btn.textContent = "Selected: press Ctrl+C";
    }
  }

  function onTicket(t) {
    if (!t || !t.ticket_id) return;
    ticket = t;
    const c = $("state-card");
    c.classList.remove("hidden");
    $("join-card").classList.add("hidden");
    clearInterval(countdownTimer);
    const nick = RT.storeGet("rtbs_nick") || "";
    const tierName = (code) => {
      const x = sale && sale.tiers.find((y) => y.code === code);
      return x ? x.name : "Room type " + code;
    };
    if (t.status === "waiting") {
      setStep("queue");
      const ahead = t.ahead;
      if (ahead != null && firstAhead[t.ticket_id] == null) firstAhead[t.ticket_id] = ahead;
      const a0 = firstAhead[t.ticket_id];
      const progress = ahead != null && a0 ? Math.min(100, 100 * (a0 - ahead) / a0) : (ahead === 0 ? 100 : 0);
      const hold = sale ? RT.fmt(sale.params.hold_timeout_s, 0) : "–";
      if (renderOnce(c, [t.ticket_id, "waiting", hold].join("|"), `
        <span class="tag brand">In the queue</span>
        <div class="row" style="align-items:flex-end;margin-top:12px">
          <div class="grow"><div class="label">Your position</div>
            <div class="big" id="pos"></div></div>
        </div>
        <div class="meter" id="qmeter" role="progressbar" aria-label="Progress through the queue" aria-valuemin="0"
             aria-valuemax="100"><div id="qbar"></div></div>
        <div class="stat-row">
          <div><div class="label">People ahead</div><div class="v" id="ahead"></div></div>
          <div><div class="label">Estimated wait</div><div class="v" id="eta"></div></div>
        </div>
        <p class="small muted">The estimate uses the live confirmation rate of this sale. When you reach the front, a room is held
          for you for ${hold} s, so keep this page open. Your place is kept on this
          device if you reload the page.</p>
        <button class="btn secondary block" id="leave-btn" style="margin-top:12px">Leave the queue</button>`)) {
        $("leave-btn").onclick = leave;
      }
      $("pos").textContent = ahead != null ? ahead + 1 : "–";
      $("ahead").textContent = ahead ?? "–";
      $("eta").textContent = t.eta_s != null ? RT.fmt(t.eta_s, 0) + " s" : "–";
      $("qmeter").setAttribute("aria-valuenow", Math.round(progress));
      $("qbar").style.width = progress + "%";
    } else if (t.status === "held" || t.status === "paying") {
      const paying = t.paying;
      const declined = !paying && t.attempts > 0;
      setStep(paying || declined ? "payment" : "held");
      const price = "€" + RT.fmt(t.price_eur, 2);
      // Updates arrive about once a second. Rebuild only when the hold changes, so Demo controls stays open and
      // the buttons are not replaced mid-click. The key sits on the rendered node: other writes to the card drop it.
      const key = [t.ticket_id, t.status, paying, t.attempts, t.attempts_left, t.seat_id].join("|");
      if (!c.firstElementChild || c.firstElementChild.holdKey !== key) {
        const demo = c.querySelector("details.disclosure");
        const demoOpen = demo ? demo.open : failNext;
        c.innerHTML = `
          <span class="tag held">Room held for you</span>
          <div class="hold-box">
            <div class="grow">
              <div class="label">Held</div>
              <div style="font-weight:700;font-size:16px">${RT.esc(tierName(t.tier_assigned))}, room ${RT.esc(t.seat_id)}</div>
              ${t.tier_assigned !== t.tier_req ? `<div class="xsmall muted">You asked for ${RT.esc(tierName(t.tier_req))}; it was full, so the next free type was held.</div>` : ""}
              <div class="small muted">${price} per night (median ADR)</div>
            </div>
            <div style="text-align:right"><div class="label">Time left</div><div class="countdown" id="cd">--:--</div></div>
          </div>
          <div class="meter" id="cdmeter"><div id="cdbar" style="width:100%"></div></div>
          ${declined ? `<div class="alert bad" role="alert"><b>Payment declined</b>The gateway declined attempt ${t.attempts}.
            ${t.attempts_left} attempt${t.attempts_left === 1 ? "" : "s"} left before the hold is released.</div>` : ""}
          <div class="checkout">
            <div class="co-head"><span>Checkout</span><span class="xsmall muted" style="font-weight:500">Demo payment gateway - no real money is charged</span></div>
            <div class="co-body">
              <div class="co-total"><span>Total</span><b>${price}</b></div>
              <button class="btn block lg" id="pay-btn" ${paying ? "disabled" : ""}>
                ${paying ? '<span class="spinner"></span>Processing payment...' : (declined ? "Retry payment " : "Pay ") + price}</button>
              <div class="xsmall muted">Attempts left: <b>${t.attempts_left}</b>. The room is confirmed only after a successful payment.
                Gateway latency is modelled, not real.</div>
              <details class="disclosure"${demoOpen ? " open" : ""}>
                <summary>Demo controls</summary>
                <div class="disclosure-body">
                  <label class="check"><input type="checkbox" id="failtoggle" ${failNext ? "checked" : ""}> Simulate a declined payment</label>
                </div>
              </details>
            </div>
          </div>
          <button class="btn link" id="leave-btn" style="margin-top:8px">Release this room</button>`;
        $("failtoggle").onchange = (e) => { failNext = e.target.checked; };
        $("pay-btn").onclick = pay;
        $("leave-btn").onclick = leave;
        c.firstElementChild.holdKey = key;
      }
      const total = sale ? sale.params.hold_timeout_s : 60;
      const t0 = performance.now();
      const left0 = t.hold_left_s || 0;
      const tick = () => {
        const left = Math.max(0, left0 - (performance.now() - t0) / 1000);
        const cd = $("cd"), bar = $("cdbar"), meter = $("cdmeter");
        const lvl = left < 10 ? "crit" : (left < 20 ? "warn" : "");
        if (cd) { cd.textContent = mmss(left); cd.className = "countdown " + lvl; }
        if (meter) meter.className = "meter " + lvl;
        if (bar) bar.style.width = (100 * left / total) + "%";
      };
      tick();
      countdownTimer = setInterval(tick, 250);
    } else if (t.outcome === "confirmed") {
      setStep("confirmed");
      if (renderOnce(c, [t.ticket_id, "confirmed", sale ? sale.sale_id : "", nick].join("|"), `
        <div class="ticket">
          <div class="t-top">
            <span class="tag ok">Confirmed</span>
            <div class="state-title">${nick ? RT.esc(nick) + ", your room is booked" : "Your room is booked"}</div>
            <div class="small muted">${RT.esc(sale ? sale.name : "")}${sale ? " · " + RT.esc(sale.hotel) : ""}</div>
          </div>
          <div class="t-perf" aria-hidden="true"></div>
          <dl class="t-bottom">
            <div class="full"><dt>Booking reference</dt><dd class="bid" id="bid">${RT.esc(t.booking_id)}</dd></div>
            <div><dt>Room type</dt><dd>${RT.esc(tierName(t.tier_assigned))}</dd></div>
            <div><dt>Room</dt><dd>${RT.esc(t.seat_id)}</dd></div>
            <div><dt>Price</dt><dd>€${RT.fmt(t.price_eur, 2)}</dd></div>
            <div><dt>Payment attempts</dt><dd>${t.attempts}</dd></div>
            <div class="full"><dt>Confirmed at</dt><dd>${RT.fmt(t.t_end, 1)} s after the sale opened
              <span class="xsmall muted">(joined at ${RT.fmt(t.t_join, 1)} s)</span></dd></div>
          </dl>
        </div>
        <button class="btn secondary block" id="copy-btn" style="margin-top:12px">Copy reference</button>`)) {
        $("copy-btn").onclick = () => copyRef(t.booking_id);
      }
    } else {
      const [title, text, action] = OUTCOME_TEXT[t.outcome] || ["Finished", t.outcome, "Back to the sale"];
      setStep(OUTCOME_STEP[t.outcome] || "queue", true);
      const tone = t.outcome === "abandoned" ? "" : "bad";
      if (renderOnce(c, [t.ticket_id, t.outcome].join("|"), `
        <span class="tag ${tone}">${RT.esc(title)}</span>
        <div class="state-title">${RT.esc(title)}</div>
        <p class="muted small">${RT.esc(text)}</p>
        <button class="btn block lg" id="again-btn" style="margin-top:12px">${RT.esc(action)}</button>`)) {
        $("again-btn").onclick = again;
      }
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
