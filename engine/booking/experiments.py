"""Shootout and sensitivity experiments for the booking DES (P2c.3)."""

from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path
from typing import Any, Optional, Sequence

import pandas as pd

from engine.booking.cli import (
    DEFAULT_CAPACITY,
    DEFAULT_REQUESTS,
    _load_window_slice,
)
from engine.booking.model import STRATEGIES, BookingConfig, requests_from_dataframe
from engine.booking.sim import simulate_booking
from engine.booking.sweep import (
    compute_eligible_reject_rate,
    compute_kappa_for_rho,
    default_base_config,
)

SHOOTOUT_RHOS: tuple[float, ...] = (0.3, 0.7, 1.0, 2.0, 5.0)
SENSITIVITY_STRATEGIES: tuple[str, ...] = (
    "virtual_queue",
    "payment_queue",
    "leaky_bucket",
)
DEADLINE_MULTIPLIERS: tuple[Optional[float], ...] = (None, 20.0, 10.0, 5.0)
LEAK_K_MULTIPLIERS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)


def _run_strategy_point(
    win_df: pd.DataFrame,
    cfg: BookingConfig,
    rho_analytic: float,
) -> dict[str, Any]:
    reqs = requests_from_dataframe(win_df, cfg)
    res = simulate_booking(reqs, cfg)
    metrics = dict(res.metrics)
    metrics["rho_analytic"] = float(rho_analytic)
    metrics["kappa"] = float(cfg.kappa)
    metrics["eligible_reject_rate"] = compute_eligible_reject_rate(res)
    return metrics


def run_shootout(
    base_config: Optional[BookingConfig] = None,
    rhos: Sequence[float] = SHOOTOUT_RHOS,
    *,
    hotel: str = "City Hotel",
    room_type: str = "A",
    window_days: int = 7,
    scarcity: float = 2.0,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
) -> dict[str, Any]:
    """Run all 5 strategies across shootout rho points with full metrics and queue_len_series."""
    win_df, start_day, end_day, paying_demand_s, default_seats, _, _ = _load_window_slice(
        hotel=hotel,
        room_type=room_type,
        window_days=window_days,
        scarcity=scarcity,
        window_start_day=None,
        requests_path=requests_path,
        capacity_path=capacity_path,
    )
    cfg_base = (
        base_config
        if base_config is not None
        else default_base_config(
            hotel=hotel,
            room_type=room_type,
            window_days=window_days,
            scarcity=scarcity,
            requests_path=requests_path,
            capacity_path=capacity_path,
        )
    )
    if base_config is None:
        cfg_base = replace(cfg_base, seats=default_seats)

    window_real_seconds = float(window_days) * 86400.0
    num_requests = int(len(win_df))
    by_rho: dict[str, dict[str, Any]] = {}

    for rho in rhos:
        rho_f = float(rho)
        kappa = compute_kappa_for_rho(
            rho=rho_f,
            gateways=cfg_base.gateways,
            window_real_seconds=window_real_seconds,
            num_requests=num_requests,
            pay_mean_s=cfg_base.pay_mean_s,
        )
        strat_results: dict[str, Any] = {}
        for strat in STRATEGIES:
            pt_cfg = replace(cfg_base, strategy=strat, kappa=kappa)
            strat_results[strat] = _run_strategy_point(win_df, pt_cfg, rho_f)
        by_rho[f"{rho_f:g}"] = {
            "rho_analytic": rho_f,
            "kappa": float(kappa),
            "strategies": strat_results,
        }

    return {
        "hotel": hotel,
        "room_type": room_type,
        "window_days": int(window_days),
        "window_created_day_start": int(start_day),
        "window_created_day_end": int(end_day),
        "demand_R": num_requests,
        "paying_demand_S": int(paying_demand_s),
        "seats_C": int(cfg_base.seats),
        "gateways_G": int(cfg_base.gateways),
        "rhos": [float(r) for r in rhos],
        "by_rho": by_rho,
    }


def _compact_sensitivity_row(metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "success_rate": float(metrics["success_rate"]),
        "fill_ratio": float(metrics["fill_ratio"]),
        "time_to_fill_s": metrics["time_to_fill_s"],
        "eligible_reject_rate": float(metrics["eligible_reject_rate"]),
        "reject_rate": float(metrics["reject_rate"]),
        "timeout_rate": float(metrics["timeout_rate"]),
        "timed_out": int(metrics["timed_out"]),
        "confirmed": int(metrics["confirmed"]),
        "wait_s": dict(metrics["wait_s"]),
        "queue_len_mean": float(metrics["queue_len_mean"]),
        "max_queue": int(metrics["max_queue"]),
        "jain_customer_type_success": float(metrics["jain_customer_type_success"]),
    }


def run_sensitivities(
    base_config: Optional[BookingConfig] = None,
    *,
    rho: float = 2.0,
    hotel: str = "City Hotel",
    room_type: str = "A",
    window_days: int = 7,
    scarcity: float = 2.0,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
) -> dict[str, Any]:
    """Run (a) pay_deadline_s, (b) leak_k, and (c) top-5 Non-Refund-heavy window sensitivities."""
    win_df, start_day, end_day, _, default_seats, _, win_info = _load_window_slice(
        hotel=hotel,
        room_type=room_type,
        window_days=window_days,
        scarcity=scarcity,
        window_start_day=None,
        requests_path=requests_path,
        capacity_path=capacity_path,
    )
    cfg_base = (
        base_config
        if base_config is not None
        else default_base_config(
            hotel=hotel,
            room_type=room_type,
            window_days=window_days,
            scarcity=scarcity,
            requests_path=requests_path,
            capacity_path=capacity_path,
        )
    )
    if base_config is None:
        cfg_base = replace(cfg_base, seats=default_seats)

    window_real_seconds = float(window_days) * 86400.0
    num_requests = int(len(win_df))
    kappa_rho = compute_kappa_for_rho(
        rho=rho,
        gateways=cfg_base.gateways,
        window_real_seconds=window_real_seconds,
        num_requests=num_requests,
        pay_mean_s=cfg_base.pay_mean_s,
    )

    # (a) pay_deadline_s in {None, 20x, 10x, 5x} * pay_mean_s
    pay_deadline_rows: list[dict[str, Any]] = []
    for mult in DEADLINE_MULTIPLIERS:
        deadline = None if mult is None else float(mult * cfg_base.pay_mean_s)
        strat_map: dict[str, Any] = {}
        for strat in SENSITIVITY_STRATEGIES:
            pt_cfg = replace(
                cfg_base,
                strategy=strat,
                kappa=kappa_rho,
                pay_deadline_s=deadline,
            )
            strat_map[strat] = _compact_sensitivity_row(
                _run_strategy_point(win_df, pt_cfg, rho)
            )
        pay_deadline_rows.append(
            {
                "multiplier": mult,
                "pay_deadline_s": deadline,
                "strategies": strat_map,
            }
        )

    # (b) leak_k in {0.5x, 1x, 2x, 4x} of default
    default_leak_k = (
        int(cfg_base.leak_k)
        if cfg_base.leak_k is not None
        else max(1, math.ceil(cfg_base.seats / 20))
    )
    leak_k_rows: list[dict[str, Any]] = []
    for mult in LEAK_K_MULTIPLIERS:
        lk = max(1, int(round(default_leak_k * mult)))
        strat_map = {}
        for strat in SENSITIVITY_STRATEGIES:
            pt_cfg = replace(
                cfg_base,
                strategy=strat,
                kappa=kappa_rho,
                leak_k=lk,
            )
            strat_map[strat] = _compact_sensitivity_row(
                _run_strategy_point(win_df, pt_cfg, rho)
            )
        leak_k_rows.append(
            {
                "multiplier": float(mult),
                "leak_k": lk,
                "strategies": strat_map,
            }
        )

    # (c) top-5 creation windows from the window table (all 5 strategies)
    df_all = pd.read_parquet(requests_path)
    sub = df_all[(df_all["hotel"] == hotel) & (df_all["room_type"] == room_type)]
    top5_rows: list[dict[str, Any]] = []
    for w in win_info["top_windows"]:
        w_start = int(w["start_day"])
        w_end = int(w["end_day"])
        w_df = sub[(sub["created_day"] >= w_start) & (sub["created_day"] <= w_end)]
        w_r = int(len(w_df))
        w_s = int((w_df["is_canceled"] == 0).sum())
        w_seats = int(math.ceil(w_s / scarcity)) if w_s > 0 else 0
        w_leak_k = max(1, math.ceil(w_seats / 20)) if w_seats > 0 else 1
        w_kappa = compute_kappa_for_rho(
            rho=rho,
            gateways=cfg_base.gateways,
            window_real_seconds=window_real_seconds,
            num_requests=w_r,
            pay_mean_s=cfg_base.pay_mean_s,
        )
        strat_map = {}
        for strat in STRATEGIES:
            pt_cfg = replace(
                cfg_base,
                strategy=strat,
                seats=w_seats,
                leak_k=w_leak_k,
                kappa=w_kappa,
            )
            m = _run_strategy_point(w_df, pt_cfg, rho)
            strat_map[strat] = {
                "success_rate": float(m["success_rate"]),
                "fill_ratio": float(m["fill_ratio"]),
                "time_to_fill_s": m["time_to_fill_s"],
                "eligible_reject_rate": float(m["eligible_reject_rate"]),
                "confirmed": int(m["confirmed"]),
                "wait_p99_s": float(m["wait_s"]["p99"]),
            }
        top5_rows.append(
            {
                "window": f"{w_start}..{w_end}",
                "start_day": w_start,
                "end_day": w_end,
                "R": w_r,
                "S": w_s,
                "seats_C": w_seats,
                "cancel_rate": float(w["cancel_rate"]),
                "qualifies": bool(w["qualifies"]),
                "deposit_type_mix": dict(w.get("deposit_type_mix", {})),
                "kappa": float(w_kappa),
                "strategies": strat_map,
            }
        )

    return {
        "rho": float(rho),
        "default_window": f"{start_day}..{end_day}",
        "default_leak_k": default_leak_k,
        "leak_dt_s": float(cfg_base.leak_dt_s),
        "pay_mean_s": float(cfg_base.pay_mean_s),
        "pay_deadline_s": pay_deadline_rows,
        "leak_k": leak_k_rows,
        "top5_windows": top5_rows,
    }
