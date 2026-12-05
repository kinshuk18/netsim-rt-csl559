/* BookSim Twin renderer: node cards laid out in tiers, edges, and requests as dots.
   Data-driven: nodes come from the snapshot's node list (with a "tier" field), so a new node
   type appears without UI changes. Two canvases: edges under the cards, dots above them
   (pointer-events: none). Dots are interpolated between 10 Hz snapshots at 60 fps. */
(function () {
  "use strict";

  const TIER_ORDER = ["TRAFFIC", "EDGE", "SERVICES", "DATA", "PAYMENTS", "AUDIT"];
  const COL = { brand: "#1e40af", retry: "#b45309", bad: "#b91c1c", grey: "#6b7280", ok: "#15803d",
    edge: "rgba(148,163,184,0.35)", edgeHot: "rgba(203,213,225,0.55)", flow: "rgba(147,164,214,0.55)",
    ring: "#e5e7eb", label: "#ffffff" };
  const REJECTED = new Set(["rate_limited", "shed", "sold_out", "rejected_busy"]);
  const INTERP_MS = 110;

  function disp(id) {
    if (/^app\d+$/.test(id)) return "app-" + (Number(id.slice(3)) + 1);
    return { clients: "Users", edge: "Edge", lb: "Load balancer", sale: "Booking core", db: "DB primary",
      gateway: "Gateway", audit: "Audit ledger" }[id] || id;
  }
  const ADM = { none: "no waiting room", st1: "waiting room ST1", st2: "payment queue ST2", st3: "leaky bucket ST3",
    random: "random admission" };
  const LBN = { round_robin: "round robin", least_conn: "least connections", p2c: "power of two choices",
    consistent_hash: "consistent hash" };
  function subtitle(n) {
    if (n.id === "clients") return "real trace + phones";
    if (n.id === "edge") return n.limiter === "token_bucket" ? "rate limiter on" : "rate limiter off";
    if (n.id === "lb") return LBN[n.kind] || n.kind;
    if (n.id === "sale") return (ADM[n.kind] || n.kind) + ", " + (n.inventory || "actor");
    if (n.id === "gateway") return "payments, breaker " + (n.breaker || "off");
    if (n.id === "audit") return "independent ledger";
    if (n.id === "db") return "bookings, tickets";
    if (/^app/.test(n.id)) return n.slots + " workers" + (n.slow && n.slow !== 1 ? `, ${n.slow}x slower` : "");
    return n.kind || "";
  }
  function hash(n) {
    let h = (n | 0) ^ 0x9e3779b9;
    h = Math.imul(h ^ (h >>> 16), 0x85ebca6b);
    h = Math.imul(h ^ (h >>> 13), 0xc2b2ae35);
    return (h ^ (h >>> 16)) >>> 0;
  }
  const f1 = (v) => (v == null ? "–" : (v >= 100 ? Math.round(v) : Number(v).toFixed(1)));
  const ms = (v) => (v == null ? "–" : (v * 1000 >= 1000 ? (v).toFixed(2) + " s" : Math.round(v * 1000) + " ms"));

  function create(host, opts) {
    opts = opts || {};
    host.classList.add("tw-stage");
    const bg = document.createElement("canvas");
    const fg = document.createElement("canvas");
    fg.style.pointerEvents = "none";
    const cards = document.createElement("div");
    const tiers = document.createElement("div");
    tiers.className = "tw-tiers";
    const legend = document.createElement("div");
    legend.className = "tw-legend";
    legend.innerHTML = `<span><i style="background:${COL.brand}"></i>in flight</span>` +
      `<span><i style="background:${COL.retry}"></i>retry</span><span><i style="background:${COL.bad}"></i>failed</span>` +
      `<span><i style="background:${COL.grey}"></i>turned away</span><span><i style="background:${COL.ok}"></i>confirmed</span>` +
      `<span><i style="background:${COL.brand};width:12px;height:12px;border:2px solid #fff"></i>phone</span>` +
      `<span><i style="background:${COL.flow};width:5px;height:5px;border:0"></i>faint: flow rate, not requests</span>`;
    if (opts.compact) legend.style.display = "none";
    const counter = document.createElement("div");
    counter.className = "tw-dotcount";
    counter.dataset.dots = "0";
    host.append(bg, cards, fg, tiers, legend, counter);

    let W = 0, H = 0, dpr = 1;
    let pos = {};            // node id -> card box and anchors
    let tierIdx = {};
    let nodeKey = "";
    let cardEls = {};
    let snap = null;
    let speed = 1;
    const dots = new Map();  // rid -> {x0,y0,x1,y1,t0,status,h,seen}
    const effects = [];      // end effects
    const flows = [];        // decorative rate-proportional dots
    const seenEnds = new Set();
    let drawn = [];
    let flowAcc = {};
    let lastFrame = performance.now();
    let alive = true;
    let selected = null;

    function resize() {
      const r = host.getBoundingClientRect();
      W = Math.max(1, Math.floor(r.width));
      H = Math.max(1, Math.floor(r.height));
      dpr = Math.min(2, window.devicePixelRatio || 1);
      for (const c of [bg, fg]) {
        c.width = W * dpr; c.height = H * dpr;
        c.style.width = W + "px"; c.style.height = H + "px";
      }
      if (snap) { layout(snap.nodes, true); drawEdges(); }
    }

    function tierOf(n) { return n.tier || "SERVICES"; }

    function layout(nodes, force) {
      const key = nodes.map((n) => n.id + ":" + tierOf(n)).join("|") + "@" + W + "x" + H;
      if (!force && key === nodeKey) return;
      nodeKey = key;
      const order = TIER_ORDER.filter((t) => nodes.some((n) => tierOf(n) === t));
      nodes.forEach((n) => { if (!order.includes(tierOf(n))) order.push(tierOf(n)); });
      tierIdx = {};
      order.forEach((t, i) => { tierIdx[t] = i; });
      const top = opts.compact ? 16 : 26, bottom = opts.compact ? 8 : 26;
      const colW = W / Math.max(1, order.length);
      const cardW = Math.max(38, Math.min(178, colW - (colW > 120 ? 22 : 6)));
      const mini = cardW < 96;
      pos = {};
      tiers.innerHTML = opts.compact ? "" : order.map((t, i) =>
        `<span style="left:${(colW * (i + 0.5)).toFixed(1)}px">${t}</span>`).join("");
      order.forEach((t, i) => {
        const list = nodes.filter((n) => tierOf(n) === t);
        const avail = H - top - bottom;
        const slot = avail / list.length;
        const cardH = Math.max(22, Math.min(mini ? 40 : 104, slot - 8));
        list.forEach((n, j) => {
          const cx = colW * (i + 0.5), cy = top + slot * (j + 0.5);
          pos[n.id] = { x: cx - cardW / 2, y: cy - cardH / 2, w: cardW, h: cardH, cx, cy, tier: i,
            compact: cardH < 74, mini };
        });
      });
      buildCards(nodes);
    }

    function buildCards(nodes) {
      cards.innerHTML = "";
      cardEls = {};
      for (const n of nodes) {
        const p = pos[n.id];
        const el = document.createElement("div");
        el.className = "tw-node" + (p.compact ? " compact" : "") + (p.w < 132 ? " narrow" : "");
        el.dataset.node = n.id;
        el.style.left = p.x + "px"; el.style.top = p.y + "px";
        el.style.width = p.w + "px"; el.style.height = p.h + "px";
        if (p.mini) {
          el.innerHTML = `<div class="hd"><span class="nm" style="font-size:10px">${RT.esc(disp(n.id))}</span></div><span class="st" data-f="st"></span>`;
        } else {
          el.innerHTML =
            `<div class="hd"><span class="nm">${RT.esc(disp(n.id))}</span><span class="st" data-f="st"></span></div>` +
            `<div class="sub hide-c" data-f="sub"></div>` +
            `<div class="kv"><span data-f="k1"></span><b data-f="v1"></b></div>` +
            `<div class="bar q hide-c"><i data-f="qb"></i></div>` +
            `<div class="kv hide-c"><span data-f="k2"></span><b data-f="v2"></b></div>` +
            `<div class="bar"><i data-f="ub"></i></div>`;
        }
        if (selected === n.id) el.classList.add("sel");
        cards.appendChild(el);
        cardEls[n.id] = el;
      }
    }

    function fillCards() {
      const m = snap.metrics || {};
      for (const n of snap.nodes) {
        const el = cardEls[n.id];
        if (!el) continue;
        el.dataset.status = n.status || (n.up ? "Healthy" : "Down");
        const q = (sel, v) => { const e = el.querySelector(`[data-f="${sel}"]`); if (e && e.textContent !== v) e.textContent = v; };
        const bar = (sel, frac) => { const e = el.querySelector(`[data-f="${sel}"]`); if (e) e.style.width = (Math.max(0, Math.min(1, frac)) * 100).toFixed(0) + "%"; };
        q("st", n.status || "");
        if (pos[n.id] && pos[n.id].mini) continue;
        q("sub", subtitle(n));
        let k1 = "rps", v1 = f1(n.arrivals_per_s) + "/s", k2 = "p99", v2 = ms(n.p99), qf = 0, uf = n.util || 0;
        if (n.id === "sale") {
          k1 = "waiting"; v1 = String(n.queue); k2 = "rooms left"; v2 = `${m.seats_left}/${m.seats}`;
          qf = n.queue / Math.max(1, m.seats || 1); uf = n.slots ? n.busy / n.slots : 0;
        } else if (n.id === "audit") {
          k1 = "bookings"; v1 = String(n.bookings); k2 = "violations"; v2 = String(n.violations); uf = 0;
        } else if (n.id === "clients") {
          k1 = "arrivals"; v1 = f1(n.arrivals_per_s) + "/s"; k2 = "p99 call"; v2 = ms(n.p99); uf = 0;
        } else if (n.id === "gateway") {
          k1 = "calls"; v1 = `${n.busy} in flight, ${n.queue} queued`;
          qf = n.queue_cap ? n.queue / n.queue_cap : 0;
        } else if (/^app/.test(n.id)) {
          k1 = "queue"; v1 = `${n.queue}/${n.queue_cap || "–"} · ${f1(n.arrivals_per_s)}/s`;
          qf = n.queue_cap ? n.queue / n.queue_cap : 0;
        } else if (n.id === "lb" || n.id === "edge") {
          const dr = Object.values(n.drops || {}).reduce((a, b) => a + b, 0);
          k2 = "dropped (10 s)"; v2 = String(dr); uf = 0;
        }
        q("k1", k1); q("v1", v1); q("k2", k2); q("v2", v2);
        bar("qb", qf); bar("ub", uf);
      }
    }

    // ---------------------------------------------------------------- geometry
    function right(id) { const p = pos[id]; return p ? { x: p.x + p.w, y: p.cy } : null; }
    function left(id) { const p = pos[id]; return p ? { x: p.x, y: p.cy } : null; }
    function curve(a, b) {
      const pa = pos[a], pb = pos[b];
      if (!pa || !pb) return null;
      if (pa.tier === pb.tier) {
        const down = pb.cy > pa.cy;
        const p0 = { x: pa.cx, y: down ? pa.y + pa.h : pa.y }, p3 = { x: pb.cx, y: down ? pb.y : pb.y + pb.h };
        return [p0, { x: p0.x + 14, y: (p0.y + p3.y) / 2 }, { x: p3.x + 14, y: (p0.y + p3.y) / 2 }, p3];
      }
      if (pb.tier < pa.tier) return null;
      const p0 = right(a), p3 = left(b);
      const dx = (p3.x - p0.x) * 0.5;
      return [p0, { x: p0.x + dx, y: p0.y }, { x: p3.x - dx, y: p3.y }, p3];
    }
    function bez(c, t) {
      const u = 1 - t;
      return { x: u * u * u * c[0].x + 3 * u * u * t * c[1].x + 3 * u * t * t * c[2].x + t * t * t * c[3].x,
        y: u * u * u * c[0].y + 3 * u * u * t * c[1].y + 3 * u * t * t * c[2].y + t * t * t * c[3].y };
    }
    function around(id, rid, side) {
      const p = pos[id];
      if (!p) return { x: W / 2, y: H / 2 };
      const h = hash(rid), hx = (h % 1000) / 1000, hy = ((h >>> 10) % 1000) / 1000;
      if (side === "inside") return { x: p.x + 4 + hx * Math.min(14, p.w * 0.12), y: p.y + 4 + hy * (p.h - 8) };
      if (p.tier === 0) return { x: p.x + 6 + hx * (p.w - 12), y: p.y + p.h + 6 + hy * Math.min(60, H - p.y - p.h - 34) };
      const span = Math.min(70, Math.max(18, (W / 6 - p.w) * 0.9));
      return { x: p.x - 5 - hx * span, y: p.cy + (hy - 0.5) * Math.max(16, p.h * 1.1) };
    }
    function target(d) {
      const parts = String(d.edge).split(">");
      const a = parts[0], b = parts[1];
      if (!b) return around(a, d.id, "out");
      if (a === "lb" && /^app/.test(b) && d.progress >= 1) {
        if (d.status === "service") return around(b, d.id, "inside");
        return around(b, d.id, "out");
      }
      if (b === "clients") {
        const p0 = left(a), p1 = right("clients");
        if (!p0 || !p1) return around(a, d.id, "out");
        const t = Math.max(0, Math.min(1, d.progress));
        return { x: p0.x + (p1.x - p0.x) * t, y: p0.y + (p1.y - p0.y) * t };
      }
      const c = curve(a, b);
      if (!c) return around(a, d.id, "out");
      return bez(c, Math.max(0, Math.min(1, d.progress)));
    }
    function colour(status) {
      if (status === "retry") return COL.retry;
      return COL.brand;
    }

    // ---------------------------------------------------------------- edges
    function drawEdges() {
      const g = bg.getContext("2d");
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, W, H);
      if (!snap) return;
      for (const e of snap.edges || []) {
        const c = curve(e.from, e.to);
        if (!c) continue;
        const r = Math.max(0, e.rate || 0);
        g.lineWidth = 1 + Math.min(9, Math.log2(1 + r));
        g.strokeStyle = r > 0 ? COL.edgeHot : COL.edge;
        g.beginPath();
        g.moveTo(c[0].x, c[0].y);
        g.bezierCurveTo(c[1].x, c[1].y, c[2].x, c[2].y, c[3].x, c[3].y);
        g.stroke();
      }
    }

    // ---------------------------------------------------------------- updates
    function update(s) {
      const first = !snap;
      snap = s;
      if (first) resize();
      layout(s.nodes, false);
      fillCards();
      drawEdges();
      const now = performance.now();
      const live = new Set();
      for (const d of s.dots || []) {
        live.add(d.id);
        const t = target(d);
        const cur = dots.get(d.id);
        if (cur) {
          const p = interp(cur, now);
          cur.x0 = p.x; cur.y0 = p.y; cur.x1 = t.x; cur.y1 = t.y; cur.t0 = now;
          cur.status = d.status; cur.h = d.h || null; cur.edge = d.edge;
        } else {
          const start = d.h ? (right("clients") || t) : t;
          dots.set(d.id, { x0: start.x, y0: start.y, x1: t.x, y1: t.y, t0: now, status: d.status, h: d.h || null, edge: d.edge });
        }
      }
      for (const e of s.ends || []) {
        const [, rid, outcome, node, tag] = e;
        const k = rid + ":" + outcome;
        if (seenEnds.has(k)) continue;
        seenEnds.add(k);
        const cur = dots.get(rid);
        const from = cur ? interp(cur, now) : (pos[node] ? { x: pos[node].x, y: pos[node].cy } : null);
        if (!from) continue;
        let kind = "bad";
        if (outcome === "confirmed" || outcome === "ok") kind = "ok";
        else if (REJECTED.has(outcome)) kind = "grey";
        const to = kind === "ok" ? (left("audit") || from) : (pos[node] ? { x: pos[node].x - 4, y: pos[node].cy } : from);
        effects.push({ kind, x0: from.x, y0: from.y, x1: to.x, y1: to.y, t0: now, tag: tag || null });
        dots.delete(rid);
        live.delete(rid);
      }
      if (seenEnds.size > 20000) seenEnds.clear();
      for (const id of Array.from(dots.keys())) if (!live.has(id)) dots.delete(id);
    }

    function interp(d, now) {
      const a = Math.min(1, (now - d.t0) / INTERP_MS);
      return { x: d.x0 + (d.x1 - d.x0) * a, y: d.y0 + (d.y1 - d.y0) * a };
    }

    function spawnFlows(dt) {
      if (!snap || opts.noFlows) return;
      for (const e of snap.edges || []) {
        const r = e.rate || 0;
        if (r <= 0) continue;
        const c = curve(e.from, e.to);
        if (!c) continue;
        const k = e.from + ">" + e.to;
        const perSec = Math.min(18, r * 0.12 * Math.max(0.5, speed));
        flowAcc[k] = (flowAcc[k] || 0) + perSec * dt;
        while (flowAcc[k] >= 1 && flows.length < 400) {
          flowAcc[k] -= 1;
          flows.push({ c, t0: performance.now(), dur: 900 });
        }
      }
    }

    function frame(now) {
      if (!alive) return;
      const dt = Math.min(0.1, (now - lastFrame) / 1000);
      lastFrame = now;
      spawnFlows(dt);
      const g = fg.getContext("2d");
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, W, H);
      // flows
      g.fillStyle = COL.flow;
      for (let i = flows.length - 1; i >= 0; i--) {
        const f = flows[i];
        const t = (now - f.t0) / f.dur;
        if (t >= 1) { flows.splice(i, 1); continue; }
        const p = bez(f.c, t);
        g.beginPath(); g.arc(p.x, p.y, 1.6, 0, Math.PI * 2); g.fill();
      }
      // request dots
      drawn = [];
      const humans = [];
      g.lineWidth = 1;
      g.strokeStyle = "rgba(229,231,235,0.85)";
      for (const [id, d] of dots) {
        const p = interp(d, now);
        if (d.h) { humans.push([id, d, p]); continue; }
        g.fillStyle = colour(d.status);
        g.beginPath(); g.arc(p.x, p.y, 3.2, 0, Math.PI * 2); g.fill(); g.stroke();
        drawn.push({ id, x: p.x, y: p.y, h: null, r: 6 });
      }
      for (const [id, d, p] of humans) {
        g.fillStyle = colour(d.status);
        g.beginPath(); g.arc(p.x, p.y, 6, 0, Math.PI * 2); g.fill();
        g.lineWidth = 2; g.strokeStyle = COL.ring;
        g.beginPath(); g.arc(p.x, p.y, 9, 0, Math.PI * 2); g.stroke();
        if (opts.highlight && opts.highlight === d.h) {
          g.strokeStyle = COL.ok; g.lineWidth = 3;
          g.beginPath(); g.arc(p.x, p.y, 14, 0, Math.PI * 2); g.stroke();
        }
        g.fillStyle = COL.label; g.font = "600 11px system-ui, sans-serif";
        g.fillText(d.h, p.x + 11, p.y - 8);
        g.lineWidth = 1; g.strokeStyle = "rgba(229,231,235,0.85)";
        drawn.push({ id, x: p.x, y: p.y, h: d.h, r: 13 });
      }
      // end effects
      for (let i = effects.length - 1; i >= 0; i--) {
        const e = effects[i];
        const t = (now - e.t0) / (e.kind === "ok" ? 800 : 650);
        if (t >= 1) { effects.splice(i, 1); continue; }
        if (t < 0) continue;                              // scheduled a moment ahead
        const x = e.x0 + (e.x1 - e.x0) * Math.min(1, t * 1.4), y = e.y0 + (e.y1 - e.y0) * Math.min(1, t * 1.4);
        const col = e.kind === "ok" ? COL.ok : e.kind === "grey" ? COL.grey : COL.bad;
        g.globalAlpha = 1 - t * 0.7;
        g.fillStyle = col;
        g.beginPath(); g.arc(x, y, e.tag ? 6 : 3.4, 0, Math.PI * 2); g.fill();
        if (e.kind === "bad") {
          g.strokeStyle = COL.bad; g.lineWidth = 2;
          g.beginPath(); g.arc(e.x1, e.y1, 4 + 20 * t, 0, Math.PI * 2); g.stroke();
          g.lineWidth = 1;
        }
        if (e.tag) { g.fillStyle = COL.label; g.font = "600 11px system-ui, sans-serif"; g.fillText(e.tag, x + 9, y - 7); }
        g.globalAlpha = 1;
        g.strokeStyle = "rgba(229,231,235,0.85)";
      }
      const n = drawn.length;
      if (counter.dataset.dots !== String(n)) {
        counter.dataset.dots = String(n);
        counter.textContent = n + " requests drawn" + (snap && snap.clock && snap.clock.dots_trimmed ? " (sampled)" : "");
      }
      requestAnimationFrame(frame);
    }

    host.addEventListener("click", (ev) => {
      const r = host.getBoundingClientRect();
      const x = ev.clientX - r.left, y = ev.clientY - r.top;
      let best = null, bd = 1e9;
      for (const d of drawn) {
        const dd = Math.hypot(d.x - x, d.y - y);
        if (dd < d.r && dd < bd) { best = d; bd = dd; }
      }
      if (best && opts.onDot) { opts.onDot(best); return; }
      const card = ev.target.closest && ev.target.closest(".tw-node");
      if (card && opts.onNode) opts.onNode(card.dataset.node);
    });

    const ro = window.ResizeObserver ? new ResizeObserver(() => resize()) : null;
    if (ro) ro.observe(host); else window.addEventListener("resize", resize);
    resize();
    requestAnimationFrame(frame);

    return {
      update,
      setSpeed(s) { speed = s || 1; },
      select(id) {
        selected = id;
        Object.entries(cardEls).forEach(([k, el]) => el.classList.toggle("sel", k === id));
      },
      setHighlight(tag) { opts.highlight = tag; },
      dots() { return drawn.map((d) => ({ id: d.id, x: Math.round(d.x), y: Math.round(d.y), h: d.h })); },
      clear() { dots.clear(); effects.length = 0; flows.length = 0; snap = null; nodeKey = ""; cards.innerHTML = "";
        tiers.innerHTML = ""; const g = bg.getContext("2d"); g.clearRect(0, 0, bg.width, bg.height); },
      dotCount() { return drawn.length; },
      destroy() { alive = false; if (ro) ro.disconnect(); host.innerHTML = ""; },
    };
  }

  window.TwinView = { create, disp, subtitle, TIER_ORDER };
})();
