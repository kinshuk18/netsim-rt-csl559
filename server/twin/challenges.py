"""Twin challenges: data-defined goals checked against a run summary, and a rule-based
"Why it broke" explainer (deterministic templates, no generated text).

Each challenge has a ``fixed`` part (real trace, surge, sizing, scheduled chaos) and two
designs: ``start`` (the one the audience starts from, which fails) and ``reference``
(our design, which passes). A custom design from the Stage replaces the design keys only.
All arrivals are real trace requests; the retry-storm challenge (C3) uses the real peak day.
"""

from __future__ import annotations

from copy import deepcopy
import threading
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from server.twin.config import TwinConfig
from server.twin.engine import TwinEngine, chaos_text

USERS = {"refresh_s": 1.0, "refresh_max": 20}
NAIVE = {"app": {"servers": 1}, "lb": {"algorithm": "round_robin"}, "admission": {"mode": "none"},
         "inventory": {"mode": "actor"}, "gateway": {"retry": "immediate", "retry_max": 3, "breaker": "off"},
         "edge": {"rate_limiter": "off"}}
OURS = {"app": {"servers": 3}, "lb": {"algorithm": "p2c"}, "admission": {"mode": "st1"},
        "inventory": {"mode": "actor"}, "gateway": {"retry": "exp_jitter", "breaker": "on"},
        "edge": {"rate_limiter": "off"}}
OURS_LABEL = "ST1 waiting room, 3 servers p2c, actor inventory, backoff + jitter + breaker"

C3_OUT_AT, C3_OUT_FOR = 60.0, 20.0
C5_KILL_AT = 30.0

CHALLENGES: dict[str, dict[str, Any]] = {
    "c1": {
        "title": "C1 Tatkal surge",
        "story": "The real peak day at 4x. Start from the naive design (1 server, no waiting room): "
                 "turned-away users press refresh, and the single server drowns.",
        "fixed": {"traffic": {"source": "peak_day", "surge": 4}, "client": USERS},
        "start": NAIVE, "start_label": "Naive: 1 server, no waiting room, immediate retries",
        "reference": OURS, "reference_label": "Our design: " + OURS_LABEL,
        "goals": [{"metric": "join_p99_s", "op": "<", "value": 2.0, "label": "join-call p99 < 2 s"},
                  {"metric": "error_pct", "op": "<", "value": 1.0, "label": "call errors < 1 %"},
                  {"metric": "oversell", "op": "==", "value": 0, "label": "zero oversell"}],
    },
    "c2": {
        "title": "C2 Double booking",
        "story": "Peak day at 10x with 64 payment sessions: many people claim the last rooms at once. "
                 "Start with no inventory protection (inventory none: check, then act on a stale read).",
        "fixed": {"traffic": {"source": "peak_day", "surge": 10}, "gateway": {"G": 64}, "client": USERS},
        "start": {**OURS, "app": {"servers": 4}, "inventory": {"mode": "none"}},
        "start_label": "Inventory none (no lock, no UNIQUE constraint), 4 servers p2c, ST1",
        "reference": {**OURS, "app": {"servers": 4}}, "reference_label": "Actor inventory (one owner per sale), 4 servers p2c, ST1",
        "goals": [{"metric": "violations", "op": "==", "value": 0, "label": "0 invariant violations"}],
    },
    "c3": {
        "title": "C3 Retry storm",
        "story": f"Real peak day, 24 payment sessions, a provider that works on 12 calls at once and still "
                 f"processes calls whose client gave up. The gateway is down from {C3_OUT_AT:g} s for {C3_OUT_FOR:g} s. "
                 "Start with immediate retries and no breaker.",
        "fixed": {"traffic": {"source": "peak_day", "surge": 1}, "sale": {"seats": 5000},
                  "gateway": {"G": 24, "provider_slots": 12, "timeout_s": 3.0}, "client": USERS,
                  "chaos": [{"at_s": C3_OUT_AT, "action": "gateway_outage", "args": {"duration_s": C3_OUT_FOR}}]},
        "start": {**OURS, "gateway": {"retry": "immediate", "breaker": "off"}},
        "start_label": "Immediate retries (up to 3), no circuit breaker",
        "reference": OURS, "reference_label": "Exponential backoff with full jitter + circuit breaker",
        "goals": [{"metric": "recovery_s", "op": "<=", "value": 15.0,
                   "label": "payment goodput back to 80 % within 15 s after the outage"}],
    },
    "c5": {
        "title": "C5 Server crash",
        "story": f"Real peak day at 1x; an app server is killed at {C5_KILL_AT:g} s, mid-sale. Start with 2 servers, "
                 "round robin and slow health checks (every 5 s, removed after 3 misses).",
        "fixed": {"traffic": {"source": "peak_day", "surge": 1}, "client": USERS,
                  "chaos": [{"at_s": C5_KILL_AT, "action": "kill_server", "args": {"i": 0}}]},
        "start": {**OURS, "app": {"servers": 2}, "gateway": {"retry": "none", "breaker": "off"},
                  "lb": {"algorithm": "round_robin", "health_interval_s": 5.0, "unhealthy_after": 3}},
        "start_label": "2 servers, round robin, health check every 5 s (3 misses)",
        "reference": OURS, "reference_label": "Our design: 3 servers p2c, health check every 2 s (2 misses)",
        "goals": [{"metric": "lost_bookings", "op": "==", "value": 0, "label": "no lost bookings"},
                  {"metric": "duplicated_bookings", "op": "==", "value": 0, "label": "no duplicated bookings"},
                  {"metric": "error_pct", "op": "<", "value": 2.0, "label": "call errors < 2 %"}],
    },
}


class CustomDesign(BaseModel):
    """The design keys a Stage user may choose (whitelisted)."""

    model_config = ConfigDict(extra="forbid")
    servers: int = Field(default=3, ge=1, le=8)
    lb: Literal["round_robin", "least_conn", "p2c", "consistent_hash"] = "p2c"
    admission: Literal["none", "st1", "st2", "st3", "random"] = "st1"
    inventory: Literal["actor", "cas", "row_lock", "none"] = "actor"
    retry: Literal["none", "immediate", "exp", "exp_jitter"] = "exp_jitter"
    breaker: Literal["off", "on"] = "on"
    shedding: Literal["off", "on"] = "off"
    rate_limiter: Literal["off", "token_bucket"] = "off"

    def as_design(self) -> dict[str, Any]:
        return {"app": {"servers": self.servers, "shedding": self.shedding}, "lb": {"algorithm": self.lb},
                "admission": {"mode": self.admission}, "inventory": {"mode": self.inventory},
                "gateway": {"retry": self.retry, "breaker": self.breaker}, "edge": {"rate_limiter": self.rate_limiter}}


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = deepcopy(v)
    return out


def build_config(cid: str, design: str, custom: Optional[CustomDesign] = None) -> TwinConfig:
    ch = CHALLENGES[cid]
    if design == "custom":
        d = (custom or CustomDesign()).as_design()
    else:
        d = ch[design]
    return TwinConfig.model_validate(_merge(d, ch["fixed"]))


def public_list() -> list[dict[str, Any]]:
    return [{"id": cid, "title": c["title"], "story": c["story"], "goals": [g["label"] for g in c["goals"]],
             "start_label": c["start_label"], "reference_label": c["reference_label"]}
            for cid, c in CHALLENGES.items()]


# ------------------------------------------------------------------ metrics
def _error_pct(s: dict[str, Any]) -> float:
    errs = sum(s["calls"]["errors"].values())
    tot = s["calls"]["ok"] + errs
    return 100.0 * errs / tot if tot else 0.0


def recovery_s(eng: TwinEngine) -> Optional[float]:
    """Seconds after the (first) gateway outage ends until payment goodput is back to 80 %."""
    outs = [c for c in eng.chaos_log if c["action"] == "gateway_outage"]
    if not outs:
        return None
    t0 = outs[0]["t"]
    t1 = t0 + outs[0]["args"]["duration_s"]
    g = eng.m.node_series("gateway", "completions")
    start = max(0, int(t0) - 20)
    pre = g[start:int(t0)]
    if not pre:
        return None
    base = sum(pre) / len(pre)
    for i in range(int(t1), len(g)):
        if g[i] >= 0.8 * base:
            return float(i - int(t1))
    return None


def metrics(eng: TwinEngine, s: dict[str, Any]) -> dict[str, Any]:
    inv = s["invariants"]
    join = s["calls_by_kind"].get("join", {})
    return {"join_p99_s": join.get("p99"), "error_pct": round(_error_pct(s), 3), "oversell": inv["oversell"],
            "violations": sum(inv.values()), "recovery_s": recovery_s(eng),
            "lost_bookings": s["confirmed"] - s["db"]["bookings_persisted"],
            "duplicated_bookings": inv["double_booking"] + inv["db_unique_violation"] + inv["multiple_terminal"],
            "confirmed": s["confirmed"], "seats": s["seats"]}


def _ok(op: str, v: Any, target: float) -> bool:
    if v is None:
        return False
    return {"<": v < target, "<=": v <= target, "==": v == target}[op]


def check(cid: str, eng: TwinEngine) -> dict[str, Any]:
    s = eng.summary()
    m = metrics(eng, s)
    goals = []
    for g in CHALLENGES[cid]["goals"]:
        v = m[g["metric"]]
        goals.append({"label": g["label"], "metric": g["metric"], "value": v, "target": g["value"],
                      "op": g["op"], "ok": _ok(g["op"], v, g["value"])})
    return {"passed": all(g["ok"] for g in goals), "goals": goals, "metrics": m, "summary": s}


# ------------------------------------------------------------------ explainer
SAT_REASONS = {"server_queue_full", "shed", "request_timeout"}


def _disp(node: str) -> str:
    if node.startswith("app") and node[3:].isdigit():
        return f"app-{int(node[3:]) + 1}"
    return {"gateway": "the payment gateway", "lb": "the load balancer", "db": "the database primary",
            "sale": "the booking core"}.get(node, node)


def first_saturation(eng: TwinEngine) -> Optional[dict[str, Any]]:
    """The first (second, component) where a component saturated, from the 1 s buckets."""
    rows = eng.m.closed
    apps = [srv.name for srv in eng.servers]
    caps = {srv.name: srv.cap for srv in eng.servers}
    for idx, (t, nb, _) in enumerate(rows):
        for n in apps + ["gateway", "db", "lb"]:
            b = nb[n]
            why = None
            if n in caps:
                hot = sum(b.drops.get(r, 0) for r in SAT_REASONS)
                if hot > 0:
                    why = "dropped " + ", ".join(f"{r} {b.drops[r]}" for r in sorted(SAT_REASONS) if b.drops.get(r))
                elif b.util >= 0.95 and b.queue >= max(1, caps[n] // 2):
                    why = "workers 100 % busy and queue over half full"
            elif n == "gateway":
                to = b.drops.get("payment_timeout", 0)
                if to >= max(3, 0.05 * b.arrivals):
                    why = f"{to} payment calls timed out in that second"
            elif n == "db":
                if b.drops.get("db_unavailable", 0) > 0:
                    why = "unavailable"
            elif n == "lb":
                bad = b.drops.get("no_healthy_backend", 0) + b.drops.get("lb_down", 0)
                if bad > 0:
                    why = f"{bad} requests had nowhere to go"
            if why:
                q_then = b.queue
                ahead = [r[1][n].queue for r in rows[idx: idx + 6]]
                q_max = max(ahead) if ahead else q_then
                q_before = rows[idx - 3][1][n].queue if idx >= 3 else 0
                return {"t": t, "node": n, "util": round(min(1.0, b.util), 3), "queue_before": q_before, "queue": q_then,
                        "queue_max_5s": q_max, "cap": caps.get(n), "why": why}
    return None


def explain(cid: str, eng: TwinEngine, res: dict[str, Any]) -> list[str]:
    s = res["summary"]
    m = res["metrics"]
    lines: list[str] = []
    for c in eng.chaos_log:
        lines.append(f"Chaos at {c['t']:.0f} s: {chaos_text(c['action'], c['args'], eng)}.")
    sat = first_saturation(eng)
    for k in eng.chaos_log:
        if k["action"] != "kill_server":
            continue
        i = k["args"]["i"]
        name = f"app{i}"
        rm = next((x["t"] for x in eng.timeline if x["kind"] == "lb_remove" and x["t"] >= k["t"]
                   and f"app-{i + 1} " in x["text"]), None)
        n_down = s["nodes"][name]["drops"].get("server_down", 0)
        if rm is not None:
            lines.append(f"The load balancer kept sending requests to app-{i + 1} for {rm - k['t']:.1f} s after it died "
                         f"({n_down:,} requests failed with server_down) until missed health checks removed it.")
    if sat:
        cap = f"/{sat['cap']}" if sat.get("cap") else ""
        if sat["node"] == "gateway":
            lines.append(f"First to saturate: the payment gateway at {sat['t']} s ({sat['why']}); provider queue "
                         f"{sat['queue_before']} three seconds before, {sat['queue']} then, up to {sat['queue_max_5s']} "
                         "in the next 5 s.")
        else:
            lines.append(f"First to saturate: {_disp(sat['node'])} at {sat['t']} s ({sat['why']}); utilisation "
                         f"{round(100 * sat['util'])} %, queue {sat['queue_before']} three seconds before, "
                         f"{sat['queue']}{cap} then, up to {sat['queue_max_5s']}{cap} in the next 5 s.")
    else:
        lines.append("No component saturated: no queue overflowed, no timeout, nothing went unrouted.")
    fails = sorted(((k, v) for k, v in s["sessions"]["outcomes"].items() if k != "confirmed"), key=lambda x: -x[1])
    if fails:
        lines.append("Top session outcomes other than confirmed: " +
                     ", ".join(f"{k} {v:,}" for k, v in fails[:3]) + ".")
    errs = sorted(s["calls"]["errors"].items(), key=lambda x: -x[1])
    if errs:
        lines.append(f"Call errors: {m['error_pct']:.2f} % of {s['calls']['offered']:,} calls; top reasons " +
                     ", ".join(f"{k} {v:,}" for k, v in errs[:3]) + ".")
    if s.get("refreshes"):
        hot = sat is not None and sat["node"].startswith("app")
        lines.append(f"Users pressed refresh {s['refreshes']:,} times (modelled)" +
                     (", adding load while the server was full." if hot else "."))
    bad_inv = [(k, v) for k, v in s["invariants"].items() if v > 0]
    if bad_inv:
        lines.append("Invariant failed: " + ", ".join(f"{k} {v:,}" for k, v in bad_inv) +
                     f" ({s['confirmed']} bookings for {s['seats']} rooms).")
    else:
        lines.append("No invariant failed.")
    if cid == "c3":
        gw = s["gateway"]
        amp = gw["physical_calls"] / gw["logical_payments"] if gw["logical_payments"] else 0
        rec = m["recovery_s"]
        lines.append(f"Gateway: {gw['physical_calls']:,} physical calls for {gw['logical_payments']:,} payments "
                     f"({amp:.2f} per payment), breaker opened {gw['breaker_opens']} times; goodput "
                     + (f"recovered {rec:.0f} s after the outage." if rec is not None else
                        "never recovered to 80 % before the run ended."))
    return lines


_REF_CACHE: dict[str, dict[str, Any]] = {}
_REF_LOCK = threading.Lock()


def reference_result(cid: str) -> dict[str, Any]:
    """Batch-run the reference design once (cached) and describe how it does on the goals."""
    with _REF_LOCK:
        if cid in _REF_CACHE:
            return _REF_CACHE[cid]
    eng = TwinEngine(build_config(cid, "reference"))
    eng.run_until(float("inf"))
    res = check(cid, eng)
    out = {"label": CHALLENGES[cid]["reference_label"], "passed": res["passed"],
           "goals": [{k: g[k] for k in ("label", "value", "ok")} for g in res["goals"]],
           "confirmed": res["metrics"]["confirmed"], "seats": res["metrics"]["seats"],
           "error_pct": res["metrics"]["error_pct"]}
    with _REF_LOCK:
        _REF_CACHE[cid] = out
    return out


def verdict(cid: str, design: str, eng: TwinEngine) -> dict[str, Any]:
    res = check(cid, eng)
    return {"challenge": cid, "title": CHALLENGES[cid]["title"], "design": design,
            "design_label": CHALLENGES[cid].get(f"{design}_label", "Custom design"),
            "passed": res["passed"], "goals": [{k: g[k] for k in ("label", "value", "target", "op", "ok")}
                                               for g in res["goals"]],
            "explain": explain(cid, eng, res), "metrics": res["metrics"]}
