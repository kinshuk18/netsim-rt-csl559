"""CLI for running booking reservation DES strategies on processed hotel traces."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any, Optional

import pandas as pd

from engine.booking.model import BookingConfig, STRATEGIES, requests_from_dataframe
from engine.booking.sim import simulate_booking

DEFAULT_REQUESTS = Path("data/processed/hotel_requests.parquet")
DEFAULT_CAPACITY = Path("data/processed/hotel_capacity.json")


def _window_stats(
    sub: pd.DataFrame,
    start_day: int,
    end_day: int,
    threshold: float,
) -> dict[str, Any]:
    """Compute request count, S, cancel_rate, qualification, and deposit_type mix."""
    win = sub[(sub["created_day"] >= start_day) & (sub["created_day"] <= end_day)]
    r_cnt = int(len(win))
    s_cnt = int((win["is_canceled"] == 0).sum()) if r_cnt > 0 else 0
    cancel_rate = float((r_cnt - s_cnt) / r_cnt) if r_cnt > 0 else 0.0
    dep_mix = (
        {str(k): int(v) for k, v in win["deposit_type"].value_counts().items()}
        if r_cnt > 0 and "deposit_type" in win.columns
        else {}
    )
    return {
        "start_day": int(start_day),
        "end_day": int(end_day),
        "R": r_cnt,
        "S": s_cnt,
        "cancel_rate": cancel_rate,
        "qualifies": bool(r_cnt > 0 and cancel_rate <= threshold),
        "deposit_type": dep_mix,
    }


def analyze_creation_windows(
    sub: pd.DataFrame,
    window_days: int,
    hotel_cancel_rate: float,
    max_cancel_slack: float = 0.10,
    top_k: int = 5,
) -> dict[str, Any]:
    """Rank rolling creation-windows and select max-R qualifying window."""
    if sub.empty:
        raise ValueError("Cannot select window from empty DataFrame.")
    if window_days < 1:
        raise ValueError(f"window_days must be >= 1, got {window_days}")

    threshold = float(hotel_cancel_rate + max_cancel_slack)
    min_day = int(sub["created_day"].min())
    max_day = int(sub["created_day"].max())

    if max_day - min_day + 1 <= window_days:
        w = _window_stats(sub, min_day, min_day + window_days - 1, threshold)
        return {
            "hotel_cancel_rate": float(hotel_cancel_rate),
            "threshold": threshold,
            "top_windows": [w],
            "selected": w,
            "relaxed": not w["qualifies"],
            "window_741_747": _window_stats(sub, 741, 747, threshold),
        }

    idx = range(min_day, max_day + 1)
    counts = sub.groupby("created_day").size().reindex(idx, fill_value=0)
    cancels = sub.groupby("created_day")["is_canceled"].sum().reindex(idx, fill_value=0)
    roll_r = counts.rolling(window=window_days, min_periods=window_days).sum().dropna()
    roll_c = cancels.rolling(window=window_days, min_periods=window_days).sum().dropna()

    candidates: list[tuple[int, int, int, float, bool]] = []
    for end_d, r_val in roll_r.items():
        r_int = int(r_val)
        if r_int <= 0:
            continue
        start_d = int(end_d) - window_days + 1
        c_int = int(roll_c.loc[end_d])
        cr = c_int / r_int
        candidates.append((r_int, start_d, int(end_d), cr, cr <= threshold))

    if not candidates:
        raise ValueError("No non-empty creation windows found.")

    candidates.sort(key=lambda row: (-row[0], row[1]))
    top_windows = [_window_stats(sub, sd, ed, threshold) for _, sd, ed, _, _ in candidates[:top_k]]

    qualifying = [row for row in candidates if row[4]]
    relaxed = False
    pool = qualifying
    if not pool:
        relaxed = True
        pool = candidates

    best_r = pool[0][0]
    tied = [row for row in pool if row[0] == best_r]
    chosen = tied[0]
    for row in tied:
        if int(counts.loc[row[1]]) > 0:
            chosen = row
            break

    selected = _window_stats(sub, chosen[1], chosen[2], threshold)
    return {
        "hotel_cancel_rate": float(hotel_cancel_rate),
        "threshold": threshold,
        "top_windows": top_windows,
        "selected": selected,
        "relaxed": relaxed,
        "window_741_747": _window_stats(sub, 741, 747, threshold),
    }


def select_default_window(
    sub: pd.DataFrame,
    window_days: int,
    hotel_cancel_rate: float,
    max_cancel_slack: float = 0.10,
) -> tuple[int, int, dict[str, Any]]:
    """Select default window: max R with cancel_rate <= hotel_cancel_rate + slack."""
    info = analyze_creation_windows(
        sub,
        window_days=window_days,
        hotel_cancel_rate=hotel_cancel_rate,
        max_cancel_slack=max_cancel_slack,
    )
    sel = info["selected"]
    return int(sel["start_day"]), int(sel["end_day"]), info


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


def _load_window_slice(
    *,
    hotel: str,
    room_type: str,
    window_days: int,
    scarcity: float,
    window_start_day: Optional[int],
    requests_path: Path,
    capacity_path: Path,
) -> tuple[pd.DataFrame, int, int, int, int, int, dict[str, Any]]:
    """Load parquet & capacity and return the selected window slice and metadata."""
    if scarcity <= 0.0:
        raise ValueError(f"scarcity must be > 0, got {scarcity}")
    df = pd.read_parquet(requests_path)
    capacity = json.loads(capacity_path.read_text(encoding="utf-8"))

    if hotel not in capacity:
        raise ValueError(f"Hotel '{hotel}' not found in {capacity_path}.")
    if room_type not in capacity[hotel]:
        raise ValueError(f"Room type '{room_type}' not found for hotel '{hotel}'.")
    capacity_proxy = int(capacity[hotel][room_type])

    hotel_df = df[df["hotel"] == hotel]
    hotel_cancel_rate = float(hotel_df["is_canceled"].mean()) if not hotel_df.empty else 0.0
    sub = hotel_df[hotel_df["room_type"] == room_type]
    if sub.empty:
        raise ValueError(f"No requests found for hotel='{hotel}', room_type='{room_type}'.")

    win_info = analyze_creation_windows(sub, window_days, hotel_cancel_rate)
    if window_start_day is None:
        sel = win_info["selected"]
        start_day = int(sel["start_day"])
        end_day = int(sel["end_day"])
        if win_info["relaxed"]:
            print(
                f"WARNING: No {window_days}-day window for {hotel}/{room_type} met "
                f"cancel_rate <= {win_info['threshold']:.4f}; relaxed to max-R window "
                f"{start_day}..{end_day} (cancel_rate={sel['cancel_rate']:.4f}).",
                file=sys.stderr,
            )
    else:
        start_day = int(window_start_day)
        end_day = start_day + window_days - 1

    win_df = sub[(sub["created_day"] >= start_day) & (sub["created_day"] <= end_day)]
    paying_demand_s = int((win_df["is_canceled"] == 0).sum())
    seats = int(math.ceil(paying_demand_s / scarcity)) if paying_demand_s > 0 else 0
    return win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info


def _run_on_slice(
    *,
    win_df: pd.DataFrame,
    strategy: str,
    hotel: str,
    room_type: str,
    window_days: int,
    scarcity: float,
    start_day: int,
    end_day: int,
    paying_demand_s: int,
    seats: int,
    capacity_proxy: int,
    win_info: dict[str, Any],
    kappa: float,
    gateways: int,
    pay_mean_s: float,
    pay_cv: float,
    leak_k: Optional[int],
    leak_dt_s: Optional[float],
    hold_timeout_s: Optional[float],
    pay_slots: Optional[int],
    pay_deadline_s: Optional[float],
    seed: int,
    custom_code: Optional[str],
) -> tuple[int, int, float, dict[str, Any]]:
    window_seconds = (window_days * 86400.0) / float(kappa)
    eff_leak_dt_s = (window_seconds / 40.0) if leak_dt_s is None else float(leak_dt_s)
    cfg = BookingConfig(
        strategy=strategy,
        seats=seats,
        gateways=gateways,
        pay_mean_s=pay_mean_s,
        pay_cv=pay_cv,
        kappa=kappa,
        leak_k=leak_k,
        leak_dt_s=eff_leak_dt_s,
        hold_timeout_s=hold_timeout_s,
        pay_slots=pay_slots,
        pay_deadline_s=pay_deadline_s,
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
    metrics["scarcity"] = float(scarcity)
    metrics["paying_demand_S"] = paying_demand_s
    metrics["capacity_proxy"] = capacity_proxy
    metrics["hotel_cancel_rate"] = win_info["hotel_cancel_rate"]
    metrics["window_cancel_threshold"] = win_info["threshold"]
    metrics["window_top5"] = win_info["top_windows"]
    metrics["window_741_747"] = win_info["window_741_747"]
    metrics["window_selection_relaxed"] = win_info["relaxed"]
    return demand_r, seats, r_over_c, metrics


def run_cli(
    *,
    strategy: str,
    hotel: str,
    room_type: str,
    window_days: int = 7,
    scarcity: float = 2.0,
    kappa: float = 2000.0,
    gateways: int = 8,
    pay_mean_s: float = 1.0,
    pay_cv: float = 0.5,
    leak_k: Optional[int] = None,
    leak_dt_s: Optional[float] = None,
    hold_timeout_s: Optional[float] = 30.0,
    pay_slots: Optional[int] = None,
    pay_deadline_s: Optional[float] = None,
    seed: int = 42,
    window_start_day: Optional[int] = None,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
    custom_code: Optional[str] = None,
) -> tuple[int, int, float, dict[str, Any]]:
    """Load the trace slice, run the booking DES, and return summary counts and metrics."""
    win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info = (
        _load_window_slice(
            hotel=hotel,
            room_type=room_type,
            window_days=window_days,
            scarcity=scarcity,
            window_start_day=window_start_day,
            requests_path=requests_path,
            capacity_path=capacity_path,
        )
    )
    return _run_on_slice(
        win_df=win_df,
        strategy=strategy,
        hotel=hotel,
        room_type=room_type,
        window_days=window_days,
        scarcity=scarcity,
        start_day=start_day,
        end_day=end_day,
        paying_demand_s=paying_demand_s,
        seats=seats,
        capacity_proxy=capacity_proxy,
        win_info=win_info,
        kappa=kappa,
        gateways=gateways,
        pay_mean_s=pay_mean_s,
        pay_cv=pay_cv,
        leak_k=leak_k,
        leak_dt_s=leak_dt_s,
        hold_timeout_s=hold_timeout_s,
        pay_slots=pay_slots,
        pay_deadline_s=pay_deadline_s,
        seed=seed,
        custom_code=custom_code,
    )


def run_compare(
    *,
    hotel: str = "City Hotel",
    room_type: str = "A",
    window_days: int = 7,
    scarcity: float = 2.0,
    kappa: float = 2000.0,
    gateways: int = 8,
    pay_mean_s: float = 1.0,
    pay_cv: float = 0.5,
    leak_k: Optional[int] = None,
    leak_dt_s: Optional[float] = None,
    hold_timeout_s: Optional[float] = 30.0,
    pay_slots: Optional[int] = None,
    pay_deadline_s: Optional[float] = None,
    seed: int = 42,
    window_start_day: Optional[int] = None,
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
    custom_code: Optional[str] = None,
) -> tuple[int, int, float, list[dict[str, Any]]]:
    """Run all 5 booking strategies on the same window slice."""
    win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info = (
        _load_window_slice(
            hotel=hotel,
            room_type=room_type,
            window_days=window_days,
            scarcity=scarcity,
            window_start_day=window_start_day,
            requests_path=requests_path,
            capacity_path=capacity_path,
        )
    )
    results: list[dict[str, Any]] = []
    demand_r = 0
    r_over_c = 0.0
    for strat in STRATEGIES:
        demand_r, seats, r_over_c, metrics = _run_on_slice(
            win_df=win_df,
            strategy=strat,
            hotel=hotel,
            room_type=room_type,
            window_days=window_days,
            scarcity=scarcity,
            start_day=start_day,
            end_day=end_day,
            paying_demand_s=paying_demand_s,
            seats=seats,
            capacity_proxy=capacity_proxy,
            win_info=win_info,
            kappa=kappa,
            gateways=gateways,
            pay_mean_s=pay_mean_s,
            pay_cv=pay_cv,
            leak_k=leak_k,
            leak_dt_s=leak_dt_s,
            hold_timeout_s=hold_timeout_s,
            pay_slots=pay_slots,
            pay_deadline_s=pay_deadline_s,
            seed=seed,
            custom_code=custom_code if strat == "custom" else None,
        )
        results.append(metrics)
    return demand_r, seats, r_over_c, results


def print_window_report(metrics: dict[str, Any]) -> None:
    """Print top-5 creation windows and qualification status for 741..747."""
    hotel = metrics["hotel"]
    room_type = metrics["room_type"]
    h_cr = metrics["hotel_cancel_rate"]
    thresh = metrics["window_cancel_threshold"]
    print(
        f"Creation windows for {hotel} / room_type={room_type} "
        f"(hotel cancel_rate={h_cr:.4f}, threshold={thresh:.4f}):"
    )
    print(f"{'Window':<12} {'R':>6} {'cancel_rate':>11} {'S':>6} {'Qual':>5}  deposit_type")
    for w in metrics["window_top5"]:
        win_lbl = f"{w['start_day']}..{w['end_day']}"
        dep_str = ", ".join(f"{k}:{v}" for k, v in sorted(w["deposit_type"].items()))
        print(
            f"{win_lbl:<12} {w['R']:>6d} {w['cancel_rate']:>11.4f} {w['S']:>6d} "
            f"{'YES' if w['qualifies'] else 'NO':>5}  {dep_str}"
        )
    w741 = metrics["window_741_747"]
    print(
        f"Window 741..747: R={w741['R']}, S={w741['S']}, "
        f"cancel_rate={w741['cancel_rate']:.4f}, qualifies={'YES' if w741['qualifies'] else 'NO'}"
    )
    print(
        f"Selected window: {metrics['window_created_day_start']}.."
        f"{metrics['window_created_day_end']} (relaxed={metrics['window_selection_relaxed']})"
    )


def _fmt_opt(val: Optional[float], fmt: str = ".2f") -> str:
    return "-" if val is None else format(val, fmt)


def print_compare_table(rows: list[dict[str, Any]]) -> None:
    """Print one comparison table across all strategies."""
    header = (
        f"{'strategy':<14} {'succ':>6} {'fill':>6} {'ttf_s':>8} "
        f"{'p50':>7} {'p95':>7} {'p99':>7} "
        f"{'max_q':>6} {'max_pay':>7} {'rej':>6} {'tout':>6} {'rej_dec':>8} {'jain':>6}"
    )
    print(header)
    print("-" * len(header))
    for m in rows:
        w = m["wait_s"]
        rej_mean = m["time_to_decision_rejected_s"]["mean"]
        print(
            f"{m['strategy']:<14} "
            f"{m['success_rate']:>6.4f} "
            f"{m['fill_ratio']:>6.4f} "
            f"{_fmt_opt(m['time_to_fill_s'], '.2f'):>8} "
            f"{w['p50']:>7.3f} {w['p95']:>7.3f} {w['p99']:>7.3f} "
            f"{m['max_queue']:>6d} "
            f"{m['max_concurrent_payments']:>7d} "
            f"{m['reject_rate']:>6.4f} "
            f"{m['timeout_rate']:>6.4f} "
            f"{_fmt_opt(rej_mean, '.2f'):>8} "
            f"{m['jain_customer_type_success']:>6.4f}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run booking DES strategy on a hotel room-type demand window."
    )
    parser.add_argument("--strategy", default=None, choices=list(STRATEGIES))
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--hotel", default="City Hotel")
    parser.add_argument("--room-type", default="A")
    parser.add_argument("--window-days", type=int, default=7)
    parser.add_argument("--scarcity", type=float, default=2.0)
    parser.add_argument("--kappa", type=float, default=2000.0)
    parser.add_argument("--gateways", type=int, default=8)
    parser.add_argument("--pay-mean-s", type=float, default=1.0)
    parser.add_argument("--pay-cv", type=float, default=0.5)
    parser.add_argument("--leak-k", type=int, default=None)
    parser.add_argument("--leak-dt-s", type=float, default=None)
    parser.add_argument("--hold-timeout-s", type=float, default=30.0)
    parser.add_argument("--pay-slots", type=int, default=None)
    parser.add_argument("--pay-deadline-s", type=float, default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--window-start-day", type=int, default=None)
    parser.add_argument("--requests", type=Path, default=DEFAULT_REQUESTS)
    parser.add_argument("--capacity", type=Path, default=DEFAULT_CAPACITY)
    parser.add_argument("--custom-file", type=Path, default=None)
    args = parser.parse_args()

    if not args.compare and args.strategy is None:
        parser.error("Either --strategy or --compare must be specified.")

    custom_code = (
        args.custom_file.read_text(encoding="utf-8")
        if args.custom_file is not None
        else None
    )

    if args.compare:
        demand_r, seats_c, r_over_c, rows = run_compare(
            hotel=args.hotel,
            room_type=args.room_type,
            window_days=args.window_days,
            scarcity=args.scarcity,
            kappa=args.kappa,
            gateways=args.gateways,
            pay_mean_s=args.pay_mean_s,
            pay_cv=args.pay_cv,
            leak_k=args.leak_k,
            leak_dt_s=args.leak_dt_s,
            hold_timeout_s=args.hold_timeout_s,
            pay_slots=args.pay_slots,
            pay_deadline_s=args.pay_deadline_s,
            seed=args.seed,
            window_start_day=args.window_start_day,
            requests_path=args.requests,
            capacity_path=args.capacity,
            custom_code=custom_code,
        )
        print_window_report(rows[0])
        print(
            f"R={demand_r} S={rows[0]['paying_demand_S']} C={seats_c} "
            f"(scarcity={rows[0]['scarcity']:.2f}, capacity_proxy={rows[0]['capacity_proxy']}) "
            f"R/C={r_over_c:.4f}"
        )
        print()
        print_compare_table(rows)
        return

    demand_r, seats_c, r_over_c, metrics = run_cli(
        strategy=args.strategy,
        hotel=args.hotel,
        room_type=args.room_type,
        window_days=args.window_days,
        scarcity=args.scarcity,
        kappa=args.kappa,
        gateways=args.gateways,
        pay_mean_s=args.pay_mean_s,
        pay_cv=args.pay_cv,
        leak_k=args.leak_k,
        leak_dt_s=args.leak_dt_s,
        hold_timeout_s=args.hold_timeout_s,
        pay_slots=args.pay_slots,
        pay_deadline_s=args.pay_deadline_s,
        seed=args.seed,
        window_start_day=args.window_start_day,
        requests_path=args.requests,
        capacity_path=args.capacity,
        custom_code=custom_code,
    )
    print_window_report(metrics)
    print(
        f"R={demand_r} S={metrics['paying_demand_S']} C={seats_c} "
        f"(scarcity={metrics['scarcity']:.2f}, capacity_proxy={metrics['capacity_proxy']}) "
        f"R/C={r_over_c:.4f}"
    )
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
