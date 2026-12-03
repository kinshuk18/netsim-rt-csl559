"""FastAPI router for Hotel Booking Surge Simulator endpoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from engine.booking.model import STRATEGIES

BASE_DIR = Path(__file__).resolve().parent.parent
BOOKING_RESULTS_DIR = BASE_DIR / "results" / "booking"
REQUESTS_PARQUET_PATH = BASE_DIR / "data" / "processed" / "hotel_requests.parquet"
CAPACITY_JSON_PATH = BASE_DIR / "data" / "processed" / "hotel_capacity.json"

PRECOMPUTED_FILES: dict[str, Path] = {
    "trace_series": BOOKING_RESULTS_DIR / "trace_series.json",
    "sweep": BOOKING_RESULTS_DIR / "sweep.json",
    "shootout": BOOKING_RESULTS_DIR / "shootout.json",
    "sensitivity": BOOKING_RESULTS_DIR / "sensitivity.json",
    "headline": BOOKING_RESULTS_DIR / "headline_booking.json",
}

router = APIRouter(prefix="/api/booking", tags=["booking"])


def _read_json_if_exists(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


@router.get("/meta")
def get_booking_meta() -> dict[str, Any]:
    """Return dataset availability, strategies, hotel/room inventory, and defaults."""
    capacity = _read_json_if_exists(CAPACITY_JSON_PATH) or {}
    headline = _read_json_if_exists(PRECOMPUTED_FILES["headline"]) or {}
    return {
        "dataset_available": REQUESTS_PARQUET_PATH.exists(),
        "strategies": list(STRATEGIES),
        "hotels": capacity,
        "defaults": headline.get("default_config", {}),
    }


@router.get("/{name}")
def get_precomputed_booking(name: str) -> Any:
    """Return a precomputed booking JSON artifact from the strict allowlist."""
    target = PRECOMPUTED_FILES.get(name)
    if target is None or not target.exists():
        return JSONResponse(
            status_code=404,
            content={"error": f"Unknown or missing booking result '{name}'"},
        )
    return _read_json_if_exists(target)
