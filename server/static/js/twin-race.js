/* A/B race: two sandbox twins, same real trace and seed, started together. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => RT.esc(v);
  const USERS = { refresh_s: 1.0, refresh_max: 20 };
  const DESIGNS = {
    naive: { label: "Naive", cfg: { app: { servers: 1 }, lb: { algorithm: "round_robin" }, admission: { mode: "none" },
      inventory: { mode: "actor" }, gateway: { retry: "immediate", retry_max: 3, breaker: "off" } } },
    ours: { label: "Our design", cfg: { app: { servers: 3 }, lb: { algorithm: "p2c" }, admission: { mode: "st1" },
      inventory: { mode: "actor" }, gateway: { retry: "exp_jitter", breaker: "on" } } },
  };
  const hdr = () => ({ "X-User-Id": RT.userId() });
  const sides = {
    a: { view: TwinView.create($("race-a"), { compact: true }), run: null, es: null, snap: null, final: null, design: "naive" },
    b: { view: TwinView.create($("race-b"), { compact: true }), run: null, es: null, snap: null, final: null, design: "ours" },
  };
  window.__race = sides;

  function msg(t, err) { $("race-msg").textContent = t || ""; $("race-msg").classList.toggle("err", !!err); }
  function cfg(design) {
    return Object.assign(JSON.parse(JSON.stringify(DESIGNS[design].cfg)), { client: Object.assign({}, USERS),
      traffic: { source: $("race-trace").value, surge: Number($("race-surge").value), seed: 42 } });
  }

  async function stopOld() {
    for (const k of ["a", "b"]) {
      const s = sides[k];
      if (s.es) { s.es.close(); s.es = null; }
      if (s.run) {
        try { await RT.api(`/api/twin/runs/${s.run}/control`, { method: "POST", headers: hdr(), body: JSON.stringify({ action: "stop" }) }); }
        catch (e) { /* already finished */ }
      }
      s.run = null; s.snap = null; s.final = null;
      s.view.clear();
    }
  }

  async function start() {
    $("race-start").disabled = true;
    $("race-verdict").textContent = "";
    try {
      await stopOld();
      sides.a.design = $("race-a-design").value;
      sides.b.design = $("race-b-design").value;
      $("race-a-title").textContent = "A: " + DESIGNS[sides.a.design].label;
      $("race-b-title").textContent = "B: " + DESIGNS[sides.b.design].label;
      $("race-h-a").textContent = "A: " + DESIGNS[sides.a.design].label;
      $("race-h-b").textContent = "B: " + DESIGNS[sides.b.design].label;
      msg("Building both twins from the same real trace ...");
      const made = await Promise.all(["a", "b"].map((k) => RT.api("/api/twin/runs", { method: "POST", headers: hdr(),
        body: JSON.stringify({ kind: "sandbox", clock: "realtime", autostart: false, label: "Race " + k.toUpperCase(), config: cfg(sides[k].design) }) })));
      sides.a.run = made[0].run_id; sides.b.run = made[1].run_id;
      const sp = Number($("race-speed").value);
      for (const k of ["a", "b"]) {
        await RT.api(`/api/twin/runs/${sides[k].run}/control`, { method: "POST", headers: hdr(), body: JSON.stringify({ action: "speed", value: sp }) });
      }
      // start both back to back (a few milliseconds apart)
      await Promise.all(["a", "b"].map((k) => RT.api(`/api/twin/runs/${sides[k].run}/control`, { method: "POST", headers: hdr(),
        body: JSON.stringify({ action: "start" }) })));
      for (const k of ["a", "b"]) stream(k);
      msg(`Racing on ${made[0].requests.toLocaleString()} real requests, ${made[0].seats} rooms, same seed.`);
      $("race-status").textContent = "running"; $("race-status").className = "pill running";
    } catch (e) {
      msg("Error: " + ((e.body && e.body.detail) || e.message) + ". Sandbox runs are limited to 4 at a time on the server.", true);
    } finally { $("race-start").disabled = false; }
  }

  function stream(k) {
    const s = sides[k];
    const id = s.run;
    s.es = new EventSource(`/api/twin/runs/${id}/stream`);
    s.es.addEventListener("snapshot", (ev) => {
      if (s.run !== id) return;
      s.snap = JSON.parse(ev.data);
      s.view.update(s.snap);
      s.view.setSpeed(s.snap.clock.speed);
      const st = $(`race-${k}-state`);
      st.textContent = s.snap.clock.state;
      st.className = "pill " + (s.snap.clock.state === "running" ? "running" : "");
      score();
    });
    s.es.addEventListener("end", async () => {
      if (s.es) s.es.close();
      s.es = null;
      try { s.final = await RT.api(`/api/twin/runs/${id}/summary`); } catch (e) { s.final = null; }
      $(`race-${k}-state`).textContent = "finished";
      score();
    });
  }

  function measures(s) {
    if (s.final) {
      const errs = Object.values(s.final.calls.errors).reduce((a, b) => a + b, 0);
      const tot = s.final.calls.ok + errs;
      return { confirmed: s.final.confirmed, seats: s.final.seats, p99: s.final.nodes.clients.latency_s.p99,
        err: tot ? 100 * errs / tot : 0, inv: Object.values(s.final.invariants).reduce((a, b) => a + b, 0),
        t: s.final.t_end_s, final: true };
    }
    if (!s.snap) return null;
    const m = s.snap.metrics;
    const cl = s.snap.nodes.find((n) => n.id === "clients");
    return { confirmed: m.confirmed, seats: m.seats, p99: cl ? cl.p99 : null,
      err: Object.values(m.error_pct || {}).reduce((a, b) => a + b, 0),
      inv: Object.values(m.invariants).reduce((a, b) => a + b, 0), t: s.snap.clock.t, final: false };
  }

  function score() {
    const A = measures(sides.a), B = measures(sides.b);
    const rows = [
      ["Rooms confirmed", (m) => (m ? `${m.confirmed} of ${m.seats}` : "–"), (m) => (m ? m.confirmed : null), 1],
      ["p99 call latency", (m) => (m && m.p99 != null ? m.p99.toFixed(2) + " s" : "–"), (m) => (m ? m.p99 : null), -1],
      ["Call errors", (m) => (m ? m.err.toFixed(2) + " %" : "–"), (m) => (m ? m.err : null), -1],
      ["Invariant violations", (m) => (m ? String(m.inv) : "–"), (m) => (m ? m.inv : null), -1],
      ["Sim time", (m) => (m ? m.t.toFixed(1) + " s" + (m.final ? " (end)" : "") : "–"), () => null, 0],
    ];
    $("race-score").querySelector("tbody").innerHTML = rows.map(([name, f, v, dir]) => {
      const va = v(A), vb = v(B);
      let wa = false, wb = false;
      if (dir && va != null && vb != null && va !== vb) { if ((va - vb) * dir > 0) wa = true; else wb = true; }
      return `<tr><td>${esc(name)}</td><td class="${wa ? "win" : ""}">${esc(f(A))}</td><td class="${wb ? "win" : ""}">${esc(f(B))}</td></tr>`;
    }).join("");
    if (A && B && A.final && B.final) {
      const better = (x, y) => (x.inv !== y.inv ? x.inv < y.inv : x.confirmed !== y.confirmed ? x.confirmed > y.confirmed : x.err <= y.err);
      const aWins = better(A, B);
      const W = aWins ? A : B, L = aWins ? B : A;
      const wn = DESIGNS[(aWins ? sides.a : sides.b).design].label, ln = DESIGNS[(aWins ? sides.b : sides.a).design].label;
      const same = A.confirmed === B.confirmed && A.inv === B.inv && Math.abs(A.err - B.err) < 0.01;
      $("race-verdict").textContent = same ? `Tie: both designs sold ${A.confirmed} rooms with the same error rate.` :
        `${wn} wins: ${W.confirmed} of ${W.seats} rooms, ${W.err.toFixed(2)} % call errors, p99 ${W.p99 == null ? "–" : W.p99.toFixed(2) + " s"}, ` +
        `${W.inv} violations. ${ln}: ${L.confirmed} rooms, ${L.err.toFixed(2)} % errors, p99 ${L.p99 == null ? "–" : L.p99.toFixed(2) + " s"}, ${L.inv} violations. Same real requests, same seed.`;
      $("race-status").textContent = "finished"; $("race-status").className = "pill";
    }
  }

  $("race-start").onclick = start;
  score();
})();
