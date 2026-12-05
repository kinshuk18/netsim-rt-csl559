#!/usr/bin/env python3
"""BookSim Twin load test on ONE uvicorn worker (the deployment's configuration).

Starts a local server, then for speed 1 and speed 4 runs a stage run (real peak day x4,
8 app servers, our design) with, at the same time:
  * 100 concurrent SSE clients on /api/twin/runs/{id}/stream,
  * 150 phone joins spread over the window, each polling its ticket every 1 s
    (what twin-join.html does),
  * one client polling the live booking system's /api/live/current every 200 ms.
Reports tick mean / p99 / max and snapshot build time and size (from the server's
/perf endpoint), the SSE event rate per client, and the live API p95 latency.
Writes results/twin_load_test.json (read by scripts/make_twin_assets.py).

The load is generated here, outside the twin: the twin's arrivals stay the real trace;
the phones are the only injected sessions, as in the demo.

Usage: .venv/bin/python scripts/twin_load_test.py [--window 45] [--sse 100] [--phones 150]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "results" / "twin_load_test.json"
OURS = {"app": {"servers": 8}, "lb": {"algorithm": "p2c"}, "admission": {"mode": "st1"},
        "inventory": {"mode": "actor"}, "gateway": {"retry": "exp_jitter", "breaker": "on"},
        "client": {"refresh_s": 1.0, "refresh_max": 20}, "traffic": {"source": "peak_day", "surge": 4}}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    ys = sorted(xs)
    return ys[min(len(ys) - 1, int(q * len(ys)))]


async def sse_client(c: httpx.AsyncClient, url: str, stop: asyncio.Event, counts: list[int], sizes: list[int]) -> None:
    n = 0
    try:
        async with c.stream("GET", url, timeout=None) as r:
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    n += 1
                    if len(sizes) < 2000:
                        sizes.append(len(line) - 6)
                if stop.is_set():
                    break
    except (httpx.HTTPError, asyncio.CancelledError):
        pass
    counts.append(n)


async def phone(c: httpx.AsyncClient, base: str, rid: str, delay: float, stop: asyncio.Event,
                out: dict[str, int], lat: list[float]) -> None:
    await asyncio.sleep(delay)
    if stop.is_set():
        return
    uid = "load-" + secrets.token_hex(6)
    t0 = time.perf_counter()
    r = await c.post(f"{base}/api/twin/runs/{rid}/join", json={}, headers={"X-User-Id": uid})
    lat.append(1000 * (time.perf_counter() - t0))
    if r.status_code != 200:
        out["join_" + str(r.status_code)] = out.get("join_" + str(r.status_code), 0) + 1
        return
    out["joined"] = out.get("joined", 0) + 1
    tk = r.json()["ticket_id"]
    while not stop.is_set():
        await asyncio.sleep(1.0)
        t0 = time.perf_counter()
        v = (await c.get(f"{base}/api/twin/runs/{rid}/ticket/{tk}")).json()
        lat.append(1000 * (time.perf_counter() - t0))
        if v.get("outcome"):
            k = "confirmed" if v["outcome"] == "confirmed" else "failed"
            out[k] = out.get(k, 0) + 1
            return


async def live_poller(c: httpx.AsyncClient, base: str, stop: asyncio.Event, lat: list[float]) -> None:
    while not stop.is_set():
        t0 = time.perf_counter()
        try:
            await c.get(f"{base}/api/live/current", timeout=10)
            lat.append(1000 * (time.perf_counter() - t0))
        except httpx.HTTPError:
            lat.append(10_000.0)
        await asyncio.sleep(0.2)


async def one_speed(base: str, token: str, speed: float, window: float, n_sse: int, n_phones: int) -> dict:
    limits = httpx.Limits(max_connections=n_sse + n_phones + 20, max_keepalive_connections=n_sse + n_phones + 20)
    async with httpx.AsyncClient(limits=limits, timeout=30) as c:
        r = await c.post(f"{base}/api/twin/runs", headers={"X-Admin-Token": token},
                         json={"kind": "stage", "config": OURS, "autostart": True, "label": f"load test x{speed:g}"})
        r.raise_for_status()
        rid = r.json()["run_id"]
        (await c.post(f"{base}/api/twin/runs/{rid}/control", headers={"X-Admin-Token": token},
                      json={"action": "speed", "value": speed})).raise_for_status()
        stop = asyncio.Event()
        counts: list[int] = []
        sizes: list[int] = []
        phones: dict[str, int] = {}
        phone_lat: list[float] = []
        live_lat: list[float] = []
        tasks = [asyncio.create_task(sse_client(c, f"{base}/api/twin/runs/{rid}/stream", stop, counts, sizes))
                 for _ in range(n_sse)]
        tasks += [asyncio.create_task(phone(c, base, rid, window * 0.6 * i / max(1, n_phones), stop, phones, phone_lat))
                  for i in range(n_phones)]
        tasks.append(asyncio.create_task(live_poller(c, base, stop, live_lat)))
        t0 = time.perf_counter()
        await asyncio.sleep(window)
        perf = (await c.get(f"{base}/api/twin/runs/{rid}/perf")).json()
        stop.set()
        elapsed = time.perf_counter() - t0
        await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await c.post(f"{base}/api/twin/runs/{rid}/control", headers={"X-Admin-Token": token}, json={"action": "stop"})
    rates = [n / elapsed for n in counts]
    return {"speed": speed, "window_s": round(elapsed, 1), "sse_clients": n_sse, "phones_planned": n_phones,
            "ticks": perf["ticks"], "snapshot_build": perf["snapshot"], "snapshot_bytes": perf["snapshot_bytes"],
            "snapshot_bytes_mean_seen": round(statistics.mean(sizes)) if sizes else None,
            "lag_s_at_end": perf["lag_s"], "sim_t_at_end": perf["sim_t"],
            "sse_events_per_client_per_s": {"mean": round(statistics.mean(rates), 2) if rates else None,
                                            "min": round(min(rates), 2) if rates else None},
            "phones": phones, "phone_api_p95_ms": round(pct(phone_lat, 0.95) or 0, 1),
            "live_current_p95_ms": round(pct(live_lat, 0.95) or 0, 1),
            "live_current_max_ms": round(max(live_lat), 1) if live_lat else None,
            "live_current_n": len(live_lat)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--window", type=float, default=45.0, help="seconds of load per speed")
    ap.add_argument("--sse", type=int, default=100)
    ap.add_argument("--phones", type=int, default=150)
    ap.add_argument("--speeds", default="1,4")
    a = ap.parse_args()
    port = free_port()
    token = secrets.token_urlsafe(16)
    env = dict(os.environ, BOOKING_ADMIN_TOKEN=token, BOOKING_DB=str(Path(tempfile.mkdtemp()) / "load.db"))
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1",
                            "--port", str(port), "--workers", "1", "--log-level", "warning"],
                           cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(base + "/api/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        res = []
        for sp in [float(x) for x in a.speeds.split(",")]:
            r = asyncio.run(one_speed(base, token, sp, a.window, a.sse, a.phones))
            res.append(r)
            print(json.dumps(r, indent=1))
        out = {"generated_by": "scripts/twin_load_test.py", "workers": 1, "machine": "local laptop",
               "config": {"trace": "peak_day", "surge": 4, "servers": 8}, "runs": res}
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(out, indent=1) + "\n")
        print(f"wrote {OUT.relative_to(ROOT)}")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=8)
        except subprocess.TimeoutExpired:
            srv.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
