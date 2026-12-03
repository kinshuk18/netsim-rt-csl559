"""Closed-form M/G/1 Pollaczek-Khinchine verification for the booking DES.

NOTE: Synthetic Poisson arrivals and lognormal service durations are strictly
confined to this pytest verification module and never used in application data.
"""

from __future__ import annotations

import numpy as np
import pytest

from engine.booking.model import (
    BookingConfig,
    BookingRequest,
    sample_lognormal_durations,
)
from engine.booking.sim import simulate_booking


def _run_mg1_check(rho: float, n_requests: int = 60_000, pay_mean_s: float = 1.0, pay_cv: float = 0.8, seed: int = 42) -> tuple[float, float]:
    """Simulate an M/G/1 queue via virtual_queue and return (sim_mean_wait, pk_wq)."""
    rng = np.random.default_rng(seed)
    lam = rho / pay_mean_s
    inter_arrivals = rng.exponential(1.0 / lam, size=n_requests)
    t_arrives = np.cumsum(inter_arrivals)
    durations = sample_lognormal_durations(n_requests, pay_mean_s, pay_cv, rng)

    requests = [
        BookingRequest(
            req_id=i,
            t_arrive=float(t_arrives[i]),
            pay_success=True,
            pay_duration_s=float(durations[i]),
            is_canceled=0,
        )
        for i in range(n_requests)
    ]

    cfg = BookingConfig(
        strategy="virtual_queue",
        seats=n_requests + 10_000,
        gateways=1,
        pay_mean_s=pay_mean_s,
        pay_cv=pay_cv,
        hold_timeout_s=None,
        seed=seed,
    )
    res = simulate_booking(requests, cfg)
    assert res.confirmed == n_requests
    assert all(rec.outcome == "confirmed" for rec in res.records)

    sim_mean_wait = float(np.mean([rec.wait_s for rec in res.records]))
    e_s2 = (pay_mean_s ** 2) * (1.0 + pay_cv ** 2)
    pk_wq = (lam * e_s2) / (2.0 * (1.0 - rho))
    return sim_mean_wait, pk_wq


@pytest.mark.parametrize(
    ("rho", "seed"),
    [
        (0.7, 42),
        (0.5, 43),
    ],
)
def test_booking_mg1_pollaczek_khinchine(rho: float, seed: int) -> None:
    """Simulated mean wait matches Pollaczek-Khinchine Wq within 10% for >= 50k arrivals."""
    sim_wait, pk_wq = _run_mg1_check(rho=rho, n_requests=60_000, pay_mean_s=1.0, pay_cv=0.8, seed=seed)
    rel_err = abs(sim_wait - pk_wq) / pk_wq
    assert rel_err <= 0.10, (
        f"rho={rho}: sim_wait={sim_wait:.4f}s vs PK Wq={pk_wq:.4f}s (rel_err={rel_err:.4%})"
    )
