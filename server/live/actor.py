"""One asyncio task per sale: the sale's single owner (actor model).

Every mutating command (join, pay_start, pay_result, expire, release_tick,
abandon, stop) is put on the actor's ``asyncio.Queue`` together with a reply
future. The actor executes commands one at a time against its ``SaleCore``,
so there are no data races by construction and no locks are needed.

Idempotency is checked *inside* the actor loop, so two concurrent requests
with the same ``Idempotency-Key`` are serialised and the second one receives
the first one's result without a second effect.

Reads (snapshots) are served directly from the core between commands: the
core is only mutated synchronously inside the actor task, so a read never sees
a half-applied command.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import time
from typing import Any, Optional

import numpy as np

from server.live.core import SaleCore, SaleParams
from server.live.store import EventStore

IDEM_CACHE_MAX = 50_000


class SaleActor:
    def __init__(self, sale_id: str, name: str, params: SaleParams, inventory: dict[str, Any],
                 store: EventStore, source: str = "human"):
        self.sale_id = sale_id
        self.name = name
        self.params = params
        self.inventory = inventory
        self.store = store
        self.source = source
        self.core = SaleCore(sale_id, params, inventory["seats"])
        self.queue: asyncio.Queue = asyncio.Queue()
        self.loop = asyncio.get_running_loop()
        self.t0: Optional[float] = None
        self.wall0: Optional[float] = None
        self.seq = 0
        self.buffer: list[dict[str, Any]] = []
        self.idem: "OrderedDict[str, Any]" = OrderedDict()
        self.waiters: dict[str, asyncio.Event] = {}
        self.waits: list[float] = []
        self.confirm_times: deque[float] = deque()
        self.join_times: deque[float] = deque()
        self.series: list[dict[str, Any]] = []
        self.tasks: list[asyncio.Task] = []
        self._timer_handles: dict[int, asyncio.TimerHandle] = {}
        self._timer_id = 0
        self._snap_cache: tuple[int, float, dict[str, Any]] | None = None
        self.replay_info: dict[str, Any] | None = None

    # -------------------------------------------------------------- lifecycle
    def now(self) -> float:
        return 0.0 if self.t0 is None else self.loop.time() - self.t0

    async def start(self) -> dict[str, Any]:
        if self.tasks:
            return {"ok": False, "error": "already started"}
        self.t0 = self.loop.time()
        self.wall0 = time.time()
        self.tasks = [
            asyncio.create_task(self._run(), name=f"sale-{self.sale_id}"),
            asyncio.create_task(self._flusher(), name=f"flush-{self.sale_id}"),
            asyncio.create_task(self._sampler(), name=f"sample-{self.sale_id}"),
        ]
        res = await self.call("start")
        await self.store.set_status(self.sale_id, "running")
        return res

    async def stop(self) -> dict[str, Any]:
        res = await self.call("stop")
        await self.flush()
        await self.store.set_status(self.sale_id, "ended")
        return res

    async def shutdown(self) -> None:
        for h in list(self._timer_handles.values()):
            h.cancel()
        for t in self.tasks:
            t.cancel()
        await self.flush()

    # ------------------------------------------------------------ actor loop
    async def call(self, cmd: str, idem_key: Optional[str] = None, **kw: Any) -> Any:
        if not self.tasks:
            return {"ok": False, "error": "sale not running"}
        fut = self.loop.create_future()
        self.queue.put_nowait((cmd, kw, fut, idem_key))
        return await fut

    def _enqueue_timer(self, timer_id: int, cmd: str, kw: dict[str, Any]) -> None:
        self._timer_handles.pop(timer_id, None)
        self.queue.put_nowait((cmd, kw, None, None))

    async def _run(self) -> None:
        core = self.core
        while True:
            cmd, kw, fut, idem_key = await self.queue.get()
            try:
                if idem_key is not None and idem_key in self.idem:
                    res = self.idem[idem_key]
                    if isinstance(res, dict):
                        res = {**res, "idempotent_replay": True}
                else:
                    res = getattr(core, cmd)(self.now(), **kw)
                    if idem_key is not None:
                        self.idem[idem_key] = res
                        if len(self.idem) > IDEM_CACHE_MAX:
                            self.idem.popitem(last=False)
                self._after()
                if fut is not None and not fut.done():
                    fut.set_result(res)
            except Exception as exc:  # keep the actor alive; report to caller
                self._after()
                if fut is not None and not fut.done():
                    fut.set_exception(exc)

    def _after(self) -> None:
        events, timers, dirty = self.core.drain()
        wall0 = self.wall0 or time.time()
        for ev in events:
            self.seq += 1
            ev["seq"] = self.seq
            ev["t_wall"] = wall0 + ev["t_rel"]
            et = ev["type"]
            if et == "admit":
                t = self.core.tickets[ev["ticket_id"]]
                self.waits.append(max(0.0, (t.t_admit or 0.0) - t.t_join))
            elif et == "confirm":
                self.confirm_times.append(ev["t_rel"])
            elif et == "join":
                self.join_times.append(ev["t_rel"])
        self.buffer.extend(events)
        for t_due, _prio, cmd, kw in timers:
            self._timer_id += 1
            if cmd == "pay_result":
                kw = {**kw, "answered_at": t_due}  # gateway answer time, not processing time
            h = self.loop.call_at(self.t0 + t_due, self._enqueue_timer, self._timer_id, cmd, kw)
            self._timer_handles[self._timer_id] = h
        for tid in dirty:
            ev = self.waiters.pop(tid, None)
            if ev is not None:
                ev.set()

    async def flush(self) -> None:
        if self.buffer:
            rows, self.buffer = self.buffer, []
            await self.store.append(rows)

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(0.2)
            try:
                await self.flush()
            except Exception as exc:  # pragma: no cover - logged, keeps running
                print(f"[live] flush error for {self.sale_id}: {exc}")

    async def _sampler(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            self.series.append(self._sample())
            if len(self.series) > 7200:
                self.series = self.series[-7200:]

    # ----------------------------------------------------------- push / wait
    async def wait_ticket(self, ticket_id: str, timeout: float) -> bool:
        ev = self.waiters.get(ticket_id)
        if ev is None:
            ev = asyncio.Event()
            self.waiters[ticket_id] = ev
        try:
            await asyncio.wait_for(ev.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # ---------------------------------------------------------------- reads
    def _rate(self, dq: deque, now: float, window: float = 10.0) -> float:
        while dq and dq[0] < now - 60.0:
            dq.popleft()
        n = sum(1 for x in dq if x >= now - window)
        return n / window

    def _sample(self) -> dict[str, Any]:
        c = self.core
        now = self.now()
        return {
            "t": round(now, 2),
            "queue": c.n_waiting,
            "held": c.held,
            "sold": c.confirmed,
            "available": c.p.seats - c.confirmed - c.held,
            "busy": c.busy,
            "joins": c.counts["joins"],
            "throughput": round(self._rate(self.confirm_times, now), 3),
            "arrival_rate": round(self._rate(self.join_times, now), 3),
        }

    def violations(self) -> dict[str, int]:
        v = dict(self.core.violations)
        v["db_unique_violation"] = self.store.unique_violations.get(self.sale_id, 0)
        return v

    def snapshot(self, include_seats: bool = False) -> dict[str, Any]:
        c = self.core
        cache = self._snap_cache
        if not include_seats and cache and cache[0] == c.version and self.loop.time() - cache[1] < 0.25:
            return cache[2]
        if self.waits:
            arr = np.asarray(self.waits, dtype=float)
            p50, p95, p99 = (float(x) for x in np.percentile(arr, [50, 95, 99]))
        else:
            p50 = p95 = p99 = 0.0
        tiers = []
        for tier in self.inventory["tiers"]:
            avail = sum(1 for s in c.seats.values() if s.tier == tier["code"] and s.state == "available")
            tiers.append({**tier, "available": avail})
        snap = {
            "sale_id": self.sale_id,
            "name": self.name,
            "mode": c.p.mode,
            "status": c.status,
            "source": self.source,
            "hotel": self.inventory["hotel"],
            "t_rel": round(self.now(), 3) if c.status == "running" else (c.t_end or 0.0),
            "params": c.p.to_dict(),
            "tiers": tiers,
            "data_source": self.inventory["source"],
            "version": c.version,
            "kpi": {
                "requests": c.counts["joins"],
                "queue": c.n_waiting,
                "max_queue": c.max_queue,
                "held": c.held,
                "sold": c.confirmed,
                "available": c.p.seats - c.confirmed - c.held,
                "seats": c.p.seats,
                "gateways_busy": c.busy,
                "gateways": c.p.gateways,
                "released": c.released if c.p.mode == "leaky_bucket" else c.p.seats,
                "pay_ok": c.counts["pay_ok"],
                "pay_fail": c.counts["pay_fail"],
                "refunds": c.counts["refunds"],
                "pay_failed": c.counts["pay_failed"],
                "expired": c.counts["expired"],
                "reject_busy": c.counts["reject_busy"],
                "reject_sold_out": c.counts["reject_sold_out"],
                "abandoned": c.counts["abandoned"],
                "wait_p50": p50,
                "wait_p95": p95,
                "wait_p99": p99,
                "throughput": round(self._rate(self.confirm_times, self.now()), 3),
                "arrival_rate": round(self._rate(self.join_times, self.now()), 3),
                "sold_out_t": c.sold_out_t,
            },
            "violations": self.violations(),
            "replay": self.replay_info,
        }
        if include_seats:
            snap["seats"] = c.seat_states()
        else:
            self._snap_cache = (c.version, self.loop.time(), snap)
        return snap

    def ticket_view(self, ticket_id: str) -> Optional[dict[str, Any]]:
        t = self.core.tickets.get(ticket_id)
        if t is None:
            return None
        out = t.public()
        out["sale_id"] = self.sale_id
        out["mode"] = self.core.p.mode
        out["now"] = round(self.now(), 3)
        out["attempts_left"] = max(0, self.core.p.max_attempts - t.attempts)
        out["hold_left_s"] = (max(0.0, t.hold_expires - self.now()) if t.hold_expires else None)
        if t.status == "waiting":
            ahead = self.core.position(ticket_id)
            out["ahead"] = ahead
            thr = self._rate(self.confirm_times, self.now(), 30.0)
            # ETA: people ahead / observed service rate, else modelled G/E[P].
            rate = thr if thr > 0 else self.core.p.gateways / max(self.core.p.pay_mean_s * 2, 0.1)
            out["eta_s"] = round(ahead / rate, 1) if rate > 0 else None
        tier = next((x for x in self.inventory["tiers"] if x["code"] == (t.tier_assigned or t.tier_req)), None)
        out["price_eur"] = tier["price_eur"] if tier else None
        return out
