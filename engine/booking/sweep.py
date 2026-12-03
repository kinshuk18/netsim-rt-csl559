"""Load surge sweep and phase-transition detection for the booking DES."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Optional, Sequence

from kneed import KneeLocator
import numpy as np
import pandas as pd
from scipy.ndimage import gaussian_filter1d

from engine.booking.cli import (
    DEFAULT_CAPACITY,
    DEFAULT_REQUESTS,
    _load_window_slice,
)
from engine.booking.model import (
    BookingConfig,
    BookingSimResult,
    STRATEGIES,
    requests_from_dataframe,
)
from engine.booking.sim import simulate_booking

DEFAULT_RHO_GRID: list[float] = (
    np.logspace(np.log10(0.1), np.log10(20.0), 24).astype(float).tolist()
)


def default_slo_wait_s(pay_mean_s: float) -> float:
    """Default wait SLO threshold: 10 * pay_mean_s (configurable)."""
    return 10.0 * float(pay_mean_s)


def default_base_config(
    *,
    hotel: str = "City Hotel",
    room_type: str = "A",
    window_days: int = 7,
    scarcity: float = 2.0,
    gateways: int = 8,
    pay_mean_s: float = 1.0,
    pay_cv: float = 0.5,
    kappa: float = 2000.0,
    hold_timeout_s: Optional[float] = 30.0,
    pay_slots: Optional[int] = None,
    pay_deadline_s: Optional[float] = None,
    seed: int = 42,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
) -> BookingConfig:
    """Build the default BookingConfig matched to the default creation window."""
    _, _, _, _, seats, _, _ = _load_window_slice(
        hotel=hotel,
        room_type=room_type,
        window_days=window_days,
        scarcity=scarcity,
        window_start_day=None,
        requests_path=requests_path,
        capacity_path=capacity_path,
    )
    window_seconds = (window_days * 86400.0) / float(kappa)
    return BookingConfig(
        strategy="virtual_queue",
        seats=seats,
        gateways=gateways,
        pay_mean_s=pay_mean_s,
        pay_cv=pay_cv,
        kappa=kappa,
        leak_k=None,
        leak_dt_s=window_seconds / 40.0,
        hold_timeout_s=hold_timeout_s,
        pay_slots=pay_slots,
        pay_deadline_s=pay_deadline_s,
        seed=seed,
    )


def compute_kappa_for_rho(
    rho: float,
    gateways: int,
    window_real_seconds: float,
    num_requests: int,
    pay_mean_s: float,
) -> float:
    """Derive time-compression kappa = rho * G * window_real_seconds / (R * pay_mean_s)."""
    if num_requests <= 0:
        raise ValueError(f"num_requests must be > 0, got {num_requests}")
    return float(
        float(rho) * float(gateways) * float(window_real_seconds)
        / (float(num_requests) * float(pay_mean_s))
    )


def compute_eligible_reject_rate(res: BookingSimResult) -> float:
    """(rejected_busy + timed_out) / requests arriving before time_to_fill_s (all if unfilled)."""
    ttf = res.metrics.get("time_to_fill_s")
    if ttf is None:
        eligible = res.records
    else:
        eligible = [
            rec for rec in res.records
            if (rec.t_arrive - res.t_first_arrive) < ttf
        ]
    if not eligible:
        return 0.0
    rejected_or_timed_out = sum(
        1 for rec in eligible if rec.outcome in ("rejected_busy", "timed_out")
    )
    return float(rejected_or_timed_out / len(eligible))


def _detect_knee(
    x_rho: np.ndarray,
    y_p99: np.ndarray,
    points: list[dict[str, Any]],
) -> dict[str, Any]:
    """Detect convex-increasing knee on wait_p99 vs rho without forcing knee <= breaking."""
    if len(x_rho) < 3 or float(np.ptp(y_p99)) <= 1e-12:
        return {
            "rho": None,
            "reason": "wait_p99 is constant across rho_grid; no convex increasing knee",
        }
    try:
        kl = KneeLocator(
            x_rho, y_p99, curve="convex", direction="increasing", S=1.0
        )
        knee_x = kl.knee
    except Exception as exc:
        return {"rho": None, "reason": f"KneeLocator failed: {exc}"}

    if knee_x is None:
        return {
            "rho": None,
            "reason": "KneeLocator returned None for convex increasing wait_p99 vs rho",
        }
    idx = int(np.argmin(np.abs(x_rho - float(knee_x))))
    if (
        idx == 0
        or idx == len(x_rho) - 1
        or bool(np.isclose(float(knee_x), float(x_rho[0]), rtol=1e-9, atol=1e-12))
        or bool(np.isclose(float(knee_x), float(x_rho[-1]), rtol=1e-9, atol=1e-12))
    ):
        return {
            "rho": None,
            "knee_status": "undefined",
            "reason": "boundary artifact: wait_p99 saturates after sell-out; no interior convex knee",
        }
    pt = points[idx]
    return {
        "rho": pt["rho_analytic"],
        "wait_p99_s": pt["wait_s"]["p99"],
        "kappa": pt["kappa"],
        "reason": "KneeLocator(convex, increasing) on wait_p99 vs rho_analytic",
    }


def _detect_inflection(
    x_rho: np.ndarray,
    y_p99: np.ndarray,
    points: list[dict[str, Any]],
) -> dict[str, Any]:
    """Detect sign change in second derivative of smoothed wait_p99 vs rho."""
    if len(x_rho) < 5 or float(np.ptp(y_p99)) <= 1e-12:
        return {
            "rho": None,
            "reason": "wait_p99 is constant across rho_grid; no inflection point",
        }
    y_smooth = gaussian_filter1d(y_p99, sigma=1.2)
    d2 = np.gradient(np.gradient(y_smooth, x_rho), x_rho)
    crossings = [i for i in range(len(d2) - 1) if d2[i] * d2[i + 1] < 0.0]
    if not crossings:
        return {
            "rho": None,
            "reason": "no second-derivative sign change on smoothed wait_p99 curve",
        }
    i = crossings[0]
    denom = float(d2[i + 1] - d2[i])
    x_cross = float(x_rho[i] - d2[i] * (x_rho[i + 1] - x_rho[i]) / denom) if denom != 0.0 else float(x_rho[i])
    idx = i if abs(float(x_rho[i]) - x_cross) <= abs(float(x_rho[i + 1]) - x_cross) else (i + 1)
    pt = points[idx]
    return {
        "rho": pt["rho_analytic"],
        "wait_p99_s": pt["wait_s"]["p99"],
        "kappa": pt["kappa"],
        "reason": "second-derivative sign change on gaussian-smoothed wait_p99 curve",
    }


def _detect_breaking(
    points: list[dict[str, Any]],
    slo_wait_s: float,
) -> dict[str, Any]:
    """Lowest rho where wait_p99 > slo_wait_s OR eligible_reject_rate > 0.05."""
    for pt in points:
        wait_breach = pt["wait_s"]["p99"] > slo_wait_s
        rej_breach = pt["eligible_reject_rate"] > 0.05
        if wait_breach or rej_breach:
            if wait_breach and rej_breach:
                reason = "wait_p99 > slo_wait_s and eligible_reject_rate > 0.05"
            elif wait_breach:
                reason = "wait_p99 > slo_wait_s"
            else:
                reason = "eligible_reject_rate > 0.05"
            return {
                "rho": pt["rho_analytic"],
                "wait_p99_s": pt["wait_s"]["p99"],
                "eligible_reject_rate": pt["eligible_reject_rate"],
                "kappa": pt["kappa"],
                "reason": reason,
            }
    return {
        "rho": None,
        "reason": f"neither wait_p99 > {slo_wait_s:.2f}s nor eligible_reject_rate > 0.05",
    }


def _extract_point_metrics(
    res: BookingSimResult,
    rho_analytic: float,
    kappa: float,
    lam_analytic: float,
) -> dict[str, Any]:
    m = res.metrics
    return {
        "rho_analytic": float(rho_analytic),
        "kappa": float(kappa),
        "lam_analytic": float(lam_analytic),
        "eligible_reject_rate": compute_eligible_reject_rate(res),
        "wait_s": dict(m["wait_s"]),
        "time_to_fill_s": m["time_to_fill_s"],
        "fill_ratio": float(m["fill_ratio"]),
        "queue_len_mean": float(m["queue_len_mean"]),
        "max_queue": int(m["max_queue"]),
        "jain_customer_type_success": float(m["jain_customer_type_success"]),
        "success_rate": float(m["success_rate"]),
        "confirmed": int(m["confirmed"]),
        "rejected_busy": int(m["rejected_busy"]),
        "rejected_sold_out": int(m["rejected_sold_out"]),
        "timed_out": int(m["timed_out"]),
    }


def surge_sweep(
    base_config: Optional[BookingConfig],
    strategy: str,
    rho_grid: Optional[Sequence[float]] = None,
    *,
    win_df: Optional[pd.DataFrame] = None,
    hotel: str = "City Hotel",
    room_type: str = "A",
    window_days: int = 7,
    scarcity: float = 2.0,
    window_start_day: Optional[int] = None,
    slo_wait_s: Optional[float] = None,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
) -> dict[str, Any]:
    """Run an offered-load sweep over rho_grid for a single booking strategy."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown booking strategy '{strategy}'.")

    if win_df is None:
        win_df, start_day, end_day, paying_demand_s, default_seats, _, _ = _load_window_slice(
            hotel=hotel,
            room_type=room_type,
            window_days=window_days,
            scarcity=scarcity,
            window_start_day=window_start_day,
            requests_path=requests_path,
            capacity_path=capacity_path,
        )
    else:
        start_day = int(win_df["created_day"].min()) if not win_df.empty else 0
        end_day = int(win_df["created_day"].max()) if not win_df.empty else 0
        paying_demand_s = int((win_df["is_canceled"] == 0).sum()) if not win_df.empty else 0
        default_seats = base_config.seats if base_config is not None else 0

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

    eff_slo_wait_s = (
        default_slo_wait_s(cfg_base.pay_mean_s)
        if slo_wait_s is None
        else float(slo_wait_s)
    )
    rhos = sorted(float(r) for r in (DEFAULT_RHO_GRID if rho_grid is None else rho_grid))
    window_real_seconds = float(window_days) * 86400.0
    num_requests = int(len(win_df))

    points: list[dict[str, Any]] = []
    for rho in rhos:
        kappa = compute_kappa_for_rho(
            rho=rho,
            gateways=cfg_base.gateways,
            window_real_seconds=window_real_seconds,
            num_requests=num_requests,
            pay_mean_s=cfg_base.pay_mean_s,
        )
        lam_analytic = (num_requests / window_real_seconds) * kappa
        rho_analytic = (lam_analytic * cfg_base.pay_mean_s) / float(cfg_base.gateways)
        pt_cfg = replace(cfg_base, strategy=strategy, kappa=kappa)
        reqs = requests_from_dataframe(win_df, pt_cfg)
        res = simulate_booking(reqs, pt_cfg)
        points.append(_extract_point_metrics(res, rho_analytic, kappa, lam_analytic))

    x_rho = np.asarray([pt["rho_analytic"] for pt in points], dtype=np.float64)
    y_p99 = np.asarray([pt["wait_s"]["p99"] for pt in points], dtype=np.float64)

    return {
        "strategy": strategy,
        "hotel": hotel,
        "room_type": room_type,
        "window_days": int(window_days),
        "window_created_day_start": int(start_day),
        "window_created_day_end": int(end_day),
        "demand_R": num_requests,
        "paying_demand_S": int(paying_demand_s),
        "seats_C": int(cfg_base.seats),
        "gateways_G": int(cfg_base.gateways),
        "pay_mean_s": float(cfg_base.pay_mean_s),
        "pay_cv": float(cfg_base.pay_cv),
        "leak_k": int(cfg_base.leak_k) if cfg_base.leak_k is not None else None,
        "leak_dt_s": float(cfg_base.leak_dt_s),
        "slo_wait_s": float(eff_slo_wait_s),
        "points": points,
        "detections": {
            "knee": _detect_knee(x_rho, y_p99, points),
            "inflection": _detect_inflection(x_rho, y_p99, points),
            "breaking": _detect_breaking(points, eff_slo_wait_s),
        },
    }


def surge_sweep_all(
    base_config: Optional[BookingConfig] = None,
    rho_grid: Optional[Sequence[float]] = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run surge_sweep for all 5 strategies."""
    cfg_base = base_config if base_config is not None else default_base_config()
    strategies_out = {
        strat: surge_sweep(cfg_base, strat, rho_grid, **kwargs)
        for strat in STRATEGIES
    }
    return {
        "rho_grid": [float(r) for r in (DEFAULT_RHO_GRID if rho_grid is None else rho_grid)],
        "slo_wait_s": float(
            kwargs.get("slo_wait_s")
            if kwargs.get("slo_wait_s") is not None
            else default_slo_wait_s(cfg_base.pay_mean_s)
        ),
        "strategies": strategies_out,
    }
