"""BookSim Twin engine: determinism, reduction to the DES, queueing theory.

Tests 1-3 of the P1a spec.
"""

from __future__ import annotations

import math
from pathlib import Path
import random

import pytest

from engine.booking.sim import simulate_booking
from scripts.replay_live import build_requests, load_trace
from server.live.core import DES_OUTCOME, SaleParams
from server.live.virtual import des_config_for
from server.twin.config import TwinConfig
from server.twin.engine import TwinEngine
from server.twin.trace import Arrival

PARQUET_PATH = Path("data/processed/hotel_requests.parquet")

# Every infrastructure effect switched off: one server with unlimited workers and
# zero service time, no network hops, no polls, no DB latency, no retries, no
# breaker and a gateway timeout far above any payment latency. What is left is
# the sale itself, which must then behave exactly like the DES.
IDEAL = {"app": {"servers": 1, "slots": 100_000, "queue_cap": 1_000_000, "service_mean_ms": 0,
                 "request_timeout_s": 3600, "shedding": "off"},
         "edge": {"rate_limiter": "off"}, "inventory": {"mode": "actor"},
         "gateway": {"retry": "none", "breaker": "off", "timeout_s": 600},
         "db": {"write_mean_ms": 0, "read_mean_ms": 0},
         "client": {"hop_ms": 0, "poll_interval_s": 0}}


def _strip(summary: dict) -> dict:
    return {k: v for k, v in summary.items() if k not in ("events",)}


def poisson_calls(lam: float, n: int, seed: int) -> list[Arrival]:
    r = random.Random(seed)
    t = 0.0
    out = []
    for i in range(n):
        t += r.expovariate(lam)
        out.append(Arrival(i, t, True, 1.0, f"u{i}"))
    return out


# ------------------------------------------------------------- 1. determinism
@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_determinism_same_seed_same_run_and_chunking_does_not_matter() -> None:
    cfg = TwinConfig.model_validate({
        "traffic": {"surge": 2}, "gateway": {"retry": "exp_jitter", "breaker": "on"},
        "lb": {"algorithm": "p2c"},
        "chaos": [{"at_s": 20, "action": "gateway_outage", "args": {"duration_s": 5}},
                  {"at_s": 30, "action": "kill_server", "args": {"i": 1}},
                  {"at_s": 40, "action": "restore_server", "args": {"i": 1}}]})
    a = TwinEngine(cfg).run_batch()
    b = TwinEngine(cfg).run_batch()
    assert _strip(a) == _strip(b)

    # realtime-style: many small, uneven run_until steps give the same run
    e = TwinEngine(cfg)
    r = random.Random(1)
    t = 0.0
    while not e.run_until(t):
        t += r.uniform(0.01, 0.4)
    assert _strip(e.summary()) == _strip(a)

    other = TwinConfig.model_validate({**cfg.model_dump(), "traffic": {"surge": 2, "seed": 7}})
    assert TwinEngine(other).run_batch()["series"] != a["series"]


# --------------------------------------------------------- 2. reduction to DES
@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
@pytest.mark.parametrize("adm,mode", [("none", "baseline_race"), ("st1", "virtual_queue"),
                                      ("st2", "payment_queue"), ("st3", "leaky_bucket")])
def test_reduces_to_des_on_peak_day(adm: str, mode: str) -> None:
    df, info = load_trace("peak_day")
    reqs, kappa = build_requests(df, info, 150.0, 1.0, 0.5, 42)
    seats = math.ceil(info["paying"] / 2)
    p = SaleParams(mode=mode, seats=seats, gateways=8, hold_timeout_s=10.0, max_attempts=1,
                   pay_mean_s=1.0, pay_cv=0.5, leak_k=max(1, math.ceil(seats / 20)),
                   leak_dt_s=150 / 40, seed=42)
    des = simulate_booking(reqs, des_config_for(p, kappa=kappa))
    e = TwinEngine(TwinConfig.model_validate({**IDEAL, "admission": {"mode": adm}}))
    s = e.run_batch()

    des_out = {r.req_id: r.outcome for r in des.records}
    twin_out = {int(tid[1:]): DES_OUTCOME.get(t.outcome, t.outcome) for tid, t in e.core.tickets.items()}
    assert set(twin_out) == set(des_out)
    diff = {k: (des_out[k], twin_out[k]) for k in des_out if des_out[k] != twin_out[k]}
    assert not diff, f"{len(diff)} differing outcomes, e.g. {list(diff.items())[:5]}"

    dm = des.metrics
    assert s["confirmed"] == dm["confirmed"]
    if dm["sell_out_time_s"] is None:
        assert s["sold_out_t_s"] is None
    else:
        # both measured from the first arrival
        assert s["sold_out_t_s"] == pytest.approx(dm["sell_out_time_s"], abs=1e-6)
    for q in ("p50", "p95", "p99"):
        assert s["wait_s"][q] == pytest.approx(dm["wait_s"][q], abs=1e-6)
    assert all(v == 0 for v in s["invariants"].values()), s["invariants"]


# -------------------------------------------------------- 3. queueing theory
def _erlang_c(c: int, a: float) -> float:
    s = sum(a ** k / math.factorial(k) for k in range(c))
    top = a ** c / math.factorial(c) * c / (c - a)
    return top / (s + top)


@pytest.mark.parametrize("c,lam", [(1, 25.0), (4, 120.0)])
def test_queueing_mm1_erlang_c_and_little(c: int, lam: float) -> None:
    mu = 50.0                                            # service mean 20 ms, exponential
    cfg = TwinConfig.model_validate({
        "client": {"hop_ms": 0, "poll_interval_s": 0},
        "app": {"servers": 1, "slots": c, "queue_cap": 1_000_000, "request_timeout_s": 3600,
                "service_dist": "exponential", "service_mean_ms": 1000.0 / mu}})
    s = TwinEngine(cfg, arrivals=poisson_calls(lam, 100_000, 7), workload="calls").run_batch()
    a0 = s["nodes"]["app0"]
    a = lam / mu
    wq = (a / c) / (mu - lam) if c == 1 else _erlang_c(c, a) / (c * mu - lam)
    assert a0["mean_wait_s"] == pytest.approx(wq, rel=0.05)
    assert a0["mean_sojourn_s"] == pytest.approx(wq + 1 / mu, rel=0.05)
    # Little: time-average number in system = throughput x mean sojourn
    assert a0["L_time_avg"] == pytest.approx(a0["throughput_per_s"] * a0["mean_sojourn_s"], rel=0.05)
    assert a0["utilisation"] == pytest.approx(a / c, rel=0.05)
    assert s["calls"]["errors"] == {}
