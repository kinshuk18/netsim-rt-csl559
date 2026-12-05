"""Twin Stage and phones: stage controls, decline action, snapshot extras, joins (M1, M2)."""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import time

import pytest

os.environ.setdefault("BOOKING_ADMIN_TOKEN", "test-admin-token")

from fastapi.testclient import TestClient  # noqa: E402

from server.live import api as live_api  # noqa: E402
from server.main import app  # noqa: E402
from server.twin import api as twin_api  # noqa: E402
from server.twin.config import TwinConfig  # noqa: E402
from server.twin.engine import HUMAN_RID0, TwinEngine  # noqa: E402
from server.twin.runner import REGISTRY  # noqa: E402

PARQUET_PATH = Path("data/processed/hotel_requests.parquet")
pytestmark = pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
ADMIN = {"X-Admin-Token": live_api.ADMIN_TOKEN}
USERS = {"refresh_s": 1.0, "refresh_max": 20}
NAIVE = {"app": {"servers": 1}, "lb": {"algorithm": "round_robin"}, "admission": {"mode": "none"},
         "gateway": {"retry": "immediate", "retry_max": 3}, "client": USERS}
OURS = {"app": {"servers": 3}, "lb": {"algorithm": "p2c"}, "admission": {"mode": "st1"},
        "gateway": {"retry": "exp_jitter", "breaker": "on"}, "client": USERS}


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.portal.call(REGISTRY.reset)
        yield c
        c.portal.call(REGISTRY.reset)


def _stage(c, cfg, autostart=True):
    r = c.post("/api/twin/runs", json={"kind": "stage", "config": cfg, "autostart": autostart, "label": "Our design"},
               headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["run_id"]


def _wait_ticket(c, rid, tk, timeout=30.0):
    t = time.time()
    while time.time() - t < timeout:
        v = c.get(f"/api/twin/runs/{rid}/ticket/{tk}").json()
        if v["outcome"]:
            return v
        time.sleep(0.05)
    raise AssertionError("ticket did not finish")


# ------------------------------------------------------------- stage control
def test_stage_speed_is_capped_at_4_and_stop_ends_the_run(client) -> None:
    rid = _stage(client, {"traffic": {"max_requests": 300}})
    ctl = f"/api/twin/runs/{rid}/control"
    assert client.post(ctl, json={"action": "speed", "value": 4}, headers=ADMIN).json()["speed"] == 4
    r = client.post(ctl, json={"action": "speed", "value": 8}, headers=ADMIN)
    assert r.status_code == 422 and "capped" in r.json()["detail"]
    assert client.get("/api/twin/stage").json()["run_id"] == rid
    assert client.get(f"/api/twin/runs/{rid}").json()["label"] == "Our design"
    assert client.post(ctl, json={"action": "stop"}, headers=ADMIN).json()["state"] == "stopped"
    assert client.post(ctl, json={"action": "stop"}, headers=ADMIN).status_code == 409
    # a stopped stage run no longer blocks a new one; /stage then points at the new run
    rid2 = _stage(client, {"traffic": {"max_requests": 300}})
    assert client.get("/api/twin/stage").json()["run_id"] == rid2
    with client.stream("GET", f"/api/twin/runs/{rid}/stream") as resp:
        text = resp.read().decode()
    assert "event: end" in text and '"stopped"' in text


def test_realtime_loops_unfreeze_gc_when_done(client) -> None:
    rid = _stage(client, {"traffic": {"max_requests": 200}})
    client.post(f"/api/twin/runs/{rid}/control", json={"action": "speed", "value": 4}, headers=ADMIN)
    t = time.time()
    while client.get(f"/api/twin/runs/{rid}/snapshot").json()["clock"]["state"] == "running":
        assert time.time() - t < 60
        time.sleep(0.1)
    assert gc.get_freeze_count() == 0


# ------------------------------------------------------------- decline action
@pytest.mark.parametrize("args", [{"rid": True}, {"rid": "5"}, {"rid": 1.5}, {"rid": -1}, {}, {"rid": 1, "x": 2}])
def test_decline_payment_args_are_whitelisted(client, args) -> None:
    rid = client.post("/api/twin/runs", json={"config": {"traffic": {"max_requests": 50}}},
                      headers={"X-User-Id": "user-one"}).json()["run_id"]
    r = client.post(f"/api/twin/runs/{rid}/chaos", json={"action": "decline_payment", "args": args},
                    headers={"X-User-Id": "user-one"})
    assert r.status_code == 422, r.text


def test_decline_payment_forces_the_next_attempt_to_decline() -> None:
    cfg = TwinConfig.model_validate({"sale": {"seats": 400}})
    base = TwinEngine(cfg)
    payer = next(a.rid for a in base.arrivals if a.pay_ok)
    s0 = base.run_batch()
    assert base.by_rid[payer].outcome == "confirmed"
    e = TwinEngine(cfg)
    e.chaos("decline_payment", {"rid": payer})
    s1 = e.run_batch()
    assert e.by_rid[payer].outcome == "payment_declined"
    assert s1["forced_declines"] == 1 and s1["confirmed"] == s0["confirmed"] - 1
    assert any(x["kind"] == "decline_payment" for x in s1["timeline"])
    assert all(v == 0 for v in s1["invariants"].values())


# ------------------------------------------------------------- snapshot extras
def test_snapshot_has_tiers_status_audit_and_stays_small() -> None:
    e = TwinEngine(TwinConfig.model_validate({**NAIVE, "traffic": {"surge": 4}}))
    for i in range(40):
        e.add_human(f"ph-user-{i:03d}")
    e.run_until(6.0)
    snap = e.snapshot()
    nodes = {n["id"]: n for n in snap["nodes"]}
    assert nodes["audit"]["tier"] == "AUDIT" and nodes["clients"]["tier"] == "TRAFFIC"
    assert nodes["app0"]["tier"] == "SERVICES" and nodes["app0"]["status"] == "Overloaded"
    assert nodes["app0"]["queue_cap"] == 64 and "little" in nodes["app0"]
    assert {n["status"] for n in snap["nodes"]} <= {"Healthy", "Degraded", "Overloaded", "Down", "Restarting"}
    assert snap["humans"]["joined"] == 40
    assert len(json.dumps(snap, separators=(",", ":"))) < 20_000
    assert snap["ends"] and all(len(x) == 5 for x in snap["ends"])
    h = e.history()
    assert len(h["t"]) == 6 and len(h["util"]["app0"]) == 6 and h["seats"] == e.C


def test_kill_server_marks_the_timeline_and_status() -> None:
    e = TwinEngine(TwinConfig.model_validate({**OURS, "traffic": {"surge": 1}}))
    e.run_until(10.0)
    e.chaos("kill_server", {"i": 1})
    e.run_until(10.5)
    st = {n["id"]: n["status"] for n in e.snapshot()["nodes"]}
    assert st["app1"] == "Down"
    e.run_until(16.0)
    kinds = [x["kind"] for x in e.timeline]
    assert "kill_server" in kinds and "lb_remove" in kinds
    e.chaos("restore_server", {"i": 1})
    e.run_until(16.01)
    assert {n["id"]: n["status"] for n in e.snapshot()["nodes"]}["app1"] == "Restarting"
    e.run_until(20.0)
    assert "lb_restore" in [x["kind"] for x in e.timeline]


# ------------------------------------------------------------- naive users refresh
def test_refresh_is_off_by_default_and_never_on_sold_out() -> None:
    assert TwinConfig().client.refresh_s == 0
    e = TwinEngine(TwinConfig.model_validate({**NAIVE, "traffic": {"surge": 1}}))
    s = e.run_batch()
    assert s["refreshes"] > 0
    assert all(x.refreshes <= 20 for x in e.sessions)
    assert all(v == 0 for v in s["invariants"].values())


# ------------------------------------------------------------- phones (engine)
def test_phone_fails_with_server_queue_full_on_naive_surge4() -> None:
    e = TwinEngine(TwinConfig.model_validate({**NAIVE, "traffic": {"surge": 4}}))
    t = 0.0
    while len(e.servers[0].queue) < e.servers[0].cap and t < 30:
        t += 0.01
        e.run_until(t)
    assert len(e.servers[0].queue) == e.servers[0].cap
    h = e.add_human("ph-tester")
    e.run_until(t + 6)
    assert h.outcome == "server_queue_full" and h.fail_node == "app0"
    assert h.rid > HUMAN_RID0 and h.tag == "P1"


def test_phone_with_declined_card_fails_at_the_gateway() -> None:
    e = TwinEngine(TwinConfig.model_validate({**OURS, "traffic": {"max_requests": 50}}))
    h = e.add_human("ph-tester", decline=True)
    e.run_batch()
    assert h.outcome == "payment_declined" and h.fail_node == "gateway"


# ------------------------------------------------------------- phones (API)
def test_join_through_to_confirmed(client) -> None:
    rid = _stage(client, {**OURS, "traffic": {"max_requests": 300}})
    client.post(f"/api/twin/runs/{rid}/control", json={"action": "speed", "value": 4}, headers=ADMIN)
    r = client.post(f"/api/twin/runs/{rid}/join", json={}, headers={"X-User-Id": "phone-aaaa"})
    assert r.status_code == 200, r.text
    tk = r.json()["ticket_id"]
    v = _wait_ticket(client, rid, tk)
    assert v["outcome"] == "confirmed" and v["twin_ticket"].startswith("TW-") and v["route"].startswith("app")
    assert any("arrive (phone)" in p[2] for p in v["path"])
    snap = client.get(f"/api/twin/runs/{rid}/snapshot").json()
    assert snap["humans"]["confirmed"] == 1
    assert client.get(f"/api/twin/runs/{rid}/ticket/tk_0000000000000000").status_code == 404
    assert client.get(f"/api/twin/runs/{rid}/ticket/../../x").status_code == 404


def test_join_rules_one_ticket_caps_and_sandbox(client, monkeypatch) -> None:
    sb = client.post("/api/twin/runs", json={"config": {"traffic": {"max_requests": 50}}, "autostart": True},
                     headers={"X-User-Id": "user-one"}).json()["run_id"]
    assert client.post(f"/api/twin/runs/{sb}/join", headers={"X-User-Id": "phone-aaaa"}).status_code == 403
    rid = _stage(client, {**OURS}, autostart=False)
    assert client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-aaaa"}).status_code == 409
    client.post(f"/api/twin/runs/{rid}/control", json={"action": "start"}, headers=ADMIN)
    client.post(f"/api/twin/runs/{rid}/control", json={"action": "pause"}, headers=ADMIN)
    assert client.post(f"/api/twin/runs/{rid}/join", headers={}).status_code == 401
    assert client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "a b"}).status_code == 422
    assert client.post(f"/api/twin/runs/{rid}/join", json={"decline": "yes", "x": 1},
                       headers={"X-User-Id": "phone-aaaa"}).status_code == 422
    r1 = client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-aaaa"})
    assert r1.status_code == 200
    r2 = client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-aaaa"})
    assert r2.status_code == 409 and "already" in r2.json()["detail"]
    # per-user token bucket: 2 joins at once, then one every 10 s
    eng = REGISTRY.runs[rid].engine
    eng.by_rid[r1.json()["rid"]].alive = False
    assert client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-aaaa"}).status_code == 200
    eng.humans[-1].alive = False
    r3 = client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-aaaa"})
    assert r3.status_code == 429
    # cap on phones per run
    monkeypatch.setattr(twin_api, "HUMANS_MAX", 4)
    assert client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-bbbb"}).status_code == 200
    assert client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-cccc"}).status_code == 200
    r = client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-dddd"})
    assert r.status_code == 429 and "phones" in r.json()["detail"]
    client.post(f"/api/twin/runs/{rid}/control", json={"action": "stop"}, headers=ADMIN)
    assert client.post(f"/api/twin/runs/{rid}/join", headers={"X-User-Id": "phone-eeee"}).status_code == 409


# ------------------------------------------------------------- hardening (M4)
def test_idle_runs_expire_with_an_injected_clock(client, monkeypatch) -> None:
    from server.twin import runner
    fake = [1000.0]
    monkeypatch.setattr(runner, "idle_clock", lambda: fake[0])
    sb = client.post("/api/twin/runs", json={"config": {"traffic": {"source": "peak_day"}}, "autostart": True},
                     headers={"X-User-Id": "user-one"}).json()["run_id"]
    st = _stage(client, {**OURS}, autostart=True)
    client.post(f"/api/twin/runs/{st}/control", json={"action": "pause"}, headers=ADMIN)
    assert client.get(f"/api/twin/runs/{sb}/snapshot").status_code == 200
    # just under the sandbox limit: still alive
    fake[0] += runner.SANDBOX_IDLE_S - 1
    time.sleep(0.2)
    assert REGISTRY.runs[sb].state == "running"
    # past it: the loop marks it expired and the registry purges it; the stage run (1 h limit) survives
    fake[0] += 2
    t = time.time()
    while REGISTRY.runs.get(sb) is not None and REGISTRY.runs[sb].state != "expired":
        assert time.time() - t < 5
        time.sleep(0.02)
    assert client.get(f"/api/twin/runs/{sb}/snapshot").status_code == 404
    assert client.get(f"/api/twin/runs/{st}/snapshot").status_code == 200
    fake[0] += runner.STAGE_IDLE_S + 1
    assert client.get(f"/api/twin/runs/{st}/snapshot").status_code == 404
    assert sb not in REGISTRY.runs and st not in REGISTRY.runs


def test_memory_stays_bounded_on_the_heaviest_preset() -> None:
    from server.twin import engine as twin_engine
    e = TwinEngine(TwinConfig.model_validate({**NAIVE, "traffic": {"surge": 4}}))
    for _ in range(5):
        e.add_human(f"ph-{_}")
    e.run_until(float("inf"))
    kept = [s for s in e.sessions if s.trace is not None and not s.human and not s.tracked]
    assert len(kept) <= twin_engine.TRACE_KEEP
    assert all(len(s.trace) <= twin_engine.TRACE_MAX for s in e.sessions if s.trace is not None)
    assert all(e.by_rid[h.rid].trace for h in e.humans)          # phones keep their trace
    assert len(e.ends) <= 240 and len(e.timeline) <= twin_engine.TIMELINE_MAX
    assert len(e.core.tickets) <= len(e.arrivals) * (USERS["refresh_max"] + 1) + len(e.humans)
    assert len(json.dumps(e.snapshot({}))) < 60_000
