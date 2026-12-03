"""Invariant and property tests for the booking discrete-event simulator."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from engine.booking.cli import run_cli, run_compare, select_peak_window
from engine.booking.model import (
    BookingConfig,
    BookingRequest,
    STRATEGIES,
    TERMINAL_OUTCOMES,
    requests_from_dataframe,
    sample_lognormal_durations,
)
from engine.booking.sim import simulate_booking

PARQUET_PATH = Path("data/processed/hotel_requests.parquet")
CAPACITY_PATH = Path("data/processed/hotel_capacity.json")

VALID_CUSTOM_CODE = """
def select_next(queue, now, state):
    # Pick the repeated guest or highest adr if any, else head of queue.
    best_idx = 0
    best_key = (-1, -1.0)
    for i, item in enumerate(queue):
        key = (int(item["is_repeated_guest"]), float(item["adr"]))
        if key > best_key:
            best_key = key
            best_idx = i
    return best_idx
"""

ESCAPE_CUSTOM_CODE = """
import os
def select_next(queue, now, state):
    return 0
"""


def _assert_booking_invariants(
    requests: list[BookingRequest],
    cfg: BookingConfig,
    custom_code: str | None = None,
) -> None:
    res1 = simulate_booking(requests, cfg, custom_code=custom_code)
    res2 = simulate_booking(requests, cfg, custom_code=custom_code)

    # 1. confirmed <= seats
    assert 0 <= res1.confirmed <= cfg.seats

    # 2. no confirmation when is_canceled == 1
    for rec in res1.records:
        if rec.is_canceled == 1:
            assert rec.outcome != "confirmed"

    # 3. exactly one terminal outcome per req_id
    assert len(res1.records) == len(requests)
    expected_ids = [r.req_id for r in requests]
    observed_ids = [rec.req_id for rec in res1.records]
    assert sorted(observed_ids) == sorted(expected_ids)
    assert len(set(observed_ids)) == len(expected_ids)
    for rec in res1.records:
        assert rec.outcome in TERMINAL_OUTCOMES
        assert rec.wait_s >= 0.0
        assert rec.t_end >= rec.t_arrive

    # 4. held seats never < 0 or > seats
    assert 0 <= res1.min_held_seats <= res1.max_held_seats <= cfg.seats
    assert 0 <= res1.max_occupied_seats <= cfg.seats

    # 5. payment_queue ends with confirmed == seats whenever >= seats successful requests exist
    n_successful = sum(1 for r in requests if r.pay_success)
    no_timeouts = all(rec.outcome != "timed_out" for rec in res1.records)
    if cfg.strategy == "payment_queue" and n_successful >= cfg.seats and no_timeouts:
        assert res1.confirmed == cfg.seats

    # 5b. P2b.3/P2b.4 strategy-specific bounds & metrics shape
    if cfg.strategy == "virtual_queue":
        assert res1.max_concurrent_payments <= cfg.gateways
    if cfg.strategy == "payment_queue":
        eff_slots = cfg.seats if cfg.pay_slots is None else cfg.pay_slots
        assert res1.max_payment_sessions <= eff_slots
    if cfg.strategy == "leaky_bucket":
        assert res1.leak_invariant_ok
    assert len(res1.metrics["queue_len_series"]) == 100
    assert res1.metrics["queue_len_mean"] >= 0.0
    assert 0.0 <= res1.metrics["fill_ratio"] <= 1.0

    # 6. deterministic for a fixed seed
    sig1 = [
        (r.req_id, r.t_arrive, r.t_pay_start, r.t_end, r.outcome, r.wait_s)
        for r in res1.records
    ]
    sig2 = [
        (r.req_id, r.t_arrive, r.t_pay_start, r.t_end, r.outcome, r.wait_s)
        for r in res2.records
    ]
    assert sig1 == sig2
    assert res1.metrics == res2.metrics


def _make_synthetic_requests(
    n: int = 120,
    seed: int = 123,
    cancel_prob: float = 0.4,
    pay_mean_s: float = 0.8,
    pay_cv: float = 0.4,
) -> list[BookingRequest]:
    rng = np.random.default_rng(seed)
    durations = sample_lognormal_durations(n, pay_mean_s, pay_cv, rng)
    reqs: list[BookingRequest] = []
    cohorts = ("Transient", "Transient-Party", "Contract", "Group")
    for i in range(n):
        canceled = int(rng.random() < cancel_prob)
        # Create bursty arrivals across 3 bursts
        t_arr = float((i // 40) * 10.0 + (i % 40) * 0.05)
        reqs.append(
            BookingRequest(
                req_id=1000 + i,
                t_arrive=t_arr,
                pay_success=(canceled == 0),
                pay_duration_s=float(durations[i]),
                is_canceled=canceled,
                customer_type=cohorts[i % len(cohorts)],
                is_repeated_guest=int(i % 5 == 0),
                adr=float(80.0 + (i % 7) * 15.0),
            )
        )
    return reqs


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_synthetic_invariants_all_strategies(strategy: str) -> None:
    reqs = _make_synthetic_requests(n=120, seed=77, cancel_prob=0.35)
    # Ensure plenty of successful requests (>= seats)
    assert sum(1 for r in reqs if r.pay_success) >= 20
    cfg = BookingConfig(
        strategy=strategy,
        seats=20,
        gateways=4,
        pay_mean_s=0.8,
        pay_cv=0.4,
        kappa=2000.0,
        leak_k=3,
        leak_dt_s=0.5,
        hold_timeout_s=50.0,
        seed=77,
        custom_code=VALID_CUSTOM_CODE if strategy == "custom" else None,
    )
    _assert_booking_invariants(reqs, cfg)


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_synthetic_all_canceled_yields_zero_confirmed(strategy: str) -> None:
    reqs = _make_synthetic_requests(n=40, seed=99, cancel_prob=1.0)
    assert all(r.is_canceled == 1 for r in reqs)
    cfg = BookingConfig(
        strategy=strategy,
        seats=10,
        gateways=3,
        pay_mean_s=0.5,
        pay_cv=0.2,
        hold_timeout_s=30.0,
        seed=99,
        custom_code=VALID_CUSTOM_CODE if strategy == "custom" else None,
    )
    res = simulate_booking(reqs, cfg)
    assert res.confirmed == 0
    _assert_booking_invariants(reqs, cfg)


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_synthetic_hold_timeout_expires_cleanly(strategy: str) -> None:
    reqs = _make_synthetic_requests(n=30, seed=11, cancel_prob=0.0, pay_mean_s=2.0, pay_cv=0.0)
    cfg = BookingConfig(
        strategy=strategy,
        seats=10,
        gateways=3,
        pay_mean_s=2.0,
        pay_cv=0.0,
        leak_k=2,
        leak_dt_s=0.2,
        hold_timeout_s=0.25,
        seed=11,
        custom_code=VALID_CUSTOM_CODE if strategy == "custom" else None,
    )
    res = simulate_booking(reqs, cfg)
    assert res.confirmed == 0
    assert res.metrics["timed_out"] > 0
    _assert_booking_invariants(reqs, cfg)


@pytest.mark.skipif(
    not (PARQUET_PATH.exists() and CAPACITY_PATH.exists()),
    reason="hotel_requests.parquet or hotel_capacity.json is absent",
)
@pytest.mark.parametrize("strategy", STRATEGIES)
def test_real_trace_slice_invariants_all_strategies(strategy: str) -> None:
    df = pd.read_parquet(PARQUET_PATH)
    cap = json.loads(CAPACITY_PATH.read_text(encoding="utf-8"))
    seats = int(cap["City Hotel"]["A"])
    sub = df[(df["hotel"] == "City Hotel") & (df["room_type"] == "A")]

    # Test both peak creation week (480..486) and sell-out creation week (741..747)
    start_peak, end_peak = select_peak_window(sub, window_days=7)
    for start_d, end_d in ((start_peak, end_peak), (741, 747)):
        win = sub[(sub["created_day"] >= start_d) & (sub["created_day"] <= end_d)]
        cfg = BookingConfig(
            strategy=strategy,
            seats=seats,
            gateways=8,
            pay_mean_s=1.0,
            pay_cv=0.5,
            kappa=2000.0,
            leak_k=4,
            leak_dt_s=1.0,
            hold_timeout_s=60.0,
            seed=42,
            custom_code=VALID_CUSTOM_CODE if strategy == "custom" else None,
        )
        reqs = requests_from_dataframe(win, cfg)
        _assert_booking_invariants(reqs, cfg)


def test_custom_escape_falls_back_to_fcfs() -> None:
    reqs = _make_synthetic_requests(n=50, seed=19, cancel_prob=0.3)
    cfg_vq = BookingConfig(
        strategy="virtual_queue",
        seats=12,
        gateways=4,
        pay_mean_s=0.8,
        pay_cv=0.3,
        hold_timeout_s=30.0,
        seed=19,
    )
    cfg_custom = BookingConfig(
        strategy="custom",
        seats=12,
        gateways=4,
        pay_mean_s=0.8,
        pay_cv=0.3,
        hold_timeout_s=30.0,
        seed=19,
        custom_code=ESCAPE_CUSTOM_CODE,
    )
    res_vq = simulate_booking(reqs, cfg_vq)
    res_custom = simulate_booking(reqs, cfg_custom)
    assert res_custom.custom_status == "fallback"
    assert [
        (r.req_id, r.outcome, r.t_pay_start, r.t_end) for r in res_custom.records
    ] == [
        (r.req_id, r.outcome, r.t_pay_start, r.t_end) for r in res_vq.records
    ]


def test_time_mapping_even_spacing_per_day() -> None:
    df = pd.DataFrame(
        [
            {"req_id": 10, "created_day": 5, "is_canceled": 0, "customer_type": "Transient"},
            {"req_id": 11, "created_day": 5, "is_canceled": 1, "customer_type": "Contract"},
            {"req_id": 12, "created_day": 5, "is_canceled": 0, "customer_type": "Transient"},
            {"req_id": 13, "created_day": 5, "is_canceled": 0, "customer_type": "Group"},
            {"req_id": 14, "created_day": 6, "is_canceled": 0, "customer_type": "Transient"},
        ]
    )
    cfg = BookingConfig(strategy="virtual_queue", seats=5, kappa=2000.0, seed=7)
    reqs = requests_from_dataframe(df, cfg)
    day_s = 86400.0 / 2000.0
    assert [r.req_id for r in reqs] == [10, 11, 12, 13, 14]
    expected_t = [
        (5.0 + 0.0 / 4.0) * day_s,
        (5.0 + 1.0 / 4.0) * day_s,
        (5.0 + 2.0 / 4.0) * day_s,
        (5.0 + 3.0 / 4.0) * day_s,
        (6.0 + 0.0 / 1.0) * day_s,
    ]
    assert [r.t_arrive for r in reqs] == pytest.approx(expected_t)


@pytest.mark.skipif(
    not (PARQUET_PATH.exists() and CAPACITY_PATH.exists()),
    reason="hotel_requests.parquet or hotel_capacity.json is absent",
)
def test_cli_runner_metrics_shape() -> None:
    demand_r, seats_c, r_over_c, metrics = run_cli(
        strategy="payment_queue",
        hotel="City Hotel",
        room_type="A",
        window_days=7,
        kappa=2000.0,
    )
    assert demand_r > 0
    assert seats_c == math.ceil(metrics["paying_demand_S"] / 2.0)
    assert metrics["capacity_proxy"] == 217
    assert r_over_c == pytest.approx(demand_r / seats_c)
    for key in (
        "success_rate",
        "fill_ratio",
        "sell_out_time_s",
        "time_to_fill_s",
        "time_to_first_confirm_s",
        "wait_s",
        "max_queue",
        "queue_len_mean",
        "queue_len_series",
        "max_concurrent_payments",
        "pay_fail_rate",
        "reject_rate",
        "timeout_rate",
        "time_to_decision_rejected_s",
        "seat_utilization",
        "jain_customer_type_success",
        "cohort_success_by_is_repeated_guest",
    ):
        assert key in metrics
    assert set(metrics["wait_s"].keys()) == {"p50", "p95", "p99"}
    assert set(metrics["time_to_decision_rejected_s"].keys()) == {"mean", "p95"}
    assert len(metrics["queue_len_series"]) == 100


def test_virtual_queue_concurrent_payments_bounded_by_gateways() -> None:
    reqs = _make_synthetic_requests(n=80, seed=5, cancel_prob=0.25, pay_mean_s=1.0, pay_cv=0.3)
    cfg = BookingConfig(
        strategy="virtual_queue",
        seats=30,
        gateways=4,
        pay_mean_s=1.0,
        pay_cv=0.3,
        seed=5,
    )
    res = simulate_booking(reqs, cfg)
    assert res.max_concurrent_payments <= cfg.gateways
    assert res.metrics["max_concurrent_payments"] == res.max_concurrent_payments
    _assert_booking_invariants(reqs, cfg)


def test_payment_queue_sessions_bounded_by_pay_slots_and_deadline() -> None:
    reqs = _make_synthetic_requests(n=60, seed=21, cancel_prob=0.2, pay_mean_s=1.5, pay_cv=0.0)
    cfg = BookingConfig(
        strategy="payment_queue",
        seats=12,
        gateways=2,
        pay_slots=5,
        pay_deadline_s=2.0,
        hold_timeout_s=None,
        pay_mean_s=1.5,
        pay_cv=0.0,
        seed=21,
    )
    res = simulate_booking(reqs, cfg)
    assert res.max_payment_sessions <= 5
    assert res.max_concurrent_payments <= 2
    assert res.metrics["timed_out"] > 0
    _assert_booking_invariants(reqs, cfg)


def test_leaky_bucket_cumulative_release_invariant() -> None:
    reqs = _make_synthetic_requests(n=100, seed=31, cancel_prob=0.3, pay_mean_s=0.4, pay_cv=0.2)
    cfg = BookingConfig(
        strategy="leaky_bucket",
        seats=20,
        gateways=6,
        leak_k=3,
        leak_dt_s=1.0,
        pay_mean_s=0.4,
        pay_cv=0.2,
        seed=31,
    )
    res = simulate_booking(reqs, cfg)
    assert res.leak_invariant_ok
    assert res.released_seats <= cfg.seats
    # Verify released(t) envelope at arrival/end timestamps from records
    t0 = res.t_first_arrive
    for rec in res.records:
        if rec.outcome == "confirmed":
            t_rel = max(0.0, rec.t_end - t0)
            released_t = min(cfg.seats, cfg.leak_k * (1 + math.floor((t_rel + 1e-12) / cfg.leak_dt_s)))
            confirmed_by_t = sum(1 for r in res.records if r.outcome == "confirmed" and r.t_end <= rec.t_end + 1e-12)
            assert confirmed_by_t <= released_t
    _assert_booking_invariants(reqs, cfg)


@pytest.mark.skipif(
    not (PARQUET_PATH.exists() and CAPACITY_PATH.exists()),
    reason="hotel_requests.parquet or hotel_capacity.json is absent",
)
def test_compare_default_scenario_reaches_high_fill_ratio() -> None:
    demand_r, seats_c, r_over_c, rows = run_compare(
        hotel="City Hotel",
        room_type="A",
        window_days=7,
        scarcity=2.0,
        kappa=2000.0,
    )
    assert demand_r > seats_c > 0
    assert r_over_c > 1.0
    assert [row["strategy"] for row in rows] == list(STRATEGIES)
    assert any(row["fill_ratio"] > 0.9 for row in rows)
    for row in rows:
        if row["strategy"] == "virtual_queue":
            assert row["max_concurrent_payments"] <= 8
        assert len(row["queue_len_series"]) == 100
