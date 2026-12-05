"""Runs: realtime / batch drivers around a ``TwinEngine`` and the run registry.

Realtime: an asyncio task wakes every 50 ms and advances sim time to
``sim_anchor + (wall - wall_anchor) * speed``. A tick stops after
``TICK_BUDGET_S`` (20 ms) of wall time even if it has not caught up, so one
tick never blocks the event loop for long; the shortfall is reported as
``lag_s`` and made up in later ticks. The sleep after a tick is the rest of the
50 ms period (at least 5 ms), so the cadence stays 50 ms.
Batch: the same task runs the engine as fast as possible in 20 ms slices,
yielding to the event loop between slices.

Registry rules: at most 4 active (created/running/paused) sandbox runs, a
sandbox run expires after 15 min without any API access, at most one active
stage run; finished runs are kept (for summaries) until they expire.

Stage runs are capped at speed 4 (the projector run must stay smooth).
Garbage collection: a full (generation 2) collection over a run's many live
objects took 55-65 ms and was the cause of the occasional long tick. While at
least one realtime run is running, the loop calls ``gc.freeze()`` every 200
ticks (10 s), which moves the objects that exist then out of the collector's
view, so later collections stay short; when the last realtime loop exits it
calls ``gc.unfreeze()`` so finished engines are collected normally.

SSE: ``Run.snapshot_text()`` serialises the snapshot at most once per 100 ms
of wall time and shares the text across every stream of that run.
"""

from __future__ import annotations

import asyncio
from collections import deque
import gc
import json
import secrets
import time
from time import perf_counter
from typing import Any, Optional

from server.twin.config import SANDBOX_MAX_REQUESTS, TwinConfig
from server.twin.engine import INF, TwinEngine

TICK_S = 0.05
TICK_BUDGET_S = 0.02            # at most 40 % of each 50 ms period goes to the engine
BATCH_SLICE_S = 0.02
SANDBOX_MAX_ACTIVE = 4
SANDBOX_IDLE_S = 15 * 60
STAGE_IDLE_S = 60 * 60
MAX_STORED = 32
SPEED_MIN, SPEED_MAX = 0.25, 8.0
STAGE_SPEED_MAX = 4.0
STEP_MAX_S = 60.0
GC_FREEZE_EVERY = 200           # ticks (10 s of wall time at 50 ms)
SNAP_SHARE_S = 0.1
HUMANS_MAX = 300
_realtime_loops = 0
idle_clock = time.monotonic     # idle-expiry clock; tests inject a fake one
ACTIVE = ("created", "running", "paused")


class RunError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class Run:
    def __init__(self, run_id: str, kind: str, owner: Optional[str], cfg: TwinConfig, clock: str,
                 engine: TwinEngine):
        self.id = run_id
        self.kind = kind
        self.owner = owner
        self.cfg = cfg
        self.clock = clock
        self.engine = engine
        self.state = "created"
        self.speed = 1.0
        self.created_wall = time.time()
        self.last_access = idle_clock()
        self.task: Optional[asyncio.Task] = None
        self.sim_anchor = 0.0
        self.wall_anchor = 0.0
        self.lag_s = 0.0
        self.ticks: deque[float] = deque(maxlen=20_000)
        self.tick_n = 0
        self.tick_sum = 0.0
        self.tick_max = 0.0
        self.error: Optional[str] = None
        self.label: Optional[str] = None
        self.challenge: Optional[str] = None      # challenge id when started from a challenge
        self.design: Optional[str] = None         # start | reference | custom
        self.verdict: Optional[dict[str, Any]] = None
        # phones (stage runs): ticket id -> rid, user id -> ticket id, per-user join buckets
        self.tickets: dict[str, int] = {}
        self.user_ticket: dict[str, str] = {}
        self.join_buckets: dict[str, list[float]] = {}
        self._snap_wall = -1.0
        self._snap_text = ""
        self._snap_frame = b""
        self.snap_serialisations = 0
        self.snap_ms: deque[float] = deque(maxlen=5000)

    # ----------------------------------------------------------------- info
    def touch(self) -> None:
        self.last_access = idle_clock()

    def idle_limit(self) -> float:
        return SANDBOX_IDLE_S if self.kind == "sandbox" else STAGE_IDLE_S

    def expired(self) -> bool:
        return idle_clock() - self.last_access > self.idle_limit()

    def tick_stats(self) -> dict[str, Any]:
        return {"n": self.tick_n, "mean_ms": round(1000 * self.tick_sum / self.tick_n, 3) if self.tick_n else None,
                "max_ms": round(1000 * self.tick_max, 3) if self.tick_n else None}

    def clock_info(self) -> dict[str, Any]:
        return {"run_id": self.id, "state": self.state, "kind": self.kind, "mode": self.clock,
                "speed": self.speed, "lag_s": round(self.lag_s, 3), "ticks": self.tick_stats(),
                **({"error": self.error} if self.error else {})}

    # ------------------------------------------------------------- control
    def control(self, action: str, value: Optional[float]) -> dict[str, Any]:
        st = self.state
        if action == "speed":
            if value is None or not (SPEED_MIN <= value <= SPEED_MAX):
                raise RunError(422, f"speed must be between {SPEED_MIN} and {SPEED_MAX}")
            if self.kind == "stage" and value > STAGE_SPEED_MAX:
                raise RunError(422, f"stage runs are capped at speed {STAGE_SPEED_MAX:g}")
            if st not in ACTIVE:
                raise RunError(409, f"run is {st}")
            self._reanchor()
            self.speed = float(value)
        elif action == "start":
            if st != "created":
                raise RunError(409, f"cannot start a run that is {st}")
            self._go()
        elif action == "pause":
            if st != "running":
                raise RunError(409, f"cannot pause a run that is {st}")
            self.state = "paused"
        elif action == "resume":
            if st != "paused":
                raise RunError(409, f"cannot resume a run that is {st}")
            self._go()
        elif action == "stop":
            if st not in ACTIVE:
                raise RunError(409, f"cannot stop a run that is {st}")
            self.state = "stopped"
            self.stop()
        elif action == "step":
            dt = 1.0 if value is None else float(value)
            if not (0 < dt <= STEP_MAX_S):
                raise RunError(422, f"step must be in (0, {STEP_MAX_S}] sim seconds")
            if st not in ("created", "paused"):
                raise RunError(409, f"can only step a created or paused run (run is {st})")
            self.state = "paused"
            if self.engine.run_until(self.engine.now + dt):
                self.state = "finished"
        else:  # pragma: no cover - guarded by the API schema
            raise RunError(422, f"unknown action {action!r}")
        return self.clock_info()

    def _reanchor(self) -> None:
        self.sim_anchor = self.engine.now
        self.wall_anchor = asyncio.get_running_loop().time() if self.task else 0.0

    def _go(self) -> None:
        self.state = "running"
        loop = asyncio.get_running_loop()
        self.sim_anchor = self.engine.now
        self.wall_anchor = loop.time()
        if self.task is None or self.task.done():
            self.task = loop.create_task(self._loop(), name=f"twin-{self.id}")

    def snapshot_text(self) -> str:
        """The snapshot as compact JSON, serialised once per 100 ms and shared by all streams."""
        now = time.monotonic()
        if now - self._snap_wall >= SNAP_SHARE_S or not self._snap_text:
            t0 = perf_counter()
            self._snap_text = json.dumps(self.engine.snapshot(self.clock_info()), separators=(",", ":"))
            self._snap_frame = f"event: snapshot\ndata: {self._snap_text}\n\n".encode()
            self.snap_ms.append(1000 * (perf_counter() - t0))
            self._snap_wall = now
            self.snap_serialisations += 1
        return self._snap_text

    def snapshot_frame(self) -> bytes:
        """The snapshot as one ready-to-send SSE frame (bytes), shared by every stream of this run."""
        self.snapshot_text()
        return self._snap_frame

    def perf(self) -> dict[str, Any]:
        """Tick and snapshot cost (for the load test): mean, p99 and max in milliseconds."""
        def stats(xs: list[float]) -> dict[str, Any]:
            if not xs:
                return {"n": 0, "mean_ms": None, "p99_ms": None, "max_ms": None}
            ys = sorted(xs)
            return {"n": len(ys), "mean_ms": round(sum(ys) / len(ys), 3),
                    "p99_ms": round(ys[min(len(ys) - 1, int(0.99 * len(ys)))], 3), "max_ms": round(ys[-1], 3)}
        return {"ticks": stats([1000 * t for t in self.ticks]), "snapshot": stats(list(self.snap_ms)),
                "snapshot_bytes": len(self._snap_text), "serialisations": self.snap_serialisations,
                "lag_s": round(self.lag_s, 3), "speed": self.speed, "state": self.state,
                "sim_t": round(self.engine.now, 3), "humans": len(self.engine.humans)}

    async def _loop(self) -> None:
        global _realtime_loops
        loop = asyncio.get_running_loop()
        eng = self.engine
        realtime = self.clock == "realtime"
        if realtime:
            _realtime_loops += 1
        try:
            while self.state in ("running", "paused"):
                if self.expired():
                    self.state = "expired"
                    break
                if self.state == "running":
                    t0 = perf_counter()
                    if self.clock == "batch":
                        done = eng.run_until(INF, budget_s=BATCH_SLICE_S)
                    else:
                        target = self.sim_anchor + (loop.time() - self.wall_anchor) * self.speed
                        done = eng.run_until(target, budget_s=TICK_BUDGET_S)
                        self.lag_s = max(0.0, target - eng.now) if not done else 0.0
                    dt = perf_counter() - t0
                    self.tick_n += 1
                    self.tick_sum += dt
                    self.tick_max = max(self.tick_max, dt)
                    self.ticks.append(dt)
                    if realtime and self.tick_n % GC_FREEZE_EVERY == 0:
                        gc.freeze()
                    if done:
                        self.state = "finished"
                        break
                    await asyncio.sleep(0 if self.clock == "batch" else max(0.005, TICK_S - dt))
                else:
                    await asyncio.sleep(TICK_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - surfaced through the API
            self.state = "failed"
            self.error = repr(exc)
        finally:
            if realtime:
                _realtime_loops -= 1
                if _realtime_loops <= 0:
                    _realtime_loops = 0
                    gc.unfreeze()

    def stop(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()


class Registry:
    def __init__(self) -> None:
        self.runs: dict[str, Run] = {}

    def purge(self) -> None:
        for rid, r in list(self.runs.items()):
            if r.expired():
                r.stop()
                del self.runs[rid]
        finished = [r for r in self.runs.values() if r.state not in ACTIVE]
        finished.sort(key=lambda r: r.last_access)
        while len(self.runs) > MAX_STORED and finished:
            r = finished.pop(0)
            self.runs.pop(r.id, None)

    def latest_stage(self) -> Optional[Run]:
        """The active stage run, else the most recently created stage run still stored."""
        self.purge()
        stages = [r for r in self.runs.values() if r.kind == "stage"]
        if not stages:
            return None
        live = [r for r in stages if r.state in ACTIVE]
        return max(live or stages, key=lambda r: r.created_wall)

    def active(self, kind: str) -> list[Run]:
        return [r for r in self.runs.values() if r.kind == kind and r.state in ACTIVE]

    def check_capacity(self, kind: str) -> None:
        self.purge()
        if kind == "sandbox" and len(self.active("sandbox")) >= SANDBOX_MAX_ACTIVE:
            raise RunError(429, f"at most {SANDBOX_MAX_ACTIVE} sandbox runs at a time; try later")
        if kind == "stage" and self.active("stage"):
            raise RunError(409, "a stage run is already active")

    def add(self, kind: str, owner: Optional[str], cfg: TwinConfig, clock: str, engine: TwinEngine) -> Run:
        self.check_capacity(kind)                      # re-check after the engine was built
        if kind == "sandbox" and len(engine.arrivals) > SANDBOX_MAX_REQUESTS:
            raise RunError(422, f"sandbox runs are limited to {SANDBOX_MAX_REQUESTS} requests")
        run = Run("tw_" + secrets.token_hex(6), kind, owner, cfg, clock, engine)
        self.runs[run.id] = run
        return run

    def get(self, run_id: str) -> Run:
        self.purge()
        r = self.runs.get(run_id)
        if r is None:
            raise RunError(404, "unknown run")
        r.touch()
        return r

    async def reset(self) -> None:
        for r in self.runs.values():
            r.stop()
        self.runs.clear()


REGISTRY = Registry()
