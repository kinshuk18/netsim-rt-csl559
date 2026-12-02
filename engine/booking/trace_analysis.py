#!/usr/bin/env python3
"""Analyze hotel_requests.parquet and hotel_capacity.json into results/trace_analysis.json."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pandas as pd

DEFAULT_REQUESTS = Path("data/processed/hotel_requests.parquet")
DEFAULT_CAPACITY = Path("data/processed/hotel_capacity.json")
DEFAULT_OUTPUT = Path("results/trace_analysis.json")

QUANTILE_POINTS = [
    ("min", 0.0),
    ("p10", 0.10),
    ("p25", 0.25),
    ("p50", 0.50),
    ("p75", 0.75),
    ("p90", 0.90),
    ("p95", 0.95),
    ("p99", 0.99),
    ("max", 1.0),
]


def _quantiles(series: pd.Series) -> dict[str, float]:
    """Return summary quantiles and mean for a non-empty numeric Series."""
    if series.empty:
        return {}
    probs = [q for _, q in QUANTILE_POINTS]
    vals = series.astype(float).quantile(probs)
    out = {name: float(vals.loc[q]) for name, q in QUANTILE_POINTS}
    out["mean"] = float(series.astype(float).mean())
    return out


def _daily_occupancy(hotel_df: pd.DataFrame) -> pd.Series:
    """Compute non-canceled nightly occupancy over min..max arrival_date."""
    active = hotel_df[(hotel_df["is_canceled"] == 0) & (hotel_df["nights"] > 0)]
    arr_idx = pd.date_range(
        hotel_df["arrival_date"].min(),
        hotel_df["arrival_date"].max(),
        freq="D",
    )
    if active.empty:
        return pd.Series(0, index=arr_idx, dtype="int64")

    starts = pd.Series(1, index=active["arrival_date"])
    ends = pd.Series(
        -1,
        index=active["arrival_date"] + pd.to_timedelta(active["nights"], unit="D"),
    )
    deltas = pd.concat([starts, ends]).groupby(level=0).sum().sort_index()
    full_idx = pd.date_range(deltas.index.min(), deltas.index.max(), freq="D")
    occ = deltas.reindex(full_idx, fill_value=0).cumsum()
    return occ.reindex(arr_idx, fill_value=0)


def _group_cancel_rates(hotel_df: pd.DataFrame, col: str) -> dict[str, float]:
    """Return cancellation rate per distinct value of col."""
    grouped = hotel_df.groupby(col, sort=True)["is_canceled"].mean()
    return {str(k): float(v) for k, v in grouped.items()}


def analyze_hotel(hotel_df: pd.DataFrame, room_caps: dict[str, int]) -> dict[str, Any]:
    """Compute all trace diagnostics for a single hotel."""
    created_counts = hotel_df.groupby("created_date").size()
    created_span = pd.date_range(
        hotel_df["created_date"].min(),
        hotel_df["created_date"].max(),
        freq="D",
    )
    daily_req = created_counts.reindex(created_span, fill_value=0)
    req_mean = float(daily_req.mean())
    req_peak = int(daily_req.max())
    active_days = int((daily_req > 0).sum())

    lead_time = (hotel_df["arrival_date"] - hotel_df["created_date"]).dt.days
    pos_wait = hotel_df.loc[hotel_df["wait_days"] > 0, "wait_days"]

    total_capacity = int(sum(room_caps.values()))
    occ_series = _daily_occupancy(hotel_df)
    occ_ratio = occ_series / float(total_capacity)

    return {
        "n_requests": int(len(hotel_df)),
        "total_capacity": total_capacity,
        "requests_per_day": {
            "mean": req_mean,
            "peak": req_peak,
            "peak_to_mean": float(req_peak / req_mean) if req_mean > 0 else 0.0,
            "span_days": int(len(daily_req)),
            "active_days": active_days,
            "active_day_mean": float(daily_req[daily_req > 0].mean()),
        },
        "lead_time_quantiles": _quantiles(lead_time),
        "cancellation_rate": {
            "overall": float(hotel_df["is_canceled"].mean()),
            "by_deposit_type": _group_cancel_rates(hotel_df, "deposit_type"),
            "by_customer_type": _group_cancel_rates(hotel_df, "customer_type"),
            "by_is_repeated_guest": _group_cancel_rates(hotel_df, "is_repeated_guest"),
        },
        "wait_days": {
            "share_gt_0": float((hotel_df["wait_days"] > 0).mean()),
            "count_gt_0": int(len(pos_wait)),
            "positive_quantiles": _quantiles(pos_wait),
        },
        "room_mismatch_rate": float(hotel_df["room_mismatch"].mean()),
        "daily_occupancy_over_capacity_quantiles": _quantiles(occ_ratio),
    }


def run_trace_analysis(
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
    output_path: Path = DEFAULT_OUTPUT,
) -> dict[str, Any]:
    """Run per-hotel trace analysis and write results/trace_analysis.json."""
    df = pd.read_parquet(requests_path)
    capacity = json.loads(capacity_path.read_text(encoding="utf-8"))

    results = {
        str(hotel): analyze_hotel(
            df[df["hotel"] == hotel],
            capacity[str(hotel)],
        )
        for hotel in sorted(df["hotel"].unique())
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze ingested hotel booking trace.")
    parser.add_argument("--requests", type=Path, default=DEFAULT_REQUESTS)
    parser.add_argument("--capacity", type=Path, default=DEFAULT_CAPACITY)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    res = run_trace_analysis(args.requests, args.capacity, args.output)
    for hotel, stats in res.items():
        rpd = stats["requests_per_day"]
        print(
            f"{hotel}: n={stats['n_requests']}, req/day mean={rpd['mean']:.2f} "
            f"peak={rpd['peak']} ptm={rpd['peak_to_mean']:.2f}, "
            f"cancel={stats['cancellation_rate']['overall']:.4f}, "
            f"mismatch={stats['room_mismatch_rate']:.4f}"
        )


if __name__ == "__main__":
    main()
