"""Tests for booking trace ingestion and room-type capacity computation."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from scripts.compute_capacity import compute_hotel_capacity
from scripts.ingest_booking import OUTPUT_COLUMNS, build_hotel_requests

RAW_PATH = Path("data/raw/booking/hotel_bookings.csv")
PARQUET_PATH = Path("data/processed/hotel_requests.parquet")
CAPACITY_PATH = Path("data/processed/hotel_capacity.json")


@pytest.mark.skipif(not PARQUET_PATH.exists(), reason="hotel_requests.parquet is absent")
def test_parquet_columns_and_sort_order() -> None:
    df = pd.read_parquet(PARQUET_PATH)
    assert list(df.columns) == OUTPUT_COLUMNS
    assert int(df["created_day"].min()) == 0
    assert (df["created_day"] == (df["created_date"] - df["created_date"].min()).dt.days).all()

    re_sorted = df.sort_values(
        by=["hotel", "created_date", "req_id"],
        kind="mergesort",
    ).reset_index(drop=True)
    assert df["req_id"].equals(re_sorted["req_id"])


@pytest.mark.skipif(
    not (PARQUET_PATH.exists() and RAW_PATH.exists()),
    reason="hotel_requests.parquet or raw hotel_bookings.csv is absent",
)
def test_parquet_row_count_and_created_date_equals_arrival_minus_lead_time() -> None:
    df = pd.read_parquet(PARQUET_PATH)
    raw = pd.read_csv(RAW_PATH)
    assert len(df) == len(raw)

    lead_days = pd.to_timedelta(raw.loc[df["req_id"], "lead_time"].to_numpy(), unit="D")
    expected_created = df["arrival_date"] - lead_days
    assert (df["created_date"] == expected_created).all()


@pytest.mark.skipif(
    not (PARQUET_PATH.exists() and CAPACITY_PATH.exists()),
    reason="hotel_requests.parquet or hotel_capacity.json is absent",
)
def test_hotel_capacity_at_least_one() -> None:
    df = pd.read_parquet(PARQUET_PATH)
    capacity = json.loads(CAPACITY_PATH.read_text(encoding="utf-8"))

    assert set(capacity.keys()) == set(df["hotel"].unique())
    for hotel, hotel_df in df.groupby("hotel"):
        assert set(capacity[hotel].keys()) == set(hotel_df["room_type"].unique())
        for room_type, cap in capacity[hotel].items():
            assert isinstance(cap, int), f"{hotel}/{room_type} capacity not int"
            assert cap >= 1, f"{hotel}/{room_type} capacity < 1: {cap}"


def test_build_hotel_requests_unit() -> None:
    raw = pd.DataFrame(
        [
            {
                "hotel": "Resort Hotel",
                "is_canceled": 0,
                "lead_time": 10,
                "arrival_date_year": 2016,
                "arrival_date_month": "July",
                "arrival_date_day_of_month": 15,
                "stays_in_weekend_nights": 1,
                "stays_in_week_nights": 2,
                "adults": 2,
                "children": float("nan"),
                "babies": 1,
                "market_segment": "Direct",
                "is_repeated_guest": 0,
                "reserved_room_type": "A",
                "assigned_room_type": "B",
                "deposit_type": "No Deposit",
                "days_in_waiting_list": 0,
                "customer_type": "Transient",
                "adr": 120.5,
            },
            {
                "hotel": "City Hotel",
                "is_canceled": 1,
                "lead_time": 5,
                "arrival_date_year": 2016,
                "arrival_date_month": "July",
                "arrival_date_day_of_month": 10,
                "stays_in_weekend_nights": 0,
                "stays_in_week_nights": 3,
                "adults": 1,
                "children": 0.0,
                "babies": 0,
                "market_segment": "Online TA",
                "is_repeated_guest": 1,
                "reserved_room_type": "C",
                "assigned_room_type": "C",
                "deposit_type": "Non Refund",
                "days_in_waiting_list": 4,
                "customer_type": "Contract",
                "adr": 90.0,
            },
        ]
    )
    out = build_hotel_requests(raw)
    assert list(out.columns) == OUTPUT_COLUMNS
    assert len(out) == 2
    assert list(out["hotel"]) == ["City Hotel", "Resort Hotel"]
    assert list(out["created_day"]) == [0, 0]
    assert bool(out.loc[1, "room_mismatch"]) is True
    assert bool(out.loc[0, "room_mismatch"]) is False
    assert int(out.loc[1, "party"]) == 3
    assert int(out.loc[1, "nights"]) == 3
    assert out.loc[1, "created_date"] == out.loc[1, "arrival_date"] - pd.Timedelta(days=10)


def test_compute_hotel_capacity_unit() -> None:
    df = pd.DataFrame(
        [
            {"hotel": "H1", "room_type": "A", "arrival_date": pd.Timestamp("2016-07-01"), "nights": 3, "is_canceled": 0},
            {"hotel": "H1", "room_type": "A", "arrival_date": pd.Timestamp("2016-07-02"), "nights": 2, "is_canceled": 0},
            {"hotel": "H1", "room_type": "A", "arrival_date": pd.Timestamp("2016-07-02"), "nights": 2, "is_canceled": 1},
            {"hotel": "H1", "room_type": "P", "arrival_date": pd.Timestamp("2016-07-01"), "nights": 1, "is_canceled": 1},
        ]
    )
    cap = compute_hotel_capacity(df)
    assert cap == {"H1": {"A": 2, "P": 1}}
