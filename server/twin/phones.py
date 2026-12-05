"""Phones inside the twin: the ticket view a phone polls, in plain words.

A phone joins the stage run (``POST /api/twin/runs/{id}/join``) and becomes one
more session in the engine, injected at the current sim time: it goes through
the same rate limiter, waiting room, load balancer, app servers, inventory and
payment gateway as the trace requests. Everything it meets is simulated: the
twin ticket it may win is not a real booking.
"""

from __future__ import annotations

from typing import Any, Optional

from server.twin.engine import TwinEngine

STEP_TEXT = {"joining": "Sending your request", "refreshing": "Refreshing", "waiting": "In the waiting room",
             "paying": "Holding a room, paying", "confirming": "Payment done, fetching your ticket",
             "done": "Finished", "new": "Starting"}


def _outage_near(eng: TwinEngine, t: float) -> bool:
    """Was a gateway outage active at ``t`` or within one gateway timeout before it?"""
    tmo = eng.cfg.gateway.timeout_s
    for c in eng.chaos_log:
        if c["action"] == "gateway_outage":
            t0, t1 = c["t"], c["t"] + c["args"]["duration_s"]
            if t0 <= t <= t1 + tmo:
                return True
    return False


def ticket_view(eng: TwinEngine, rid: int, run_id: str, speed: float) -> Optional[dict[str, Any]]:
    s = eng.by_rid.get(rid)
    if s is None:
        return None
    core = eng.core
    pos: Optional[int] = None
    eta_s: Optional[float] = None
    if s.phase == "waiting" and s.tid:
        try:
            pos = list(core.waiting).index(s.tid) + 1
        except ValueError:
            pos = None
        if pos is not None:
            rows = eng.m.closed[-10:]
            admits = sum(nb["sale"].completions for _, nb, _ in rows) / max(1, len(rows))
            if admits > 0:
                eta_s = round(pos / admits / max(speed, 0.25), 1)
    seat = None
    if s.outcome == "confirmed":
        for tid, st, _key in eng.bookings:
            if tid == s.tid:
                seat = st
                break
    ctx = None
    if s.outcome == "payment_timeout" and s.t_end is not None and _outage_near(eng, s.t_end):
        ctx = "outage"
    trace = [list(x) for x in (s.trace or [])][-60:]
    t = core.tickets.get(s.tid) if s.tid else None
    room = None
    if t is not None and t.seat_id is not None and eng.seatdb is None:
        room = t.seat_id
    elif eng.seatdb is not None and s.tid in eng.seatdb.claims:
        room = f"A{eng.seatdb.claims[s.tid] + 1:04d}"
    hold_left = None
    if t is not None and t.hold_expires is not None and not t.terminal:
        hold_left = round(max(0.0, t.hold_expires - eng.now) / max(speed, 0.25), 1)
    forced = any("forced by presenter" in x[2] for x in (s.trace or []))
    return {"run_id": run_id, "rid": rid, "tag": s.tag, "phase": s.phase, "step": STEP_TEXT.get(s.phase, s.phase),
            "outcome": s.outcome, "fail_node": s.fail_node, "context": ctx, "route": s.route,
            "position": pos, "eta_s": eta_s, "t_now": round(eng.now, 3), "t0": round(s.t0, 3),
            "t_end": None if s.t_end is None else round(s.t_end, 3),
            "twin_ticket": f"TW-{run_id[-6:].upper()}-{s.tag}-{seat}" if seat is not None else None,
            "room": room or (seat if seat is not None else None), "hold_left_s": hold_left, "forced_decline": forced,
            "speed": speed, "path": trace, "finished_run": eng.finished}
