"""Pure state machine for one live sale.

The core never touches the clock, the network or the database. Every method
takes ``now`` (seconds since sale start) and mutates state synchronously. It
reports its side effects through three outboxes the caller drains:

- ``events``  append-only event records (persisted by the store)
- ``timers``  ``(t_due, prio, command, kwargs)`` to fire later
- ``dirty``   ticket ids whose status changed (for push notifications)

Because the asyncio actor serialises every command through one queue, and the
virtual-time test driver feeds the very same core from a heap, the semantics of
the live system and of the discrete-event simulator can be compared request by
request (see ``tests/test_live_des_equivalence.py``).

Modes mirror ``engine.booking`` strategies (same names and parameter names):

- ``baseline_race``  no queue; a request gets a seat only if a seat and a
  payment session are free at that instant, else ``reject_busy``. Humans pick
  a concrete seat: the first hold wins.
- ``virtual_queue`` (ST1) FIFO; at most ``gateways`` concurrent payment
  sessions; the seat is held when the session starts.
- ``payment_queue`` (ST2) the first ``min(seats, pay_slots)`` arrivals enter the
  payment stage holding a seat; others wait FIFO; ``gateways`` bounds
  concurrent gateway calls; failure/expiry frees the seat and promotes the next.
- ``leaky_bucket`` (ST3) cumulative release ``min(C, k*(1+floor(t/dt)))``; the
  FIFO head takes an open slot; a failed payment returns its slot.

Rule enforced everywhere: a seat becomes ``sold`` only inside ``pay_result``
when the gateway reports success for a ticket whose hold is still valid. A
success that arrives after the hold expired is refunded (``refund`` event).
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import math
import random
from typing import Any, Optional

MODES = ("baseline_race", "virtual_queue", "payment_queue", "leaky_bucket")
MODE_ALIASES = {"race": "baseline_race", "st1": "virtual_queue", "st2": "payment_queue", "st3": "leaky_bucket"}
QUEUE_MODES = ("virtual_queue", "payment_queue", "leaky_bucket")

TERMINAL = ("confirmed", "pay_failed", "expired", "reject_busy", "reject_sold_out", "abandoned")
# Mapping of live terminal outcomes to engine.booking DES outcomes.
DES_OUTCOME = {
    "confirmed": "confirmed",
    "pay_failed": "pay_failed",
    "expired": "timed_out",
    "reject_busy": "rejected_busy",
    "reject_sold_out": "rejected_sold_out",
    "abandoned": "abandoned",
}

# Timer priorities at identical timestamps (same order as engine.booking.sim).
PRIO_PAY_RESULT = 0
PRIO_EXPIRE = 1
PRIO_RELEASE = 2

INVARIANTS = (
    "oversell",                 # confirmed > seats
    "double_booking",           # a seat sold twice
    "confirm_without_payment",  # confirm with != 1 successful payment
    "confirm_after_expiry",     # confirm on an expired hold
    "unrefunded_late_payment",  # success after expiry without refund
    "multiple_terminal",        # a ticket reaching two terminal outcomes
    "gateway_over_limit",       # busy gateways > G
    "leak_over_release",        # confirmed + held > released (leaky bucket)
    "fifo_inversion",           # queue modes: admitted someone behind a waiter
    "db_unique_violation",      # SQLite UNIQUE constraint hit (2nd line of defence)
)


def normalize_mode(mode: str) -> str:
    m = MODE_ALIASES.get(mode, mode)
    if m not in MODES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {MODES}")
    return m


@dataclass
class SaleParams:
    """Sale parameters. Names follow ``engine.booking.model.BookingConfig``."""

    mode: str = "virtual_queue"
    seats: int = 60
    gateways: int = 8
    leak_k: Optional[int] = None
    leak_dt_s: float = 10.0
    hold_timeout_s: float = 60.0
    max_attempts: int = 3
    pay_mean_s: float = 1.5   # modelled payment latency (lognormal mean)
    pay_cv: float = 0.5       # modelled payment latency coefficient of variation
    fail_rate: float = 0.0    # extra failure rate for human payments (demo knob)
    pay_slots: Optional[int] = None
    seed: int = 42

    def __post_init__(self) -> None:
        self.mode = normalize_mode(self.mode)
        if self.seats < 1:
            raise ValueError("seats must be >= 1")
        if self.gateways < 1:
            raise ValueError("gateways must be >= 1")
        if self.leak_k is None:
            self.leak_k = max(1, math.ceil(self.seats / 20))
        if self.leak_k < 1 or self.leak_dt_s <= 0:
            raise ValueError("leak_k must be >= 1 and leak_dt_s > 0")
        if self.hold_timeout_s <= 0:
            raise ValueError("hold_timeout_s must be > 0")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.pay_mean_s <= 0 or self.pay_cv < 0:
            raise ValueError("pay_mean_s must be > 0 and pay_cv >= 0")
        if not 0.0 <= self.fail_rate <= 1.0:
            raise ValueError("fail_rate must be in [0, 1]")
        if self.pay_slots is not None and self.pay_slots < 1:
            raise ValueError("pay_slots must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Seat:
    seat_id: str
    tier: str
    state: str = "available"  # available | held | sold
    ticket_id: Optional[str] = None
    version: int = 0


@dataclass
class Ticket:
    ticket_id: str
    user_id: str
    join_seq: int
    t_join: float
    tier_req: str
    cohort: dict[str, Any]
    source: str = "human"            # human | replay
    real_outcome: Optional[bool] = None  # replay: real is_canceled == 0
    req_ref: Optional[str] = None    # replay: real dataset req_id
    status: str = "waiting"          # waiting | held | paying | <terminal>
    seat_id: Optional[str] = None
    tier_assigned: Optional[str] = None
    t_admit: Optional[float] = None
    t_first_pay: Optional[float] = None
    t_end: Optional[float] = None
    hold_expires: Optional[float] = None
    hold_seq: int = 0
    attempts: int = 0
    pay_inflight: Optional[str] = None  # pay_id of the in-flight call
    gw_held: bool = False
    session: bool = False           # holds a payment session (vq / lb / race)
    in_stage: bool = False          # payment_queue: in payment stage
    gw_waiting: bool = False        # payment_queue: waiting for a gateway
    pay_ok_count: int = 0
    queue_pos_at_join: int = 0
    outcome: Optional[str] = None
    reason: Optional[str] = None
    booking_id: Optional[str] = None

    @property
    def terminal(self) -> bool:
        return self.outcome is not None

    def public(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "status": self.status,
            "outcome": self.outcome,
            "reason": self.reason,
            "seat_id": self.seat_id,
            "tier_req": self.tier_req,
            "tier_assigned": self.tier_assigned,
            "t_join": self.t_join,
            "t_admit": self.t_admit,
            "t_end": self.t_end,
            "hold_expires": self.hold_expires,
            "attempts": self.attempts,
            "paying": self.pay_inflight is not None or self.gw_waiting,
            "booking_id": self.booking_id,
        }


def lognormal_sample(rng: random.Random, mean_s: float, cv: float) -> float:
    """Modelled payment latency: lognormal with exact mean and CoV."""
    if cv == 0:
        return float(mean_s)
    sigma2 = math.log(1.0 + cv * cv)
    mu = math.log(mean_s) - 0.5 * sigma2
    return float(rng.lognormvariate(mu, math.sqrt(sigma2)))


class SaleCore:
    """Single-owner state machine for one sale (see module docstring)."""

    def __init__(self, sale_id: str, params: SaleParams, seats: list[tuple[str, str]]):
        if len(seats) != params.seats:
            raise ValueError("seat list length must equal params.seats")
        self.sale_id = sale_id
        self.p = params
        self.rng = random.Random(params.seed)
        self.seats: "OrderedDict[str, Seat]" = OrderedDict(
            (sid, Seat(sid, tier)) for sid, tier in seats
        )
        self.tier_order: list[str] = []
        for _, tier in seats:
            if tier not in self.tier_order:
                self.tier_order.append(tier)
        self.tickets: dict[str, Ticket] = {}
        self.waiting: deque[str] = deque()  # FIFO of ticket ids (lazy removal)
        self.gw_queue: deque[str] = deque()  # payment_queue: tickets waiting for a gateway
        self.events: list[dict[str, Any]] = []
        self.timers: list[tuple[float, int, str, dict[str, Any]]] = []
        self.dirty: set[str] = set()
        self.violations = {k: 0 for k in INVARIANTS}
        self.version = 0
        self.status = "created"
        self.t_end: Optional[float] = None
        self.join_seq = 0
        self.pay_seq = 0
        self.last_admit_seq = -1
        # counters
        self.confirmed = 0
        self.held = 0
        self.busy = 0
        self.max_busy = 0
        self.released = 0
        self.open_slots = 0
        self.leak_step = 0
        self.n_waiting = 0
        self.max_queue = 0
        self.sold_out_t: Optional[float] = None
        self.counts = {k: 0 for k in ("joins", "admits", "pay_starts", "pay_ok", "pay_fail",
                                      "refunds", "confirmed", "pay_failed", "expired",
                                      "reject_busy", "reject_sold_out", "abandoned")}

    # ------------------------------------------------------------------ utils
    def _emit(self, now: float, etype: str, t: Optional[Ticket] = None,
              seat_id: Optional[str] = None, **payload: Any) -> None:
        self.events.append({
            "sale_id": self.sale_id,
            "t_rel": round(float(now), 6),
            "type": etype,
            "ticket_id": t.ticket_id if t else None,
            "user_id": t.user_id if t else None,
            "seat_id": seat_id if seat_id is not None else (t.seat_id if t else None),
            "tier": (t.tier_assigned or t.tier_req) if t else None,
            "cohort": (t.cohort.get("customer_type") if t else None),
            "payload": payload,
        })
        self.version += 1

    def _touch(self, t: Ticket) -> None:
        self.dirty.add(t.ticket_id)
        self.version += 1

    def _timer(self, t_due: float, prio: int, cmd: str, **kw: Any) -> None:
        self.timers.append((float(t_due), prio, cmd, kw))

    def _seat_set(self, seat: Seat, state: str, ticket_id: Optional[str]) -> None:
        seat.state = state
        seat.ticket_id = ticket_id
        self.version += 1
        seat.version = self.version

    def _available(self) -> int:
        return self.p.seats - self.confirmed - self.held

    def _pick_seat(self, tier: str) -> Optional[Seat]:
        order = [tier] + [x for x in self.tier_order if x != tier]
        for want in order:
            for seat in self.seats.values():
                if seat.tier == want and seat.state == "available":
                    return seat
        return None

    def _terminate(self, now: float, t: Ticket, outcome: str, reason: Optional[str] = None) -> None:
        if t.terminal:
            self.violations["multiple_terminal"] += 1
            return
        t.outcome = outcome
        t.status = outcome
        t.reason = reason
        t.t_end = now
        t.hold_expires = None
        if outcome in self.counts:
            self.counts[outcome] += 1
        self._touch(t)

    def _release_resources(self, now: float, t: Ticket, return_slot: bool) -> None:
        """Free the seat hold and payment session/gateway held by ``t``."""
        if t.seat_id is not None and (t.session or t.in_stage):
            seat = self.seats[t.seat_id]
            if seat.state == "held" and seat.ticket_id == t.ticket_id:
                self._seat_set(seat, "available", None)
            self.held -= 1
        if t.session:
            t.session = False
            self.busy -= 1
        if t.gw_held:
            t.gw_held = False
            self.busy -= 1
        if t.gw_waiting:
            t.gw_waiting = False
            try:
                self.gw_queue.remove(t.ticket_id)
            except ValueError:
                pass
        t.in_stage = False
        if return_slot and self.p.mode == "leaky_bucket" and self.confirmed < self.p.seats:
            self.open_slots += 1

    def _check_bounds(self) -> None:
        if self.confirmed > self.p.seats:
            self.violations["oversell"] += 1
        if self.busy > self.p.gateways:
            self.violations["gateway_over_limit"] += 1
        if self.p.mode == "leaky_bucket" and self.confirmed + self.held > self.released:
            self.violations["leak_over_release"] += 1
        if self.busy > self.max_busy:
            self.max_busy = self.busy

    def queue_len(self) -> int:
        return self.n_waiting

    # --------------------------------------------------------------- admission
    def _admit(self, now: float, t: Ticket, seat: Seat) -> None:
        """Hold ``seat`` for ``t``; start its session/stage and hold timer."""
        if self.p.mode in QUEUE_MODES:
            if t.join_seq < self.last_admit_seq:
                self.violations["fifo_inversion"] += 1
            self.last_admit_seq = max(self.last_admit_seq, t.join_seq)
        self._seat_set(seat, "held", t.ticket_id)
        self.held += 1
        t.seat_id = seat.seat_id
        t.tier_assigned = seat.tier
        t.t_admit = now
        t.status = "held"
        if self.p.mode == "payment_queue":
            t.in_stage = True
        else:
            t.session = True
            self.busy += 1
        t.hold_seq += 1
        t.hold_expires = now + self.p.hold_timeout_s
        self._timer(t.hold_expires, PRIO_EXPIRE, "expire", ticket_id=t.ticket_id, hold_seq=t.hold_seq)
        self.counts["admits"] += 1
        self._emit(now, "admit", t, queue_len=self.n_waiting)
        self._emit(now, "hold", t, expires=round(t.hold_expires, 6))
        self._touch(t)
        self._check_bounds()

    def _pop_waiter(self) -> Optional[Ticket]:
        while self.waiting:
            tid = self.waiting.popleft()
            t = self.tickets[tid]
            if t.status == "waiting" and not t.terminal:
                self.n_waiting -= 1
                return t
        return None

    def _peek_waiter(self) -> Optional[Ticket]:
        while self.waiting:
            t = self.tickets[self.waiting[0]]
            if t.status == "waiting" and not t.terminal:
                return t
            self.waiting.popleft()
        return None

    def _dispatch(self, now: float) -> None:
        mode = self.p.mode
        if self.status != "running":
            return
        if mode == "virtual_queue":
            while self.busy < self.p.gateways and self._available() > 0 and self._peek_waiter():
                t = self._pop_waiter()
                self._admit(now, t, self._pick_seat(t.tier_req))
        elif mode == "leaky_bucket":
            while (self.open_slots > 0 and self.busy < self.p.gateways
                   and self._available() > 0 and self._peek_waiter()):
                t = self._pop_waiter()
                self.open_slots -= 1
                self._admit(now, t, self._pick_seat(t.tier_req))
        elif mode == "payment_queue":
            slots = self.p.seats if self.p.pay_slots is None else min(self.p.seats, self.p.pay_slots)
            while self._available() > 0 and self.held < slots and self._peek_waiter():
                t = self._pop_waiter()
                self._admit(now, t, self._pick_seat(t.tier_req))
            while self.gw_queue and self.busy < self.p.gateways:
                tid = self.gw_queue.popleft()
                t = self.tickets[tid]
                if t.terminal or not t.gw_waiting:
                    continue
                t.gw_waiting = False
                self._start_call(now, t, *t._pending_call)  # type: ignore[attr-defined]
        self._check_bounds()

    def _sold_out(self, now: float) -> None:
        if self.sold_out_t is None:
            self.sold_out_t = now
        while True:
            t = self._pop_waiter()
            if t is None:
                break
            self._emit(now, "reject_sold_out", t)
            self._terminate(now, t, "reject_sold_out", "sold_out")

    # ---------------------------------------------------------------- commands
    def start(self, now: float) -> dict[str, Any]:
        if self.status != "created":
            return {"ok": False, "error": "already started"}
        self.status = "running"
        self._emit(now, "sale_start", params=self.p.to_dict())
        if self.p.mode == "leaky_bucket":
            self.release_tick(now, step=0)
        return {"ok": True}

    def join(self, now: float, user_id: str, tier: Optional[str] = None,
             cohort: Optional[dict[str, Any]] = None, seat_id: Optional[str] = None,
             source: str = "human", real_outcome: Optional[bool] = None,
             req_ref: Optional[str] = None, ticket_id: Optional[str] = None) -> dict[str, Any]:
        if self.status != "running":
            return {"ok": False, "error": "sale not running", "status": self.status}
        tier = tier if tier in self.tier_order else self.tier_order[0]
        if seat_id is not None and seat_id in self.seats:
            tier = self.seats[seat_id].tier
        self.join_seq += 1
        tid = ticket_id or f"{self.sale_id}-T{self.join_seq:06d}"
        t = Ticket(ticket_id=tid, user_id=user_id, join_seq=self.join_seq, t_join=now,
                   tier_req=tier, cohort=dict(cohort or {}), source=source,
                   real_outcome=real_outcome, req_ref=req_ref)
        t.queue_pos_at_join = self.n_waiting
        self.tickets[tid] = t
        self.counts["joins"] += 1
        self._emit(now, "join", t, source=source, req_ref=req_ref,
                   queue_len=self.n_waiting, cohort_full=t.cohort, seat_wanted=seat_id)
        mode = self.p.mode
        if mode == "baseline_race":
            seat = None
            if seat_id is not None:
                s = self.seats.get(seat_id)
                seat = s if (s is not None and s.state == "available") else None
            elif self._available() > 0:
                seat = self._pick_seat(tier)
            if seat is not None and self.busy < self.p.gateways:
                self._admit(now, t, seat)
            else:
                reason = "sold_out" if self.confirmed >= self.p.seats else (
                    "seat_taken" if seat_id is not None and seat is None else "no_free_seat_or_gateway")
                self._emit(now, "reject_busy", t, reason=reason)
                self._terminate(now, t, "reject_busy", reason)
        else:
            if self.confirmed >= self.p.seats:
                self._emit(now, "reject_sold_out", t)
                self._terminate(now, t, "reject_sold_out", "sold_out")
            else:
                self.waiting.append(tid)
                self.n_waiting += 1
                self.max_queue = max(self.max_queue, self.n_waiting)
                self._dispatch(now)
        self._touch(t)
        return {"ok": True, "ticket": t.public()}

    def pay_start(self, now: float, ticket_id: str, force_fail: bool = False,
                  duration_s: Optional[float] = None, outcome_ok: Optional[bool] = None) -> dict[str, Any]:
        t = self.tickets.get(ticket_id)
        if t is None:
            return {"ok": False, "error": "unknown ticket"}
        if t.terminal:
            return {"ok": False, "error": f"ticket is {t.outcome}", "ticket": t.public()}
        if t.status not in ("held",) or t.pay_inflight is not None or t.gw_waiting:
            return {"ok": False, "error": f"cannot pay in state {t.status}", "ticket": t.public()}
        if t.attempts >= self.p.max_attempts:
            return {"ok": False, "error": "no attempts left", "ticket": t.public()}
        # Decide the (mock) gateway outcome at submission time.
        if outcome_ok is not None:
            ok = bool(outcome_ok)             # replay: real outcome from the trace
        elif t.real_outcome is not None:
            ok = bool(t.real_outcome)
        else:
            ok = (not force_fail) and (self.rng.random() >= self.p.fail_rate)
        dur = float(duration_s) if duration_s is not None else lognormal_sample(
            self.rng, self.p.pay_mean_s, self.p.pay_cv)
        if self.p.mode == "payment_queue":
            if self.busy >= self.p.gateways:
                t.gw_waiting = True
                t._pending_call = (ok, dur)  # type: ignore[attr-defined]
                self.gw_queue.append(t.ticket_id)
                t.status = "paying"
                self._touch(t)
                return {"ok": True, "queued_for_gateway": True, "ticket": t.public()}
        self._start_call(now, t, ok, dur)
        return {"ok": True, "ticket": t.public()}

    def _start_call(self, now: float, t: Ticket, ok: bool, dur: float) -> None:
        if self.p.mode == "payment_queue":
            t.gw_held = True
            self.busy += 1
        self.pay_seq += 1
        pay_id = f"{self.sale_id}-P{self.pay_seq:06d}"
        t.attempts += 1
        t.pay_inflight = pay_id
        t.status = "paying"
        if t.t_first_pay is None:
            t.t_first_pay = now
        self.counts["pay_starts"] += 1
        self._emit(now, "pay_start", t, pay_id=pay_id, attempt=t.attempts,
                   latency_modelled_s=round(dur, 6))
        self._timer(now + dur, PRIO_PAY_RESULT, "pay_result", ticket_id=t.ticket_id, pay_id=pay_id, ok=ok)
        self._touch(t)
        self._check_bounds()

    def pay_result(self, now: float, ticket_id: str, pay_id: str, ok: bool,
                   answered_at: Optional[float] = None) -> dict[str, Any]:
        """Apply a gateway answer. ``answered_at`` is when the gateway answered (the
        timer's due time); the live actor may process it a few ms later under load.
        The hold is still live here unless ``expire`` ran first (pay_id check below)."""
        t = self.tickets[ticket_id]
        answered = now if answered_at is None else min(now, answered_at)
        if t.pay_inflight != pay_id:
            # The hold expired (or the ticket was abandoned) while the call was
            # in flight: a success must be refunded.
            if ok:
                self.counts["pay_ok"] += 1
                self._emit(now, "pay_ok", t, pay_id=pay_id, late=True)
                self.counts["refunds"] += 1
                self._emit(now, "refund", t, pay_id=pay_id, reason="hold_expired")
            else:
                self.counts["pay_fail"] += 1
                self._emit(now, "pay_fail", t, pay_id=pay_id, late=True)
            return {"ok": True, "late": True}
        t.pay_inflight = None
        if self.p.mode == "payment_queue" and t.gw_held:
            t.gw_held = False
            self.busy -= 1
        if ok:
            self.counts["pay_ok"] += 1
            self._emit(now, "pay_ok", t, pay_id=pay_id)
            t.pay_ok_count += 1
            seat = self.seats[t.seat_id]  # type: ignore[index]
            if t.hold_expires is None or answered > t.hold_expires + 1e-9:
                # Defensive: the expire timer (due earlier) should already have fired.
                self.violations["confirm_after_expiry"] += 1
            if seat.state == "sold":
                self.violations["double_booking"] += 1
            if t.pay_ok_count != 1:
                self.violations["confirm_without_payment"] += 1
            self._release_resources(now, t, return_slot=False)
            self._seat_set(seat, "sold", t.ticket_id)
            self.confirmed += 1
            t.booking_id = f"BK-{self.sale_id}-{seat.seat_id}"
            self._emit(now, "confirm", t, pay_id=pay_id, booking_id=t.booking_id,
                       price=None)
            self._terminate(now, t, "confirmed")
            self._check_bounds()
            if self.confirmed >= self.p.seats:
                self._sold_out(now)
        else:
            self.counts["pay_fail"] += 1
            self._emit(now, "pay_fail", t, pay_id=pay_id, attempt=t.attempts,
                       final=t.attempts >= self.p.max_attempts)
            if t.attempts >= self.p.max_attempts:
                self._release_resources(now, t, return_slot=True)
                self._terminate(now, t, "pay_failed", "attempts_exhausted")
            else:
                t.status = "held"
                self._touch(t)
        self._dispatch(now)
        return {"ok": True}

    def expire(self, now: float, ticket_id: str, hold_seq: int) -> dict[str, Any]:
        t = self.tickets[ticket_id]
        if t.terminal or t.hold_seq != hold_seq or t.status not in ("held", "paying"):
            return {"ok": True, "noop": True}
        if t.pay_inflight is not None:
            t.pay_inflight = None  # result will arrive late -> refund if ok
        self._emit(now, "hold_expire", t)
        self._release_resources(now, t, return_slot=True)
        self._terminate(now, t, "expired", "hold_timeout")
        self._dispatch(now)
        return {"ok": True}

    def abandon(self, now: float, ticket_id: str, reason: str = "user") -> dict[str, Any]:
        t = self.tickets.get(ticket_id)
        if t is None:
            return {"ok": False, "error": "unknown ticket"}
        if t.terminal:
            return {"ok": True, "ticket": t.public()}
        if t.status == "waiting":
            self.n_waiting -= 1  # lazy removal from the deque
        else:
            if t.pay_inflight is not None:
                t.pay_inflight = None
            self._release_resources(now, t, return_slot=True)
        self._emit(now, "abandon", t, reason=reason)
        self._terminate(now, t, "abandoned", reason)
        self._dispatch(now)
        return {"ok": True, "ticket": t.public()}

    def release_tick(self, now: float, step: int) -> dict[str, Any]:
        if self.p.mode != "leaky_bucket" or self.status != "running":
            return {"ok": True, "noop": True}
        if self.confirmed < self.p.seats and self.released < self.p.seats:
            target = min(self.p.seats, int(self.p.leak_k) * (1 + step))
            batch = max(0, target - self.released)
            self.released += batch
            self.open_slots += batch
            self.leak_step = step + 1
            self._emit(now, "release_tick", step=step, released=self.released, batch=batch)
            self._dispatch(now)
            if self.released < self.p.seats:
                self._timer(self.leak_step * self.p.leak_dt_s, PRIO_RELEASE, "release_tick", step=self.leak_step)
        return {"ok": True}

    def stop(self, now: float, reason: str = "admin") -> dict[str, Any]:
        if self.status != "running":
            return {"ok": False, "error": f"sale is {self.status}"}
        for t in list(self.tickets.values()):
            if not t.terminal:
                if t.status == "waiting":
                    self.n_waiting -= 1
                else:
                    t.pay_inflight = None
                    self._release_resources(now, t, return_slot=False)
                self._emit(now, "abandon", t, reason="sale_end")
                self._terminate(now, t, "abandoned", "sale_end")
        self.waiting.clear()
        self.status = "ended"
        self.t_end = now
        self._emit(now, "sale_end", reason=reason, confirmed=self.confirmed)
        return {"ok": True}

    # ----------------------------------------------------------------- queries
    def position(self, ticket_id: str) -> int:
        """People ahead of ``ticket_id`` in the FIFO (0 = next)."""
        t = self.tickets.get(ticket_id)
        if t is None or t.status != "waiting":
            return 0
        ahead = 0
        for tid in self.waiting:
            if tid == ticket_id:
                break
            o = self.tickets[tid]
            if o.status == "waiting" and not o.terminal:
                ahead += 1
        return ahead

    def seat_states(self) -> list[list[Any]]:
        return [[s.seat_id, s.tier, s.state] for s in self.seats.values()]

    def seat_diff(self, since_version: int) -> list[list[Any]]:
        return [[s.seat_id, s.state] for s in self.seats.values() if s.version > since_version]

    def drain(self) -> tuple[list[dict[str, Any]], list[tuple[float, int, str, dict[str, Any]]], set[str]]:
        ev, tm, dt = self.events, self.timers, self.dirty
        self.events, self.timers, self.dirty = [], [], set()
        return ev, tm, dt
