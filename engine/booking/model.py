"""Data models and trace-to-arrival mapping for the booking DES."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional
import math

import numpy as np
import pandas as pd

STRATEGIES = (
    "baseline_race",
    "virtual_queue",
    "payment_queue",
    "leaky_bucket",
    "custom",
)

TERMINAL_OUTCOMES = (
    "confirmed",
    "pay_failed",
    "rejected_busy",
    "rejected_sold_out",
    "timed_out",
)


@dataclass
class BookingConfig:
    """Configuration for the booking discrete-event simulator.

    Assumptions:
    - Intra-day arrival timestamps are unobserved in the booking trace; requests
      sharing a ``created_day`` are spaced evenly across that day in dataset order
      using ``t = (created_day + frac) * 86400 / kappa``.
    - Payment processing duration is unobserved in the trace and modeled as a
      seeded ``lognormal(pay_mean_s, pay_cv)`` distribution.
    - Real payment outcome is replayed from ``is_canceled == 0``.
    """

    strategy: str = "baseline_race"
    seats: int = 100
    gateways: int = 8
    pay_mean_s: float = 1.0
    pay_cv: float = 0.5
    kappa: float = 2000.0
    leak_k: Optional[int] = None
    leak_dt_s: float = 1.0
    hold_timeout_s: Optional[float] = 30.0
    pay_slots: Optional[int] = None
    pay_deadline_s: Optional[float] = None
    seed: int = 42
    custom_code: Optional[str] = None

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise ValueError(
                f"Unknown booking strategy '{self.strategy}'. Expected one of {STRATEGIES}."
            )
        if self.seats < 0:
            raise ValueError(f"seats must be >= 0, got {self.seats}")
        if self.gateways < 1:
            raise ValueError(f"gateways must be >= 1, got {self.gateways}")
        if self.pay_mean_s <= 0.0:
            raise ValueError(f"pay_mean_s must be > 0, got {self.pay_mean_s}")
        if self.pay_cv < 0.0:
            raise ValueError(f"pay_cv must be >= 0, got {self.pay_cv}")
        if self.kappa <= 0.0:
            raise ValueError(f"kappa must be > 0, got {self.kappa}")
        if self.leak_k is None:
            self.leak_k = max(1, math.ceil(self.seats / 20)) if self.seats > 0 else 1
        if self.leak_k < 1:
            raise ValueError(f"leak_k must be >= 1, got {self.leak_k}")
        if self.leak_dt_s <= 0.0:
            raise ValueError(f"leak_dt_s must be > 0, got {self.leak_dt_s}")
        if self.hold_timeout_s is not None and self.hold_timeout_s <= 0.0:
            raise ValueError(
                f"hold_timeout_s must be > 0 or None, got {self.hold_timeout_s}"
            )
        if self.pay_slots is not None and self.pay_slots < 1:
            raise ValueError(f"pay_slots must be >= 1 or None, got {self.pay_slots}")
        if self.pay_deadline_s is not None and self.pay_deadline_s <= 0.0:
            raise ValueError(
                f"pay_deadline_s must be > 0 or None, got {self.pay_deadline_s}"
            )


@dataclass(slots=True)
class BookingRequest:
    """Single booking arrival entering the reservation DES."""

    req_id: int
    t_arrive: float
    pay_success: bool
    pay_duration_s: float
    is_canceled: int = 0
    customer_type: str = "Unknown"
    deposit_type: str = "Unknown"
    market_segment: str = "Unknown"
    is_repeated_guest: int = 0
    nights: int = 1
    party: int = 1
    adr: float = 0.0
    wait_days: int = 0


@dataclass(slots=True)
class BookingRecord:
    """Per-request terminal record emitted by the booking DES."""

    req_id: int
    t_arrive: float
    t_pay_start: Optional[float]
    t_end: float
    outcome: str
    wait_s: float
    customer_type: str = "Unknown"
    is_canceled: int = 0
    is_repeated_guest: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "req_id": self.req_id,
            "t_arrive": self.t_arrive,
            "t_pay_start": self.t_pay_start,
            "t_end": self.t_end,
            "outcome": self.outcome,
            "wait_s": self.wait_s,
            "customer_type": self.customer_type,
            "is_canceled": self.is_canceled,
            "is_repeated_guest": self.is_repeated_guest,
        }


@dataclass
class BookingSimResult:
    """Full result and invariant telemetry from a booking DES run."""

    config: BookingConfig
    records: list[BookingRecord]
    confirmed: int
    max_queue: int
    sell_out_time_s: Optional[float]
    min_held_seats: int
    max_held_seats: int
    max_occupied_seats: int
    t_first_arrive: float
    t_last_end: float
    max_concurrent_payments: int = 0
    max_payment_sessions: int = 0
    released_seats: int = 0
    leak_invariant_ok: bool = True
    time_to_first_confirm_s: Optional[float] = None
    queue_len_mean: float = 0.0
    queue_len_series: list[float] = field(default_factory=list)
    custom_status: Optional[str] = None
    custom_error: Optional[str] = None
    metrics: dict[str, Any] = field(default_factory=dict)


def sample_lognormal_durations(
    n: int,
    mean_s: float,
    cv: float,
    rng: np.random.Generator,
) -> np.ndarray:
    """Sample ``n`` payment durations with exact mean ``mean_s`` and CoV ``cv``.

    Assumes unobserved payment service times follow ``lognormal(mean_s, cv)``.
    """
    if n <= 0:
        return np.empty(0, dtype=np.float64)
    if mean_s <= 0.0:
        raise ValueError(f"mean_s must be > 0, got {mean_s}")
    if cv < 0.0:
        raise ValueError(f"cv must be >= 0, got {cv}")
    if cv == 0.0:
        return np.full(n, float(mean_s), dtype=np.float64)
    sigma2 = math.log(1.0 + cv * cv)
    sigma = math.sqrt(sigma2)
    mu = math.log(mean_s) - 0.5 * sigma2
    return rng.lognormal(mean=mu, sigma=sigma, size=n).astype(np.float64)


def requests_from_dataframe(
    df: pd.DataFrame,
    config: BookingConfig,
) -> list[BookingRequest]:
    """Convert a booking DataFrame into time-mapped ``BookingRequest`` objects.

    Requests sharing a ``created_day`` are spaced evenly across ``[0, 1)`` of
    that day in dataset order (``frac = idx_in_day / count_in_day``), because
    intra-day arrival timestamps are unobserved in the trace. Each timestamp is
    mapped via ``t = (created_day + frac) * 86400 / kappa``.
    """
    if df.empty:
        return []

    ordered = df.sort_values(by=["created_day"], kind="mergesort").reset_index(drop=True)
    day_counts = ordered.groupby("created_day", sort=False)["created_day"].transform("size")
    day_pos = ordered.groupby("created_day", sort=False).cumcount()
    frac = day_pos.to_numpy(dtype=np.float64) / day_counts.to_numpy(dtype=np.float64)
    created_day = ordered["created_day"].to_numpy(dtype=np.float64)
    t_arrives = (created_day + frac) * (86400.0 / float(config.kappa))

    rng = np.random.default_rng(config.seed)
    durations = sample_lognormal_durations(
        len(ordered), config.pay_mean_s, config.pay_cv, rng
    )

    req_ids = ordered["req_id"].to_numpy(dtype=np.int64)
    is_canceled_arr = ordered["is_canceled"].to_numpy(dtype=np.int64)
    customer_types = (
        ordered["customer_type"].astype(str).tolist()
        if "customer_type" in ordered.columns
        else ["Unknown"] * len(ordered)
    )
    deposit_types = (
        ordered["deposit_type"].astype(str).tolist()
        if "deposit_type" in ordered.columns
        else ["Unknown"] * len(ordered)
    )
    market_segments = (
        ordered["market_segment"].astype(str).tolist()
        if "market_segment" in ordered.columns
        else ["Unknown"] * len(ordered)
    )
    repeated = (
        ordered["is_repeated_guest"].to_numpy(dtype=np.int64)
        if "is_repeated_guest" in ordered.columns
        else np.zeros(len(ordered), dtype=np.int64)
    )
    nights = (
        ordered["nights"].to_numpy(dtype=np.int64)
        if "nights" in ordered.columns
        else np.ones(len(ordered), dtype=np.int64)
    )
    party = (
        ordered["party"].to_numpy(dtype=np.int64)
        if "party" in ordered.columns
        else np.ones(len(ordered), dtype=np.int64)
    )
    adr = (
        ordered["adr"].to_numpy(dtype=np.float64)
        if "adr" in ordered.columns
        else np.zeros(len(ordered), dtype=np.float64)
    )
    wait_days = (
        ordered["wait_days"].to_numpy(dtype=np.int64)
        if "wait_days" in ordered.columns
        else np.zeros(len(ordered), dtype=np.int64)
    )

    requests: list[BookingRequest] = []
    for i in range(len(ordered)):
        canceled = int(is_canceled_arr[i])
        requests.append(
            BookingRequest(
                req_id=int(req_ids[i]),
                t_arrive=float(t_arrives[i]),
                pay_success=(canceled == 0),
                pay_duration_s=float(durations[i]),
                is_canceled=canceled,
                customer_type=customer_types[i],
                deposit_type=deposit_types[i],
                market_segment=market_segments[i],
                is_repeated_guest=int(repeated[i]),
                nights=int(nights[i]),
                party=int(party[i]),
                adr=float(adr[i]),
                wait_days=int(wait_days[i]),
            )
        )
    return requests
