# BookSim: Booking Simulator and Trace Analysis

> CSL559 - Computer Systems Design, Sub-theme 5: Booking Simulator and Trace Analysis  
> Team: Kinshuk Gupta (12341190), Maloth Madhu (12341370), Bhukya Raju (12340520)

## 1. Pitch

BookSim is a trace-driven booking systems simulator focused on reservation intake, queueing behavior, fairness across customer cohorts, and capacity pressure under bursty demand. It uses a real hotel booking dataset for event ordering and outcomes, then layers explicit system-model components for unobserved timing and operational controls.

The goal is not to claim perfect production realism. The goal is to create an auditable systems model where each approximation is explicit, testable, and reproducible.

## 2. Architecture and Methodology

![BookSim architecture](docs/architecture.png)

![BookSim methodology](docs/methodology.png)

## 3. Dataset

BookSim is built around the Hotel Booking Demand dataset.

| Dataset | Rows | Source | Citation |
| :--- | ---: | :--- | :--- |
| Hotel Booking Demand | 119,390 | Public CSV mirror (TidyTuesday) | Antonio et al. (2019), DOI 10.1016/j.dib.2018.11.126 |

Download command:

```bash
curl -L -o data/raw/booking/hotel_bookings.csv "https://raw.githubusercontent.com/rfordatascience/tidytuesday/master/data/2020/2020-02-11/hotels.csv"
```

## 4. What Is Real vs. Modelled

- Real (from dataset): booking attributes, arrival dates, stay lengths, cancellation label, customer and channel cohorts.
- Modelled (in simulator): intra-day event timing, payment duration distribution, seat pool release abstraction, and queue scheduling policy effects.

## 5. Setup and Local Run

From repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Data and precomputation pipeline
.venv/bin/python scripts/ingest_booking.py
.venv/bin/python scripts/compute_capacity.py
.venv/bin/python scripts/precompute_booking.py

# Local demo server
bash scripts/demo_local.sh
```

Default app URL: http://127.0.0.1:3507

## 6. Tests and Smoke Checks

```bash
.venv/bin/pytest -q
.venv/bin/python scripts/smoke_ui.py
```

## 7. Live Deployment Access

- Campus network URL: http://10.1.75.40:3507
- SSH tunnel fallback:

```bash
ssh -N -f -L 3607:localhost:3507 -p 2507 student@10.1.75.40
```

Then open: http://localhost:3607

## 8. Repository Layout

- `engine/` core simulator engine, booking model, policies, sweep tooling
- `server/` API and UI serving layer
- `scripts/` ingestion, capacity estimation, precompute, smoke checks, utility runners
- `data/raw/booking/` raw booking CSV input
- `data/processed/` processed artifacts used by the simulator
- `results/booking/` generated run outputs and headline summaries
- `tests/` unit and integration test coverage
- `docs/` report-supporting documentation

Headline outputs are tracked in `results/booking/headline_booking.json`.

## 9. Honest Limitations

- Intra-day booking timing is unobserved in the source data.
- Cancellation is used as a booking-completion proxy.
- Capacity is inferred from observed peak occupancy, not true inventory disclosure.
- Seat pool is stylized for controlled experiments.
- Payment duration is a model parameter, not directly logged by the source trace.
- Fairness is measured by cohort because user IDs are removed.

## 10. Team

| Name | Roll Number |
| :--- | :--- |
| Kinshuk Gupta | 12341190 |
| Maloth Madhu | 12341370 |
| Bhukya Raju | 12340520 |
