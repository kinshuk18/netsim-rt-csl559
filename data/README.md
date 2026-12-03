# BookSim Data README

This project uses the Hotel Booking Demand dataset as the primary trace source for booking simulation and analysis.

## Dataset

| Dataset | Rows | Citation |
| :--- | ---: | :--- |
| Hotel Booking Demand | 119,390 | Antonio et al. (2019), DOI 10.1016/j.dib.2018.11.126 |

Download the CSV to the expected raw path:

```bash
curl -L -o data/raw/booking/hotel_bookings.csv "https://raw.githubusercontent.com/rfordatascience/tidytuesday/master/data/2020/2020-02-11/hotels.csv"
```

## Processing Pipeline

Run the dataset preparation pipeline from repository root:

```bash
.venv/bin/python scripts/ingest_booking.py
.venv/bin/python scripts/compute_capacity.py
.venv/bin/python scripts/precompute_booking.py
```

## Notes

- Raw source file location: `data/raw/booking/hotel_bookings.csv`
- Derived artifacts are written under `data/processed/` and `results/booking/`.
- The pipeline is deterministic for fixed seeds and fixed source data.
