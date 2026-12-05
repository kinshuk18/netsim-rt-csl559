"""BookSim Twin API (/api/twin) and realtime performance.

Tests 9 and 10 of the P1a spec.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import statistics
import time

import pytest

os.environ.setdefault("BOOKING_ADMIN_TOKEN", "test-admin-token")

from fastapi.testclient import TestClient  # noqa: E402

from server.live import api as live_api  # noqa: E402
from server.main import app  # noqa: E402
from server.twin.config import TwinConfig  # noqa: E402
from server.twin.engine import TwinEngine  # noqa: E402
from server.twin.runner import REGISTRY  # noqa: E402

ADMIN = {"X-Admin-Token": live_api.ADMIN_TOKEN}
U1 = {"X-User-Id": "user-one"}
U2 = {"X-User-Id": "user-two"}
PARQUET_PATH = Path("data/processed/hotel_requests.parquet")
SMALL = {"traffic": {"max_requests": 300}}


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.portal.call(REGISTRY.reset)
        yield c
        c.portal.call(REGISTRY.reset)


def _create(c, cfg=None, headers=U1, **kw):
    return c.post("/api/twin/runs", json={"config": cfg if cfg is not None else SMALL, **kw}, headers=headers)


def _wait(c, rid, state="finished", timeout=60.0):
    t = time.time()
    while time.time() - t < timeout:
        snap = c.get(f"/api/twin/runs/{rid}/snapshot").json()
        if snap["clock"]["state"] == state:
            return snap
        time.sleep(0.05)
    raise AssertionError(f"run did not reach {state}")


# -------------------------------------------------------------- validation
@pytest.mark.parametrize("cfg", [
    {"traffic": {"surge": 3}}, {"traffic": {"surge": 2.0}}, {"traffic": {"surge": True}},
    {"traffic": {"source": "synthetic"}}, {"admission": {"mode": "fifo"}}, {"app": {"servers": 9}},
    {"app": {"servers": 2, "speed_factors": [1, 1, 1]}}, {"gateway": {"retry": "forever"}},
    {"lb": {"algorithm": "random"}}, {"inventory": {"mode": "optimistic"}}, {"nope": 1},
    {"traffic": {"max_requests": 50_001}},
    {"chaos": [{"at_s": 1, "action": "kill_server", "args": {"i": 5}}]},
    {"chaos": [{"at_s": 1, "action": "rm_rf", "args": {}}]},
])
def test_bad_config_is_422(client, cfg) -> None:
    r = _create(client, cfg)
    assert r.status_code == 422, r.text


def test_bad_kind_and_bad_user_id_are_422(client) -> None:
    assert _create(client, kind="prod").status_code == 422
    assert _create(client, headers={"X-User-Id": "a b"}).status_code == 422


def test_unknown_run_is_404(client) -> None:
    for path in ("snapshot", "summary", "request/1", "stream"):
        assert client.get(f"/api/twin/runs/tw_nope/{path}").status_code == 404
    assert client.post("/api/twin/runs/tw_nope/control", json={"action": "start"}, headers=U1).status_code == 404
    assert client.post("/api/twin/runs/tw_nope/chaos", json={"action": "kill_lb"}, headers=U1).status_code == 404


# --------------------------------------------------------- lifecycle / auth
@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_sandbox_lifecycle_ownership_and_states(client) -> None:
    r = _create(client)
    assert r.status_code == 200, r.text
    body = r.json()
    rid = body["run_id"]
    assert body["owner"] == "user-one" and body["requests"] == 300

    ctl = f"/api/twin/runs/{rid}/control"
    assert client.post(ctl, json={"action": "start"}).status_code == 401
    assert client.post(ctl, json={"action": "start"}, headers=U2).status_code == 403
    assert client.post(ctl, json={"action": "pause"}, headers=U1).status_code == 409   # not running yet
    # step a created run: it becomes paused at t = 2
    r = client.post(ctl, json={"action": "step", "value": 2}, headers=U1)
    assert r.status_code == 200 and r.json()["state"] == "paused"
    assert client.get(f"/api/twin/runs/{rid}/snapshot").json()["clock"]["t"] == pytest.approx(2.0)
    assert client.post(ctl, json={"action": "step", "value": 0}, headers=U1).status_code == 422
    assert client.post(ctl, json={"action": "speed", "value": 9}, headers=U1).status_code == 422
    assert client.post(ctl, json={"action": "speed", "value": 0.1}, headers=U1).status_code == 422
    assert client.post(ctl, json={"action": "warp"}, headers=U1).status_code == 422
    assert client.post(ctl, json={"action": "start"}, headers=U1).status_code == 409   # paused: resume
    assert client.post(ctl, json={"action": "speed", "value": 8}, headers=U1).json()["speed"] == 8
    assert client.post(ctl, json={"action": "resume"}, headers=U1).json()["state"] == "running"
    assert client.post(ctl, json={"action": "resume"}, headers=U1).status_code == 409
    assert client.post(ctl, json={"action": "step"}, headers=U1).status_code == 409    # running
    assert client.post(ctl, json={"action": "pause"}, headers=U1).json()["state"] == "paused"
    t_paused = client.get(f"/api/twin/runs/{rid}/snapshot").json()["clock"]["t"]
    time.sleep(0.3)
    assert client.get(f"/api/twin/runs/{rid}/snapshot").json()["clock"]["t"] == t_paused

    # chaos: owner only, whitelisted, validated
    ch = f"/api/twin/runs/{rid}/chaos"
    assert client.post(ch, json={"action": "kill_lb"}, headers=U2).status_code == 403
    assert client.post(ch, json={"action": "drop_db"}, headers=U1).status_code == 422
    assert client.post(ch, json={"action": "kill_server", "args": {"i": 2}}, headers=U1).status_code == 422
    assert client.post(ch, json={"action": "kill_server", "args": {"i": True}}, headers=U1).status_code == 422
    assert client.post(ch, json={"action": "kill_server", "args": {"i": "0"}}, headers=U1).status_code == 422
    assert client.post(ch, json={"action": "gateway_slowdown", "args": {"factor": 3}}, headers=U1).status_code == 422
    r = client.post(ch, json={"action": "kill_server", "args": {"i": 1}}, headers=U1)
    assert r.status_code == 200 and r.json()["at_s"] == pytest.approx(t_paused, abs=1e-3)
    r = client.post(ch, json={"action": "restore_server", "args": {"i": 1}, "at_s": t_paused + 5}, headers=U1)
    assert r.status_code == 200 and r.json()["at_s"] == pytest.approx(t_paused + 5)  # absolute sim time

    # finish the run with large steps from the paused state
    state = "paused"
    for _ in range(100):
        state = client.post(ctl, json={"action": "step", "value": 60}, headers=U1).json()["state"]
        if state == "finished":
            break
    assert state == "finished"
    assert client.get(f"/api/twin/runs/{rid}/snapshot").json()["clock"]["finished"] is True
    assert client.post(ctl, json={"action": "step"}, headers=U1).status_code == 409
    assert client.post(ctl, json={"action": "resume"}, headers=U1).status_code == 409
    assert client.post(ch, json={"action": "kill_lb"}, headers=U1).status_code == 409
    s = client.get(f"/api/twin/runs/{rid}/summary").json()
    assert all(v == 0 for v in s["invariants"].values())
    assert [c["action"] for c in s["chaos_log"]] == ["kill_server", "restore_server"]


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_batch_run_snapshot_stream_summary_and_request(client) -> None:
    r = _create(client, {"traffic": {"max_requests": 600}, "track": [0]}, clock="batch", autostart=True)
    assert r.status_code == 200, r.text
    rid = r.json()["run_id"]
    snap = _wait(client, rid)
    raw = client.get(f"/api/twin/runs/{rid}/snapshot").content
    assert len(raw) < 20_000
    for k in ("clock", "nodes", "edges", "dots", "tracked", "recent_events", "metrics"):
        assert k in snap
    assert {n["id"] for n in snap["nodes"]} >= {"clients", "edge", "lb", "app0", "app1", "gateway", "db"}
    assert "invariants" in snap["metrics"]

    with client.stream("GET", f"/api/twin/runs/{rid}/stream") as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        text = resp.read().decode()
    events = [blk for blk in text.split("\n\n") if blk.strip()]
    assert events[0].startswith("event: snapshot") and events[-1].startswith("event: end")
    first = json.loads(events[0].split("data: ", 1)[1])
    assert first["clock"]["state"] == "finished"

    s = client.get(f"/api/twin/runs/{rid}/summary").json()
    assert s["finished"] and s["sessions"]["started"] == 600
    some = next(iter(s["series"]["t"]), None)
    assert some is not None
    # look up a request that exists in this trace
    eng = REGISTRY.runs[rid].engine
    real = eng.arrivals[0].rid
    q = client.get(f"/api/twin/runs/{rid}/request/{real}")
    assert q.status_code == 200 and q.json()["id"] == real
    assert client.get(f"/api/twin/runs/{rid}/request/999999999").status_code == 404


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_stream_in_realtime_at_10hz(client) -> None:
    rid = _create(client, autostart=True).json()["run_id"]
    t = time.time()
    with client.stream("GET", f"/api/twin/runs/{rid}/stream", params={"max_events": 6}) as resp:
        blocks = [b for b in resp.read().decode().split("\n\n") if b.strip()]
    dt = time.time() - t
    assert len(blocks) == 6 and all(b.startswith("event: snapshot") for b in blocks)
    assert 0.4 <= dt < 3.0                                # 6 snapshots, 5 gaps of 100 ms
    clocks = [json.loads(b.split("data: ", 1)[1])["clock"]["t"] for b in blocks]
    assert clocks == sorted(clocks) and clocks[-1] > clocks[0]


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_sandbox_cap_is_429_and_stage_needs_admin_one_at_a_time(client) -> None:
    for _ in range(4):
        assert _create(client).status_code == 200
    assert _create(client).status_code == 429

    assert _create(client, kind="stage", headers={}).status_code == 401
    assert _create(client, kind="stage", headers={"X-Admin-Token": "wrong"}).status_code == 403
    r = _create(client, kind="stage", headers=ADMIN)
    assert r.status_code == 200, r.text
    sid = r.json()["run_id"]
    assert _create(client, kind="stage", headers=ADMIN).status_code == 409
    ctl = f"/api/twin/runs/{sid}/control"
    assert client.post(ctl, json={"action": "start"}, headers=U1).status_code == 401
    assert client.post(ctl, json={"action": "start"}, headers=ADMIN).status_code == 200
    ch = f"/api/twin/runs/{sid}/chaos"
    assert client.post(ch, json={"action": "kill_db"}, headers=U1).status_code == 401
    assert client.post(ch, json={"action": "kill_db"}, headers=ADMIN).status_code == 200


def test_defaults_endpoint(client) -> None:
    d = client.get("/api/twin/defaults").json()
    assert d["config"]["app"]["servers"] == 2 and d["config"]["gateway"]["G"] == 8
    assert "server_queue_full" in d["reasons"] and "kill_server" in d["chaos_actions"]


# ---------------------------------------------------------- 10. performance
@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_realtime_tick_cost_peak_day_surge4_8_servers() -> None:
    """At speed 1 a 50 ms tick advances 50 ms of sim time; it must cost far less than 50 ms."""
    cfg = TwinConfig.model_validate({"traffic": {"surge": 4}, "app": {"servers": 8}})
    e = TwinEngine(cfg)
    ticks, snaps = [], []
    sim = 0.0
    while True:
        sim += 0.05
        t = time.perf_counter()
        done = e.run_until(sim)
        ticks.append(time.perf_counter() - t)
        if len(ticks) % 2 == 0:                          # snapshots at 10 Hz
            t = time.perf_counter()
            snap = e.snapshot()
            snaps.append(time.perf_counter() - t)
        if done:
            break
    ticks.sort()
    snaps.sort()
    mean_ms = 1000 * statistics.mean(ticks)
    p99_ms = 1000 * ticks[int(0.99 * len(ticks))]
    print(f"\n[twin perf] ticks={len(ticks)} mean={mean_ms:.3f} ms p99={p99_ms:.3f} ms "
          f"max={1000 * ticks[-1]:.3f} ms snapshot mean={1000 * statistics.mean(snaps):.3f} ms "
          f"p99={1000 * snaps[int(0.99 * len(snaps))]:.3f} ms events={e.events_processed}")
    assert e.finished and e.sold() == e.C
    assert mean_ms < 5.0
    assert p99_ms < 25.0
    assert 1000 * statistics.mean(snaps) < 10.0
    assert len(json.dumps(snap, separators=(",", ":"))) < 20_000
