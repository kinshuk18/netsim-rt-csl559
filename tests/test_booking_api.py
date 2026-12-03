"""FastAPI TestClient tests for /api/booking/* endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import sys

import pytest

from server import booking_api
from server.main import app

PARQUET_PATH = Path("data/processed/hotel_requests.parquet")
client = TestClient(app)


def test_get_booking_meta() -> None:
    resp = client.get("/api/booking/meta")
    assert resp.status_code == 200
    body = resp.json()
    assert {"dataset_available", "strategies", "hotels", "defaults"} <= set(body.keys())
    assert isinstance(body["dataset_available"], bool)
    assert "virtual_queue" in body["strategies"]
    assert "City Hotel" in body["hotels"]
    assert body["defaults"].get("hotel") == "City Hotel"


@pytest.mark.parametrize(
    ("name", "expected_keys"),
    [
        ("trace_series", {"hotels"}),
        ("sweep", {"rho_grid", "slo_wait_s", "strategies"}),
        ("shootout", {"hotel", "room_type", "rhos", "by_rho"}),
        ("sensitivity", {"rho", "pay_deadline_s", "leak_k", "top5_windows"}),
        ("headline", {"default_config", "window_burstiness", "detections", "best_worst", "vq_vs_pq"}),
    ],
)
def test_get_precomputed_booking_endpoints(name: str, expected_keys: set[str]) -> None:
    resp = client.get(f"/api/booking/{name}")
    assert resp.status_code == 200
    assert expected_keys <= set(resp.json().keys())


@pytest.mark.parametrize("bad_name", ["unknown_artifact", "..headline", "cache.duckdb"])
def test_get_booking_invalid_name_returns_404(bad_name: str) -> None:
    resp = client.get(f"/api/booking/{bad_name}")
    assert resp.status_code == 404
    assert "error" in resp.json()


def test_simulate_validation_ranges() -> None:
    for payload in (
        {"gateways": 0},
        {"gateways": 65},
        {"scarcity": 0.5},
        {"scarcity": 11.0},
        {"rho": 0.01},
        {"rho": 31.0},
    ):
        resp = client.post("/api/booking/simulate", json=payload)
        assert resp.status_code == 422


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_simulate_returns_200_and_caches() -> None:
    payload = {
        "hotel": "City Hotel",
        "room_type": "A",
        "strategy": "virtual_queue",
        "scarcity": 2.0,
        "gateways": 8,
        "pay_mean_s": 1.0,
        "pay_cv": 0.5,
        "rho": 0.7,
        "seed": 42,
    }
    r1 = client.post("/api/booking/simulate", json=payload)
    assert r1.status_code == 200
    body1 = r1.json()
    assert {"metrics", "queue_len_series", "outcomes", "cohort_success"} <= set(body1.keys())
    assert len(body1["queue_len_series"]) == 100
    assert body1["outcomes"]["confirmed"] == body1["metrics"]["confirmed"]

    r2 = client.post("/api/booking/simulate", json=payload)
    assert r2.status_code == 200
    assert r2.json()["cached"] is True


def test_simulate_returns_503_when_parquet_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(booking_api, "REQUESTS_PARQUET_PATH", tmp_path / "missing.parquet")
    resp = client.post("/api/booking/simulate", json={"strategy": "virtual_queue", "rho": 0.7})
    assert resp.status_code == 503
    assert resp.json() == {"error": "dataset not on this server; use precomputed endpoints"}


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
def test_custom_rejects_import_os_without_executing(tmp_path: Path) -> None:
    marker = tmp_path / "pwned.txt"
    evil_code = (
        "import os\n"
        "def select_next(queue, now, state):\n"
        f"    os.system('touch {marker}')\n"
        "    return 0\n"
    )
    resp = client.post(
        "/api/booking/custom",
        json={"strategy": "custom", "rho": 0.7, "seed": 42, "code": evil_code},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert not marker.exists()
    assert body["fallback_used"] is True
    assert body["metrics"].get("custom_status") == "fallback"


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet absent")
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="sandbox child relies on POSIX fork + rlimits; Windows spawn exceeds the 5 s limit",
)
def test_custom_valid_code_runs_without_fallback() -> None:
    good_code = (
        "def select_next(queue, now, state):\n"
        "    return 0\n"
    )
    resp = client.post(
        "/api/booking/custom",
        json={"strategy": "custom", "rho": 0.7, "seed": 42, "code": good_code},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["fallback_used"] is False
    assert body["metrics"]["confirmed"] > 0
