#!/usr/bin/env python3
"""Ingest real Hotel Booking Demand CSV into data/processed/hotel_requests.parquet."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

DEFAULT_INPUT = Path("data/raw/booking/hotel_bookings.csv")
DEFAULT_OUTPUT = Path("data/processed/hotel_requests.parquet")

OUTPUT_COLUMNS = [
    "req_id",
    "hotel",
    "arrival_date",
    "created_date",
    "created_day",
    "room_type",
    "assigned_room_type",
    "room_mismatch",
    "party",
    "nights",
    "deposit_type",
    "customer_type",
    "market_segment",
    "is_repeated_guest",
    "is_canceled",
    "wait_days",
    "adr",
]


def build_hotel_requests(raw_df: pd.DataFrame) -> pd.DataFrame:
    """Transform raw hotel_bookings DataFrame into sorted hotel_requests schema."""
    df = raw_df.copy()
    orig_order = np.arange(len(df), dtype=np.int64)

    arrival_date = pd.to_datetime(
        df["arrival_date_year"].astype(str)
        + "-"
        + df["arrival_date_month"].astype(str)
        + "-"
        + df["arrival_date_day_of_month"].astype(str),
        format="%Y-%B-%d",
    )
    lead_days = pd.to_timedelta(df["lead_time"].astype(np.int64), unit="D")
    created_date = arrival_date - lead_days
    min_created = created_date.min()
    created_day = (created_date - min_created).dt.days.astype(np.int64)

    reserved = df["reserved_room_type"].astype(str)
    assigned = df["assigned_room_type"].astype(str)
    children = df["children"].fillna(0).astype(np.int64)
    party = (
        df["adults"].astype(np.int64)
        + children
        + df["babies"].astype(np.int64)
    )
    nights = (
        df["stays_in_weekend_nights"].astype(np.int64)
        + df["stays_in_week_nights"].astype(np.int64)
    )

    out = pd.DataFrame(
        {
            "req_id": orig_order,
            "hotel": df["hotel"].astype(str),
            "arrival_date": arrival_date,
            "created_date": created_date,
            "created_day": created_day,
            "room_type": reserved,
            "assigned_room_type": assigned,
            "room_mismatch": (reserved != assigned).astype(bool),
            "party": party,
            "nights": nights,
            "deposit_type": df["deposit_type"].astype(str),
            "customer_type": df["customer_type"].astype(str),
            "market_segment": df["market_segment"].astype(str),
            "is_repeated_guest": df["is_repeated_guest"].astype(np.int64),
            "is_canceled": df["is_canceled"].astype(np.int64),
            "wait_days": df["days_in_waiting_list"].astype(np.int64),
            "adr": df["adr"].astype(np.float64),
            "_orig_order": orig_order,
        }
    )

    out = out.sort_values(
        by=["hotel", "created_date", "_orig_order"],
        kind="mergesort",
    ).reset_index(drop=True)

    return out[OUTPUT_COLUMNS]


def ingest_booking(
    input_path: Path = DEFAULT_INPUT,
    output_path: Path = DEFAULT_OUTPUT,
) -> pd.DataFrame:
    """Read raw booking CSV, transform, write parquet, and print counts per hotel."""
    raw_df = pd.read_csv(input_path)
    out_df = build_hotel_requests(raw_df)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    out_df.to_parquet(output_path, index=False)

    counts = out_df.groupby("hotel", sort=True).size()
    for hotel, count in counts.items():
        print(f"{hotel}: {count}")
    print(f"Total: {len(out_df)}")
    return out_df


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Hotel Booking Demand CSV.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    ingest_booking(args.input, args.output)


if __name__ == "__main__":
    main()
