"""BookSim Twin scenarios: inventory races, server kill, retry storm, shedding, LB.

Tests 4-8 of the P1a spec.
"""

from __future__ import annotations

from pathlib import Path
import random

import pytest

from server.live.core import lognormal_sample
from server.twin.config import TwinConfig
from server.twin.engine import TwinEngine
from server.twin.trace import Arrival

PARQUET_PATH = Path("data/processed/hotel_requests.parquet")


def poisson(lam: float, T: float, seed: int, sessions: bool = True) -> list[Arrival]:
    r = random.Random(seed)
    t = 0.0
    out = []
    i = 0
    while True:
        t += r.expovariate(lam)
        if t > T:
            return out
        pay_s = lognormal_sample(r, 1.0, 0.5) if sessions else 1.0
        out.append(Arrival(i, t, True, pay_s, f"u{i}"))
        i += 1


# -------------------------------------------------------- 4. inventory races
CONTENDED = {"traffic": {"source": "peak_day", "surge": 10}, "gateway": {"G": 64},
             "admission": {"mode": "st1"}, "app": {"servers": 4}}


def _run(inv: str) -> dict:
    cfg = TwinConfig.model_validate({**CONTENDED, "inventory": {"mode": inv}})
    return TwinEngine(cfg).run_batch()


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_inventory_none_oversells_under_contention() -> None:
    s = _run("none")
    inv = s["invariants"]
    assert inv["oversell"] > 0 and inv["double_booking"] > 0, inv
    assert s["confirmed"] > s["seats"]


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
@pytest.mark.parametrize("inv", ["actor", "cas", "row_lock"])
def test_inventory_safe_modes_have_no_violations(inv: str) -> None:
    s = _run(inv)
    assert all(v == 0 for v in s["invariants"].values()), s["invariants"]
    assert 0 < s["confirmed"] <= s["seats"]
    assert s["db"]["bookings_persisted"] == s["confirmed"]
    if inv == "cas":
        assert s["db"]["cas_conflicts"] > 0                    # contention really happened
    if inv == "row_lock":
        assert s["db"]["lock_waits"] > 0


# ---------------------------------------------------------- 5. kill a server
@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_kill_server_fails_over_without_breaking_the_sale() -> None:
    kill_t = 30.5
    cfg = TwinConfig.model_validate({"chaos": [{"at_s": kill_t, "action": "kill_server", "args": {"i": 0}}]})
    e = TwinEngine(cfg)
    s = e.run_batch()
    # errors only until the health check removes the dead server
    # (2 missed checks at a 2 s interval, plus at most one interval of phase)
    down = [t for t, errs in zip(s["series"]["t"], s["series"]["errors"]) if errs.get("server_down")]
    assert down, "the kill must be visible to clients"
    assert min(down) >= int(kill_t) and max(down) <= kill_t + 3 * 2.0
    assert not s["nodes"]["app0"]["alive"]
    assert e.healthy == [False, True]                            # the LB took app0 out of rotation
    assert s["confirmed"] == s["seats"]                          # the sale still sells out
    assert all(v == 0 for v in s["invariants"].values()), s["invariants"]
    assert s["db"]["bookings_persisted"] == s["confirmed"]


# ------------------------------------------------------------ 6. retry storm
STORM_T, OUT_AT, OUT_FOR = 200.0, 60, 20


def _storm(retry: str, breaker: str, seed: int) -> tuple[float, list[int]]:
    """Closed loop of 40 payment sessions in front of a 12-slot provider, 6 arrivals/s.

    Returns (mean bookings/s in the 20 s before the outage, bookings per second after it).
    """
    cfg = TwinConfig.model_validate({
        "sale": {"seats": 5000}, "admission": {"mode": "st1"},
        "gateway": {"G": 40, "provider_slots": 12, "retry": retry, "breaker": breaker},
        "chaos": [{"at_s": OUT_AT, "action": "gateway_outage", "args": {"duration_s": OUT_FOR}}]})
    s = TwinEngine(cfg, arrivals=poisson(6.0, STORM_T, seed)).run_batch()
    g = s["series"]["confirmed"]
    pre = sum(g[OUT_AT - 20:OUT_AT]) / 20
    assert all(v == 0 for v in s["invariants"].values()), s["invariants"]
    return pre, g[OUT_AT + OUT_FOR:OUT_AT + OUT_FOR + 60]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_retry_storm_immediate_retries_stay_down(seed: int) -> None:
    pre, post = _storm("immediate", "off", seed)
    assert pre > 3.0
    assert sum(post[:20]) == 0, post[:20]                 # metastable: no goodput 20 s after recovery


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_retry_storm_jitter_and_breaker_recover(seed: int) -> None:
    pre, post = _storm("exp_jitter", "on", seed)
    first = next(i for i, x in enumerate(post) if x >= 0.8 * pre)
    assert first <= 15, post[:20]
    tail = post[20:60]
    assert sum(tail) / len(tail) >= 0.8 * pre


# ------------------------------------------------------------- 7. shedding
def test_load_shedding_raises_goodput_at_twice_capacity() -> None:
    # 2 servers x 4 workers x 50/s = 400 calls/s; offer 800/s for 60 s. A deep queue
    # (K = 4096) lets waits pass the 5 s client timeout, so most finished work is wasted.
    arr = poisson(800.0, 60.0, 3, sessions=False)
    good = {}
    for shed in ("off", "on"):
        cfg = TwinConfig.model_validate({"app": {"servers": 2, "slots": 4, "queue_cap": 4096, "shedding": shed},
                                         "client": {"poll_interval_s": 0}})
        s = TwinEngine(cfg, arrivals=arr, workload="calls").run_batch()
        good[shed] = s["calls"]["ok"]
        if shed == "on":
            assert s["calls"]["errors"].get("shed", 0) > 0
    assert good["on"] >= 1.5 * good["off"], good


# ---------------------------------------------------------- 8. p2c vs rr
def test_p2c_avoids_the_slow_server_round_robin_does_not() -> None:
    arr = poisson(240.0, 60.0, 5, sessions=False)
    res = {}
    for alg in ("round_robin", "p2c"):
        cfg = TwinConfig.model_validate({"app": {"servers": 4, "slots": 4, "queue_cap": 100_000,
                                                 "speed_factors": [3, 1, 1, 1]},
                                         "lb": {"algorithm": alg}, "client": {"poll_interval_s": 0}})
        res[alg] = TwinEngine(cfg, arrivals=arr, workload="calls").run_batch()
    rr, p2c = res["round_robin"], res["p2c"]
    assert rr["nodes"]["app0"]["max_queue"] > 2 * max(1, p2c["nodes"]["app0"]["max_queue"])
    assert p2c["nodes"]["clients"]["latency_s"]["p99"] < rr["nodes"]["clients"]["latency_s"]["p99"]
    assert p2c["nodes"]["app0"]["served"] < rr["nodes"]["app0"]["served"]   # slow server gets less work
