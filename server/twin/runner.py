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
"""

from __future__ import annotations

import asyncio
from collections import deque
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
STEP_MAX_S = 60.0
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
        self.last_access = time.monotonic()
        self.task: Optional[asyncio.Task] = None
        self.sim_anchor = 0.0
        self.wall_anchor = 0.0
        self.lag_s = 0.0
        self.ticks: deque[float] = deque(maxlen=20_000)
        self.tick_n = 0
        self.tick_sum = 0.0
        self.tick_max = 0.0
        self.error: Optional[str] = None

    # ----------------------------------------------------------------- info
    def touch(self) -> None:
        self.last_access = time.monotonic()

    def idle_limit(self) -> float:
        return SANDBOX_IDLE_S if self.kind == "sandbox" else STAGE_IDLE_S

    def expired(self) -> bool:
        return time.monotonic() - self.last_access > self.idle_limit()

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

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        eng = self.engine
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
