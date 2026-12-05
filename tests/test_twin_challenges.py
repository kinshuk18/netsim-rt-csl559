"""Twin challenges: pass/fail of the start and reference designs, explainer, API (M3)."""

from __future__ import annotations

import os
from pathlib import Path
import time

import pytest

os.environ.setdefault("BOOKING_ADMIN_TOKEN", "test-admin-token")

from fastapi.testclient import TestClient  # noqa: E402

from server.main import app  # noqa: E402
from server.twin import challenges as ch  # noqa: E402
from server.twin.engine import TwinEngine  # noqa: E402
from server.twin.runner import REGISTRY  # noqa: E402

PARQUET_PATH = Path("data/processed/hotel_requests.parquet")
U1 = {"X-User-Id": "user-one"}


def _run(cid: str, design: str) -> tuple[TwinEngine, dict]:
    e = TwinEngine(ch.build_config(cid, design))
    e.run_until(float("inf"))
    return e, ch.verdict(cid, design, e)


@pytest.fixture(scope="module")
def results():
    return {(cid, d): _run(cid, d) for cid in ch.CHALLENGES for d in ("start", "reference")}


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
@pytest.mark.parametrize("cid", list(ch.CHALLENGES))
def test_start_design_fails_and_reference_passes(results, cid) -> None:
    _, start = results[(cid, "start")]
    _, ref = results[(cid, "reference")]
    assert start["passed"] is False, start["goals"]
    assert ref["passed"] is True, ref["goals"]
    assert ref["metrics"]["confirmed"] > 0


def test_all_challenges_use_real_traces_only() -> None:
    for cid in ch.CHALLENGES:
        for d in ("start", "reference"):
            cfg = ch.build_config(cid, d)
            assert cfg.traffic.source in ("peak_day", "default_window")


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_c1_explainer_names_the_overloaded_server(results) -> None:
    e, v = results[("c1", "start")]
    sat = ch.first_saturation(e)
    assert sat["node"] == "app0" and "server_queue_full" in sat["why"]
    text = " ".join(v["explain"])
    assert "First to saturate: app-1" in text
    top = [ln for ln in v["explain"] if ln.startswith("Top session outcomes")][0]
    assert top.startswith("Top session outcomes other than confirmed: server_queue_full")
    err = next(g for g in v["goals"] if g["label"] == "call errors < 1 %")
    assert err["ok"] is False and err["value"] > 50


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_c2_explainer_reports_the_failed_invariants(results) -> None:
    _, v = results[("c2", "start")]
    inv = [ln for ln in v["explain"] if ln.startswith("Invariant failed")][0]
    assert "oversell" in inv and "double_booking" in inv
    _, r = results[("c2", "reference")]
    assert "No invariant failed." in r["explain"]


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_c3_retry_storm_on_the_real_trace(results) -> None:
    _, s = results[("c3", "start")]
    _, r = results[("c3", "reference")]
    assert s["metrics"]["recovery_s"] is None or s["metrics"]["recovery_s"] > 15
    assert r["metrics"]["recovery_s"] is not None and r["metrics"]["recovery_s"] <= 15
    assert any(ln.startswith("Gateway: ") for ln in s["explain"])
    assert "First to saturate: the payment gateway" in " ".join(s["explain"])


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_c5_explainer_explains_the_dead_server(results) -> None:
    _, s = results[("c5", "start")]
    text = " ".join(s["explain"])
    assert "kept sending requests to app-1" in text and "server_down" in text
    lost = next(g for g in s["goals"] if g["label"] == "no lost bookings")
    assert lost["ok"] is True                         # bookings survive; the errors are what fail


# ------------------------------------------------------------------ API
@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.portal.call(REGISTRY.reset)
        yield c
        c.portal.call(REGISTRY.reset)


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_challenge_api_batch_run_and_verdict(client) -> None:
    lst = client.get("/api/twin/challenges").json()["challenges"]
    assert [c["id"] for c in lst] == ["c1", "c2", "c3", "c5"]
    assert client.post("/api/twin/challenges/c9/runs", json={}, headers=U1).status_code == 404
    assert client.post("/api/twin/challenges/c1/runs", json={"design": "custom", "custom": {"servers": 9}},
                       headers=U1).status_code == 422
    assert client.post("/api/twin/challenges/c1/runs", json={"design": "best"}, headers=U1).status_code == 422
    assert client.post("/api/twin/challenges/c1/runs", json={"kind": "stage"}, headers=U1).status_code == 401
    r = client.post("/api/twin/challenges/c2/runs", json={"design": "start", "clock": "batch"}, headers=U1)
    assert r.status_code == 200, r.text
    rid = r.json()["run_id"]
    t = time.time()
    while client.get(f"/api/twin/runs/{rid}/snapshot").json()["clock"]["state"] != "finished":
        assert time.time() - t < 60
        time.sleep(0.05)
    v = client.get(f"/api/twin/runs/{rid}/verdict").json()
    assert v["passed"] is False and v["challenge"] == "c2" and v["reference"]["passed"] is True
    assert any("oversell" in ln for ln in v["explain"])
    # a realtime challenge run is not finished yet; a plain run has no verdict
    r2 = client.post("/api/twin/challenges/c1/runs", json={"design": "custom", "custom": {"servers": 2}},
                     headers=U1).json()["run_id"]
    assert client.get(f"/api/twin/runs/{r2}/verdict").status_code == 409
    plain = client.post("/api/twin/runs", json={"config": {"traffic": {"max_requests": 20}}}, headers=U1).json()["run_id"]
    assert client.get(f"/api/twin/runs/{plain}/verdict").status_code == 404
