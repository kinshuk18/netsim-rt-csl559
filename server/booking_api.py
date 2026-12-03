"""FastAPI router for Hotel Booking Surge Simulator endpoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from engine.booking.cli import _load_window_slice, _run_on_slice
from engine.booking.model import STRATEGIES, BookingConfig, requests_from_dataframe
from engine.booking.sweep import compute_kappa_for_rho
from engine.sandbox import run_sandboxed_booking_simulation
from server.cache import get_cache

BASE_DIR = Path(__file__).resolve().parent.parent
BOOKING_RESULTS_DIR = BASE_DIR / "results" / "booking"
REQUESTS_PARQUET_PATH = BASE_DIR / "data" / "processed" / "hotel_requests.parquet"
CAPACITY_JSON_PATH = BASE_DIR / "data" / "processed" / "hotel_capacity.json"
DEFAULT_WINDOW_DAYS = 7
DEFAULT_KAPPA = 2000.0
DEFAULT_HOLD_TIMEOUT_S = 30.0

PRECOMPUTED_FILES: dict[str, Path] = {
    "trace_series": BOOKING_RESULTS_DIR / "trace_series.json",
    "sweep": BOOKING_RESULTS_DIR / "sweep.json",
    "shootout": BOOKING_RESULTS_DIR / "shootout.json",
    "sensitivity": BOOKING_RESULTS_DIR / "sensitivity.json",
    "headline": BOOKING_RESULTS_DIR / "headline_booking.json",
}

router = APIRouter(prefix="/api/booking", tags=["booking"])


class BookingSimulateRequest(BaseModel):
    hotel: str = Field(default="City Hotel")
    room_type: str = Field(default="A")
    strategy: str = Field(default="virtual_queue")
    scarcity: float = Field(default=2.0, ge=1.0, le=10.0)
    gateways: int = Field(default=8, ge=1, le=64)
    pay_mean_s: float = Field(default=1.0, gt=0.0, le=60.0)
    pay_cv: float = Field(default=0.5, ge=0.0, le=5.0)
    rho: Optional[float] = Field(default=None, ge=0.05, le=30.0)
    leak_k: Optional[int] = Field(default=None, ge=1)
    leak_dt_s: Optional[float] = Field(default=None, gt=0.0)
    pay_deadline_s: Optional[float] = Field(default=None, gt=0.0)
    seed: int = Field(default=42)

    @field_validator("strategy")
    @classmethod
    def _validate_strategy(cls, v: str) -> str:
        if v not in STRATEGIES:
            raise ValueError(f"Unknown strategy '{v}'. Must be one of {STRATEGIES}.")
        return v


class BookingCustomRequest(BookingSimulateRequest):
    strategy: str = Field(default="custom")
    code: str = Field(..., max_length=5000)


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


def _format_sim_response(
    req: BookingSimulateRequest,
    metrics: dict[str, Any],
    kappa: float,
    start_day: int,
    end_day: int,
    demand_r: int,
    seats_c: int,
) -> dict[str, Any]:
    return {
        "metrics": metrics,
        "queue_len_series": metrics["queue_len_series"],
        "outcomes": {
            "confirmed": metrics["confirmed"],
            "pay_failed": metrics["pay_failed"],
            "rejected_busy": metrics["rejected_busy"],
            "rejected_sold_out": metrics["rejected_sold_out"],
            "timed_out": metrics["timed_out"],
        },
        "cohort_success": {
            "by_customer_type": metrics["cohort_success_by_customer_type"],
            "by_is_repeated_guest": metrics["cohort_success_by_is_repeated_guest"],
        },
        "config": {
            "hotel": req.hotel,
            "room_type": req.room_type,
            "strategy": req.strategy,
            "window": f"{start_day}..{end_day}",
            "window_days": DEFAULT_WINDOW_DAYS,
            "R": demand_r,
            "S": metrics["paying_demand_S"],
            "C": seats_c,
            "scarcity": req.scarcity,
            "gateways": req.gateways,
            "pay_mean_s": req.pay_mean_s,
            "pay_cv": req.pay_cv,
            "rho": req.rho,
            "kappa": float(kappa),
            "leak_k": req.leak_k,
            "leak_dt_s": req.leak_dt_s,
            "pay_deadline_s": req.pay_deadline_s,
            "seed": req.seed,
        },
    }


def _load_slice_and_kappa(req: BookingSimulateRequest):
    win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info = (
        _load_window_slice(
            hotel=req.hotel,
            room_type=req.room_type,
            window_days=DEFAULT_WINDOW_DAYS,
            scarcity=req.scarcity,
            window_start_day=None,
            requests_path=REQUESTS_PARQUET_PATH,
            capacity_path=CAPACITY_JSON_PATH,
        )
    )
    kappa = (
        compute_kappa_for_rho(
            rho=req.rho,
            gateways=req.gateways,
            window_real_seconds=DEFAULT_WINDOW_DAYS * 86400.0,
            num_requests=len(win_df),
            pay_mean_s=req.pay_mean_s,
        )
        if req.rho is not None
        else DEFAULT_KAPPA
    )
    return win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info, kappa


@router.post("/simulate")
def post_booking_simulate(req: BookingSimulateRequest) -> Any:
    """Run booking DES on the default window for the given hotel/room_type."""
    if not REQUESTS_PARQUET_PATH.exists():
        return JSONResponse(
            status_code=503,
            content={"error": "dataset not on this server; use precomputed endpoints"},
        )

    cache = get_cache()
    config_dict = req.model_dump()
    config_dict["trace_path"] = str(REQUESTS_PARQUET_PATH)
    config_dict["policy"] = req.strategy
    config_dict["endpoint"] = "booking_simulate"

    cached = cache.get(config_dict)
    if cached:
        cached["cached"] = True
        return cached

    try:
        win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info, kappa = (
            _load_slice_and_kappa(req)
        )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})

    demand_r, seats_c, _, metrics = _run_on_slice(
        win_df=win_df,
        strategy=req.strategy,
        hotel=req.hotel,
        room_type=req.room_type,
        window_days=DEFAULT_WINDOW_DAYS,
        scarcity=req.scarcity,
        start_day=start_day,
        end_day=end_day,
        paying_demand_s=paying_demand_s,
        seats=seats,
        capacity_proxy=capacity_proxy,
        win_info=win_info,
        kappa=kappa,
        gateways=req.gateways,
        pay_mean_s=req.pay_mean_s,
        pay_cv=req.pay_cv,
        leak_k=req.leak_k,
        leak_dt_s=req.leak_dt_s,
        hold_timeout_s=DEFAULT_HOLD_TIMEOUT_S,
        pay_slots=None,
        pay_deadline_s=req.pay_deadline_s,
        seed=req.seed,
        custom_code=None,
    )
    response = _format_sim_response(req, metrics, kappa, start_day, end_day, demand_r, seats_c)
    response["cached"] = False
    cache.put(config_dict, response)
    return response


@router.post("/custom")
def post_booking_custom(req: BookingCustomRequest) -> Any:
    """Run sandboxed custom selector on the default window with FCFS fallback."""
    if not REQUESTS_PARQUET_PATH.exists():
        return JSONResponse(
            status_code=503,
            content={"error": "dataset not on this server; use precomputed endpoints"},
        )

    cache = get_cache()
    config_dict = req.model_dump()
    config_dict["strategy"] = "custom"
    config_dict["trace_path"] = str(REQUESTS_PARQUET_PATH)
    config_dict["policy"] = "custom"
    config_dict["endpoint"] = "booking_custom"

    cached = cache.get(config_dict)
    if cached:
        cached["cached"] = True
        return cached

    try:
        win_df, start_day, end_day, paying_demand_s, seats, capacity_proxy, win_info, kappa = (
            _load_slice_and_kappa(req)
        )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})

    window_seconds = (DEFAULT_WINDOW_DAYS * 86400.0) / float(kappa)
    eff_leak_dt_s = (window_seconds / 40.0) if req.leak_dt_s is None else float(req.leak_dt_s)
    cfg = BookingConfig(
        strategy="custom",
        seats=seats,
        gateways=req.gateways,
        pay_mean_s=req.pay_mean_s,
        pay_cv=req.pay_cv,
        kappa=kappa,
        leak_k=req.leak_k,
        leak_dt_s=eff_leak_dt_s,
        hold_timeout_s=DEFAULT_HOLD_TIMEOUT_S,
        pay_slots=None,
        pay_deadline_s=req.pay_deadline_s,
        seed=req.seed,
        custom_code=None,
    )
    requests = requests_from_dataframe(win_df, cfg)
    metrics, fallback_used = run_sandboxed_booking_simulation(req.code, requests, cfg)
    metrics["hotel"] = req.hotel
    metrics["room_type"] = req.room_type
    metrics["window_days"] = DEFAULT_WINDOW_DAYS
    metrics["window_created_day_start"] = start_day
    metrics["window_created_day_end"] = end_day
    metrics["scarcity"] = float(req.scarcity)
    metrics["paying_demand_S"] = paying_demand_s
    metrics["capacity_proxy"] = capacity_proxy
    metrics["hotel_cancel_rate"] = win_info["hotel_cancel_rate"]
    metrics["window_cancel_threshold"] = win_info["threshold"]
    metrics["window_top5"] = win_info["top_windows"]
    metrics["window_741_747"] = win_info["window_741_747"]
    metrics["window_selection_relaxed"] = win_info["relaxed"]

    req_for_fmt = req.model_copy(update={"strategy": "custom"})
    response = _format_sim_response(
        req_for_fmt, metrics, kappa, start_day, end_day, len(requests), seats
    )
    response["fallback_used"] = bool(fallback_used)
    response["cached"] = False
    cache.put(config_dict, response)
    return response
