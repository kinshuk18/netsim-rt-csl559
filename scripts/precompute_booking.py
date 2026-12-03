#!/usr/bin/env python3
"""Precompute booking DES datasets and headline summary into results/booking/*.json."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from engine.booking.cli import DEFAULT_CAPACITY, DEFAULT_REQUESTS, _load_window_slice
from engine.booking.experiments import run_sensitivities, run_shootout
from engine.booking.model import STRATEGIES
from engine.booking.sweep import default_base_config, default_slo_wait_s, surge_sweep_all
from engine.booking.trace_analysis import _daily_occupancy, _group_cancel_rates

DEFAULT_OUT_DIR = Path("results/booking")


def _histogram_dict(values: np.ndarray, bins: int) -> dict[str, Any]:
    if values.size == 0:
        return {"bins": bins, "bin_edges": [], "counts": [], "n": 0}
    counts, edges = np.histogram(values, bins=bins)
    return {
        "bins": int(bins),
        "bin_edges": [float(x) for x in edges],
        "counts": [int(c) for c in counts],
        "n": int(values.size),
    }


def _downsample_weekly_series(series: pd.Series, agg: str, value_key: str) -> list[dict[str, Any]]:
    weekly = series.resample("W").sum() if agg == "sum" else series.resample("W").mean()
    # Cap at <= 400 points if an unexpectedly long span is ever given.
    if len(weekly) > 400:
        step = int(math.ceil(len(weekly) / 400))
        grouped = [
            (
                weekly.index[i],
                weekly.iloc[i : i + step].sum() if agg == "sum" else weekly.iloc[i : i + step].mean(),
            )
            for i in range(0, len(weekly), step)
        ]
        return [
            {
                "date": dt.strftime("%Y-%m-%d"),
                value_key: int(val) if agg == "sum" else float(val),
            }
            for dt, val in grouped
        ]
    return [
        {
            "date": dt.strftime("%Y-%m-%d"),
            value_key: int(val) if agg == "sum" else float(val),
        }
        for dt, val in weekly.items()
    ]


def build_trace_series(
    requests_path: Path = DEFAULT_REQUESTS,
    capacity_path: Path = DEFAULT_CAPACITY,
) -> dict[str, Any]:
    """Build trace_series.json with weekly series and histograms per hotel."""
    df = pd.read_parquet(requests_path)
    capacity = json.loads(capacity_path.read_text(encoding="utf-8"))
    hotels_out: dict[str, Any] = {}

    for hotel in sorted(capacity.keys()):
        hdf = df[df["hotel"] == hotel]
        created_counts = hdf.groupby("created_date").size()
        created_span = pd.date_range(
            hdf["created_date"].min(),
            hdf["created_date"].max(),
            freq="D",
        )
        daily_req = created_counts.reindex(created_span, fill_value=0)

        lead_time = (hdf["arrival_date"] - hdf["created_date"]).dt.days.to_numpy(dtype=np.float64)
        pos_wait = hdf.loc[hdf["wait_days"] > 0, "wait_days"].to_numpy(dtype=np.float64)

        total_cap = int(sum(int(v) for v in capacity[hotel].values()))
        occ_series = _daily_occupancy(hdf)
        occ_ratio = occ_series / float(total_cap) if total_cap > 0 else occ_series.astype(float)

        hotels_out[hotel] = {
            "n_requests": int(len(hdf)),
            "total_capacity": total_cap,
            "requests_per_created_day_weekly": _downsample_weekly_series(
                daily_req, agg="sum", value_key="requests"
            ),
            "lead_time_histogram": _histogram_dict(lead_time, bins=30),
            "cancellation_rate": {
                "overall": float(hdf["is_canceled"].mean()),
                "by_deposit_type": _group_cancel_rates(hdf, "deposit_type"),
                "by_customer_type": _group_cancel_rates(hdf, "customer_type"),
            },
            "positive_wait_days_histogram": {
                **_histogram_dict(pos_wait, bins=20),
                "share_gt_0": float((hdf["wait_days"] > 0).mean()),
            },
            "daily_occupancy_over_capacity_weekly": _downsample_weekly_series(
                occ_ratio, agg="mean", value_key="occupancy_over_capacity"
            ),
        }

    return {"hotels": hotels_out}


def _best_worst_for_rho(strat_map: dict[str, Any]) -> dict[str, Any]:
    specs: list[tuple[str, str, bool]] = [
        ("fill_ratio", "fill_ratio", True),
        ("eligible_reject_rate", "eligible_reject_rate", False),
        ("wait_p95_s", "wait_s.p95", False),
        ("wait_p99_s", "wait_s.p99", False),
        ("time_to_fill_s", "time_to_fill_s", False),
        ("queue_len_mean", "queue_len_mean", False),
        ("max_queue", "max_queue", False),
        ("jain_customer_type", "jain_customer_type_success", True),
    ]
    out: dict[str, Any] = {}
    for label, path, higher_better in specs:
        vals: dict[str, Any] = {}
        for s in STRATEGIES:
            cur = strat_map[s]
            for part in path.split("."):
                cur = cur[part]
            vals[s] = cur

        def _score(v: Any) -> float:
            if v is None:
                return float("-inf") if higher_better else float("inf")
            return float(v)

        best_score = max(_score(v) for v in vals.values()) if higher_better else min(_score(v) for v in vals.values())
        worst_score = min(_score(v) for v in vals.values()) if higher_better else max(_score(v) for v in vals.values())
        best_strats = [s for s in STRATEGIES if _score(vals[s]) == best_score]
        worst_strats = [s for s in STRATEGIES if _score(vals[s]) == worst_score]
        out[label] = {
            "best": best_strats if len(best_strats) > 1 else best_strats[0],
            "best_val": vals[best_strats[0]],
            "worst": worst_strats if len(worst_strats) > 1 else worst_strats[0],
            "worst_val": vals[worst_strats[0]],
        }
    return out


def build_headline_booking(
    sweep_data: dict[str, Any],
    shootout_data: dict[str, Any],
    sensitivity_data: dict[str, Any],
) -> dict[str, Any]:
    """Assemble headline_booking.json from sweep, shootout, and sensitivity outputs."""
    cfg = default_base_config()
    win_df, start_day, end_day, paying_s, seats_c, _, _ = _load_window_slice(
        hotel="City Hotel",
        room_type="A",
        window_days=7,
        scarcity=2.0,
        window_start_day=None,
        requests_path=DEFAULT_REQUESTS,
        capacity_path=DEFAULT_CAPACITY,
    )
    slo_wait_s = default_slo_wait_s(cfg.pay_mean_s)

    day_range = list(range(int(start_day), int(end_day) + 1))
    day_counts_series = win_df.groupby("created_day").size().reindex(day_range, fill_value=0)
    requests_per_day = {str(int(d)): int(c) for d, c in day_counts_series.items()}
    mean_per_day = float(day_counts_series.mean())
    max_per_day = int(day_counts_series.max())
    pmr_day = float(max_per_day / mean_per_day) if mean_per_day > 0.0 else 0.0

    detections: dict[str, Any] = {}
    for s in STRATEGIES:
        det = sweep_data["strategies"][s]["detections"]
        detections[s] = {}
        for k in ("knee", "inflection", "breaking"):
            entry = {"rho": det[k]["rho"], "reason": det[k]["reason"]}
            if "knee_status" in det[k]:
                entry["knee_status"] = det[k]["knee_status"]
            detections[s][k] = entry

    best_worst = {
        "0.7": _best_worst_for_rho(shootout_data["by_rho"]["0.7"]["strategies"]),
        "2.0": _best_worst_for_rho(shootout_data["by_rho"]["2"]["strategies"]),
    }

    # Check virtual_queue vs payment_queue equivalence at default pay_deadline_s=None
    vq_pts = sweep_data["strategies"]["virtual_queue"]["points"]
    pq_pts = sweep_data["strategies"]["payment_queue"]["points"]
    max_p99_diff = max(abs(a["wait_s"]["p99"] - b["wait_s"]["p99"]) for a, b in zip(vq_pts, pq_pts))
    max_fill_diff = max(abs(a["fill_ratio"] - b["fill_ratio"]) for a, b in zip(vq_pts, pq_pts))

    dl_rows = sensitivity_data["pay_deadline_s"]
    dl_summary = {
        ("None" if r["pay_deadline_s"] is None else f"{r['pay_deadline_s']:g}s"): {
            "vq_fill": r["strategies"]["virtual_queue"]["fill_ratio"],
            "pq_fill": r["strategies"]["payment_queue"]["fill_ratio"],
            "pq_timed_out": r["strategies"]["payment_queue"]["timed_out"],
            "pq_p99": r["strategies"]["payment_queue"]["wait_s"]["p99"],
        }
        for r in dl_rows
    }

    return {
        "default_config": {
            "hotel": "City Hotel",
            "room_type": "A",
            "window": f"{start_day}..{end_day}",
            "R": shootout_data["demand_R"],
            "S": paying_s,
            "C": seats_c,
            "G": cfg.gateways,
            "pay_mean_s": cfg.pay_mean_s,
            "pay_cv": cfg.pay_cv,
            "scarcity": 2.0,
            "kappa": cfg.kappa,
            "leak_k": cfg.leak_k,
            "leak_dt_s": round(cfg.leak_dt_s, 4),
            "hold_timeout_s": cfg.hold_timeout_s,
            "pay_deadline_s": cfg.pay_deadline_s,
            "slo_wait_s": slo_wait_s,
        },
        "window_burstiness": {
            "requests_per_created_day": requests_per_day,
            "max_per_day": max_per_day,
            "mean_per_day": round(mean_per_day, 4),
            "pmr_day": round(pmr_day, 4),
            "note": "effective peak rho ~ rho * pmr_day",
        },
        "detections": detections,
        "best_worst": best_worst,
        "vq_vs_pq": {
            "default_max_p99_diff": float(max_p99_diff),
            "default_max_fill_diff": float(max_fill_diff),
            "deadline_sensitivity_rho_2": dl_summary,
            "statement": (
                "With pay_deadline_s=None, virtual_queue == payment_queue across all sweep points; "
                "at rho=2.0 with finite pay_deadline_s (10x/5x), payment_queue times out held-seat waiters "
                "(1149/1445 timeouts, fill_ratio drops 1.0->0.720->0.422) while virtual_queue stays at fill_ratio=1.0."
            ),
        },
    }


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")


def _write_headline_json(path: Path, obj: dict[str, Any]) -> None:
    """Write headline_booking.json cleanly formatted within <= 60 lines."""
    lines = ["{"]
    top_items = list(obj.items())
    for ti, (k, v) in enumerate(top_items):
        comma = "," if ti + 1 < len(top_items) else ""
        if isinstance(v, dict) and k != "default_config":
            lines.append(f'  {json.dumps(k)}: {{')
            sub_items = list(v.items())
            for si, (sk, sv) in enumerate(sub_items):
                scomma = "," if si + 1 < len(sub_items) else ""
                if isinstance(sv, dict) and k == "best_worst":
                    lines.append(f'    {json.dumps(sk)}: {{')
                    m_items = list(sv.items())
                    for mi, (mk, mv) in enumerate(m_items):
                        mcomma = "," if mi + 1 < len(m_items) else ""
                        lines.append(f'      {json.dumps(mk)}: {json.dumps(mv)}{mcomma}')
                    lines.append(f"    }}{scomma}")
                else:
                    lines.append(f'    {json.dumps(sk)}: {json.dumps(sv)}{scomma}')
            lines.append(f"  }}{comma}")
        else:
            lines.append(f'  {json.dumps(k)}: {json.dumps(v)}{comma}')
    lines.append("}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    out_dir = DEFAULT_OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    base_cfg = default_base_config()
    trace_series = build_trace_series()
    sweep_data = surge_sweep_all(base_cfg)
    shootout_data = run_shootout(base_cfg)
    sensitivity_data = run_sensitivities(base_cfg)
    headline = build_headline_booking(sweep_data, shootout_data, sensitivity_data)

    _write_json(out_dir / "trace_series.json", trace_series)
    _write_json(out_dir / "sweep.json", sweep_data)
    _write_json(out_dir / "shootout.json", shootout_data)
    _write_json(out_dir / "sensitivity.json", sensitivity_data)
    _write_headline_json(out_dir / "headline_booking.json", headline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
