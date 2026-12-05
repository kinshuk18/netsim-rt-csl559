/* Twin Stage: Challenges panel (pick, run, pass/fail card with "Why it broke"). */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => RT.esc(v);
  let list = [];
  let current = null;

  function fmtGoal(g) {
    const v = g.value;
    if (v == null) return g.label.includes("goodput") ? "never recovered" : "–";
    if (/p99/.test(g.label)) return v.toFixed(2) + " s";
    if (/%/.test(g.label) && !/goodput/.test(g.label)) return v.toFixed(2) + " %";
    if (/goodput/.test(g.label)) return v.toFixed(0) + " s";
    return String(v);
  }

  function render() {
    const body = $("tw-ch-body");
    if (!list.length) { body.textContent = "No challenges available."; return; }
    body.innerHTML = `<div class="tw-ch-list" id="ch-list">` + list.map((c, i) =>
      `<label><input type="radio" name="ch" value="${c.id}"${i === 0 ? " checked" : ""}>` +
      `<span><b>${esc(c.title)}</b><br><span class="xsmall muted">${esc(c.story)}</span>` +
      `<br><span class="xsmall">Goals: ${esc(c.goals.join("; "))}</span></span></label>`).join("") + `</div>` +
      `<div class="tw-chaos-grid" style="margin-top:8px">` +
      `<button class="btn" id="ch-run-start">Run start design</button>` +
      `<button class="btn secondary" id="ch-run-ref">Apply reference design</button>` +
      `<button class="btn secondary" id="ch-run-custom" title="Run the challenge with the design chosen in the top bar">Run Stage's design</button></div>` +
      `<label class="check" style="min-height:32px"><input type="checkbox" id="ch-batch"> Instant result (batch, no animation)</label>` +
      `<div id="ch-card"></div>`;
    $("ch-run-start").onclick = () => run("start");
    $("ch-run-ref").onclick = () => run("reference");
    $("ch-run-custom").onclick = () => run("custom");
  }

  function selected() { const r = document.querySelector('input[name="ch"]:checked'); return r ? r.value : null; }

  function customFromStage() {
    const c = window.TwinStage.buildConfig();
    return { servers: c.app.servers, lb: c.lb.algorithm, admission: c.admission.mode, inventory: c.inventory.mode,
      retry: c.gateway.retry, breaker: c.gateway.breaker, shedding: c.app.shedding || "off",
      rate_limiter: (c.edge && c.edge.rate_limiter) || "off" };
  }

  async function run(design) {
    const cid = selected();
    const TS = window.TwinStage;
    if (!cid || !TS) return;
    const card = $("ch-card");
    if (TS.mode === "stage" && !TS.canControl && !document.getElementById("tw-auth").textContent.includes("presenter")) {
      card.innerHTML = `<div class="tw-card"><b>Stage runs need the admin token.</b> Switch Run to "Start my own sandbox" to try a challenge yourself.</div>`;
      return;
    }
    const body = { design, kind: TS.mode, clock: $("ch-batch").checked ? "batch" : "realtime" };
    if (design === "custom") body.custom = customFromStage();
    card.innerHTML = `<div class="tw-card">Starting ${esc(cid.toUpperCase())} with the ${design} design ...</div>`;
    try {
      if (TS.mode === "stage" && TS.runId && TS.canControl) {
        // one stage run at a time: the challenge replaces the current one, as Restart does
        try { await RT.api(`/api/twin/runs/${TS.runId}/control`, { method: "POST", headers: TS.hdr(), body: JSON.stringify({ action: "stop" }) }); }
        catch (e) { /* already over */ }
      }
      const r = await RT.api(`/api/twin/challenges/${cid}/runs`, { method: "POST", headers: TS.hdr(), body: JSON.stringify(body) });
      if (TS.mode === "sandbox") RT.storeSet("twin_sandbox", r.run_id);
      current = r.run_id;
      await TS.attach(r.run_id);
      card.innerHTML = `<div class="tw-card" data-run="${r.run_id}"><b>${esc(r.label)}</b> is running. The verdict appears when it finishes.</div>`;
    } catch (e) {
      const d = e.body && e.body.detail;
      card.innerHTML = `<div class="tw-card fail">Error: ${esc(Array.isArray(d) ? d.map((x) => x.msg).join("; ") : (d || e.message))}</div>`;
    }
  }

  async function onRunEnd(runId) {
    if (runId !== current) return;                      // only runs started from this panel have a verdict
    let v;
    try { v = await RT.api(`/api/twin/runs/${runId}/verdict`); } catch (e) { return; }
    if (!$("ch-card")) return;
    const goals = v.goals.map((g) => `<li class="${g.ok ? "goal-ok" : "goal-bad"}">${g.ok ? "Met" : "Missed"}: ${esc(g.label)} ` +
      `(measured ${esc(fmtGoal(g))})</li>`).join("");
    const why = v.explain.map((l) => `<li>${esc(l)}</li>`).join("");
    const ref = v.reference;
    const refGoals = ref.goals.map((g) => `${esc(g.label)}: ${esc(fmtGoal(g))}`).join("; ");
    $("ch-card").innerHTML = `<div class="tw-card ${v.passed ? "pass" : "fail"}" id="ch-verdict" data-passed="${v.passed}">` +
      `<h3>${esc(v.title)}: ${v.passed ? "PASS" : "FAIL"}</h3><div class="xsmall muted">${esc(v.design_label)}</div>` +
      `<ul>${goals}</ul><h3 style="margin-top:8px">${v.passed ? "Why it held" : "Why it broke"}</h3><ul>${why}</ul>` +
      `<h3 style="margin-top:8px">How the reference design does it</h3><div class="small">${esc(ref.label)}: ${ref.passed ? "passes" : "fails"} ` +
      `(${refGoals}; ${ref.confirmed} of ${ref.seats} rooms sold).</div>` +
      (v.design !== "reference" ? `<button class="btn secondary" id="ch-apply-ref" style="margin-top:8px">Apply reference design</button>` : "") +
      `<div class="xsmall muted" style="margin-top:6px">Rule-based explanation computed from the run's per-second metrics; no generated text.</div></div>`;
    const b = $("ch-apply-ref");
    if (b) b.onclick = () => run("reference");
  }

  async function load() {
    try { list = (await RT.api("/api/twin/challenges")).challenges; } catch (e) { list = []; }
    render();
  }

  window.TwinChallenges = { onRunEnd, run, get current() { return current; } };
  load();
})();
