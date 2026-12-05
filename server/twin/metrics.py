"""Twin metrics: 1 s sim-time buckets per node plus global counters.

Per node and bucket: arrivals, completions, drops by reason, queue length
(at the bucket's end), utilisation (busy-time integral / capacity) and
latency samples. Global per bucket: offered calls, successful calls,
confirmed bookings and call errors by reason. ``window(10)`` merges the last
ten buckets (the rolling 10 s window).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import numpy as np

MAX_LAT_PER_BUCKET = 2000
MAX_LAT_TOTAL = 250_000
MAX_BUCKETS = 7200


class NodeBucket:
    __slots__ = ("arrivals", "completions", "drops", "lat", "queue", "util")

    def __init__(self) -> None:
        self.arrivals = 0
        self.completions = 0
        self.drops: dict[str, int] = {}
        self.lat: list[float] = []
        self.queue = 0
        self.util = 0.0


class GlobalBucket:
    __slots__ = ("offered", "ok_calls", "confirmed", "errors", "sessions")

    def __init__(self) -> None:
        self.offered = 0
        self.ok_calls = 0
        self.confirmed = 0
        self.errors: dict[str, int] = {}
        self.sessions = 0


class NodeTotals:
    __slots__ = ("arrivals", "completions", "drops", "lat")

    def __init__(self) -> None:
        self.arrivals = 0
        self.completions = 0
        self.drops: dict[str, int] = {}
        self.lat: list[float] = []


def pcts(xs: list[float]) -> dict[str, Optional[float]]:
    if not xs:
        return {"p50": None, "p95": None, "p99": None, "n": 0}
    p50, p95, p99 = np.percentile(np.asarray(xs, dtype=np.float64), [50.0, 95.0, 99.0])
    return {"p50": float(p50), "p95": float(p95), "p99": float(p99), "n": len(xs)}


class Metrics:
    def __init__(self, nodes: list[str]):
        self.nodes = list(nodes)
        self.t_bucket = 0                      # index of the open bucket
        self.cur = {n: NodeBucket() for n in self.nodes}
        self.gcur = GlobalBucket()
        self.closed: list[tuple[int, dict[str, NodeBucket], GlobalBucket]] = []
        self.tot = {n: NodeTotals() for n in self.nodes}
        self.g_offered = 0
        self.g_ok = 0
        self.g_confirmed = 0
        self.g_errors: dict[str, int] = {}
        # closers fill queue/util of the open bucket at its end: name -> fn(t_end) -> (queue, util)
        self.probes: dict[str, Callable[[float], tuple[int, float]]] = {}

    # ---------------------------------------------------------------- record
    def arrive(self, node: str) -> None:
        self.cur[node].arrivals += 1
        self.tot[node].arrivals += 1

    def complete(self, node: str, latency: Optional[float] = None) -> None:
        b = self.cur[node]
        b.completions += 1
        t = self.tot[node]
        t.completions += 1
        if latency is not None:
            if len(b.lat) < MAX_LAT_PER_BUCKET:
                b.lat.append(latency)
            if len(t.lat) < MAX_LAT_TOTAL:
                t.lat.append(latency)

    def drop(self, node: str, reason: str) -> None:
        d = self.cur[node].drops
        d[reason] = d.get(reason, 0) + 1
        d = self.tot[node].drops
        d[reason] = d.get(reason, 0) + 1

    def offered(self) -> None:
        self.gcur.offered += 1
        self.g_offered += 1

    def call_result(self, reason: Optional[str]) -> None:
        if reason is None:
            self.gcur.ok_calls += 1
            self.g_ok += 1
        else:
            self.gcur.errors[reason] = self.gcur.errors.get(reason, 0) + 1
            self.g_errors[reason] = self.g_errors.get(reason, 0) + 1

    def confirmed(self) -> None:
        self.gcur.confirmed += 1
        self.g_confirmed += 1

    # ---------------------------------------------------------------- buckets
    def advance(self, now: float) -> None:
        """Close every bucket that ended at or before ``now``."""
        while now >= self.t_bucket + 1:
            t_end = float(self.t_bucket + 1)
            for name, probe in self.probes.items():
                q, u = probe(t_end)
                b = self.cur[name]
                b.queue, b.util = q, u
            self.closed.append((self.t_bucket, self.cur, self.gcur))
            if len(self.closed) > MAX_BUCKETS:
                del self.closed[0]
            self.t_bucket += 1
            self.cur = {n: NodeBucket() for n in self.nodes}
            self.gcur = GlobalBucket()

    def window(self, k: int = 10) -> dict[str, Any]:
        """Merge the last ``k`` closed buckets (the rolling window)."""
        rows = self.closed[-k:]
        span = max(1, len(rows))
        nodes: dict[str, Any] = {}
        for n in self.nodes:
            arr = comp = 0
            drops: dict[str, int] = {}
            lat: list[float] = []
            for _, nb, _ in rows:
                b = nb[n]
                arr += b.arrivals
                comp += b.completions
                for r, c in b.drops.items():
                    drops[r] = drops.get(r, 0) + c
                lat.extend(b.lat)
            last = rows[-1][1][n] if rows else None
            nodes[n] = {"arrivals_per_s": arr / span, "completions_per_s": comp / span,
                        "drops": drops, "queue": last.queue if last else 0,
                        "util": round(last.util, 4) if last else 0.0, **_rounded(pcts(lat))}
        off = sum(g.offered for _, _, g in rows)
        ok = sum(g.ok_calls for _, _, g in rows)
        conf = sum(g.confirmed for _, _, g in rows)
        errs: dict[str, int] = {}
        for _, _, g in rows:
            for r, c in g.errors.items():
                errs[r] = errs.get(r, 0) + c
        n_calls = ok + sum(errs.values())
        return {"span_s": span, "nodes": nodes, "offered_rps": off / span,
                "goodput_calls_per_s": ok / span, "goodput_bookings_per_s": conf / span,
                "error_pct": {r: round(100.0 * c / n_calls, 3) for r, c in sorted(errs.items())}
                if n_calls else {}}

    def series(self) -> dict[str, list[Any]]:
        """Per-second global series over every closed bucket (for summaries and plots)."""
        return {
            "t": [t for t, _, _ in self.closed],
            "offered": [g.offered for _, _, g in self.closed],
            "ok_calls": [g.ok_calls for _, _, g in self.closed],
            "confirmed": [g.confirmed for _, _, g in self.closed],
            "errors": [dict(sorted(g.errors.items())) for _, _, g in self.closed],
        }

    def node_series(self, node: str, field: str) -> list[Any]:
        return [getattr(nb[node], field) for _, nb, _ in self.closed]


def _rounded(d: dict[str, Any]) -> dict[str, Any]:
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in d.items()}
