"""Trace analysis for live sales (sub-theme 5) and an independent auditor.

Input is the append-only event log of one sale. Everything here is derived
from that log alone, so the same code analyses a human booking drive, a
real-trace replay, or a captured trace loaded from CSV.
"""

from __future__ import annotations

from collections import defaultdict
import math
from typing import Any, Iterable, Optional

import numpy as np
import pandas as pd


TERMINAL_EVENTS = {
    "confirm": "confirmed",
    "reject_busy": "reject_busy",
    "reject_sold_out": "reject_sold_out",
    "hold_expire": "expired",
    "abandon": "abandoned",
}

EVENT_CSV_COLS = ["sale_id", "seq", "t_wall", "t_rel", "type", "ticket_id", "user_id",
                  "seat_id", "tier", "cohort", "payload"]


def events_frame(events: list[dict[str, Any]]) -> pd.DataFrame:
    import json

    rows = []
    for e in events:
        r = {c: e.get(c) for c in EVENT_CSV_COLS}
        p = dict(e.get("payload") or {})
        p.pop("params", None) if e.get("type") != "sale_start" else None
        r["payload"] = json.dumps(p, separators=(",", ":"), sort_keys=True)
        rows.append(r)
    return pd.DataFrame(rows, columns=EVENT_CSV_COLS)


def _is_terminal(e: dict[str, Any]) -> Optional[str]:
    et = e["type"]
    if et in TERMINAL_EVENTS:
        return TERMINAL_EVENTS[et]
    if et == "pay_fail" and (e.get("payload") or {}).get("final") and not (e.get("payload") or {}).get("late"):
        return "pay_failed"
    return None


def requests_frame(events: list[dict[str, Any]]) -> pd.DataFrame:
    """One row per request (ticket)."""
    tk: dict[str, dict[str, Any]] = {}
    for e in events:
        tid = e.get("ticket_id")
        if not tid:
            continue
        p = e.get("payload") or {}
        if e["type"] == "join":
            c = p.get("cohort_full") or {}
            tk[tid] = {
                "ticket_id": tid,
                "user_anon": e.get("user_id"),
                "source": p.get("source"),
                "req_ref": p.get("req_ref"),
                "customer_type": c.get("customer_type"),
                "is_repeated_guest": c.get("is_repeated_guest"),
                "deposit_type": c.get("deposit_type"),
                "tier_requested": e.get("tier"),
                "tier_assigned": None,
                "seat_id": None,
                "t_arrival": e["t_rel"],
                "queue_len_at_join": p.get("queue_len", 0),
                "t_admit": None,
                "t_first_pay": None,
                "t_end": None,
                "attempts": 0,
                "pay_ok": 0,
                "refunded": 0,
                "outcome": None,
            }
            continue
        r = tk.get(tid)
        if r is None:
            continue
        et = e["type"]
        if et == "admit":
            r["t_admit"] = e["t_rel"]
            r["seat_id"] = e.get("seat_id")
            r["tier_assigned"] = e.get("tier")
        elif et == "pay_start":
            r["attempts"] += 1
            if r["t_first_pay"] is None:
                r["t_first_pay"] = e["t_rel"]
        elif et == "pay_ok":
            r["pay_ok"] += 1
        elif et == "refund":
            r["refunded"] += 1
        term = _is_terminal(e)
        if term is not None and r["outcome"] is None:
            r["outcome"] = term
            r["t_end"] = e["t_rel"]
    df = pd.DataFrame(list(tk.values()))
    if df.empty:
        return df
    df["wait_admit_s"] = np.where(df["t_admit"].notna(), df["t_admit"] - df["t_arrival"],
                                  df["t_end"] - df["t_arrival"])
    # DES-comparable wait: time until the payment call started (else until the end).
    df["wait_pay_s"] = np.where(df["t_first_pay"].notna(), df["t_first_pay"] - df["t_arrival"],
                                df["t_end"] - df["t_arrival"])
    return df


def audit(events: list[dict[str, Any]], seats: int, gateways: int, mode: str) -> dict[str, int]:
    """Independently re-check every booking invariant from the event log."""
    v = defaultdict(int)
    sold_seats: dict[str, str] = {}
    pay_ok_by_ticket: dict[str, set[str]] = defaultdict(set)
    expired: set[str] = set()
    terminal_count: dict[str, int] = defaultdict(int)
    late_ok: set[str] = set()
    refunded: set[str] = set()
    waiting: dict[str, int] = {}
    join_order: dict[str, int] = {}
    sessions: set[str] = set()
    inflight: dict[str, str] = {}
    released = seats if mode != "leaky_bucket" else 0
    held: set[str] = set()
    confirmed = 0
    for e in events:
        et, tid = e["type"], e.get("ticket_id")
        p = e.get("payload") or {}
        if et == "join":
            join_order[tid] = len(join_order)
            waiting[tid] = join_order[tid]
        elif et == "release_tick":
            released = int(p.get("released", released))
        elif et == "admit":
            if mode != "baseline_race" and waiting:
                if min(waiting.values()) < join_order.get(tid, 0):
                    v["fifo_inversion"] += 1
            waiting.pop(tid, None)
            held.add(tid)
            if mode != "payment_queue":
                sessions.add(tid)
        elif et == "pay_start":
            inflight[tid] = p.get("pay_id")
        elif et == "pay_ok":
            if p.get("late"):
                late_ok.add(p.get("pay_id"))
            else:
                pay_ok_by_ticket[tid].add(p.get("pay_id"))
            inflight.pop(tid, None)
        elif et == "pay_fail":
            inflight.pop(tid, None)
        elif et == "refund":
            refunded.add(p.get("pay_id"))
        elif et == "confirm":
            confirmed += 1
            seat = e.get("seat_id")
            if seat in sold_seats:
                v["double_booking"] += 1
            sold_seats[seat] = tid
            if len(pay_ok_by_ticket.get(tid, ())) != 1 or p.get("pay_id") not in pay_ok_by_ticket.get(tid, ()):
                v["confirm_without_payment"] += 1
            if tid in expired:
                v["confirm_after_expiry"] += 1
        elif et == "hold_expire":
            expired.add(tid)
            inflight.pop(tid, None)
        elif et == "abandon":
            inflight.pop(tid, None)
        term = _is_terminal(e)
        if term is not None and tid:
            terminal_count[tid] += 1
            waiting.pop(tid, None)
            held.discard(tid)
            sessions.discard(tid)
            if term != "confirmed":
                inflight.pop(tid, None)
        if confirmed > seats:
            v["oversell"] += 1
        busy = len(sessions) if mode != "payment_queue" else len(inflight)
        if busy > gateways:
            v["gateway_over_limit"] += 1
        if mode == "leaky_bucket" and confirmed + len(held) > released:
            v["leak_over_release"] += 1
    v["multiple_terminal"] = sum(1 for n in terminal_count.values() if n > 1)
    v["missing_terminal"] = sum(1 for t in join_order if terminal_count.get(t, 0) == 0)
    v["unrefunded_late_payment"] = len(late_ok - refunded)
    keys = ["oversell", "double_booking", "confirm_without_payment", "confirm_after_expiry",
            "unrefunded_late_payment", "multiple_terminal", "missing_terminal",
            "gateway_over_limit", "leak_over_release", "fifo_inversion"]
    return {k: int(v.get(k, 0)) for k in keys}


def _jain(vals: Iterable[float]) -> float:
    vals = [float(x) for x in vals]
    s2 = sum(x * x for x in vals)
    return (sum(vals) ** 2) / (len(vals) * s2) if vals and s2 > 0 else 1.0


def _pcts(x: pd.Series) -> dict[str, float]:
    x = x.dropna().astype(float)
    if x.empty:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "mean": 0.0, "n": 0}
    p50, p95, p99 = np.percentile(x.to_numpy(), [50, 95, 99])
    return {"p50": float(p50), "p95": float(p95), "p99": float(p99), "mean": float(x.mean()),
            "n": int(len(x))}


def _step_series(events: list[dict[str, Any]], t_end: float, mode: str, gateways: int,
                 n_bins: int = 120) -> dict[str, Any]:
    """Queue length, held, sold and busy gateways as step functions, sampled."""
    if t_end <= 0:
        t_end = 1.0
    ts = np.linspace(0.0, t_end, n_bins + 1)
    marks: list[tuple[float, int, int, int, int]] = []
    q = held = sold = busy = 0
    status: dict[str, str] = {}
    inflight: set[str] = set()
    area_busy = 0.0
    last_t = 0.0
    for e in events:
        tid, et, t = e.get("ticket_id"), e["type"], e["t_rel"]
        area_busy += busy * max(0.0, t - last_t)
        last_t = t
        if et == "join":
            status[tid] = "waiting"
            q += 1
        elif et == "admit":
            if status.get(tid) == "waiting":
                q -= 1
            status[tid] = "held"
            held += 1
            if mode != "payment_queue":
                busy += 1
        elif et == "pay_start" and mode == "payment_queue":
            inflight.add(tid)
            busy += 1
        elif et in ("pay_ok", "pay_fail") and mode == "payment_queue" and tid in inflight:
            inflight.discard(tid)
            busy -= 1
        term = _is_terminal(e)
        if term is not None and tid in status:
            st = status[tid]
            if st == "waiting":
                q -= 1
            elif st == "held":
                held -= 1
                if mode != "payment_queue":
                    busy -= 1
                elif tid in inflight:
                    inflight.discard(tid)
                    busy -= 1
            if term == "confirmed":
                sold += 1
            status[tid] = "done"
        marks.append((t, q, held, sold, busy))
    area_busy += busy * max(0.0, t_end - last_t)
    out = {"t": ts.round(3).tolist(), "queue": [], "held": [], "sold": [], "busy": []}
    j = 0
    cur = (0, 0, 0, 0)
    for tv in ts:
        while j < len(marks) and marks[j][0] <= tv:
            cur = marks[j][1:]
            j += 1
        out["queue"].append(cur[0])
        out["held"].append(cur[1])
        out["sold"].append(cur[2])
        out["busy"].append(cur[3])
    out["gateway_utilisation"] = float(area_busy / (gateways * t_end)) if gateways and t_end else 0.0
    out["max_queue"] = int(max((m[1] for m in marks), default=0))
    return out


def analyze_sale(events: list[dict[str, Any]], meta: dict[str, Any]) -> dict[str, Any]:
    params = meta.get("params") or {}
    mode = params.get("mode", meta.get("mode", "virtual_queue"))
    seats = int(params.get("seats", 0))
    gateways = int(params.get("gateways", 1))
    req = requests_frame(events)
    t_end = max((e["t_rel"] for e in events), default=0.0)
    out: dict[str, Any] = {
        "sale_id": meta.get("sale_id"),
        "name": meta.get("name"),
        "mode": mode,
        "source": meta.get("source"),
        "status": meta.get("status"),
        "params": params,
        "inventory": meta.get("inventory"),
        "n_events": len(events),
        "duration_s": t_end,
        "audit": audit(events, seats, gateways, mode),
    }
    if meta.get("status") != "ended":
        # Tickets still in flight are not violations while the sale runs.
        out["audit"]["missing_terminal"] = None
    if req.empty:
        out["n_requests"] = 0
        return out
    out["n_requests"] = int(len(req))
    # Requests over time (1 s bins, or coarser for long sales)
    width = max(1.0, math.ceil(t_end / 150.0))
    bins = np.arange(0.0, t_end + width, width)
    h, _ = np.histogram(req["t_arrival"].to_numpy(), bins=bins)
    out["requests_over_time"] = {"bin_s": width, "t": bins[:-1].round(2).tolist(), "count": h.tolist()}
    out["series"] = _step_series(events, t_end, mode, gateways)
    # Payment outcomes
    counts = req["outcome"].fillna("open").value_counts().to_dict()
    n_ok = sum(1 for e in events if e["type"] == "pay_ok")
    n_fail = sum(1 for e in events if e["type"] == "pay_fail")
    out["outcomes"] = {k: int(v) for k, v in counts.items()}
    out["payments"] = {
        "attempts": int(req["attempts"].sum()),
        "ok": n_ok,
        "fail": n_fail,
        "refund": int(req["refunded"].sum()),
        "abandon": int(counts.get("abandoned", 0)),
        "expired": int(counts.get("expired", 0)),
    }
    # Seat allocation
    conf = req[req["outcome"] == "confirmed"]
    alloc = (conf.groupby(["tier_requested", "tier_assigned"]).size()
             .reset_index(name="n").to_dict(orient="records"))
    fill_t = sorted(conf["t_end"].dropna().tolist())
    sold_out_t = fill_t[-1] if seats and len(fill_t) >= seats else None
    out["allocation"] = {
        "requested_vs_assigned": alloc,
        "fill_curve": {"t": [round(x, 3) for x in fill_t], "sold": list(range(1, len(fill_t) + 1))},
        "confirmed": int(len(conf)),
        "seats": seats,
        "time_to_sell_out_s": sold_out_t,
        "time_to_first_confirm_s": fill_t[0] if fill_t else None,
        "tier_mismatch_rate": float((conf["tier_requested"] != conf["tier_assigned"]).mean()) if len(conf) else 0.0,
    }
    # Waits
    admitted = req[req["t_admit"].notna()]
    out["waits"] = {
        "admit_wait_s": _pcts(admitted["wait_admit_s"]),
        "des_comparable_wait_s": _pcts(req["wait_pay_s"]),
        "by_cohort": {str(k): _pcts(g["wait_admit_s"]) for k, g in admitted.groupby("customer_type")},
    }
    # Fairness
    succ = req.assign(ok=(req["outcome"] == "confirmed").astype(float))
    by_cohort = succ.groupby("customer_type")["ok"].agg(["mean", "size"]).reset_index()
    out["fairness"] = {
        "success_by_cohort": {str(r["customer_type"]): {"success": float(r["mean"]), "n": int(r["size"])}
                              for _, r in by_cohort.iterrows()},
        "jain_cohort_success": _jain(by_cohort["mean"].tolist()),
        "success_by_repeated_guest": {str(k): float(v) for k, v in
                                      succ.groupby("is_repeated_guest")["ok"].mean().items()},
        "fifo_inversions": out["audit"]["fifo_inversion"],
    }
    # Queue position at join vs outcome
    q = req["queue_len_at_join"].fillna(0).astype(int)
    edges = [0, 1, 10, 50, 100, 250, 500, 1000, 10**9]
    labels = ["0", "1-9", "10-49", "50-99", "100-249", "250-499", "500-999", "1000+"]
    req["qbucket"] = pd.cut(q, bins=edges, right=False, labels=labels)
    pos = (succ.assign(qbucket=req["qbucket"]).groupby("qbucket", observed=True)["ok"]
           .agg(["mean", "size"]).reset_index())
    out["fairness"]["position_vs_outcome"] = [
        {"queue_ahead": str(r["qbucket"]), "success": float(r["mean"]), "n": int(r["size"])}
        for _, r in pos.iterrows()]
    # Gateways and throughput
    span = (fill_t[-1] - fill_t[0]) if len(fill_t) > 1 else 0.0
    out["throughput"] = {
        "confirms_per_s": float(len(fill_t) / t_end) if t_end > 0 else 0.0,
        "confirms_per_s_while_selling": float((len(fill_t) - 1) / span) if span > 0 else 0.0,
        "gateway_utilisation": out["series"]["gateway_utilisation"],
        "max_queue": out["series"]["max_queue"],
    }
    return out
