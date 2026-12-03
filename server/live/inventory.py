"""Sale inventory derived from the real Hotel Booking Demand dataset.

- Tiers  = the hotel's 3 largest room types by inferred capacity
           (``data/processed/hotel_capacity.json``, from observed peak occupancy).
- Counts = proportional to those capacities, scaled to the sale size
           (largest-remainder rounding, at least one seat per tier).
- Price  = median real ``adr`` (average daily rate, EUR) per room type.
"""

from __future__ import annotations

from functools import lru_cache
import json
import math
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent.parent
REQUESTS_PATH = BASE_DIR / "data" / "processed" / "hotel_requests.parquet"
CAPACITY_PATH = BASE_DIR / "data" / "processed" / "hotel_capacity.json"
RAW_CSV_PATH = BASE_DIR / "data" / "raw" / "booking" / "hotel_bookings.csv"

DATA_SOURCE = (
    "Hotel Booking Demand dataset (Antonio, de Almeida & Nunes, Data in Brief 22:41-49, 2019): "
    "119,390 real bookings. Room types are anonymised letters in the source."
)


@lru_cache(maxsize=4)
def _median_adr(hotel: str) -> dict[str, float]:
    import pandas as pd

    if REQUESTS_PATH.exists():
        df = pd.read_parquet(REQUESTS_PATH, columns=["hotel", "room_type", "adr"])
    elif RAW_CSV_PATH.exists():
        df = pd.read_csv(RAW_CSV_PATH, usecols=["hotel", "reserved_room_type", "adr"]).rename(
            columns={"reserved_room_type": "room_type"})
    else:
        return {}
    sub = df[(df["hotel"] == hotel) & (df["adr"] > 0)]
    return {str(k): float(v) for k, v in sub.groupby("room_type")["adr"].median().items()}


def load_capacity() -> dict[str, dict[str, int]]:
    return json.loads(CAPACITY_PATH.read_text(encoding="utf-8"))


def scale_counts(weights: dict[str, int], total: int) -> dict[str, int]:
    """Largest-remainder apportionment with a minimum of 1 per tier."""
    keys = list(weights)
    if total < len(keys):
        keys = keys[:total]
    wsum = float(sum(weights[k] for k in keys))
    raw = {k: total * weights[k] / wsum for k in keys}
    out = {k: max(1, int(math.floor(raw[k]))) for k in keys}
    while sum(out.values()) > total:
        k = max((k for k in keys if out[k] > 1), key=lambda k: out[k] - raw[k])
        out[k] -= 1
    rem = sorted(keys, key=lambda k: raw[k] - math.floor(raw[k]), reverse=True)
    i = 0
    while sum(out.values()) < total:
        out[rem[i % len(rem)]] += 1
        i += 1
    return out


def build_inventory(hotel: str = "City Hotel", seats: int = 60, n_tiers: int = 3) -> dict[str, Any]:
    cap = load_capacity()[hotel]
    top = dict(sorted(cap.items(), key=lambda kv: kv[1], reverse=True)[:n_tiers])
    counts = scale_counts(top, seats)
    prices = _median_adr(hotel)
    tiers = []
    seat_list: list[tuple[str, str]] = []
    for code, n in counts.items():
        tiers.append({
            "code": code,
            "name": f"Room type {code}",
            "count": n,
            "capacity_real": int(top[code]),
            "price_eur": round(prices.get(code, 0.0), 2),
        })
        seat_list.extend((f"{code}{i + 1:03d}", code) for i in range(n))
    return {
        "hotel": hotel,
        "tiers": tiers,
        "seats": seat_list,
        "source": DATA_SOURCE + " Tier counts are proportional to capacity inferred from peak "
                  "occupancy; prices are the median real ADR per room type.",
    }
