#!/usr/bin/env python3
"""Run the same REAL trace under the 4 modes as sequential live sales.

For each demand regime (real peak day, default 7-day window) and each mode,
replays the trace against the running server (scripts/replay_live.py), then
writes:
- results/live/runs/<source>__<mode>.json   one file per live sale
- results/live/compare.json                 table + headline per regime
- results/live/validation.json              live-replay vs DES, same trace/params

Usage:
  BOOKING_ADMIN_TOKEN=... python scripts/run_live_compare.py --base http://127.0.0.1:3507
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from replay_live import RUNS_DIR, run_replay  # noqa: E402

OUT = ROOT / "results" / "live"
MODES = ["baseline_race", "virtual_queue", "payment_queue", "leaky_bucket"]
REGIMES = {
    "peak_day": {"compress_s": 150.0, "label": "Real peak creation day (City Hotel, room A)"},
    "default_window": {"compress_s": 150.0, "label": "Default 7-day window (City Hotel, room A)"},
}
LABEL = {"baseline_race": "Race", "virtual_queue": "Virtual queue (ST1)",
         "payment_queue": "Payment queue (ST2)", "leaky_bucket": "Leaky bucket (ST3)"}


def rel(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None:
        return None
    if b == 0:
        return 0.0 if a == 0 else None
    return (a - b) / b


def row(r: dict[str, Any]) -> dict[str, Any]:
    lv, des = r["live"], r["des"]
    oc = lv["outcomes"]
    rejects_live = oc.get("reject_busy", 0) + oc.get("reject_sold_out", 0)
    rejects_des = des["rejected_busy"] + des["rejected_sold_out"]
    return {
        "mode": r["mode"], "sale_id": r["sale_id"], "n": r["trace"]["n"], "seats": r["params"]["seats"],
        "live_confirmed": lv["confirmed"], "des_confirmed": des["confirmed"],
        "live_fill_time_s": lv["time_to_sell_out_s"], "des_fill_time_s": des["sell_out_time_s"],
        "live_wait_p95_s": (lv["wait_s"] or {}).get("p95"), "des_wait_p95_s": des["wait_s"]["p95"],
        "live_wait_p50_s": (lv["wait_s"] or {}).get("p50"), "des_wait_p50_s": des["wait_s"]["p50"],
        "live_rejects": rejects_live, "des_rejects": rejects_des,
        "live_expired": oc.get("expired", 0), "des_timed_out": des["timed_out"],
        "live_pay_failed": oc.get("pay_failed", 0), "des_pay_failed": des["pay_failed"],
        "live_max_queue": lv["max_queue"], "des_max_queue": des["max_queue"],
        "gateway_utilisation": lv["gateway_utilisation"],
        "jain_live": lv["jain_cohort_success"], "jain_des": des["jain_customer_type_success"],
        "audit_violations": sum(v or 0 for v in (lv["audit"] or {}).values()),
        "engine_violations": sum(v or 0 for v in (lv["engine_violations"] or {}).values()),
        "per_request_agreement": r["per_request_agreement"]["rate"],
        "client_join_p95_ms": r["client"]["join_ms"]["p95"],
        "client_pay_p95_ms": r["client"]["pay_ms"]["p95"],
        "client_errors": sum(r["client"]["errors"].values()),
        "max_inflight": r["client"]["max_inflight"],
    }


def headline(regime: str, rows: list[dict[str, Any]]) -> str:
    by = {x["mode"]: x for x in rows}
    best_fill = min((x for x in rows if x["live_fill_time_s"] is not None),
                    key=lambda x: x["live_fill_time_s"], default=None)
    most = max(rows, key=lambda x: x["live_confirmed"])
    race = by.get("baseline_race")
    parts = []
    if race:
        parts.append(f"race confirmed {race['live_confirmed']}/{race['seats']} seats and rejected "
                     f"{race['live_rejects']} of {race['n']} requests as busy")
    parts.append(f"{LABEL[most['mode']]} confirmed the most ({most['live_confirmed']}/{most['seats']})")
    if best_fill:
        parts.append(f"{LABEL[best_fill['mode']]} sold out fastest ({best_fill['live_fill_time_s']:.1f} s)")
    vq = by.get("virtual_queue")
    if vq and vq["live_wait_p95_s"] is not None:
        parts.append(f"the virtual queue's p95 wait was {vq['live_wait_p95_s']:.1f} s")
    tot_v = sum(x["audit_violations"] + x["engine_violations"] for x in rows)
    parts.append(f"invariant violations: {tot_v}")
    return f"{REGIMES[regime]['label']}: " + "; ".join(parts) + "."


async def main_async(base: str, token: str, regimes: list[str], modes: list[str]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    for regime in regimes:
        for mode in modes:
            res = await run_replay(base, token, regime, mode, REGIMES[regime]["compress_s"],
                                   max_inflight=3000, log=lambda s: print(s, flush=True))
            p = RUNS_DIR / f"{regime}__{mode}.json"
            p.write_text(json.dumps(res, indent=2, default=float) + "\n", encoding="utf-8")
            print(f"[compare] wrote {p.relative_to(ROOT).as_posix()}", flush=True)
            await asyncio.sleep(2)
    build_outputs()


def build_outputs() -> None:
    compare: dict[str, Any] = {"generated_wall": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "note": "Live sales replaying the REAL hotel trace through the HTTP API; DES = "
                                       "engine.booking.sim on the same requests, parameters and modelled payment "
                                       "durations. Payment latency is modelled (lognormal).",
                               "regimes": {}}
    validation: dict[str, Any] = {"metric_definitions": {
        "fill_time": "time from first arrival to the last seat confirmed (s)",
        "wait_p95": "95th percentile of time from arrival to payment start (DES definition), s",
        "rejects": "reject_busy + reject_sold_out",
        "rel_diff": "(live - des) / des"}, "runs": []}
    for regime in REGIMES:
        rows = []
        for mode in MODES:
            p = RUNS_DIR / f"{regime}__{mode}.json"
            if not p.exists():
                continue
            r = json.loads(p.read_text(encoding="utf-8"))
            x = row(r)
            rows.append(x)
            validation["runs"].append({
                "regime": regime, "mode": mode, "sale_id": r["sale_id"],
                "fill_time": {"live": x["live_fill_time_s"], "des": x["des_fill_time_s"],
                              "rel_diff": rel(x["live_fill_time_s"], x["des_fill_time_s"])},
                "wait_p95": {"live": x["live_wait_p95_s"], "des": x["des_wait_p95_s"],
                             "rel_diff": rel(x["live_wait_p95_s"], x["des_wait_p95_s"])},
                "rejects": {"live": x["live_rejects"], "des": x["des_rejects"],
                            "rel_diff": rel(x["live_rejects"], x["des_rejects"])},
                "confirmed": {"live": x["live_confirmed"], "des": x["des_confirmed"]},
                "per_request_agreement": x["per_request_agreement"],
            })
        if rows:
            first = json.loads((RUNS_DIR / f"{regime}__{rows[0]['mode']}.json").read_text(encoding="utf-8"))
            compare["regimes"][regime] = {"label": REGIMES[regime]["label"], "trace": first["trace"],
                                          "params": first["params"], "rows": rows,
                                          "headline": headline(regime, rows)}
    agg = [v for v in validation["runs"]]
    def mean_abs(key: str) -> Optional[float]:
        vals = [abs(v[key]["rel_diff"]) for v in agg if v[key]["rel_diff"] is not None]
        return sum(vals) / len(vals) if vals else None
    validation["summary"] = {
        "n_runs": len(agg),
        "mean_abs_rel_diff_fill_time": mean_abs("fill_time"),
        "mean_abs_rel_diff_wait_p95": mean_abs("wait_p95"),
        "mean_abs_rel_diff_rejects": mean_abs("rejects"),
        "mean_per_request_agreement": (sum(v["per_request_agreement"] or 0 for v in agg) / len(agg)) if agg else None,
        "virtual_time_equivalence": "tests/test_live_engine.py::test_des_equivalence_real_slice: identical per-request outcomes "
                                    "(400 real requests x 4 modes) when the live core runs in virtual time",
    }
    (OUT / "compare.json").write_text(json.dumps(compare, indent=2, default=float) + "\n", encoding="utf-8")
    (OUT / "validation.json").write_text(json.dumps(validation, indent=2, default=float) + "\n", encoding="utf-8")
    print("[compare] wrote results/live/compare.json and validation.json")
    for reg in compare["regimes"].values():
        print(reg["headline"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:3507")
    ap.add_argument("--regimes", default=",".join(REGIMES))
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--rebuild-only", action="store_true")
    a = ap.parse_args()
    if a.rebuild_only:
        build_outputs()
        return
    token = os.environ.get("BOOKING_ADMIN_TOKEN", "")
    if not token:
        raise SystemExit("set BOOKING_ADMIN_TOKEN")
    asyncio.run(main_async(a.base.rstrip("/"), token, a.regimes.split(","), a.modes.split(",")))


if __name__ == "__main__":
    main()
