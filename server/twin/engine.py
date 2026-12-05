"""BookSim Twin engine: a trace-driven discrete-event model of the booking platform.

Clock and events
    One heap ordered by ``(time, seq)``; ``seq`` is a global insertion counter, so
    same-time events run in the order they were scheduled. Every component draws
    from its own seeded ``random.Random`` stream (``f"{seed}:{name}"``), so adding
    a component or a chaos action never shifts another component's samples.

Reuse
    The sale itself is ``server.live.core.SaleCore`` (the live system's state
    machine, validated request by request against ``engine.booking.sim`` by
    ``tests/test_live_engine.py::test_des_equivalence_real_slice``). The twin
    drives it exactly as ``server.live.virtual.run_virtual`` does, except that the
    core's ``pay_result`` timer is not fired directly: it marks the moment the
    gateway call starts, and the twin's gateway model (timeouts, retries, breaker,
    outages) decides when and how ``pay_result`` is called.

One session (= one trace request = one user)
    1. ``join``     client -> edge (rate limiter) -> LB -> app server (queue, worker,
                    service time) -> DB write (ticket row) -> SaleCore.join.
    2. waiting      the sale pushes status changes to the client (the live system's
                    long-poll/SSE); while waiting the client also sends a ``poll``
                    (status call, full path, no DB) every ``poll_interval_s``.
    3. ``pay``      sent as soon as the client learns it holds a seat. Handler:
                    (non-actor inventories) claim a seat in the DB, then
                    SaleCore.pay_start; the gateway call runs asynchronously.
    4. ``confirm``  after the pushed payment result says confirmed: the client
                    fetches its booking (DB read). The booking itself was already
                    written server-side, so a failed confirm call does not lose it.
    A failed join or pay call ends the session with that call's reason (the
    client gives up); a failed poll is retried at the next poll; a failed
    confirm still leaves the session confirmed. Server-side work for a call
    whose client timed out still happens (no deadline propagation), so a stale
    ``pay`` can still produce a booking: the session is then counted confirmed.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict, deque
import heapq
import json
import math
import random
from time import perf_counter
from typing import Any, Callable, Optional
import zlib

from server.live.core import INVARIANTS, SaleCore, SaleParams, lognormal_sample
from server.twin.config import ADMISSION_MODES, TwinConfig, validate_chaos
from server.twin.metrics import Metrics, pcts
from server.twin.reasons import REASONS, Reason
from server.twin.trace import Arrival, load_arrivals

INF = float("inf")
SAMPLE_MAX = 300
TRACE_MAX = 160
TRACE_KEEP = 600            # finished sampled sessions whose trace is kept (memory bound)
SNAPSHOT_BUDGET = 19_500
HUMAN_RID0 = 10_000_000          # phone sessions get rids above every dataset req_id
HUMAN_DOTS_MAX = 150
TIMELINE_MAX = 400
KIND_LAT_MAX = 60_000
R = Reason

# Which component a failure reason belongs to (for the Stage's red bursts and the phone).
REASON_NODE = {R.rate_limited.value: "edge", R.lb_down.value: "lb", R.no_healthy_backend.value: "lb",
               R.sold_out.value: "sale", R.hold_expired.value: "sale", R.rejected_busy.value: "sale",
               R.payment_declined.value: "gateway", R.payment_timeout.value: "gateway",
               R.circuit_open.value: "gateway", R.db_unavailable.value: "db",
               R.cas_conflict_exhausted.value: "db"}
SERVER_REASONS = {R.server_down.value, R.server_queue_full.value, R.shed.value, R.request_timeout.value}
TIERS = {"clients": "TRAFFIC", "edge": "EDGE", "lb": "EDGE", "sale": "DATA", "db": "DATA",
         "gateway": "PAYMENTS", "audit": "AUDIT"}

# Reasons that are call (HTTP) errors; business outcomes ride on a successful call.
CALL_ERRORS = {R.rate_limited.value, R.lb_down.value, R.no_healthy_backend.value, R.server_down.value,
               R.server_queue_full.value, R.shed.value, R.request_timeout.value, R.db_unavailable.value}


def chaos_text(action: str, a: dict[str, Any], eng: Optional["TwinEngine"] = None) -> str:
    """Plain words for a chaos action (timeline and event feed)."""
    if action in ("kill_server", "restore_server"):
        return f"{'killed' if action == 'kill_server' else 'restored'} app-{a['i'] + 1}"
    if action == "gateway_outage":
        return f"payment gateway outage for {a['duration_s']:g} s"
    if action == "gateway_slowdown":
        return f"payment gateway {a['factor']:g}x slower for {a['duration_s']:g} s"
    if action == "traffic_spike":
        return f"traffic spike x{a['factor']:g} for {a['duration_s']:g} s"
    if action == "decline_payment":
        tag = None
        if eng is not None:
            fs = eng.by_rid.get(int(a["rid"]))
            tag = fs.tag if fs is not None else None
        return f"presenter declines the next payment of {tag or 'request ' + str(a['rid'])}"
    return {"kill_lb": "killed the load balancer", "restore_lb": "restored the load balancer",
            "kill_db": "killed the database primary", "restore_db": "restored the database primary"}.get(action, action)


class TwinCore(SaleCore):
    """SaleCore plus the ``random`` admission mode (uniform pick from the waiting set)."""

    def __init__(self, sale_id: str, params: SaleParams, seats: list[tuple[str, str]],
                 random_pick: bool = False, pick_rng: Optional[random.Random] = None):
        super().__init__(sale_id, params, seats)
        self.random_pick = random_pick
        self.pick_rng = pick_rng or random.Random(0)

    def _pop_waiter(self):  # type: ignore[override]
        if not self.random_pick:
            return super()._pop_waiter()
        valid = [tid for tid in self.waiting
                 if self.tickets[tid].status == "waiting" and not self.tickets[tid].terminal]
        if not valid:
            self.waiting.clear()
            return None
        tid = valid.pop(self.pick_rng.randrange(len(valid)))
        self.waiting = deque(valid)
        self.n_waiting -= 1
        return self.tickets[tid]

    def _admit(self, now, t, seat):  # type: ignore[override]
        before = self.violations["fifo_inversion"]
        super()._admit(now, t, seat)
        if self.random_pick:            # random admission is non-FIFO by design
            self.violations["fifo_inversion"] = before


class Session:
    __slots__ = ("rid", "a", "uid", "t0", "phase", "alive", "outcome", "client_reason", "t_end",
                 "tid", "pays", "confirm_sent", "polling", "trace", "call", "pay_t0", "tracked",
                 "refreshes", "human", "tag", "tbase", "fail_node", "route", "key")

    def __init__(self, a: Arrival, t0: float):
        self.rid = a.rid
        self.a = a
        self.uid = a.user
        self.t0 = t0
        self.phase = "new"
        self.alive = True
        self.outcome: Optional[str] = None
        self.client_reason: Optional[str] = None
        self.t_end: Optional[float] = None
        self.tid: Optional[str] = None
        self.pays = 0
        self.confirm_sent = False
        self.polling = False
        self.trace: Optional[list[tuple[float, str, str]]] = None
        self.call: Optional[Call] = None
        self.pay_t0: Optional[float] = None
        self.tracked = False
        self.refreshes = 0
        self.human = False
        self.tag: Optional[str] = None
        self.tbase = f"R{a.rid}"
        self.fail_node: Optional[str] = None
        self.route: Optional[str] = None
        self.key: Optional[str] = None


class Call:
    __slots__ = ("cid", "kind", "s", "t_sent", "deadline", "done", "srv", "epoch", "stage",
                 "t_stage", "t_arr", "t_start")

    def __init__(self, cid: int, kind: str, s: Session, now: float, deadline: float):
        self.cid = cid
        self.kind = kind
        self.s = s
        self.t_sent = now
        self.deadline = deadline
        self.done = False
        self.srv: Optional[Server] = None
        self.epoch = -1
        self.stage = "to_edge"
        self.t_stage = now
        self.t_arr = now
        self.t_start = now


class Server:
    __slots__ = ("idx", "name", "slots", "cap", "speed", "alive", "epoch", "queue", "busy", "active",
                 "inbound", "db_inflight", "last_t", "area_n", "area_busy", "b_busy", "n_done",
                 "sum_wait", "sum_soj", "max_queue", "t_first", "rng")

    def __init__(self, idx: int, slots: int, cap: int, speed: float, rng: random.Random):
        self.idx = idx
        self.name = f"app{idx}"
        self.slots = slots
        self.cap = cap
        self.speed = speed
        self.alive = True
        self.epoch = 0
        self.queue: deque[Call] = deque()
        self.busy = 0
        self.active: dict[int, Call] = {}
        self.inbound = 0
        self.db_inflight = 0
        self.last_t = 0.0
        self.area_n = 0.0
        self.area_busy = 0.0
        self.b_busy = 0.0
        self.n_done = 0
        self.sum_wait = 0.0
        self.sum_soj = 0.0
        self.max_queue = 0
        self.t_first: Optional[float] = None
        self.rng = rng

    def acc(self, now: float) -> None:
        dt = now - self.last_t
        if dt > 0:
            self.area_n += (len(self.queue) + self.busy) * dt
            self.area_busy += self.busy * dt
            self.b_busy += self.busy * dt
            self.last_t = now

    def load(self) -> int:
        return self.inbound + len(self.queue) + self.busy


class Logical:
    """One logical payment (one SaleCore pay_id = one idempotency key)."""

    __slots__ = ("tid", "key", "ok", "first", "attempt", "done", "cur", "t0")

    def __init__(self, tid: str, key: str, ok: bool, first: float, t0: float):
        self.tid = tid
        self.key = key
        self.ok = ok
        self.first = first
        self.attempt = 0
        self.done = False
        self.cur: Optional[Phys] = None
        self.t0 = t0


class Phys:
    """One physical gateway call (attempt) carrying the logical payment's key."""

    __slots__ = ("lg", "attempt", "t_sent", "lat", "answered", "timed_out", "probe", "pid")

    def __init__(self, lg: Logical, attempt: int, t_sent: float, lat: float, probe: bool, pid: int):
        self.lg = lg
        self.attempt = attempt
        self.t_sent = t_sent
        self.lat = lat
        self.answered = False
        self.timed_out = False
        self.probe = probe
        self.pid = pid


class SeatDB:
    """DB-backed seat inventory for the non-actor modes (cas, row_lock, none).

    State is one inventory row (``remaining`` plus a ``version``) and a seat
    table. ``cas`` reads the row then commits iff the version is unchanged
    (retries on conflict); ``row_lock`` serialises claims on a FIFO row lock held
    for the DB write; ``none`` snapshots the row, and one read latency later
    blindly writes the snapshot's first free seat and ``remaining - 1`` (lost
    updates: it can oversell and double-book). The booking table has a UNIQUE
    seat constraint except in ``none`` mode. A claim that finds no free seat
    fails with ``sold_out`` if every seat is sold, else ``rejected_busy`` (the
    remaining seats are all held by others at that instant).
    """

    def __init__(self, eng: "TwinEngine", seats: int, mode: str):
        self.eng = eng
        self.C = seats
        self.mode = mode
        self.remaining = seats
        self.version = 0
        self.state: list[str] = ["free"] * seats
        self.free: list[int] = list(range(seats))
        self.holders: dict[int, list[str]] = {}
        self.claims: dict[str, int] = {}
        self.sold = 0
        self.booked: dict[int, int] = {}
        self.sold_out = False
        self.lock_busy = False
        self.lock_q: deque[Callable[[], None]] = deque()
        self.cas_conflicts = 0
        self.lock_waits = 0
        self.double_booking = 0
        self.unique_violation = 0
        self.overflow = 0

    def no_seat(self) -> str:
        """Reason for a claim that found no free seat: sold out, or only held right now."""
        return R.sold_out.value if self.sold >= self.C else R.rejected_busy.value

    def first_free(self) -> Optional[int]:
        while self.free and self.state[self.free[0]] != "free":
            heapq.heappop(self.free)
        return self.free[0] if self.free else None

    def _take(self, tid: str, seat: Optional[int], remaining_after: Optional[int] = None) -> None:
        if seat is None:                       # only ``none`` gets here: counter says yes, no seat left
            seat = self.C + self.overflow
            self.overflow += 1
            self.state.append("free")
        self.holders.setdefault(seat, []).append(tid)
        self.state[seat] = "held"
        self.remaining = self.remaining - 1 if remaining_after is None else remaining_after
        self.version += 1
        self.claims[tid] = seat

    def release(self, tid: str) -> None:
        seat = self.claims.pop(tid, None)
        if seat is None:
            return
        hs = self.holders.get(seat, [])
        if tid in hs:
            hs.remove(tid)
        if self.state[seat] != "sold" and not hs:
            self.state[seat] = "free"
            if seat < self.C:
                heapq.heappush(self.free, seat)
        self.remaining += 1
        self.version += 1

    def sell(self, tid: str) -> Optional[int]:
        seat = self.claims.pop(tid, None)
        if seat is None:
            return None
        hs = self.holders.get(seat, [])
        if tid in hs:
            hs.remove(tid)
        n = self.booked.get(seat, 0) + 1
        self.booked[seat] = n
        if n > 1:
            if self.mode == "none":
                self.double_booking += 1        # no UNIQUE constraint: a real double booking
            else:
                self.unique_violation += 1      # would be rejected by UNIQUE(seat)
        self.state[seat] = "sold"
        self.sold += 1
        self.version += 1
        return seat

    # ----------------------------------------------------------------- claims
    def claim(self, srv: "Server", tid: str, cont: Callable[[Optional[str]], None]) -> None:
        if self.mode == "cas":
            self._cas(srv, tid, cont, 0)
        elif self.mode == "row_lock":
            self._lock(srv, tid, cont)
        else:
            self._racy(srv, tid, cont)

    def _cas(self, srv: "Server", tid: str, cont: Callable[[Optional[str]], None], tries: int) -> None:
        eng = self.eng

        def after_read(ok: bool) -> None:
            if not ok:
                cont(R.db_unavailable.value)
                return
            if self.remaining <= 0:
                cont(self.no_seat())
                return
            snap_v = self.version

            def after_write(ok2: bool) -> None:
                if not ok2:
                    cont(R.db_unavailable.value)
                elif self.version == snap_v and self.remaining > 0:
                    self._take(tid, self.first_free())
                    cont(None)
                else:
                    self.cas_conflicts += 1
                    eng.m.drop("db", "cas_conflict")
                    if tries + 1 > eng.cfg.inventory.cas_max_retries:
                        cont(R.cas_conflict_exhausted.value)
                    else:
                        self._cas(srv, tid, cont, tries + 1)
            eng.db_op(srv, "write", after_write)
        eng.db_op(srv, "read", after_read)

    def _lock(self, srv: "Server", tid: str, cont: Callable[[Optional[str]], None]) -> None:
        eng = self.eng

        def granted() -> None:
            def after_write(ok: bool) -> None:
                if not ok:
                    res: Optional[str] = R.db_unavailable.value
                elif self.remaining > 0:
                    self._take(tid, self.first_free())
                    res = None
                else:
                    res = self.no_seat()
                self._unlock()
                cont(res)
            eng.db_op(srv, "write", after_write)

        if not eng.db_alive:
            cont(R.db_unavailable.value)
        elif self.lock_busy:
            self.lock_waits += 1
            self.lock_q.append(lambda: granted() if eng.db_alive else (self._unlock(), cont(R.db_unavailable.value)))
        else:
            self.lock_busy = True
            granted()

    def _unlock(self) -> None:
        if self.lock_q:
            nxt = self.lock_q.popleft()
            nxt()
        else:
            self.lock_busy = False

    def fail_lock_waiters(self) -> None:
        q, self.lock_q = self.lock_q, deque()
        for fn in q:
            fn()                                 # each one sees db_alive False and fails

    def _racy(self, srv: "Server", tid: str, cont: Callable[[Optional[str]], None]) -> None:
        eng = self.eng
        snap_remaining = self.remaining          # check ...
        snap_seat = self.first_free()

        def after_read(ok: bool) -> None:
            if not ok:
                cont(R.db_unavailable.value)
                return
            if snap_remaining <= 0:
                cont(self.no_seat())
                return
            # ... then act, one read latency later, on the stale snapshot
            # if someone took snap_seat meanwhile we take it too (double booking)
            self._take(tid, snap_seat, remaining_after=snap_remaining - 1)

            def after_write(ok2: bool) -> None:
                cont(None if ok2 else R.db_unavailable.value)
            eng.db_op(srv, "write", after_write)
        eng.db_op(srv, "read", after_read)


class TwinEngine:
    def __init__(self, cfg: TwinConfig, arrivals: Optional[list[Arrival]] = None,
                 meta: Optional[dict[str, Any]] = None, workload: str = "sessions",
                 seats: Optional[int] = None):
        if workload not in ("sessions", "calls"):
            raise ValueError("workload must be 'sessions' or 'calls'")
        self.cfg = cfg
        self.workload = workload
        if arrivals is None:
            arrivals, meta = load_arrivals(cfg)
        self.arrivals = arrivals
        self.meta = dict(meta or {"source": "synthetic", "n": len(arrivals),
                                  "paying": sum(1 for a in arrivals if a.pay_ok)})
        seed = cfg.traffic.seed
        self._rngs: dict[str, random.Random] = {}
        self._seed = seed

        # clock
        self.heap: list[tuple[float, int, Callable[..., Any], tuple[Any, ...], bool]] = []
        self.seq = 0
        self.fg = 0
        self.now = 0.0
        self.finished = False
        t_last = arrivals[-1].t if arrivals else 0.0
        self.horizon = t_last + cfg.run.max_drain_s
        self.events_processed = 0

        # client side
        self.h = cfg.client.hop_ms / 1000.0
        self.poll_s = cfg.client.poll_interval_s
        self.timeout = cfg.app.request_timeout_s
        self.sessions: list[Session] = []
        self.by_rid: dict[int, Session] = {}
        self.by_tid: dict[str, Session] = {}
        self.track = set(cfg.track)
        self.sample: "OrderedDict[int, Session]" = OrderedDict()
        self.n_seen = 0
        self.cid = 0
        self.outcomes: dict[str, int] = {}
        self.confirmed_after_client_error = 0
        self.lost_pushes = 0
        self.refreshes = 0
        self.humans: list[Session] = []
        self.force_decline: set[int] = set()
        self.forced_declines = 0
        self.ends: deque[tuple[float, int, str, str, Optional[str]]] = deque(maxlen=240)
        self.trace_kept: deque[Session] = deque()
        self.timeline: list[dict[str, Any]] = []
        self.timeline_n = 0
        self.kind_lat: dict[str, list[float]] = {}
        self.kind_n: dict[str, list[int]] = {}

        # arrival process (traffic_spike changes ``rate``)
        self.next_i = 0
        self.trace_pos = 0.0
        self.anchor = 0.0
        self.rate = 1.0
        self.arr_gen = 0
        self.spikes: list[tuple[float, float]] = []

        # edge
        self.buckets: dict[str, list[float]] = {}

        # LB + servers
        n = cfg.app.servers
        speeds = cfg.app.speed_factors or [1.0] * n
        self.servers = [Server(i, cfg.app.slots, cfg.app.queue_cap, speeds[i], self.rng(f"server{i}"))
                        for i in range(n)]
        self.lb_alive = True
        self.healthy = [True] * n
        self.misses = [0] * n
        self.rr = 0
        ring = sorted((zlib.crc32(f"app{i}#{v}".encode()), i) for i in range(n) for v in range(64))
        self.ring_keys = [k for k, _ in ring]
        self.ring_idx = [i for _, i in ring]
        self.svc_mean = cfg.app.service_mean_ms / 1000.0

        # DB
        self.db_alive = True
        self.db_epoch = 0
        self.db_inflight = 0
        self.persisted = 0
        self.outbox = 0

        # sale (SaleCore) and inventory
        self.C = int(seats or cfg.sale.seats or self.meta.get("default_seats")
                     or max(1, math.ceil(self.meta.get("paying", 1) / 2.0)))
        self.non_actor = cfg.inventory.mode != "actor"
        core_mode = ADMISSION_MODES[cfg.admission.mode]
        compress_s = self.meta.get("compress_s", cfg.traffic.compress_s)
        leak_k = cfg.admission.leak_k or max(1, math.ceil(self.C / 20))
        leak_dt = cfg.admission.leak_dt_s or compress_s / 40.0
        core_seats = self.C + len(arrivals) + 1 if self.non_actor else self.C
        params = SaleParams(
            mode=core_mode, seats=core_seats, gateways=cfg.gateway.G, leak_k=leak_k, leak_dt_s=leak_dt,
            hold_timeout_s=cfg.sale.hold_s, max_attempts=cfg.sale.max_attempts,
            pay_mean_s=cfg.gateway.latency_mean_s, pay_cv=cfg.gateway.latency_cv,
            pay_slots=self.C if (self.non_actor and core_mode == "payment_queue") else None, seed=seed)
        self.core = TwinCore("TW", params, [(f"A{i + 1:04d}", "A") for i in range(core_seats)],
                             random_pick=cfg.admission.mode == "random", pick_rng=self.rng("admission"))
        self.seatdb = SeatDB(self, self.C, cfg.inventory.mode) if self.non_actor else None
        self.leak = {"k": leak_k, "dt_s": leak_dt}
        self.sold_out_t: Optional[float] = None

        # gateway
        g = cfg.gateway
        self.G = g.G
        self.prov_cap = g.provider_slots if g.provider_slots is not None else INF
        self.logical: dict[str, Logical] = {}
        self.pay_reason: dict[str, str] = {}
        self.prov_q: deque[Phys] = deque()
        self.prov_busy = 0
        self.prov_epoch = 0
        self.prov_down_until = -INF
        self.slow_factor = 1.0
        self.slow_until = -INF
        self.prov_results: dict[str, str] = {}
        self.prov_last_t = 0.0
        self.prov_b_busy = 0.0
        self.prov_max_q = 0
        self.pid = 0
        self.phys_calls = 0
        self.retries = 0
        self.br_state = "closed"
        self.br_win: deque[tuple[float, bool]] = deque()
        self.br_fails = 0
        self.br_t_open = -INF
        self.br_probe_out = False
        self.br_opens = 0

        # ledger (independent audit)
        self.charges: dict[str, str] = {}
        self.refunds: set[str] = set()
        self.bookings: list[tuple[str, Any, str]] = []
        self.booked_keys: set[str] = set()
        self.booked_seats: dict[Any, int] = {}
        self.v_oversell = 0
        self.v_double = 0
        self.v_without_pay = 0

        # observability
        node_names = ["clients", "edge", "lb"] + [s.name for s in self.servers] + ["sale", "db", "gateway"]
        self.m = Metrics(node_names)
        for srv in self.servers:
            self.m.probes[srv.name] = self._server_probe(srv)
        self.m.probes["gateway"] = self._gw_probe
        self.m.probes["sale"] = lambda t_end: (self.core.n_waiting, self.core.busy / max(1, self.G))
        self.edge_cnt: dict[str, int] = {}
        self.edge_hist: deque[dict[str, int]] = deque(maxlen=11)
        self.recent: deque[tuple[float, str]] = deque(maxlen=40)
        self.chaos_log: list[dict[str, Any]] = []
        self.edge_transit = 0

        # start
        self.core.start(0.0)
        self._drain()
        self._schedule_next_arrival()
        self.at(cfg.lb.health_interval_s, self._health, fg=False)
        for item in cfg.chaos:
            self.chaos(item.action, item.args, at_s=item.at_s, source="config")

    # ================================================================ plumbing
    def rng(self, name: str) -> random.Random:
        r = self._rngs.get(name)
        if r is None:
            r = self._rngs[name] = random.Random(f"{self._seed}:{name}")
        return r

    def at(self, t: float, fn: Callable[..., Any], *args: Any, fg: bool = True) -> None:
        self.seq += 1
        heapq.heappush(self.heap, (t, self.seq, fn, args, fg))
        if fg:
            self.fg += 1

    def note(self, text: str) -> None:
        self.recent.append((round(self.now, 3), text))

    def mark(self, kind: str, text: str) -> None:
        """A structured timeline entry (chaos, LB removal/restore, sold out, breaker, ...)."""
        self.timeline_n += 1
        self.timeline.append({"i": self.timeline_n, "t": round(self.now, 3), "kind": kind, "text": text})
        if len(self.timeline) > TIMELINE_MAX:
            del self.timeline[0]

    def _edge(self, key: str) -> None:
        self.edge_cnt[key] = self.edge_cnt.get(key, 0) + 1

    def _trace(self, s: Session, node: str, ev: str) -> None:
        tr = s.trace
        if tr is not None and len(tr) < TRACE_MAX:
            tr.append((round(self.now, 5), node, ev))

    def run_until(self, t_target: float, budget_s: Optional[float] = None) -> bool:
        """Process events with time <= ``t_target``; return True when the run has finished.

        With ``budget_s`` the call returns early (clock behind ``t_target``) once
        that much wall time is spent, so one realtime tick stays short.
        """
        heap = self.heap
        pop = heapq.heappop
        m = self.m
        deadline = perf_counter() + budget_s if budget_s is not None else None
        n = 0
        while not self.finished:
            # Done when nothing foreground is pending and no ticket waits for admission
            # (a leaky-bucket waiter may need a background release tick).
            if not heap or (self.fg <= 0 and self.core.n_waiting == 0):
                self._finish()
                break
            t = heap[0][0]
            if t > t_target:
                break
            if t > self.horizon:
                self._finish()
                break
            _, _, fn, args, fg = pop(heap)
            if fg:
                self.fg -= 1
            if t > self.now:
                self.now = t
                if t >= m.t_bucket + 1:
                    self._close_buckets(t)
            fn(*args)
            n += 1
            if deadline is not None and (n & 15) == 0 and perf_counter() >= deadline:
                self.events_processed += n
                return self.finished
        self.events_processed += n
        if not self.finished and t_target != INF and t_target > self.now:
            self.now = t_target
            self._close_buckets(t_target)
        return self.finished

    def run_batch(self) -> dict[str, Any]:
        self.run_until(INF)
        return self.summary()

    def _close_buckets(self, t: float) -> None:
        m = self.m
        while t >= m.t_bucket + 1:
            m.advance(float(m.t_bucket + 1))
            self.edge_hist.append(dict(self.edge_cnt))

    def _finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        self._close_buckets(math.floor(self.now) + 1.0)
        self.note("run finished")
        self.mark("finished", "run finished")

    # ================================================================ arrivals
    def _schedule_next_arrival(self) -> None:
        if self.next_i >= len(self.arrivals):
            return
        t_tr = self.arrivals[self.next_i].t
        t_sim = self.anchor + (t_tr - self.trace_pos) / self.rate
        self.at(max(t_sim, self.now), self._arrive, self.arr_gen)

    def _set_rate(self, rate: float) -> None:
        self.trace_pos += (self.now - self.anchor) * self.rate
        self.anchor = self.now
        self.rate = rate
        self.arr_gen += 1
        self._schedule_next_arrival()

    def _arrive(self, gen: int) -> None:
        if gen != self.arr_gen:
            return
        a = self.arrivals[self.next_i]
        self.next_i += 1
        self._schedule_next_arrival()
        s = Session(a, self.now)
        self.sessions.append(s)
        self.by_rid[a.rid] = s
        self.m.arrive("clients")
        self.m.gcur.sessions += 1
        self._sample_in(s)
        self._trace(s, "clients", "arrive")
        if self.workload == "calls":
            s.phase = "calling"
            self._send(s, "ping")
        else:
            s.phase = "joining"
            self._send(s, "join")

    def _sample_in(self, s: Session) -> None:
        if s.rid in self.track:
            s.tracked = True
            s.trace = []
        self.n_seen += 1
        rng = self.rng("sampler")
        if len(self.sample) < SAMPLE_MAX:
            self.sample[s.rid] = s
        else:
            j = rng.randrange(self.n_seen)
            if j < SAMPLE_MAX:
                keys = list(self.sample)
                del self.sample[keys[rng.randrange(len(keys))]]
                self.sample[s.rid] = s
            else:
                return
        if s.trace is None:
            s.trace = []

    # ================================================================ client
    def _send(self, s: Session, kind: str) -> None:
        self.cid += 1
        now = self.now
        c = Call(self.cid, kind, s, now, now + self.timeout)
        s.call = c
        self.m.offered()
        self.edge_transit += 1
        self._edge("clients>edge")
        self._trace(s, "clients", f"send {kind}")
        self.at(now + self.h, self._at_edge, c)
        self.at(c.deadline, self._call_timeout, c, fg=False)

    def _reply(self, c: Call, reason: Optional[str], data: Any = None, via: Optional[str] = None) -> None:
        c.stage = "reply"
        c.t_stage = self.now
        if via:
            self._edge(via)
        self.at(self.now + self.h, self._client_recv, c, reason, data)

    def _call_timeout(self, c: Call) -> None:
        if not c.done:
            self._client_recv(c, R.request_timeout.value, None)

    def _client_recv(self, c: Call, reason: Optional[str], data: Any) -> None:
        if c.done:
            return
        c.done = True
        s = c.s
        m = self.m
        m.call_result(reason)
        if reason is None:
            m.complete("clients", self.now - c.t_sent)
        k = c.kind
        kl = self.kind_lat.get(k)
        if kl is None:
            kl = self.kind_lat[k] = []
            self.kind_n[k] = [0, 0]
        if len(kl) < KIND_LAT_MAX:
            kl.append(self.now - c.t_sent)
        self.kind_n[k][0 if reason is None else 1] += 1
        self._trace(s, "clients", f"{c.kind} {'ok' if reason is None else reason}")
        if k == "ping":
            self._session_done(s, reason)
        elif k == "join":
            if reason is not None:
                self._join_failed(s, reason)
            else:
                self._on_status(s, *data)
        elif k == "poll":
            s.polling = False
            if reason is None and data:
                self._on_status(s, *data)
            if s.alive and s.phase == "waiting":
                self._ensure_poll(s)
        elif k == "pay":
            if reason is not None:
                self._session_done(s, reason)
            elif data:
                self._on_status(s, *data)
        elif k == "confirm":
            self._session_done(s, None)

    def _ensure_poll(self, s: Session) -> None:
        if self.poll_s > 0 and not s.polling and s.alive:
            s.polling = True
            self.at(self.now + self.poll_s, self._poll_due, s)

    def _poll_due(self, s: Session) -> None:
        if s.alive and s.phase == "waiting":
            self._send(s, "poll")
        else:
            s.polling = False

    def _on_status(self, s: Session, status: str, reason: Optional[str] = None) -> None:
        if not s.alive:
            return
        if status == "waiting":
            if s.phase == "joining":
                s.phase = "waiting"
                self._ensure_poll(s)
        elif status == "held":
            if s.pays == 0 or reason == "retry":
                s.pays += 1
                s.phase = "paying"
                self._send(s, "pay")
        elif status == "paying":
            s.phase = "paying"
        elif status == "confirmed":
            if not s.confirm_sent:
                s.confirm_sent = True
                s.phase = "confirming"
                self._send(s, "confirm")
        elif s.phase == "joining":                 # turned away in the join reply itself
            self._join_failed(s, reason or R.sold_out.value)
        else:
            self._session_done(s, reason or R.sold_out.value)

    def _join_failed(self, s: Session, reason: str) -> None:
        """A join failed: a trace user may press refresh (modelled, off by default)."""
        cc = self.cfg.client
        if (cc.refresh_s > 0 and not s.human and s.refreshes < cc.refresh_max
                and reason != R.sold_out.value):
            s.refreshes += 1
            self.refreshes += 1
            s.phase = "refreshing"
            s.tid = None
            delay = cc.refresh_s * self.rng("refresh").uniform(0.5, 1.5)
            self._trace(s, "clients", f"refresh #{s.refreshes} after {reason}")
            self.at(self.now + delay, self._rejoin, s)
            return
        self._session_done(s, reason)

    def _rejoin(self, s: Session) -> None:
        if s.alive and s.phase == "refreshing":
            s.phase = "joining"
            s.pays = 0
            s.confirm_sent = False
            self._send(s, "join")

    def _session_done(self, s: Session, reason: Optional[str]) -> None:
        if s.outcome is not None:
            return
        out = "confirmed" if reason is None else reason
        if self.workload == "calls":
            out = "ok" if reason is None else reason
        s.outcome = out
        s.t_end = self.now
        s.alive = False
        s.phase = "done"
        self.outcomes[out] = self.outcomes.get(out, 0) + 1
        if reason is None:
            self.m.complete("clients")
            s.fail_node = None
        else:
            self.m.drop("clients", reason)
            s.fail_node = self.reason_node(s, reason)
        self._trace(s, "clients", f"done {out}")
        if s.trace is not None:
            self.ends.append((round(self.now, 3), s.rid, out, s.fail_node or "audit", s.tag))
            if not s.tracked and not s.human:
                self.trace_kept.append(s)
                if len(self.trace_kept) > TRACE_KEEP:
                    self.trace_kept.popleft().trace = None
        self.sample.pop(s.rid, None)

    def reason_node(self, s: Session, reason: str) -> str:
        if reason in SERVER_REASONS:
            c = s.call
            if c is not None and c.srv is not None:
                return c.srv.name
            return "lb" if reason != R.request_timeout.value else "clients"
        return REASON_NODE.get(reason, "clients")

    def _push(self, s: Optional[Session], status: str, reason: Optional[str] = None) -> None:
        if s is None or not s.alive:
            return
        self._edge("sale>clients")
        self.at(self.now + self.h, self._push_recv, s, status, reason)

    def _push_recv(self, s: Session, status: str, reason: Optional[str]) -> None:
        if not self.lb_alive:               # the push channel runs through the LB
            self.lost_pushes += 1
            return
        self._on_status(s, status, reason)

    # ================================================================ edge + LB
    def _allow(self, uid: str) -> bool:
        e = self.cfg.edge
        now = self.now
        b = self.buckets.get(uid)
        if b is None:
            b = self.buckets[uid] = [float(e.burst), now]
        tokens = min(float(e.burst), b[0] + (now - b[1]) * e.refill_per_s)
        b[1] = now
        if tokens < 1.0:
            b[0] = tokens
            return False
        b[0] = tokens - 1.0
        return True

    def _at_edge(self, c: Call) -> None:
        self.edge_transit -= 1
        m = self.m
        s = c.s
        m.arrive("edge")
        if self.cfg.edge.rate_limiter == "token_bucket" and not self._allow(s.uid):
            m.drop("edge", R.rate_limited.value)
            self._trace(s, "edge", "rate_limited")
            self._reply(c, R.rate_limited.value)
            return
        m.complete("edge")
        self._edge("edge>lb")
        m.arrive("lb")
        if not self.lb_alive:
            m.drop("lb", R.lb_down.value)
            self._trace(s, "lb", "lb_down")
            self._reply(c, R.lb_down.value)
            return
        srv = self._pick(s)
        if srv is None:
            m.drop("lb", R.no_healthy_backend.value)
            self._trace(s, "lb", "no_healthy_backend")
            self._reply(c, R.no_healthy_backend.value)
            return
        m.complete("lb")
        self._edge(f"lb>{srv.name}")
        self._trace(s, "lb", f"route {srv.name}")
        s.route = srv.name
        srv.inbound += 1
        c.stage = "to_srv"
        c.t_stage = self.now
        c.srv = srv
        self.at(self.now + self.h, self._at_server, c, srv)

    def _pick(self, s: Session) -> Optional[Server]:
        hs = [i for i, ok in enumerate(self.healthy) if ok]
        if not hs:
            return None
        alg = self.cfg.lb.algorithm
        if alg == "round_robin":
            i = hs[self.rr % len(hs)]
            self.rr += 1
        elif alg == "least_conn":
            i = min(hs, key=lambda j: (self.servers[j].load(), j))
        elif alg == "p2c":
            if len(hs) == 1:
                i = hs[0]
            else:
                a, b = self.rng("lb").sample(hs, 2)
                i = a if self.servers[a].load() <= self.servers[b].load() else b
        else:  # consistent_hash on the user id
            pos = bisect_right(self.ring_keys, zlib.crc32(s.uid.encode()))
            n = len(self.ring_keys)
            i = hs[0]
            for k in range(n):
                cand = self.ring_idx[(pos + k) % n]
                if self.healthy[cand]:
                    i = cand
                    break
        return self.servers[i]

    def _health(self) -> None:
        lim = self.cfg.lb.unhealthy_after
        for i, srv in enumerate(self.servers):
            if srv.alive:
                self.misses[i] = 0
                if not self.healthy[i]:
                    self.healthy[i] = True
                    self.note(f"lb: {srv.name} healthy")
                    self.mark("lb_restore", f"LB put app-{i + 1} back in rotation")
            else:
                self.misses[i] += 1
                if self.misses[i] >= lim and self.healthy[i]:
                    self.healthy[i] = False
                    self.note(f"lb: {srv.name} removed after {self.misses[i]} missed checks")
                    self.mark("lb_remove", f"LB removed app-{i + 1} after {self.misses[i]} missed health checks")
        self.at(self.now + self.cfg.lb.health_interval_s, self._health, fg=False)

    # ================================================================ app server
    def _server_probe(self, srv: Server) -> Callable[[float], tuple[int, float]]:
        def probe(t_end: float) -> tuple[int, float]:
            srv.acc(t_end)
            u = srv.b_busy / srv.slots
            srv.b_busy = 0.0
            return len(srv.queue), u
        return probe

    def _at_server(self, c: Call, srv: Server) -> None:
        srv.inbound -= 1
        m = self.m
        m.arrive(srv.name)
        s = c.s
        if not srv.alive:
            m.drop(srv.name, R.server_down.value)
            self._trace(s, srv.name, "server_down")
            self._reply(c, R.server_down.value)
            return
        srv.acc(self.now)
        if srv.t_first is None:
            srv.t_first = self.now
        if self.cfg.app.shedding == "on" and srv.busy >= srv.slots:
            est_wait = (len(srv.queue) + 1) * self.svc_mean * srv.speed / srv.slots
            if est_wait > self.timeout:
                m.drop(srv.name, R.shed.value)
                self._trace(s, srv.name, "shed")
                self._reply(c, R.shed.value)
                return
        c.epoch = srv.epoch
        c.t_arr = self.now
        if srv.busy < srv.slots:
            self._start(srv, c)
        elif len(srv.queue) < srv.cap:
            srv.queue.append(c)
            c.stage = "queued"
            c.t_stage = self.now
            if len(srv.queue) > srv.max_queue:
                srv.max_queue = len(srv.queue)
            self._trace(s, srv.name, "queued")
        else:
            m.drop(srv.name, R.server_queue_full.value)
            self._trace(s, srv.name, "server_queue_full")
            self._reply(c, R.server_queue_full.value)

    def _svc_sample(self, srv: Server) -> float:
        mean = self.svc_mean
        if mean <= 0:
            return 0.0
        if self.cfg.app.service_dist == "exponential":
            return srv.rng.expovariate(1.0 / mean) * srv.speed
        return lognormal_sample(srv.rng, mean, self.cfg.app.service_cv) * srv.speed

    def _start(self, srv: Server, c: Call) -> None:
        srv.acc(self.now)
        srv.busy += 1
        srv.active[c.cid] = c
        c.t_start = self.now
        c.stage = "service"
        c.t_stage = self.now
        self._trace(c.s, srv.name, "start")
        self.at(self.now + self._svc_sample(srv), self._svc_done, c, srv, srv.epoch)

    def _svc_done(self, c: Call, srv: Server, epoch: int) -> None:
        if epoch != srv.epoch:
            return
        k = c.kind
        if k == "ping":
            self._finish_call(c, srv)
        elif k == "join":
            self._h_join(c, srv)
        elif k == "poll":
            self._edge(f"{srv.name}>sale")
            self._finish_call(c, srv, None, self._status(c.s))
        elif k == "pay":
            self._h_pay(c, srv)
        elif k == "confirm":
            self._h_confirm(c, srv)

    def _call_alive(self, c: Call, srv: Server) -> bool:
        return c.epoch == srv.epoch and srv.alive and c.cid in srv.active

    def _finish_call(self, c: Call, srv: Server, reason: Optional[str] = None, data: Any = None) -> None:
        if not self._call_alive(c, srv):
            return
        now = self.now
        srv.acc(now)
        srv.busy -= 1
        del srv.active[c.cid]
        srv.n_done += 1
        srv.sum_wait += c.t_start - c.t_arr
        srv.sum_soj += now - c.t_arr
        self.m.complete(srv.name, now - c.t_arr)
        self._trace(c.s, srv.name, "done")
        self._reply(c, reason, data, via=f"{srv.name}>clients")
        if srv.queue and srv.busy < srv.slots:
            self._start(srv, srv.queue.popleft())

    # ---------------------------------------------------------------- handlers
    def _h_join(self, c: Call, srv: Server) -> None:
        if self.seatdb is not None and self.seatdb.sold_out:
            self._finish_call(c, srv, None, ("failed", R.sold_out.value))
            return

        def after_write(ok: bool) -> None:
            if not self._call_alive(c, srv):
                return
            if not ok:
                self._finish_call(c, srv, R.db_unavailable.value)
                return
            s = c.s
            tid = s.tbase if not s.refreshes else f"{s.tbase}.{s.refreshes}"
            self._edge(f"{srv.name}>sale")
            self.m.arrive("sale")
            self.core.join(self.now, user_id=s.uid, tier="A", ticket_id=tid, source="replay",
                           real_outcome=s.a.pay_ok, req_ref=str(s.rid))
            s.tid = tid
            self.by_tid[tid] = s
            self._trace(s, "sale", "join")
            self._drain()
            self._finish_call(c, srv, None, self._status(s))
        self.db_op(srv, "write", after_write)

    def _h_pay(self, c: Call, srv: Server) -> None:
        s = c.s
        t = self.core.tickets.get(s.tid) if s.tid else None
        self._edge(f"{srv.name}>sale")
        if t is None or t.terminal or t.status != "held":
            self._finish_call(c, srv, None, self._status(s))
            return
        if self.seatdb is None:
            self._pay_start(s)
            self._finish_call(c, srv, None, self._status(s))
            return

        def claimed(res: Optional[str]) -> None:
            tk = self.core.tickets[s.tid]  # type: ignore[index]
            alive = self._call_alive(c, srv)
            if res is None:
                self._trace(s, "db", "seat claimed")
                if not alive or tk.terminal or tk.status != "held":
                    if tk.terminal:          # the hold ended while claiming: give the seat back
                        self.seatdb.release(s.tid)  # type: ignore[union-attr, arg-type]
                    if alive:
                        self._finish_call(c, srv, None, self._status(s))
                    return
                self._pay_start(s)
                self._finish_call(c, srv, None, self._status(s))
                return
            self._trace(s, "db", f"claim {res}")
            if not alive:
                return                       # nobody to answer; the hold will expire
            if not tk.terminal:
                self.pay_reason[s.tid] = res  # type: ignore[index]
                self.core.abandon(self.now, s.tid, reason=res)  # type: ignore[arg-type]
            if res == R.sold_out.value:
                self._check_sold_out()
            self._drain()
            self._finish_call(c, srv, res if res in CALL_ERRORS else None,
                              None if res in CALL_ERRORS else ("failed", res))
        self.seatdb.claim(srv, s.tid, claimed)  # type: ignore[arg-type]

    def _h_confirm(self, c: Call, srv: Server) -> None:
        def after_read(ok: bool) -> None:
            self._finish_call(c, srv, None if ok else R.db_unavailable.value)
        self.db_op(srv, "read", after_read)

    def _pay_start(self, s: Session) -> None:
        s.pay_t0 = self.now
        s.key = None
        self.core.pay_start(self.now, s.tid, duration_s=s.a.pay_s, outcome_ok=s.a.pay_ok)
        self._trace(s, "sale", "pay_start")
        self._drain()

    # ================================================================ DB
    def db_op(self, srv: Optional[Server], kind: str, cont: Callable[[bool], None]) -> None:
        m = self.m
        m.arrive("db")
        if srv is not None:
            self._edge(f"{srv.name}>db")
        if not self.db_alive:
            m.drop("db", R.db_unavailable.value)
            cont(False)
            return
        d = self.cfg.db
        mean, cv = (d.write_mean_ms, d.write_cv) if kind == "write" else (d.read_mean_ms, d.read_cv)
        lat = lognormal_sample(self.rng("db"), mean / 1000.0, cv) if mean > 0 else 0.0
        if srv is not None:
            srv.db_inflight += 1
        self.db_inflight += 1
        self.at(self.now + lat, self._db_done, srv, self.db_epoch, cont, self.now)

    def _db_done(self, srv: Optional[Server], epoch: int, cont: Callable[[bool], None], t0: float) -> None:
        if srv is not None:
            srv.db_inflight -= 1
        self.db_inflight -= 1
        ok = self.db_alive and epoch == self.db_epoch
        if ok:
            self.m.complete("db", self.now - t0)
        else:
            self.m.drop("db", R.db_unavailable.value)
        cont(ok)

    def _persist_booking(self, tid: str) -> None:
        """Write-behind of a confirmed booking (durable outbox, retried until the DB answers)."""
        def done(ok: bool) -> None:
            if ok:
                self.persisted += 1
                self.outbox -= 1
            else:
                self.at(self.now + 0.5, self.db_op, None, "write", done)
        self.outbox += 1
        self.db_op(None, "write", done)

    # ================================================================ sale (SaleCore)
    def _drain(self) -> None:
        core = self.core
        while core.events or core.timers:
            events, timers, _ = core.drain()
            for t_due, _prio, cmd, kw in timers:
                if cmd == "pay_result":          # = the gateway call starts now
                    self._gw_start(kw["ticket_id"], kw["pay_id"], bool(kw["ok"]))
                elif cmd == "expire":
                    self.at(t_due, self._core_expire, kw["ticket_id"], kw["hold_seq"])
                else:
                    self.at(t_due, self._core_release, kw["step"], fg=False)
            for e in events:
                self._on_core_event(e)

    def _core_expire(self, tid: str, hold_seq: int) -> None:
        self.core.expire(self.now, tid, hold_seq=hold_seq)
        self._drain()

    def _core_release(self, step: int) -> None:
        self.core.release_tick(self.now, step=step)
        self._drain()

    def _status(self, s: Session) -> tuple[str, Optional[str]]:
        t = self.core.tickets.get(s.tid) if s.tid else None
        if t is None:
            return ("failed", R.sold_out.value)
        if t.outcome is None:
            return (t.status, None)
        return self._terminal_status(t)

    def _terminal_status(self, t: Any) -> tuple[str, Optional[str]]:
        o = t.outcome
        if o == "confirmed":
            return ("confirmed", None)
        if o == "expired":
            return ("failed", R.hold_expired.value)
        if o == "reject_sold_out":
            return ("failed", R.sold_out.value)
        if o == "reject_busy":
            return ("failed", R.sold_out.value if t.reason == "sold_out" else R.rejected_busy.value)
        if o == "pay_failed":
            return ("failed", self.pay_reason.get(t.ticket_id, R.payment_declined.value))
        return ("failed", t.reason if t.reason in REASONS else R.sold_out.value)

    def _on_core_event(self, e: dict[str, Any]) -> None:
        typ = e["type"]
        tid = e["ticket_id"]
        s = self.by_tid.get(tid) if tid else None
        if typ == "admit":
            t = self.core.tickets[tid]
            self.m.complete("sale", self.now - t.t_join)
            if s is not None:
                self._trace(s, "sale", "admitted")
                self._push(s, "held")
        elif typ == "confirm":
            self._on_confirm(e, s)
        elif typ == "pay_fail":
            p = e["payload"]
            if p.get("late"):
                return
            if p.get("final"):
                self._ticket_ended(tid)
                if s is not None:
                    self._push(s, *self._terminal_status(self.core.tickets[tid]))
            elif s is not None:
                self._push(s, "held", "retry")
        elif typ == "hold_expire":
            self._ticket_ended(tid)
            if s is not None:
                self._trace(s, "sale", "hold_expired")
                self._push(s, "failed", R.hold_expired.value)
        elif typ == "reject_sold_out":
            self.m.drop("sale", R.sold_out.value)
            self._ticket_ended(tid)
            if s is not None and s.phase != "joining":
                self._push(s, "failed", R.sold_out.value)
        elif typ == "reject_busy":
            self.m.drop("sale", R.rejected_busy.value)
        elif typ == "abandon":
            self._ticket_ended(tid)
            if s is not None:
                self._push(s, *self._terminal_status(self.core.tickets[tid]))
        elif typ == "refund":
            key = e["payload"].get("pay_id")
            if key:
                self.refunds.add(key)

    def _ticket_ended(self, tid: str) -> None:
        if self.seatdb is not None:
            self.seatdb.release(tid)

    def _on_confirm(self, e: dict[str, Any], s: Optional[Session]) -> None:
        tid = e["ticket_id"]
        key = e["payload"].get("pay_id")
        if self.seatdb is not None:
            seat: Any = self.seatdb.sell(tid)
            if self.seatdb.sold >= self.C:
                self._check_sold_out()
        else:
            seat = e.get("seat_id")
            if self.core.sold_out_t is not None and self.sold_out_t is None:
                self.sold_out_t = self.core.sold_out_t
                self.note("sold out")
                self.mark("sold_out", "sold out")
        n = self.booked_seats.get(seat, 0) + 1
        self.booked_seats[seat] = n
        if n > 1 and self.seatdb is None:
            self.v_double += 1
        self.bookings.append((tid, seat, key))
        self.booked_keys.add(key)
        if key not in self.charges:
            self.v_without_pay += 1
        if len(self.bookings) > self.C:
            self.v_oversell += 1
        self.m.confirmed()
        self._edge("sale>audit")
        self._persist_booking(tid)
        if s is not None:
            self._trace(s, "sale", "confirmed")
            if s.outcome is not None and s.outcome != "confirmed":
                # The client had given up (e.g. its pay call timed out) but the stale
                # request still paid: the booking exists, so the session is confirmed.
                self.outcomes[s.outcome] -= 1
                self.outcomes["confirmed"] = self.outcomes.get("confirmed", 0) + 1
                s.client_reason = s.outcome
                s.outcome = "confirmed"
                self.confirmed_after_client_error += 1
            else:
                self._push(s, "confirmed")

    def _check_sold_out(self) -> None:
        db = self.seatdb
        if db is None or db.sold_out or db.sold < self.C:
            return
        db.sold_out = True
        self.sold_out_t = self.now
        self.note("sold out")
        self.mark("sold_out", "sold out")
        for tid in list(self.core.waiting):
            t = self.core.tickets[tid]
            if t.status == "waiting" and not t.terminal:
                self.core.abandon(self.now, tid, reason=R.sold_out.value)
        # callers drain the core's outbox

    # ================================================================ gateway
    def _gw_probe(self, t_end: float) -> tuple[int, float]:
        self._prov_acc(t_end)
        u = self.prov_b_busy / (self.prov_cap if self.prov_cap != INF else self.G)
        self.prov_b_busy = 0.0
        return len(self.prov_q), u

    def _prov_acc(self, now: float) -> None:
        dt = now - self.prov_last_t
        if dt > 0:
            self.prov_b_busy += self.prov_busy * dt
            self.prov_last_t = now

    def _gw_start(self, tid: str, key: str, ok: bool) -> None:
        s = self.by_tid.get(tid)
        first = s.a.pay_s if s is not None else lognormal_sample(
            self.rng("gateway"), self.cfg.gateway.latency_mean_s, self.cfg.gateway.latency_cv)
        lg = Logical(tid, key, ok, first, self.now)
        self.logical[key] = lg
        if s is not None:
            s.key = key
        self.at(self.now, self._gw_send, lg)

    def _gw_live(self, lg: Logical) -> bool:
        t = self.core.tickets.get(lg.tid)
        return t is not None and not t.terminal and t.pay_inflight == lg.key

    def _gw_send(self, lg: Logical) -> None:
        if lg.done:
            return
        if not self._gw_live(lg):            # hold expired (or ticket ended) meanwhile
            lg.done = True
            self._settle_key(lg.key)
            return
        probe = False
        if self.cfg.gateway.breaker == "on":
            allowed, probe = self._br_allow()
            if not allowed:
                self.m.arrive("gateway")
                self.m.drop("gateway", R.circuit_open.value)
                self._gw_fail(lg, R.circuit_open.value)
                return
        lg.attempt += 1
        if lg.attempt > 1:
            self.retries += 1
        g = self.cfg.gateway
        lat = lg.first if lg.attempt == 1 else lognormal_sample(self.rng("gateway"), g.latency_mean_s,
                                                                 g.latency_cv)
        self.pid += 1
        p = Phys(lg, lg.attempt, self.now, lat, probe, self.pid)
        lg.cur = p
        self.phys_calls += 1
        self.m.arrive("gateway")
        self._edge("sale>gateway")
        s = self.by_tid.get(lg.tid)
        if s is not None:
            self._trace(s, "gateway", f"call #{lg.attempt}")
        self.prov_q.append(p)
        if len(self.prov_q) > self.prov_max_q:
            self.prov_max_q = len(self.prov_q)
        self._prov_kick()
        self.at(self.now + g.timeout_s, self._gw_timeout, p, fg=False)

    def _prov_kick(self) -> None:
        if self.now < self.prov_down_until:
            return
        while self.prov_busy < self.prov_cap and self.prov_q:
            p = self.prov_q.popleft()
            self._prov_acc(self.now)
            self.prov_busy += 1
            lat = p.lat * (self.slow_factor if self.now < self.slow_until else 1.0)
            self.at(self.now + lat, self._prov_done, p, self.prov_epoch)

    def _prov_done(self, p: Phys, epoch: int) -> None:
        if epoch != self.prov_epoch:
            return                               # lost in an outage: never answered
        self._prov_acc(self.now)
        self.prov_busy -= 1
        key = p.lg.key
        res = self.prov_results.get(key)
        if res is None:                          # idempotency key: one charge at most
            ok = p.lg.ok
            if self.force_decline:
                fs = self.by_tid.get(p.lg.tid)
                if fs is not None and fs.rid in self.force_decline:
                    ok = False
                    self.force_decline.discard(fs.rid)
                    self.forced_declines += 1
                    self._trace(fs, "gateway", "declined (forced by presenter)")
            res = "charged" if ok else "declined"
            self.prov_results[key] = res
            if res == "charged":
                self.charges[key] = p.lg.tid
        if p.timed_out:                          # wasted work: the client gave up on this call
            self._settle_key(key)
        else:
            p.answered = True
            self.m.complete("gateway", self.now - p.t_sent)
            self._edge("gateway>sale")
            self._br_record(True, p.probe)
            self._gw_answer(p, res)
        self._prov_kick()

    def _gw_answer(self, p: Phys, res: str) -> None:
        lg = p.lg
        if lg.done or lg.cur is not p:
            self._settle_key(lg.key)
            return
        lg.done = True
        ok = res == "charged"
        if not ok:
            self.pay_reason[lg.tid] = R.payment_declined.value
        s = self.by_tid.get(lg.tid)
        if s is not None:
            self._trace(s, "gateway", "charged" if ok else "declined")
        self.core.pay_result(self.now, lg.tid, pay_id=lg.key, ok=ok, answered_at=self.now)
        self._drain()
        self._settle_key(lg.key)

    def _gw_timeout(self, p: Phys) -> None:
        if p.answered:
            return
        p.timed_out = True
        self.m.drop("gateway", R.payment_timeout.value)
        self._br_record(False, p.probe)
        lg = p.lg
        s = self.by_tid.get(lg.tid)
        if s is not None:
            self._trace(s, "gateway", f"timeout #{p.attempt}")
        if lg.done or lg.cur is not p:
            return
        g = self.cfg.gateway
        live = self._gw_live(lg)
        if live and g.retry != "none" and lg.attempt <= g.retry_max:
            k = lg.attempt - 1
            if g.retry == "immediate":
                delay = 0.0
            elif g.retry == "exp":
                delay = min(g.retry_cap_s, g.retry_base_s * (2 ** k))
            else:                                # exp_jitter: "full jitter"
                delay = self.rng("retry").uniform(0.0, min(g.retry_cap_s, g.retry_base_s * (2 ** k)))
            if delay <= 0:
                self._gw_send(lg)
            else:
                self.at(self.now + delay, self._gw_send, lg)
        elif live:
            self._gw_fail(lg, R.payment_timeout.value)
        else:
            lg.done = True
            self._settle_key(lg.key)

    def _gw_fail(self, lg: Logical, reason: str) -> None:
        if lg.done:
            return
        lg.done = True
        self.pay_reason[lg.tid] = reason
        if self._gw_live(lg):
            self.core.pay_result(self.now, lg.tid, pay_id=lg.key, ok=False, answered_at=self.now)
            self._drain()
        self._settle_key(lg.key)

    def _settle_key(self, key: str) -> None:
        """Refund a charge that can no longer become a booking."""
        if key not in self.charges or key in self.refunds or key in self.booked_keys:
            return
        lg = self.logical.get(key)
        if lg is not None and not lg.done:
            return                               # still retrying: the charge may yet be used
        self.refunds.add(key)
        self.note(f"refund {key}")

    # ---------------------------------------------------------------- breaker
    def _br_allow(self) -> tuple[bool, bool]:
        g = self.cfg.gateway
        if self.br_state == "open":
            if self.now >= self.br_t_open + g.breaker_half_open_s:
                self.br_state = "half_open"
                self.br_probe_out = False
                self.note("breaker half-open")
            else:
                return False, False
        if self.br_state == "half_open":
            if self.br_probe_out:
                return False, False
            self.br_probe_out = True
            return True, True
        return True, False

    def _br_record(self, ok: bool, probe: bool) -> None:
        g = self.cfg.gateway
        if g.breaker != "on":
            return
        if probe and self.br_state == "half_open":
            self.br_probe_out = False
            if ok:
                self.br_state = "closed"
                self.br_win.clear()
                self.br_fails = 0
                self.note("breaker closed")
                self.mark("breaker_closed", "circuit breaker closed")
            else:
                self.br_state = "open"
                self.br_t_open = self.now
                self.note("breaker re-opened (probe failed)")
            return
        win = self.br_win
        win.append((self.now, ok))
        if not ok:
            self.br_fails += 1
        lim = self.now - g.breaker_window_s
        while win and win[0][0] < lim:
            _, o = win.popleft()
            if not o:
                self.br_fails -= 1
        if (self.br_state == "closed" and len(win) >= g.breaker_min_calls
                and self.br_fails / len(win) >= g.breaker_threshold):
            self.br_state = "open"
            self.br_t_open = self.now
            self.br_opens += 1
            self.note(f"breaker open ({self.br_fails}/{len(win)} failed in {g.breaker_window_s:g} s)")
            self.mark("breaker_open", f"circuit breaker opened ({self.br_fails}/{len(win)} calls failed)")

    # ================================================================ chaos
    def chaos(self, action: str, args: dict[str, Any], at_s: Optional[float] = None,
              source: str = "api") -> dict[str, Any]:
        parsed = validate_chaos(action, args or {}, len(self.servers))
        when = self.now if at_s is None or at_s <= self.now else float(at_s)
        self.chaos_log.append({"t": round(when, 6), "action": action, "args": parsed, "source": source})
        if when <= self.now:
            self._apply_chaos(action, parsed)
        else:
            self.at(when, self._apply_chaos, action, parsed, fg=False)
        return {"action": action, "args": parsed, "at_s": when}

    def _apply_chaos(self, action: str, a: dict[str, Any]) -> None:
        self.note(f"chaos {action} {json.dumps(a, separators=(',', ':'))}")
        self.mark(action, chaos_text(action, a, self))
        if action == "decline_payment":
            self.force_decline.add(int(a["rid"]))
            fs = self.by_rid.get(int(a["rid"]))
            if fs is not None:
                self._trace(fs, "gateway", "presenter: decline the next payment attempt")
        elif action == "kill_server":
            srv = self.servers[a["i"]]
            if not srv.alive:
                return
            srv.acc(self.now)
            srv.alive = False
            srv.epoch += 1
            lost = list(srv.queue) + list(srv.active.values())
            srv.queue.clear()
            srv.active.clear()
            srv.busy = 0
            for c in lost:
                self.m.drop(srv.name, R.server_down.value)
                self._trace(c.s, srv.name, "server_down (killed)")
                self._reply(c, R.server_down.value)
        elif action == "restore_server":
            srv = self.servers[a["i"]]
            if not srv.alive:
                srv.acc(self.now)
                srv.alive = True
        elif action == "kill_lb":
            self.lb_alive = False
        elif action == "restore_lb":
            self.lb_alive = True
        elif action == "kill_db":
            if self.db_alive:
                self.db_alive = False
                self.db_epoch += 1
                if self.seatdb is not None:
                    self.seatdb.fail_lock_waiters()
        elif action == "restore_db":
            self.db_alive = True
        elif action == "gateway_outage":
            end = self.now + a["duration_s"]
            if end > self.prov_down_until:
                self.prov_down_until = end
            self._prov_acc(self.now)
            self.prov_epoch += 1                 # calls in service are lost (never answered)
            self.prov_busy = 0
            self.at(end, self._prov_recover, fg=False)
        elif action == "gateway_slowdown":
            self.slow_factor = a["factor"]
            self.slow_until = self.now + a["duration_s"]
        elif action == "traffic_spike":
            self.spikes.append((self.now + a["duration_s"], a["factor"]))
            self._set_rate(max(f for _, f in self.spikes))
            self.at(self.now + a["duration_s"], self._spike_end, fg=False)

    def _prov_recover(self) -> None:
        if self.now >= self.prov_down_until:
            self.note("gateway recovered")
            self.mark("gateway_recovered", "payment gateway recovered")
            self._prov_kick()

    def _spike_end(self) -> None:
        self.spikes = [(e, f) for e, f in self.spikes if e > self.now]
        self._set_rate(max([f for _, f in self.spikes], default=1.0))

    # ================================================================ reports
    def invariants(self) -> dict[str, int]:
        cv = self.core.violations
        out = {k: 0 for k in INVARIANTS}
        out["oversell"] = self.v_oversell
        out["double_booking"] = self.v_double + (self.seatdb.double_booking if self.seatdb else 0)
        out["confirm_without_payment"] = self.v_without_pay
        out["confirm_after_expiry"] = cv["confirm_after_expiry"]
        final_unrefunded = 0
        for key in self.charges:
            if key in self.refunds or key in self.booked_keys:
                continue
            lg = self.logical.get(key)
            if lg is None or lg.done:
                final_unrefunded += 1
        out["unrefunded_late_payment"] = final_unrefunded + cv["unrefunded_late_payment"]
        out["multiple_terminal"] = cv["multiple_terminal"]
        out["gateway_over_limit"] = cv["gateway_over_limit"]
        out["leak_over_release"] = cv["leak_over_release"]
        out["fifo_inversion"] = cv["fifo_inversion"]
        out["db_unique_violation"] = self.seatdb.unique_violation if self.seatdb else 0
        if self.seatdb is None:                  # actor: the core's own seat counters too
            for k in ("oversell", "double_booking", "confirm_without_payment"):
                out[k] = max(out[k], cv[k])
        return out

    def _waits(self) -> list[float]:
        """DES-comparable wait: arrival -> gateway call start, or -> end if never paid."""
        out = []
        tickets = self.core.tickets
        for s in self.sessions:
            t = tickets.get(s.tid) if s.tid else None
            if t is not None and t.t_first_pay is not None:
                w = t.t_first_pay - s.t0
            elif t is not None and t.t_end is not None:
                w = t.t_end - s.t0
            else:
                w = (s.t_end if s.t_end is not None else self.now) - s.t0
            out.append(max(0.0, w))
        return out

    def sold(self) -> int:
        return len(self.bookings)

    def summary(self) -> dict[str, Any]:
        m = self.m
        nodes: dict[str, Any] = {}
        for name, tot in m.tot.items():
            d: dict[str, Any] = {"arrivals": tot.arrivals, "completions": tot.completions,
                                 "drops": dict(sorted(tot.drops.items())), "latency_s": pcts(tot.lat)}
            nodes[name] = d
        for srv in self.servers:
            span = (srv.last_t - (srv.t_first or 0.0)) or 1e-12
            nodes[srv.name].update({
                "max_queue": srv.max_queue, "served": srv.n_done,
                "mean_wait_s": srv.sum_wait / srv.n_done if srv.n_done else None,
                "mean_sojourn_s": srv.sum_soj / srv.n_done if srv.n_done else None,
                "L_time_avg": srv.area_n / span if srv.t_first is not None else None,
                "throughput_per_s": srv.n_done / span if srv.t_first is not None else None,
                "utilisation": srv.area_busy / (span * srv.slots) if srv.t_first is not None else None,
                "alive": srv.alive})
        waits = self._waits()
        sold_out_t = self.core.sold_out_t if self.seatdb is None else self.sold_out_t
        sessions_by_outcome = dict(sorted(self.outcomes.items()))
        return {
            "workload": self.workload,
            "trace": self.meta,
            "seats": self.C,
            "leak": self.leak,
            "finished": self.finished,
            "t_end_s": round(self.now, 9),
            "events": self.events_processed,
            "sessions": {"started": len(self.sessions),
                         "ended": sum(sessions_by_outcome.values()),
                         "outcomes": sessions_by_outcome,
                         "confirmed_after_client_error": self.confirmed_after_client_error},
            "confirmed": self.sold(),
            "seats_left": self.C - self.sold(),
            "sold_out_t_s": sold_out_t,
            "wait_s": pcts(waits) | {"mean": (sum(waits) / len(waits)) if waits else None},
            "calls": {"offered": m.g_offered, "ok": m.g_ok, "errors": dict(sorted(m.g_errors.items()))},
            "nodes": nodes,
            "gateway": {"logical_payments": len(self.logical), "physical_calls": self.phys_calls,
                        "retries": self.retries, "charges": len(self.charges), "refunds": len(self.refunds),
                        "max_provider_queue": self.prov_max_q, "breaker_opens": self.br_opens,
                        "breaker_state": self.br_state},
            "db": {"bookings_persisted": self.persisted, "outbox_pending": self.outbox,
                   "cas_conflicts": self.seatdb.cas_conflicts if self.seatdb else 0,
                   "lock_waits": self.seatdb.lock_waits if self.seatdb else 0},
            "invariants": self.invariants(),
            "core_violations": dict(self.core.violations),
            "lost_pushes": self.lost_pushes,
            "series": m.series(),
            "chaos_log": list(self.chaos_log),
            "calls_by_kind": self.calls_by_kind(),
            "humans": self.human_counts(),
            "refreshes": self.refreshes,
            "forced_declines": self.forced_declines,
            "timeline": list(self.timeline),
            "gateway_series": {"completions": m.node_series("gateway", "completions")},
        }

    # ---------------------------------------------------------------- snapshot
    def _edges(self) -> list[dict[str, Any]]:
        hist = self.edge_hist
        old = hist[0] if len(hist) > 1 else {}
        new = hist[-1] if hist else {}
        span = max(1, len(hist) - 1)
        keys = ["clients>edge", "edge>lb"]
        for srv in self.servers:
            keys += [f"lb>{srv.name}", f"{srv.name}>sale", f"{srv.name}>db", f"{srv.name}>clients"]
        keys += ["sale>gateway", "gateway>sale", "sale>clients", "sale>audit"]
        inflight: dict[str, int] = {"clients>edge": self.edge_transit,
                                    "sale>gateway": self.prov_busy + len(self.prov_q)}
        for srv in self.servers:
            inflight[f"lb>{srv.name}"] = srv.inbound + len(srv.queue) + srv.busy
            inflight[f"{srv.name}>db"] = srv.db_inflight
        out = []
        for k in keys:
            a, b = k.split(">")
            out.append({"from": a, "to": b, "rate": round((new.get(k, 0) - old.get(k, 0)) / span, 2),
                        "in_flight": inflight.get(k, 0)})
        return out

    def _dot(self, s: Session) -> Optional[dict[str, Any]]:
        now = self.now
        c = s.call
        h = self.h or 1e-9
        if c is not None and not c.done:
            st = c.stage
            srv = c.srv
            if st == "to_edge":
                return {"id": s.rid, "edge": "clients>edge", "progress": round(min(1.0, (now - c.t_sent) / h), 2),
                        "status": c.kind}
            if srv is None:
                return {"id": s.rid, "edge": "edge>lb", "progress": 1.0, "status": c.kind}
            if st == "to_srv":
                return {"id": s.rid, "edge": f"lb>{srv.name}",
                        "progress": round(min(1.0, (now - c.t_stage) / h), 2), "status": c.kind}
            if st == "reply":
                return {"id": s.rid, "edge": f"{srv.name}>clients",
                        "progress": round(min(1.0, (now - c.t_stage) / h), 2), "status": c.kind}
            return {"id": s.rid, "edge": f"lb>{srv.name}", "progress": 1.0, "status": st}
        if s.phase == "waiting":
            return {"id": s.rid, "edge": "sale", "progress": 1.0, "status": "waiting"}
        if s.phase == "paying":
            lg_mean = self.cfg.gateway.latency_mean_s
            t0 = s.pay_t0 if s.pay_t0 is not None else now
            lg = self.logical.get(s.key) if s.key else None
            return {"id": s.rid, "edge": "sale>gateway", "progress": round(min(1.0, (now - t0) / lg_mean), 2),
                    "status": "retry" if (lg is not None and lg.attempt > 1) else "paying"}
        if s.phase == "refreshing":
            return {"id": s.rid, "edge": "clients", "progress": 1.0, "status": "retry"}
        return None

    def _node_rows(self, win: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        wn = win["nodes"]

        def row(name: str, kind: str, up: bool, queue: int, busy: int, slots: int) -> dict[str, Any]:
            w = wn[name]
            return {"id": name, "kind": kind, "up": up, "queue": queue, "busy": busy, "slots": slots,
                    "util": w["util"], "arrivals_per_s": round(w["arrivals_per_s"], 2),
                    "completions_per_s": round(w["completions_per_s"], 2), "drops": w["drops"],
                    "p50": w["p50"], "p95": w["p95"], "p99": w["p99"]}
        rows.append(row("clients", "source", True, 0, sum(1 for s in self.sample.values() if s.alive), 0))
        rows.append(row("edge", "rate_limiter", True, 0, 0, 0))
        rows.append(row("lb", self.cfg.lb.algorithm, self.lb_alive, 0, 0, 0))
        for i, srv in enumerate(self.servers):
            r = row(srv.name, "app", srv.alive, len(srv.queue), srv.busy, srv.slots)
            r["healthy"] = self.healthy[i]
            rows.append(r)
        rows.append(row("sale", self.cfg.admission.mode, True, self.core.n_waiting, self.core.busy, self.G))
        rows.append(row("db", "primary", self.db_alive, 0, self.db_inflight, 0))
        r = row("gateway", "provider", self.now >= self.prov_down_until, len(self.prov_q), self.prov_busy, self.G)
        r["breaker"] = self.br_state if self.cfg.gateway.breaker == "on" else "off"
        rows.append(r)
        self._decorate(rows)
        return rows

    # ---------------------------------------------------------------- stage view
    def _last_drops(self, name: str) -> dict[str, int]:
        cl = self.m.closed
        return cl[-1][1][name].drops if cl else {}

    def _decorate(self, rows: list[dict[str, Any]]) -> None:
        """Tier, plain status and extra fields for the Twin Stage (additive keys only)."""
        for r in rows:
            nid = r["id"]
            r["tier"] = TIERS.get(nid, "SERVICES")
            st = "Healthy"
            if nid.startswith("app"):
                srv = self.servers[int(nid[3:])]
                r["queue_cap"] = srv.cap
                last = self._last_drops(nid)
                hot = sum(last.get(k, 0) for k in (R.server_queue_full.value, R.shed.value, R.request_timeout.value))
                if not srv.alive:
                    st = "Down"
                elif not r.get("healthy", True):
                    st = "Restarting"
                elif hot > 0 or len(srv.queue) >= 0.5 * srv.cap:
                    st = "Overloaded"
                elif r["util"] >= 0.85 or sum(r["drops"].values()) > 0 or len(srv.queue) > srv.slots:
                    st = "Degraded"
                span = (srv.last_t - srv.t_first) if srv.t_first is not None else 0.0
                if span > 0 and srv.n_done:
                    r["little"] = {"L": round(srv.area_n / span, 4), "lambda": round(srv.n_done / span, 4),
                                   "W": round(srv.sum_soj / srv.n_done, 6)}
                r["slow"] = srv.speed
            elif nid == "lb":
                if not self.lb_alive:
                    st = "Down"
                elif not all(self.healthy):
                    st = "Degraded"
            elif nid == "db":
                st = "Healthy" if self.db_alive else "Down"
            elif nid == "gateway":
                r["queue_cap"] = None if self.prov_cap == INF else int(self.prov_cap)
                last = self._last_drops(nid)
                if self.now < self.prov_down_until:
                    st = "Down"
                elif self.br_state == "open" or last.get(R.payment_timeout.value, 0) > 0:
                    st = "Overloaded"
                elif self.now < self.slow_until or self.br_state == "half_open" or r["drops"]:
                    st = "Degraded"
            elif nid == "edge":
                r["limiter"] = self.cfg.edge.rate_limiter
            elif nid == "sale":
                r["sold_out"] = (self.sold_out_t is not None) or (self.core.sold_out_t is not None)
                r["inventory"] = self.cfg.inventory.mode
            r["status"] = st
        inv = self.invariants()
        bad = sum(inv.values())
        rows.append({"id": "audit", "kind": "ledger", "tier": "AUDIT", "up": True, "queue": self.outbox,
                     "busy": 0, "slots": 0, "util": 0.0, "arrivals_per_s": 0.0, "completions_per_s": 0.0,
                     "drops": {}, "p50": None, "p95": None, "p99": None,
                     "status": "Degraded" if bad else "Healthy", "violations": bad,
                     "bookings": len(self.bookings), "persisted": self.persisted})

    def add_human(self, uid: str, decline: bool = False) -> Session:
        """Inject one phone user at the current sim time; it takes the same path as trace users."""
        n = len(self.humans) + 1
        g = self.cfg.gateway
        a = Arrival(rid=HUMAN_RID0 + n, t=self.now, pay_ok=not decline,
                    pay_s=lognormal_sample(self.rng("humans"), g.latency_mean_s, g.latency_cv), user=uid)
        s = Session(a, self.now)
        s.human = True
        s.tracked = True
        s.trace = []
        s.tag = f"P{n}"
        s.tbase = f"H{n}"
        self.humans.append(s)
        self.sessions.append(s)
        self.by_rid[a.rid] = s
        self.m.arrive("clients")
        self.m.gcur.sessions += 1
        self._trace(s, "clients", "arrive (phone)" + (" with a declined card" if decline else ""))
        s.phase = "joining"
        self._send(s, "join")
        return s

    def human_counts(self) -> dict[str, int]:
        hs = self.humans
        conf = sum(1 for h in hs if h.outcome == "confirmed")
        done = sum(1 for h in hs if h.outcome is not None)
        return {"joined": len(hs), "active": len(hs) - done, "confirmed": conf, "failed": done - conf}

    def calls_by_kind(self) -> dict[str, Any]:
        out = {}
        for k, lat in sorted(self.kind_lat.items()):
            ok, err = self.kind_n[k]
            out[k] = {"ok": ok, "errors": err, **pcts(lat)}
        return out

    def history(self) -> dict[str, Any]:
        """Per-second series of every closed bucket, for scrubbing a finished run."""
        m = self.m
        rows = m.closed
        conf = 0
        seats_left = []
        for _, _, g in rows:
            conf += g.confirmed
            seats_left.append(max(0, self.C - conf))
        node_ids = [n for n in m.nodes if n not in ("clients",)]
        p99 = []
        for _, nb, _ in rows:
            lat = nb["clients"].lat
            p99.append(round(float(pcts(lat)["p99"]), 4) if lat else None)
        return {"t": [t for t, _, _ in rows], "offered": [g.offered for _, _, g in rows],
                "ok_calls": [g.ok_calls for _, _, g in rows], "confirmed": [g.confirmed for _, _, g in rows],
                "errors": [dict(g.errors) for _, _, g in rows], "seats_left": seats_left, "p99": p99,
                "util": {n: [round(nb[n].util, 3) for _, nb, _ in rows] for n in node_ids},
                "queue": {n: [nb[n].queue for _, nb, _ in rows] for n in node_ids},
                "timeline": list(self.timeline), "seats": self.C}

    def snapshot(self, clock: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        win = self.m.window(10)
        sold = self.sold()
        snap: dict[str, Any] = {
            "clock": {"t": round(self.now, 3), "finished": self.finished,
                      "arrived": self.next_i, "total": len(self.arrivals), **(clock or {})},
            "nodes": self._node_rows(win),
            "edges": self._edges(),
            "dots": [],
            "tracked": [self._req_brief(self.by_rid[r]) for r in sorted(self.track) if r in self.by_rid],
            "recent_events": [list(x) for x in list(self.recent)[-15:]],
            "metrics": {"offered_rps": round(win["offered_rps"], 2),
                        "goodput_calls_per_s": round(win["goodput_calls_per_s"], 2),
                        "goodput_bookings_per_s": round(win["goodput_bookings_per_s"], 2),
                        "error_pct": win["error_pct"], "confirmed": sold, "seats": self.C,
                        "seats_left": self.C - sold, "waiting": self.core.n_waiting,
                        "outcomes": dict(sorted(self.outcomes.items())),
                        "invariants": self.invariants()},
        }
        # Stage extras (additive): recent endings of sampled/phone requests, timeline, phones.
        t_min = self.now - 2.0
        snap["ends"] = [list(e) for e in self.ends if e[0] >= t_min][-60:]
        snap["timeline"] = self.timeline[-12:]
        snap["humans"] = self.human_counts()
        snap["metrics"]["refreshes"] = self.refreshes
        size = len(json.dumps(snap, separators=(",", ":")))
        dots = snap["dots"]
        shown = 0
        for s in self.humans:
            if not s.alive or shown >= HUMAN_DOTS_MAX:
                continue
            d = self._dot(s)
            if d is None:
                d = {"id": s.rid, "edge": "clients", "progress": 1.0, "status": s.phase}
            d["h"] = s.tag
            add = len(json.dumps(d, separators=(",", ":"))) + 1
            if size + add > SNAPSHOT_BUDGET:
                snap["clock"]["dots_trimmed"] = True
                break
            dots.append(d)
            size += add
            shown += 1
        for s in self.sample.values():
            d = self._dot(s)
            if d is None:
                continue
            add = len(json.dumps(d, separators=(",", ":"))) + 1
            if size + add > SNAPSHOT_BUDGET:
                snap["clock"]["dots_trimmed"] = True
                break
            dots.append(d)
            size += add
        return snap

    def _req_brief(self, s: Session) -> dict[str, Any]:
        return {"id": s.rid, "phase": s.phase, "outcome": s.outcome, "t0": round(s.t0, 4),
                "t_end": None if s.t_end is None else round(s.t_end, 4)}

    def request(self, rid: int) -> Optional[dict[str, Any]]:
        s = self.by_rid.get(rid)
        if s is None:
            return None
        t = self.core.tickets.get(s.tid) if s.tid else None
        return {**self._req_brief(s), "user": s.uid, "pay_ok_in_trace": s.a.pay_ok,
                "human": s.human, "tag": s.tag, "fail_node": s.fail_node, "route": s.route,
                "refreshes": s.refreshes,
                "client_reason": s.client_reason, "ticket": t.public() if t is not None else None,
                "sampled": s.trace is not None, "tracked": s.tracked,
                "trace": [list(x) for x in s.trace] if s.trace is not None else None}
