#!/usr/bin/env python3
"""Compute per-hotel, per-room-type peak observed capacity from hotel_requests.parquet."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

DEFAULT_INPUT = Path("data/processed/hotel_requests.parquet")
DEFAULT_OUTPUT = Path("data/processed/hotel_capacity.json")


def compute_hotel_capacity(df: pd.DataFrame) -> dict[str, dict[str, int]]:
    """Return {hotel: {room_type: capacity}} using peak non-canceled nightly occupancy."""
    active = df[(df["is_canceled"] == 0) & (df["nights"] > 0)]
    capacity: dict[str, dict[str, int]] = {}

    for hotel in sorted(df["hotel"].unique()):
        hotel_df = df[df["hotel"] == hotel]
        hotel_active = active[active["hotel"] == hotel]
        room_caps: dict[str, int] = {}

        for room_type in sorted(hotel_df["room_type"].unique()):
            sub = hotel_active[hotel_active["room_type"] == room_type]
            if sub.empty:
                room_caps[str(room_type)] = 1
                continue

            starts = pd.Series(1, index=sub["arrival_date"])
            ends = pd.Series(
                -1,
                index=sub["arrival_date"] + pd.to_timedelta(sub["nights"], unit="D"),
            )
            deltas = pd.concat([starts, ends]).groupby(level=0).sum().sort_index()
            peak = int(deltas.cumsum().max())
            room_caps[str(room_type)] = max(1, peak)

        capacity[str(hotel)] = room_caps

    return capacity


def write_capacity(
    input_path: Path = DEFAULT_INPUT,
    output_path: Path = DEFAULT_OUTPUT,
) -> dict[str, dict[str, int]]:
    """Load hotel requests parquet and write hotel_capacity.json."""
    df = pd.read_parquet(input_path)
    capacity = compute_hotel_capacity(df)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(capacity, indent=2) + "\n", encoding="utf-8")
    return capacity


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute hotel room-type capacities.")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    cap = write_capacity(args.input, args.output)
    for hotel, rooms in cap.items():
        print(f"{hotel}: total={sum(rooms.values())}, types={rooms}")


if __name__ == "__main__":
    main()
