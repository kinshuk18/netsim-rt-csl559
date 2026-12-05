"""Real-trace arrivals for the twin, through the live replay's own loaders.

``scripts/replay_live.load_trace`` selects the rows (peak_day: City Hotel room A,
the busiest creation day; default_window: the Simulator Lab's 7-day window via
``engine.booking.cli._load_window_slice``) and ``build_requests`` maps them to
time with ``engine.booking.model.requests_from_dataframe``: requests sharing a
creation day are spaced evenly inside that day and ``kappa`` makes the whole
trace last ``compress_s`` seconds. Payment latencies are sampled there with the
DES's own generator and seed, so the twin's first payment attempt has exactly
the latency the DES gives the same request.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import math
from typing import Any

from server.twin.config import TwinConfig


@dataclass(slots=True)
class Arrival:
    rid: int            # real dataset req_id
    t: float            # seconds since the first arrival
    pay_ok: bool        # real outcome: is_canceled == 0
    pay_s: float        # modelled first-attempt payment latency (DES sample)
    user: str


@lru_cache(maxsize=4)
def _load(source: str) -> tuple[Any, dict[str, Any]]:
    from scripts.replay_live import load_trace

    return load_trace(source)


def load_arrivals(cfg: TwinConfig) -> tuple[list[Arrival], dict[str, Any]]:
    from scripts.replay_live import build_requests

    df, info = _load(cfg.traffic.source)
    compress_s = cfg.traffic.compress_s
    reqs, kappa = build_requests(df, info, compress_s, cfg.gateway.latency_mean_s,
                                 cfg.gateway.latency_cv, cfg.traffic.seed)
    reqs.sort(key=lambda r: (r.t_arrive, r.req_id))      # same order as replay and run_virtual
    if cfg.traffic.max_requests is not None:
        reqs = reqs[: cfg.traffic.max_requests]
    t0 = reqs[0].t_arrive if reqs else 0.0
    arrivals = [Arrival(rid=int(r.req_id), t=r.t_arrive - t0, pay_ok=bool(r.pay_success),
                        pay_s=float(r.pay_duration_s), user=f"replay-{r.req_id}") for r in reqs]
    paying = sum(1 for a in arrivals if a.pay_ok)
    meta = {k: v for k, v in info.items() if isinstance(v, (int, float, str))}
    meta.update({"n": len(arrivals), "paying": paying, "kappa": float(kappa),
                 "compress_s": compress_s, "surge": cfg.traffic.surge,
                 "default_seats": max(1, math.ceil(paying / 2.0))})
    return arrivals, meta
