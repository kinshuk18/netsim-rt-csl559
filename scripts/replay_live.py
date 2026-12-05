#!/usr/bin/env python3
"""Replay a REAL booking trace against the LIVE HTTP API (sub-theme 5).

Sources
- ``peak_day``        City Hotel, room type A, the real peak creation day (2,509 requests)
- ``default_window``  the simulator's default 7-day creation window (City Hotel, room A)
- ``captured:<csv>``  a trace captured from humans on the live system (export_capture.py)

Time mapping is the simulator's: ``t = (created_day + frac) * 86400 / kappa`` with
requests spaced evenly inside a creation day (intra-day times are not in the
data). ``kappa`` is chosen so the whole trace lasts ``--compress-s`` seconds.

Each replayed request carries its real cohort (customer_type, is_repeated_guest,
deposit_type), requested room type and real payment outcome
(``is_canceled == 0`` => pays, else the payment fails and the client leaves).
The modelled payment latency (lognormal) is sampled exactly as the DES samples
it (same seed) and passed to the gateway, so DES and live differ only through
real system effects (HTTP, scheduling, timers).

Every request is an independent async HTTP client (httpx.AsyncClient, up to
``--max-inflight`` in flight); client-side join/pay latencies are recorded.

Usage:
  BOOKING_ADMIN_TOKEN=... python scripts/replay_live.py --base http://127.0.0.1:3507 \
      --source peak_day --mode virtual_queue --compress-s 150
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from engine.booking.model import BookingConfig, BookingRequest, requests_from_dataframe  # noqa: E402
from engine.booking.sim import simulate_booking  # noqa: E402

REQUESTS = ROOT / "data" / "processed" / "hotel_requests.parquet"
CAPACITY = ROOT / "data" / "processed" / "hotel_capacity.json"
RUNS_DIR = ROOT / "results" / "live" / "runs"      # written only by run_live_compare.py
ADHOC_DIR = ROOT / "data" / "live" / "replays"     # ad-hoc replays (gitignored)


# --------------------------------------------------------------------- trace
def load_trace(source: str, hotel: str = "City Hotel", room: str = "A") -> tuple[pd.DataFrame, dict[str, Any]]:
    if source.startswith("captured:"):
        path = Path(source.split(":", 1)[1])
        if not path.is_absolute():
            path = ROOT / path
        cap = pd.read_csv(path)
        df = pd.DataFrame({
            "req_id": np.arange(len(cap)),
            "t_arrival": cap["t_arrival"].astype(float),
            "customer_type": cap.get("customer_type", pd.Series(["Live human"] * len(cap))).fillna("Live human"),
            "deposit_type": cap.get("deposit_type", pd.Series(["Live"] * len(cap))).fillna("Live"),
            "is_repeated_guest": cap.get("is_repeated_guest", pd.Series([0] * len(cap))).fillna(0).astype(int),
            "room_type": cap.get("tier_requested", pd.Series(["A"] * len(cap))).fillna("A"),
            "is_canceled": (cap["pay_ok"].fillna(0).astype(int) == 0).astype(int),
        })
        span = float(df["t_arrival"].max() - df["t_arrival"].min()) or 1.0
        return df, {"source": source, "kind": "captured", "span_real_s": span, "n": len(df),
                    "paying": int((df["is_canceled"] == 0).sum())}
    df_all = pd.read_parquet(REQUESTS)
    sub = df_all[(df_all["hotel"] == hotel) & (df_all["room_type"] == room)]
    if source == "peak_day":
        counts = sub.groupby("created_day").size()
        day = int(counts.idxmax())
        df = sub[sub["created_day"] == day]
        info = {"created_day_start": day, "created_day_end": day, "days": 1,
                "created_date": str(df["created_date"].iloc[0].date())}
    elif source == "default_window":
        from engine.booking.cli import _load_window_slice

        df, start, end, _, _, _, _ = _load_window_slice(
            hotel=hotel, room_type=room, window_days=7, scarcity=2.0, window_start_day=None,
            requests_path=REQUESTS, capacity_path=CAPACITY)
        info = {"created_day_start": int(start), "created_day_end": int(end), "days": 7,
                "created_date": f"{df['created_date'].min().date()}..{df['created_date'].max().date()}"}
    else:
        raise SystemExit(f"unknown source {source!r}")
    info.update({"source": source, "kind": "hotel", "hotel": hotel, "room_type": room,
                 "n": int(len(df)), "paying": int((df["is_canceled"] == 0).sum()),
                 "cancel_rate": float(df["is_canceled"].mean()),
                 "span_real_s": info["days"] * 86400.0})
    return df.reset_index(drop=True), info


def build_requests(df: pd.DataFrame, info: dict[str, Any], compress_s: float, pay_mean_s: float,
                   pay_cv: float, seed: int) -> tuple[list[BookingRequest], float]:
    if info["kind"] == "captured":
        # Real captured arrival times, linearly rescaled to compress_s.
        scale = compress_s / info["span_real_s"]
        rng = np.random.default_rng(seed)
        from engine.booking.model import sample_lognormal_durations

        dur = sample_lognormal_durations(len(df), pay_mean_s, pay_cv, rng)
        t0 = float(df["t_arrival"].min())
        reqs = [BookingRequest(req_id=int(r.req_id), t_arrive=(float(r.t_arrival) - t0) * scale,
                               pay_success=int(r.is_canceled) == 0, pay_duration_s=float(dur[i]),
                               is_canceled=int(r.is_canceled), customer_type=str(r.customer_type),
                               deposit_type=str(r.deposit_type), is_repeated_guest=int(r.is_repeated_guest))
                for i, r in enumerate(df.itertuples())]
        return reqs, info["span_real_s"] / compress_s
    kappa = info["span_real_s"] / compress_s
    cfg = BookingConfig(strategy="virtual_queue", seats=1, kappa=kappa, pay_mean_s=pay_mean_s,
                        pay_cv=pay_cv, seed=seed)
    return requests_from_dataframe(df, cfg), kappa


# -------------------------------------------------------------------- client
class Stats:
    def __init__(self) -> None:
        self.join_ms: list[float] = []
        self.pay_ms: list[float] = []
        self.start_lag_ms: list[float] = []
        self.errors: dict[str, int] = {}
        self.outcomes: dict[int, str] = {}
        self.inflight = 0
        self.max_inflight = 0

    def err(self, k: str) -> None:
        self.errors[k] = self.errors.get(k, 0) + 1


async def _client(c: httpx.AsyncClient, base: str, sale_id: str, req: BookingRequest, tier: str,
                  t_start: float, sem: asyncio.Semaphore, st: Stats, hdr: dict[str, str]) -> None:
    loop = asyncio.get_running_loop()
    delay = t_start + req.t_arrive - loop.time()
    if delay > 0:
        await asyncio.sleep(delay)
    async with sem:
        st.inflight += 1
        st.max_inflight = max(st.max_inflight, st.inflight)
        st.start_lag_ms.append(max(0.0, (loop.time() - (t_start + req.t_arrive)) * 1000))
        uid = f"replay-{req.req_id}"
        try:
            body = {"user_id": uid, "tier": tier, "real_outcome": bool(req.pay_success),
                    "req_ref": str(req.req_id),
                    "cohort": {"customer_type": req.customer_type, "is_repeated_guest": int(req.is_repeated_guest),
                               "deposit_type": req.deposit_type}}
            t0 = time.perf_counter()
            r = await c.post(f"{base}/api/live/sales/{sale_id}/join", json=body,
                             headers={**hdr, "Idempotency-Key": f"join-{req.req_id}"})
            st.join_ms.append((time.perf_counter() - t0) * 1000)
            if r.status_code != 200:
                st.err(f"join_{r.status_code}")
                return
            t = r.json()["ticket"]
            tid = t["ticket_id"]
            paid = False
            while t["outcome"] is None:
                if t["status"] == "held" and not paid:
                    t0 = time.perf_counter()
                    r = await c.post(f"{base}/api/live/tickets/{tid}/pay",
                                     json={"user_id": uid, "duration_s": req.pay_duration_s},
                                     headers={**hdr, "Idempotency-Key": f"pay-{req.req_id}"})
                    st.pay_ms.append((time.perf_counter() - t0) * 1000)
                    paid = True
                    t = r.json().get("ticket", t)
                    continue
                r = await c.get(f"{base}/api/live/tickets/{tid}/wait",
                                params={"status": t["status"], "timeout": 25})
                if r.status_code != 200:
                    st.err(f"wait_{r.status_code}")
                    await asyncio.sleep(0.5)
                    continue
                t = r.json()
            st.outcomes[req.req_id] = t["outcome"]
        except Exception as exc:  # network errors are recorded, not fatal
            st.err(type(exc).__name__)
        finally:
            st.inflight -= 1


def _pct(xs: list[float]) -> dict[str, float]:
    if not xs:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}
    a = np.asarray(xs)
    p50, p95, p99 = np.percentile(a, [50, 95, 99])
    return {"p50": float(p50), "p95": float(p95), "p99": float(p99), "max": float(a.max()), "n": int(len(a))}


def des_prediction(reqs: list[BookingRequest], mode: str, seats: int, gateways: int, hold: float,
                   pay_mean: float, pay_cv: float, leak_k: int, leak_dt: float, kappa: float,
                   seed: int) -> dict[str, Any]:
    from server.live.core import SaleParams
    from server.live.virtual import des_config_for

    p = SaleParams(mode=mode, seats=seats, gateways=gateways, hold_timeout_s=hold, max_attempts=1,
                   pay_mean_s=pay_mean, pay_cv=pay_cv, leak_k=leak_k, leak_dt_s=leak_dt, seed=seed)
    cfg = des_config_for(p, kappa=kappa)
    res = simulate_booking(reqs, cfg)
    m = res.metrics
    return {
        "confirmed": m["confirmed"], "pay_failed": m["pay_failed"], "timed_out": m["timed_out"],
        "rejected_busy": m["rejected_busy"], "rejected_sold_out": m["rejected_sold_out"],
        "sell_out_time_s": m["sell_out_time_s"], "wait_s": m["wait_s"], "max_queue": m["max_queue"],
        "jain_customer_type_success": m["jain_customer_type_success"],
        "outcomes": {r.req_id: r.outcome for r in res.records},
    }


async def run_replay(base: str, token: str, source: str, mode: str, compress_s: float,
                     gateways: int = 8, seats: Optional[int] = None, hold_timeout_s: float = 10.0,
                     pay_mean_s: float = 1.0, pay_cv: float = 0.5, leak_dt_s: Optional[float] = None,
                     seed: int = 42, max_inflight: int = 3000, make_current: bool = True,
                     name: Optional[str] = None, log=print) -> dict[str, Any]:
    df, info = load_trace(source)
    reqs, kappa = build_requests(df, info, compress_s, pay_mean_s, pay_cv, seed)
    reqs.sort(key=lambda r: (r.t_arrive, r.req_id))
    t_first = reqs[0].t_arrive
    for r in reqs:
        r.t_arrive -= t_first
    seats = seats or max(1, math.ceil(info["paying"] / 2.0))  # simulator default scarcity = 2
    leak_dt_s = leak_dt_s or compress_s / 40.0                # simulator default: window / 40
    leak_k = max(1, math.ceil(seats / 20))
    hdr = {"X-Admin-Token": token}
    # Shard clients over many small connection pools: one httpcore pool with
    # ~1000 connections spends O(n^2) time assigning requests to connections.
    n_pools = max(1, math.ceil(max_inflight / 40))
    limits = httpx.Limits(max_connections=48, max_keepalive_connections=48)
    pools = [httpx.AsyncClient(timeout=httpx.Timeout(60.0), limits=limits) for _ in range(n_pools)]
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as c:
        body = {"name": name or f"Replay {source} · {mode}", "mode": mode, "seats": seats,
                "gateways": gateways, "leak_k": leak_k, "leak_dt_s": leak_dt_s,
                "hold_timeout_s": hold_timeout_s, "max_attempts": 1, "pay_mean_s": pay_mean_s,
                "pay_cv": pay_cv, "seed": seed, "source": f"replay:{source}", "autostart": False}
        r = await c.post(f"{base}/api/live/sales", json=body, headers=hdr)
        r.raise_for_status()
        sale_id = r.json()["sale_id"]
        tiers = [t["code"] for t in r.json()["tiers"]]
        log(f"[replay] sale {sale_id}: {source} n={len(reqs)} paying={info['paying']} seats={seats} "
            f"mode={mode} G={gateways} compress={compress_s}s kappa={kappa:.1f}")
        await c.post(f"{base}/api/live/sales/{sale_id}/start", headers=hdr)
        st = Stats()
        sem = asyncio.Semaphore(max_inflight)
        loop = asyncio.get_running_loop()
        t_start = loop.time() + 0.5
        wall0 = time.time()

        async def progress():
            while True:
                await asyncio.sleep(10)
                log(f"[replay] t={loop.time() - t_start:6.1f}s done={len(st.outcomes)}/{len(reqs)} "
                    f"inflight={st.inflight} errors={st.errors}")
        prog = asyncio.create_task(progress())
        room_of = dict(zip(df["req_id"].astype(int), df["room_type"].astype(str)))
        tasks = [asyncio.create_task(_client(
            pools[i % n_pools], base, sale_id, rq, room_of.get(rq.req_id, tiers[0]) if room_of.get(rq.req_id) in tiers else tiers[0],
            t_start, sem, st, hdr)) for i, rq in enumerate(reqs)]
        await asyncio.gather(*tasks)
        prog.cancel()
        for pc in pools:
            await pc.aclose()
        wall = time.time() - wall0
        await asyncio.sleep(max(1.5, pay_mean_s * 3))   # let late results/refunds land
        await c.post(f"{base}/api/live/sales/{sale_id}/stop", headers=hdr)
        await asyncio.sleep(0.5)
        analysis = (await c.get(f"{base}/api/live/sales/{sale_id}/analysis")).json()
        snap = (await c.get(f"{base}/api/live/sales/{sale_id}", params={"seats": False})).json()
    des = des_prediction(reqs, mode, seats, gateways, hold_timeout_s, pay_mean_s, pay_cv, leak_k,
                         leak_dt_s, kappa, seed)
    des_out = des.pop("outcomes")
    from server.live.core import DES_OUTCOME

    same = sum(1 for k, v in st.outcomes.items() if DES_OUTCOME.get(v, v) == des_out.get(k))
    result = {
        "sale_id": sale_id, "source": source, "trace": info, "mode": mode,
        "params": {"seats": seats, "gateways": gateways, "hold_timeout_s": hold_timeout_s,
                   "pay_mean_s": pay_mean_s, "pay_cv": pay_cv, "leak_k": leak_k, "leak_dt_s": leak_dt_s,
                   "compress_s": compress_s, "kappa": kappa, "max_attempts": 1, "seed": seed,
                   "payment_latency": "modelled lognormal"},
        "replay_wall_s": wall,
        "client": {"join_ms": _pct(st.join_ms), "pay_ms": _pct(st.pay_ms),
                   "start_lag_ms": _pct(st.start_lag_ms), "max_inflight": st.max_inflight,
                   "errors": st.errors, "completed": len(st.outcomes)},
        "live": {
            "confirmed": analysis.get("allocation", {}).get("confirmed", 0),
            "outcomes": analysis.get("outcomes", {}),
            "time_to_sell_out_s": analysis.get("allocation", {}).get("time_to_sell_out_s"),
            "wait_s": analysis.get("waits", {}).get("des_comparable_wait_s"),
            "admit_wait_s": analysis.get("waits", {}).get("admit_wait_s"),
            "max_queue": analysis.get("throughput", {}).get("max_queue"),
            "gateway_utilisation": analysis.get("throughput", {}).get("gateway_utilisation"),
            "jain_cohort_success": analysis.get("fairness", {}).get("jain_cohort_success"),
            "audit": analysis.get("audit"),
            "engine_violations": snap.get("violations"),
        },
        "des": des,
        "per_request_agreement": {"same_outcome": same, "n": len(st.outcomes),
                                  "rate": same / len(st.outcomes) if st.outcomes else None},
    }
    log(f"[replay] done {sale_id}: live confirmed={result['live']['confirmed']} des confirmed={des['confirmed']} "
        f"agreement={result['per_request_agreement']['rate']} audit={result['live']['audit']}")
    return result


def _rel(p: Path) -> str:
    try:
        return p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://127.0.0.1:3507")
    ap.add_argument("--source", default="peak_day")
    ap.add_argument("--mode", default="virtual_queue")
    ap.add_argument("--compress-s", type=float, default=150.0)
    ap.add_argument("--gateways", type=int, default=8)
    ap.add_argument("--seats", type=int, default=None)
    ap.add_argument("--hold-timeout-s", type=float, default=10.0)
    ap.add_argument("--pay-mean-s", type=float, default=1.0)
    ap.add_argument("--pay-cv", type=float, default=0.5)
    ap.add_argument("--leak-dt-s", type=float, default=None)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-inflight", type=int, default=3000)
    ap.add_argument("--make-current", action="store_true")
    ap.add_argument("--name", default=None, help="sale name (default: 'Replay <source> · <mode>')")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    token = os.environ.get("BOOKING_ADMIN_TOKEN", "")
    if not token:
        raise SystemExit("set BOOKING_ADMIN_TOKEN (the server's admin token)")
    res = asyncio.run(run_replay(a.base.rstrip("/"), token, a.source, a.mode, a.compress_s, a.gateways,
                                 a.seats, a.hold_timeout_s, a.pay_mean_s, a.pay_cv, a.leak_dt_s, a.seed,
                                 a.max_inflight, a.make_current, name=a.name,
                                 log=lambda s: print(s, flush=True)))
    if not a.no_save:
        out = a.out or ADHOC_DIR / f"{a.source.replace(':', '_').replace('/', '_')}__{a.mode}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res, indent=2, default=float) + "\n", encoding="utf-8")
        print(f"[replay] wrote {_rel(out)}")


if __name__ == "__main__":
    main()
