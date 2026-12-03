"""Drive a ``SaleCore`` in virtual time with real-trace requests.

The live engine's state machine is fed exactly the requests the DES sees
(same arrival times, same modelled payment durations, same real outcomes),
with timers ordered by the DES priorities. Each replayed client pays the
instant it is admitted, as the DES assumes. The resulting per-request
outcomes can be compared one-to-one with ``engine.booking.sim``.
"""

from __future__ import annotations

import heapq
from typing import Any

from engine.booking.model import BookingConfig, BookingRequest
from server.live.core import DES_OUTCOME, SaleCore, SaleParams

PRIO_ARRIVE = 3


def des_config_for(params: SaleParams, kappa: float = 1.0) -> BookingConfig:
    """BookingConfig with the same semantics as the live ``params``."""
    mode = params.mode
    return BookingConfig(
        strategy=mode,
        seats=params.seats,
        gateways=params.gateways,
        pay_mean_s=params.pay_mean_s,
        pay_cv=params.pay_cv,
        kappa=kappa,
        leak_k=params.leak_k,
        leak_dt_s=params.leak_dt_s,
        hold_timeout_s=None if mode == "payment_queue" else params.hold_timeout_s,
        pay_slots=params.pay_slots,
        pay_deadline_s=params.hold_timeout_s if mode == "payment_queue" else None,
        seed=params.seed,
    )


def run_virtual(requests: list[BookingRequest], params: SaleParams,
                seats: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    if params.max_attempts != 1:
        raise ValueError("DES models a single payment attempt; use max_attempts=1")
    seats = seats or [(f"A{i + 1:04d}", "A") for i in range(params.seats)]
    core = SaleCore("V", params, seats)
    reqs = sorted(enumerate(requests), key=lambda p: (p[1].t_arrive, p[0]))
    t_first = reqs[0][1].t_arrive if reqs else 0.0
    heap: list[tuple[float, int, int, str, dict[str, Any]]] = []
    seq = 0
    meta: dict[str, BookingRequest] = {}

    def push(t: float, prio: int, cmd: str, kw: dict[str, Any]) -> None:
        nonlocal seq
        heapq.heappush(heap, (t, prio, seq, cmd, kw))
        seq += 1

    def settle(now: float) -> None:
        # Drain outboxes; replayed clients pay immediately when admitted.
        while True:
            events, timers, _ = core.drain()
            for t_due, prio, cmd, kw in timers:
                push(t_due, prio, cmd, kw)
            admitted = [e["ticket_id"] for e in events if e["type"] == "admit"]
            if not admitted:
                break
            for tid in admitted:
                r = meta[tid]
                core.pay_start(now, tid, duration_s=r.pay_duration_s, outcome_ok=r.pay_success)

    core.start(0.0)
    settle(0.0)
    for _, r in reqs:
        push(r.t_arrive - t_first, PRIO_ARRIVE, "arrive", {"req": r})
    while heap:
        now, _prio, _s, cmd, kw = heapq.heappop(heap)
        if cmd == "arrive":
            r = kw["req"]
            tid = f"R{r.req_id}"
            meta[tid] = r
            core.join(now, user_id=tid, tier="A", ticket_id=tid, source="replay",
                      real_outcome=r.pay_success, req_ref=str(r.req_id),
                      cohort={"customer_type": r.customer_type})
        else:
            getattr(core, cmd)(now, **kw)
        settle(now)
    outcomes = {int(tid[1:]): DES_OUTCOME.get(t.outcome or "", t.outcome) for tid, t in core.tickets.items()}
    return {"outcomes": outcomes, "core": core}
