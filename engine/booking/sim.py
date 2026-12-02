"""Discrete-event simulator (DES) for booking admission & payment strategies."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import heapq
import math
from typing import Any, Callable, Optional

import numpy as np

from engine.booking.model import (
    BookingConfig,
    BookingRecord,
    BookingRequest,
    BookingSimResult,
    TERMINAL_OUTCOMES,
)
from engine.sandbox import validate_code_ast

# Event priorities at identical timestamps: completions/releases before arrivals.
_PRIO_PAY_DONE = 0
_PRIO_HOLD_EXPIRE = 1
_PRIO_LEAK = 2
_PRIO_ARRIVE = 3

_SAFE_BUILTINS: dict[str, Any] = {
    "len": len,
    "min": min,
    "max": max,
    "sum": sum,
    "abs": abs,
    "round": round,
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "list": list,
    "dict": dict,
    "tuple": tuple,
    "set": set,
    "enumerate": enumerate,
    "zip": zip,
    "range": range,
    "sorted": sorted,
    "any": any,
    "all": all,
}


@dataclass(frozen=True, slots=True)
class QueueItem:
    """Read-only request snapshot exposed to sandboxed ``select_next`` policies."""

    req_id: int
    t_arrive: float
    customer_type: str
    deposit_type: str
    market_segment: str
    is_repeated_guest: int
    nights: int
    party: int
    adr: float
    wait_days: int

    def __getitem__(self, key: str) -> Any:
        if not isinstance(key, str) or key.startswith("_"):
            raise KeyError(key)
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


@dataclass(slots=True)
class _ReqState:
    req: BookingRequest
    t_pay_start: Optional[float] = None
    t_end: float = -1.0
    outcome: Optional[str] = None
    in_flight: bool = False


def _compile_custom_selector(
    code: Optional[str],
) -> tuple[Optional[Callable[..., Any]], str, Optional[str]]:
    """Validate and compile sandboxed ``select_next(queue, now, state)``."""
    if not code or not code.strip():
        return None, "fallback", "No custom policy code provided; using FCFS fallback."

    valid, err = validate_code_ast(code)
    if not valid:
        return None, "fallback", f"Security/AST rejection: {err}"

    namespace: dict[str, Any] = {"__builtins__": dict(_SAFE_BUILTINS)}
    try:
        compiled = compile(code, "<custom_booking_policy>", "exec")
        exec(compiled, namespace, namespace)  # noqa: S102
    except Exception as exc:  # pragma: no cover - defensive fallback
        return None, "fallback", f"Compile/exec error: {exc}"

    fn = namespace.get("select_next")
    if not callable(fn):
        return None, "fallback", "Missing callable select_next(queue, now, state)."
    return fn, "ok", None


def compute_metrics(result: BookingSimResult) -> dict[str, Any]:
    """Compute summary KPIs and cohort Jain fairness from a ``BookingSimResult``."""
    records = result.records
    total_r = len(records)
    seats_c = result.config.seats

    counts = {name: 0 for name in TERMINAL_OUTCOMES}
    cohort_total: dict[str, int] = {}
    cohort_confirmed: dict[str, int] = {}

    for rec in records:
        counts[rec.outcome] += 1
        cohort = rec.customer_type
        cohort_total[cohort] = cohort_total.get(cohort, 0) + 1
        if rec.outcome == "confirmed":
            cohort_confirmed[cohort] = cohort_confirmed.get(cohort, 0) + 1

    confirmed = counts["confirmed"]
    pay_failed = counts["pay_failed"]
    rejected = counts["rejected_busy"] + counts["rejected_sold_out"]
    timed_out = counts["timed_out"]

    if total_r > 0:
        waits = np.fromiter((rec.wait_s for rec in records), dtype=np.float64, count=total_r)
        p50, p95, p99 = (float(x) for x in np.percentile(waits, [50.0, 95.0, 99.0]))
        success_rate = confirmed / total_r
        pay_fail_rate = pay_failed / total_r
        reject_rate = rejected / total_r
        timeout_rate = timed_out / total_r
    else:
        p50 = p95 = p99 = 0.0
        success_rate = pay_fail_rate = reject_rate = timeout_rate = 0.0

    cohort_success = {
        cohort: (cohort_confirmed.get(cohort, 0) / n)
        for cohort, n in sorted(cohort_total.items())
        if n > 0
    }
    if cohort_success:
        vals = list(cohort_success.values())
        sum_v = sum(vals)
        sum_sq = sum(v * v for v in vals)
        jain = (sum_v * sum_v) / (len(vals) * sum_sq) if sum_sq > 0.0 else 1.0
    else:
        jain = 1.0

    metrics: dict[str, Any] = {
        "strategy": result.config.strategy,
        "demand_R": total_r,
        "seats_C": seats_c,
        "R_over_C": (total_r / seats_c) if seats_c > 0 else 0.0,
        "confirmed": confirmed,
        "pay_failed": pay_failed,
        "rejected_busy": counts["rejected_busy"],
        "rejected_sold_out": counts["rejected_sold_out"],
        "timed_out": timed_out,
        "success_rate": float(success_rate),
        "sell_out_time_s": result.sell_out_time_s,
        "wait_s": {
            "p50": p50,
            "p95": p95,
            "p99": p99,
        },
        "max_queue": int(result.max_queue),
        "pay_fail_rate": float(pay_fail_rate),
        "reject_rate": float(reject_rate),
        "timeout_rate": float(timeout_rate),
        "seat_utilization": float(confirmed / seats_c) if seats_c > 0 else 0.0,
        "jain_customer_type_success": float(jain),
        "cohort_success_by_customer_type": cohort_success,
    }
    if result.custom_status is not None:
        metrics["custom_status"] = result.custom_status
        if result.custom_error is not None:
            metrics["custom_error"] = result.custom_error
    return metrics


def simulate_booking(
    requests: list[BookingRequest],
    config: BookingConfig,
    custom_code: Optional[str] = None,
) -> BookingSimResult:
    """Run the heap-driven booking DES for the configured strategy."""
    if not requests:
        empty_res = BookingSimResult(
            config=config,
            records=[],
            confirmed=0,
            max_queue=0,
            sell_out_time_s=None,
            min_held_seats=0,
            max_held_seats=0,
            max_occupied_seats=0,
            t_first_arrive=0.0,
            t_last_end=0.0,
        )
        empty_res.metrics = compute_metrics(empty_res)
        return empty_res

    ordered_reqs = sorted(enumerate(requests), key=lambda pair: (pair[1].t_arrive, pair[0]))
    arrivals = [pair[1] for pair in ordered_reqs]
    states = [_ReqState(req=r) for r in arrivals]

    strategy = config.strategy
    seats = config.seats
    gateways = config.gateways
    hold_timeout_s = config.hold_timeout_s

    custom_fn: Optional[Callable[..., Any]] = None
    custom_status: Optional[str] = None
    custom_error: Optional[str] = None
    if strategy == "custom":
        code_src = custom_code if custom_code is not None else config.custom_code
        custom_fn, custom_status, custom_error = _compile_custom_selector(code_src)

    heap: list[tuple[float, int, int, str, Any]] = []
    seq = 0

    def push_event(t: float, prio: int, ev_type: str, payload: Any) -> None:
        nonlocal seq
        heapq.heappush(heap, (float(t), prio, seq, ev_type, payload))
        seq += 1

    for idx, req in enumerate(arrivals):
        push_event(req.t_arrive, _PRIO_ARRIVE, "ARRIVE", idx)

    t_first_arrive = arrivals[0].t_arrive
    next_arrive_pos = 0
    total_reqs = len(arrivals)

    confirmed = 0
    held = 0  # Seats held by in-flight payments (or pay_queue + in-flight for payment_queue)
    busy_gateways = 0
    sell_out_t: Optional[float] = None
    t_last_end = t_first_arrive

    min_held = 0
    max_held = 0
    max_occupied = 0
    max_queue = 0

    # Strategy-specific queues
    fifo_queue: deque[int] = deque()
    pay_queue: deque[int] = deque()
    custom_queue: list[int] = []

    open_slots = 0
    leak_scheduled = False

    def record_seat_bounds() -> None:
        nonlocal min_held, max_held, max_occupied
        if held < min_held:
            min_held = held
        if held > max_held:
            max_held = held
        occ = confirmed + held
        if occ > max_occupied:
            max_occupied = occ
        assert 0 <= held <= seats, f"Invariant violated: held={held}, seats={seats}"
        assert 0 <= occ <= seats, f"Invariant violated: confirmed+held={occ}, seats={seats}"

    def record_queue_len() -> None:
        nonlocal max_queue
        if strategy == "payment_queue":
            q_len = len(pay_queue) + len(fifo_queue)
        elif strategy == "custom":
            q_len = len(custom_queue)
        elif strategy in ("virtual_queue", "leaky_bucket"):
            q_len = len(fifo_queue)
        else:
            q_len = 0
        if q_len > max_queue:
            max_queue = q_len

    def terminate(idx: int, outcome: str, now: float) -> None:
        nonlocal t_last_end
        st = states[idx]
        assert st.outcome is None, f"Duplicate terminal outcome for req_id={st.req.req_id}"
        st.outcome = outcome
        st.t_end = now
        st.in_flight = False
        if now > t_last_end:
            t_last_end = now

    def drop_waiting_sold_out(now: float) -> None:
        if strategy == "custom":
            while custom_queue:
                idx = custom_queue.pop(0)
                terminate(idx, "rejected_sold_out", now)
        else:
            while fifo_queue:
                idx = fifo_queue.popleft()
                terminate(idx, "rejected_sold_out", now)

    def start_payment(idx: int, now: float, reserve_seat: bool) -> None:
        nonlocal held, busy_gateways
        st = states[idx]
        st.t_pay_start = now
        st.in_flight = True
        busy_gateways += 1
        if reserve_seat:
            held += 1
            record_seat_bounds()
        push_event(now + st.req.pay_duration_s, _PRIO_PAY_DONE, "PAY_DONE", idx)
        if hold_timeout_s is not None:
            push_event(now + hold_timeout_s, _PRIO_HOLD_EXPIRE, "HOLD_EXPIRE", idx)

    def schedule_next_leak(now: float) -> None:
        nonlocal leak_scheduled
        if strategy != "leaky_bucket" or leak_scheduled:
            return
        if confirmed >= seats:
            return
        remaining_arrivals = total_reqs - next_arrive_pos
        if remaining_arrivals <= 0 and not fifo_queue:
            return
        next_t = now + config.leak_dt_s
        if not fifo_queue and open_slots >= config.leak_k and remaining_arrivals > 0:
            next_arr_t = arrivals[next_arrive_pos].t_arrive
            if next_arr_t > next_t:
                steps = math.floor((next_arr_t - t_first_arrive) / config.leak_dt_s)
                jump_t = t_first_arrive + steps * config.leak_dt_s
                if jump_t <= now:
                    jump_t += config.leak_dt_s
                next_t = jump_t
        push_event(next_t, _PRIO_LEAK, "LEAK", None)
        leak_scheduled = True

    def select_custom_index(now: float) -> int:
        nonlocal custom_fn, custom_status, custom_error
        if custom_fn is None or len(custom_queue) <= 1:
            return 0
        queue_view = [
            QueueItem(
                req_id=states[i].req.req_id,
                t_arrive=states[i].req.t_arrive,
                customer_type=states[i].req.customer_type,
                deposit_type=states[i].req.deposit_type,
                market_segment=states[i].req.market_segment,
                is_repeated_guest=states[i].req.is_repeated_guest,
                nights=states[i].req.nights,
                party=states[i].req.party,
                adr=states[i].req.adr,
                wait_days=states[i].req.wait_days,
            )
            for i in custom_queue
        ]
        state_view = {
            "now": now,
            "seats": seats,
            "confirmed": confirmed,
            "held": held,
            "seats_free": seats - confirmed - held,
            "gateways": gateways,
            "busy_gateways": busy_gateways,
            "queue_len": len(custom_queue),
        }
        try:
            choice = custom_fn(queue_view, now, state_view)
            if isinstance(choice, int) and not isinstance(choice, bool):
                if 0 <= choice < len(custom_queue):
                    return choice
        except Exception as exc:
            custom_status = "fallback"
            custom_error = f"Runtime error in select_next: {exc}"
            custom_fn = None
        return 0

    def dispatch(now: float) -> None:
        nonlocal open_slots, held, busy_gateways
        if strategy == "virtual_queue":
            while fifo_queue and busy_gateways < gateways and (confirmed + held) < seats:
                idx = fifo_queue.popleft()
                start_payment(idx, now, reserve_seat=True)
        elif strategy == "payment_queue":
            while pay_queue and busy_gateways < gateways:
                idx = pay_queue.popleft()
                # Seat was already reserved in `held` when entering pay_queue.
                start_payment(idx, now, reserve_seat=False)
        elif strategy == "leaky_bucket":
            while (
                fifo_queue
                and open_slots > 0
                and busy_gateways < gateways
                and (confirmed + held) < seats
            ):
                idx = fifo_queue.popleft()
                open_slots -= 1
                start_payment(idx, now, reserve_seat=True)
            if open_slots < config.leak_k or fifo_queue:
                schedule_next_leak(now)
        elif strategy == "custom":
            while custom_queue and busy_gateways < gateways and (confirmed + held) < seats:
                pos = select_custom_index(now)
                idx = custom_queue.pop(pos)
                start_payment(idx, now, reserve_seat=True)

    if strategy == "leaky_bucket" and seats > 0:
        # Initial LEAK at first arrival releases the first batch of leak_k open slots.
        push_event(t_first_arrive, _PRIO_LEAK, "LEAK", None)
        leak_scheduled = True

    while heap:
        now, _prio, _seq, ev_type, payload = heapq.heappop(heap)

        if ev_type == "ARRIVE":
            idx = payload
            next_arrive_pos += 1
            if strategy == "baseline_race":
                if busy_gateways < gateways and (confirmed + held) < seats:
                    start_payment(idx, now, reserve_seat=True)
                else:
                    terminate(idx, "rejected_busy", now)
            elif strategy == "virtual_queue":
                if confirmed >= seats:
                    terminate(idx, "rejected_sold_out", now)
                else:
                    fifo_queue.append(idx)
                    dispatch(now)
                    record_queue_len()
            elif strategy == "payment_queue":
                if confirmed >= seats:
                    terminate(idx, "rejected_sold_out", now)
                elif (confirmed + held) < seats:
                    held += 1
                    record_seat_bounds()
                    pay_queue.append(idx)
                    dispatch(now)
                    record_queue_len()
                else:
                    fifo_queue.append(idx)
                    record_queue_len()
            elif strategy == "leaky_bucket":
                if confirmed >= seats:
                    terminate(idx, "rejected_sold_out", now)
                else:
                    fifo_queue.append(idx)
                    dispatch(now)
                    record_queue_len()
                    schedule_next_leak(now)
            elif strategy == "custom":
                if confirmed >= seats:
                    terminate(idx, "rejected_sold_out", now)
                else:
                    custom_queue.append(idx)
                    dispatch(now)
                    record_queue_len()

        elif ev_type == "LEAK":
            leak_scheduled = False
            if confirmed < seats:
                if open_slots < config.leak_k:
                    open_slots = min(config.leak_k, open_slots + config.leak_k)
                dispatch(now)
                record_queue_len()
                schedule_next_leak(now)

        elif ev_type in ("PAY_DONE", "HOLD_EXPIRE"):
            idx = payload
            st = states[idx]
            if not st.in_flight or st.outcome is not None:
                continue

            busy_gateways -= 1
            held -= 1

            if ev_type == "PAY_DONE" and st.req.pay_success:
                confirmed += 1
                record_seat_bounds()
                terminate(idx, "confirmed", now)
                if confirmed == seats:
                    if sell_out_t is None:
                        sell_out_t = now
                    drop_waiting_sold_out(now)
            else:
                outcome = "pay_failed" if ev_type == "PAY_DONE" else "timed_out"
                record_seat_bounds()
                terminate(idx, outcome, now)
                if strategy == "payment_queue" and fifo_queue and (confirmed + held) < seats:
                    nxt = fifo_queue.popleft()
                    held += 1
                    record_seat_bounds()
                    pay_queue.append(nxt)
                elif strategy == "leaky_bucket" and confirmed < seats:
                    open_slots += 1

            dispatch(now)
            record_queue_len()

    records: list[BookingRecord] = []
    for st in states:
        assert st.outcome is not None, f"Unresolved request req_id={st.req.req_id}"
        wait_s = (
            (st.t_pay_start - st.req.t_arrive)
            if st.t_pay_start is not None
            else (st.t_end - st.req.t_arrive)
        )
        records.append(
            BookingRecord(
                req_id=st.req.req_id,
                t_arrive=st.req.t_arrive,
                t_pay_start=st.t_pay_start,
                t_end=st.t_end,
                outcome=st.outcome,
                wait_s=max(0.0, float(wait_s)),
                customer_type=st.req.customer_type,
                is_canceled=st.req.is_canceled,
            )
        )

    sell_out_time_s = (
        float(sell_out_t - t_first_arrive) if sell_out_t is not None else None
    )
    result = BookingSimResult(
        config=config,
        records=records,
        confirmed=confirmed,
        max_queue=max_queue,
        sell_out_time_s=sell_out_time_s,
        min_held_seats=min_held,
        max_held_seats=max_held,
        max_occupied_seats=max_occupied,
        t_first_arrive=t_first_arrive,
        t_last_end=t_last_end,
        custom_status=custom_status,
        custom_error=custom_error,
    )
    result.metrics = compute_metrics(result)
    return result
