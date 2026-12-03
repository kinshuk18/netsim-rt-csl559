#!/usr/bin/env python3
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOOKING = ROOT / "results" / "booking"


def load(name):
    with (BOOKING / name).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def fmt(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value == 0:
            return "0"
        return format(value, ".4g")
    return str(value)


def scalar_items(mapping, keys):
    return " ".join(f"{key}={fmt(mapping.get(key))}" for key in keys)


headline = load("headline_booking.json")
shootout = load("shootout.json")
sweep = load("sweep.json")
sensitivity = load("sensitivity.json")
trace_series = load("trace_series.json")
with (ROOT / "results" / "trace_analysis.json").open("r", encoding="utf-8") as handle:
    trace_analysis = json.load(handle)

print("[default_config]")
print(scalar_items(headline["default_config"], [
    "hotel", "room_type", "window", "R", "S", "C", "G", "pay_mean_s",
    "pay_cv", "scarcity", "kappa", "leak_k", "leak_dt_s", "hold_timeout_s",
    "pay_deadline_s", "slo_wait_s",
]))

print("\n[detections]")
for strategy, detection in headline["detections"].items():
    knee = detection["knee"]
    inflection = detection["inflection"]
    breaking = detection["breaking"]
    knee_status = knee.get("knee_status", "defined" if knee.get("rho") is not None else "undefined")
    print(
        f"{strategy}: knee_status={knee_status} knee_rho={fmt(knee.get('rho'))} "
        f"knee_reason={knee.get('reason')} "
        f"inflection_rho={fmt(inflection.get('rho'))} inflection_reason={inflection.get('reason')} "
        f"breaking_rho={fmt(breaking.get('rho'))} breaking_reason={breaking.get('reason')}"
    )

print("\n[shootout]")
for rho, rho_row in shootout["by_rho"].items():
    print(f"rho={fmt(rho_row.get('rho_analytic', float(rho)))}")
    for strategy, row in rho_row["strategies"].items():
        wait = row["wait_s"]
        print(
            f"{strategy}: success_rate={fmt(row['success_rate'])} "
            f"fill_ratio={fmt(row['fill_ratio'])} time_to_fill_s={fmt(row['time_to_fill_s'])} "
            f"wait_p50={fmt(wait['p50'])} wait_p95={fmt(wait['p95'])} wait_p99={fmt(wait['p99'])} "
            f"eligible_reject_rate={fmt(row['eligible_reject_rate'])} max_queue={fmt(row['max_queue'])} "
            f"queue_len_mean={fmt(row['queue_len_mean'])} "
            f"jain_customer_type={fmt(row['jain_customer_type_success'])}"
        )

print("\n[sensitivity_pay_deadline_s]")
for row in sensitivity["pay_deadline_s"]:
    deadline = row["pay_deadline_s"]
    virtual = row["strategies"]["virtual_queue"]
    payment = row["strategies"]["payment_queue"]
    print(
        f"pay_deadline_s={fmt(deadline)} virtual_queue_fill={fmt(virtual['fill_ratio'])} "
        f"virtual_queue_timed_out={fmt(virtual['timed_out'])} "
        f"payment_queue_fill={fmt(payment['fill_ratio'])} payment_queue_timed_out={fmt(payment['timed_out'])}"
    )

print("\n[sensitivity_leak_k]")
for row in sensitivity["leak_k"]:
    print(f"leak_k={fmt(row['leak_k'])}")
    for strategy in ("virtual_queue", "payment_queue", "leaky_bucket"):
        metric = row["strategies"][strategy]
        print(
            f"{strategy}: fill={fmt(metric['fill_ratio'])} timed_out={fmt(metric['timed_out'])}"
        )

print("\n[sensitivity_top5_windows]")
for row in sensitivity["top5_windows"]:
    print(
        f"window={row['window']} R={fmt(row['R'])} S={fmt(row['S'])} seats_C={fmt(row['seats_C'])} "
        f"cancel_rate={fmt(row['cancel_rate'])} qualifies={fmt(row['qualifies'])}"
    )
    for strategy, metric in row["strategies"].items():
        wait_p99 = metric.get("wait_p99_s")
        print(
            f"{strategy}: fill={fmt(metric['fill_ratio'])} time_to_fill_s={fmt(metric['time_to_fill_s'])} "
            f"wait_p99_s={fmt(wait_p99)} eligible_reject_rate={fmt(metric['eligible_reject_rate'])}"
        )

print("\n[window_burstiness]")
burst = headline["window_burstiness"]
print(scalar_items(burst, ["max_per_day", "mean_per_day", "pmr_day", "note"]))
print("requests_per_created_day=" + " ".join(f"{day}:{fmt(count)}" for day, count in burst["requests_per_created_day"].items()))

print("\n[trace_analysis]")
for hotel, row in trace_analysis.items():
    cancel = row["cancellation_rate"]
    occupancy = row["daily_occupancy_over_capacity_quantiles"]
    deposit = " ".join(
        f"{name}={fmt(rate)}" for name, rate in cancel["by_deposit_type"].items()
    )
    print(
        f"hotel={hotel} n_requests={fmt(row['n_requests'])} "
        f"peak_to_mean={fmt(row['requests_per_day']['peak_to_mean'])} "
        f"cancel_overall={fmt(cancel['overall'])} cancel_by_deposit_type={deposit} "
        f"wait_days_share_gt_0={fmt(row['wait_days']['share_gt_0'])} "
        f"room_mismatch_rate={fmt(row['room_mismatch_rate'])} "
        f"occupancy_p50={fmt(occupancy['p50'])} occupancy_p95={fmt(occupancy['p95'])}"
    )
