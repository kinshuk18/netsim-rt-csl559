"""CLI for running booking reservation DES strategies on processed hotel traces."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from engine.booking.model import BookingConfig, STRATEGIES, requests_from_dataframe
from engine.booking.sim import simulate_booking

DEFAULT_REQUESTS = Path("data/processed/hotel_requests.parquet")
DEFAULT_CAPACITY = Path("data/processed/hotel_capacity.json")


def select_peak_window(df: pd.DataFrame, window_days: int) -> tuple[int, int]:
    """Return ``(start_day, end_day)`` (inclusive) of the densest ``window_days`` slice."""
    if df.empty:
        raise ValueError("Cannot select window from empty DataFrame.")
    if window_days < 1:
        raise ValueError(f"window_days must be >= 1, got {window_days}")

    min_day = int(df["created_day"].min())
    max_day = int(df["created_day"].max())
    if max_day - min_day + 1 <= window_days:
        return min_day, min_day + window_days - 1

    counts = df.groupby("created_day").size()
    dense = pd.Series(0, index=range(min_day, max_day + 1), dtype="int64")
    dense.update(counts)
    roll = dense.rolling(window=window_days, min_periods=window_days).sum().dropna()
    max_val = int(roll.max())

    # Prefer the earliest window achieving max_val whose start_day has at least one arrival.
    candidates = [int(end_d) - window_days + 1 for end_d, val in roll.items() if int(val) == max_val]
    for start_d in candidates:
        if int(dense.loc[start_d]) > 0:
            return start_d, start_d + window_days - 1
    best_start = candidates[0]
    return best_start, best_start + window_days - 1


def run_cli(
    *,
    strategy: str,
    hotel: str,
    room_type: str,
    window_days: int = 7,
    kappa: float = 2000.0,
    gateways: int = 8,
    pay_mean_s: float = 1.0,
    pay_cv: float = 0.5,
    leak_k: int = 4,
    leak_dt_s: float = 1.0,
    hold_timeout_s: Optional[float] = 30.0,
    seed: int = 42,
    window_start_day: Optional[int] = None,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
    custom_code: Optional[str] = None,
) -> tuple[int, int, float, dict[str, Any]]:
    """Load the trace slice, run the booking DES, and return summary counts and metrics."""
    df = pd.read_parquet(requests_path)
    capacity = json.loads(capacity_path.read_text(encoding="utf-8"))

    if hotel not in capacity:
        raise ValueError(f"Hotel '{hotel}' not found in {capacity_path}.")
    if room_type not in capacity[hotel]:
        raise ValueError(f"Room type '{room_type}' not found for hotel '{hotel}'.")
    seats = int(capacity[hotel][room_type])

    sub = df[(df["hotel"] == hotel) & (df["room_type"] == room_type)]
    if sub.empty:
        raise ValueError(f"No requests found for hotel='{hotel}', room_type='{room_type}'.")

    if window_start_day is None:
        start_day, end_day = select_peak_window(sub, window_days)
    else:
        start_day = int(window_start_day)
        end_day = start_day + window_days - 1

    win_df = sub[(sub["created_day"] >= start_day) & (sub["created_day"] <= end_day)]
    cfg = BookingConfig(
        strategy=strategy,
        seats=seats,
        gateways=gateways,
        pay_mean_s=pay_mean_s,
        pay_cv=pay_cv,
        kappa=kappa,
        leak_k=leak_k,
        leak_dt_s=leak_dt_s,
        hold_timeout_s=hold_timeout_s,
        seed=seed,
        custom_code=custom_code,
    )
    requests = requests_from_dataframe(win_df, cfg)
    res = simulate_booking(requests, cfg)
    demand_r = len(requests)
    r_over_c = (demand_r / seats) if seats > 0 else 0.0

    metrics = dict(res.metrics)
    metrics["hotel"] = hotel
    metrics["room_type"] = room_type
    metrics["window_days"] = window_days
    metrics["window_created_day_start"] = start_day
    metrics["window_created_day_end"] = end_day
    return demand_r, seats, r_over_c, metrics


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run booking DES strategy on a hotel room-type demand window."
    )
    parser.add_argument("--strategy", required=True, choices=list(STRATEGIES))
    parser.add_argument("--hotel", default="City Hotel")
    parser.add_argument("--room-type", default="A")
    parser.add_argument("--window-days", type=int, default=7)
    parser.add_argument("--kappa", type=float, default=2000.0)
    parser.add_argument("--gateways", type=int, default=8)
    parser.add_argument("--pay-mean-s", type=float, default=1.0)
    parser.add_argument("--pay-cv", type=float, default=0.5)
    parser.add_argument("--leak-k", type=int, default=4)
    parser.add_argument("--leak-dt-s", type=float, default=1.0)
    parser.add_argument("--hold-timeout-s", type=float, default=30.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--window-start-day", type=int, default=None)
    parser.add_argument("--requests", type=Path, default=DEFAULT_REQUESTS)
    parser.add_argument("--capacity", type=Path, default=DEFAULT_CAPACITY)
    parser.add_argument("--custom-file", type=Path, default=None)
    args = parser.parse_args()

    custom_code = (
        args.custom_file.read_text(encoding="utf-8")
        if args.custom_file is not None
        else None
    )

    demand_r, seats_c, r_over_c, metrics = run_cli(
        strategy=args.strategy,
        hotel=args.hotel,
        room_type=args.room_type,
        window_days=args.window_days,
        kappa=args.kappa,
        gateways=args.gateways,
        pay_mean_s=args.pay_mean_s,
        pay_cv=args.pay_cv,
        leak_k=args.leak_k,
        leak_dt_s=args.leak_dt_s,
        hold_timeout_s=args.hold_timeout_s,
        seed=args.seed,
        window_start_day=args.window_start_day,
        requests_path=args.requests,
        capacity_path=args.capacity,
        custom_code=custom_code,
    )
    print(f"R={demand_r} C={seats_c} R/C={r_over_c:.4f}")
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
