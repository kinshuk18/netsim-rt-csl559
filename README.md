# Real-Time Booking System

> CSL559 Computer Systems Design (IIT Bhilai), sub-theme 5: **Booking Simulator and Trace Analysis**
> Team: Kinshuk Gupta (12341190), Maloth Madhu (12341370), Bhukya Raju (12340520)

A live, multi-user room-booking system you can use from a phone, driven and validated by **real booking
traces**. High demand meets limited rooms: requests queue, hold a room, pay through a payment gateway
with a fixed number of slots, and **a room is confirmed only after a successful payment**. Four
admission strategies run in the live engine and in a discrete-event simulator (DES) with identical semantics:

| Mode | Sub-theme | Rule |
|---|---|---|
| `baseline_race` | baseline | no queue; a request gets a room only if a room and a payment session are free at that instant |
| `virtual_queue` | ST1 | FIFO virtual queue, at most G concurrent payment sessions |
| `payment_queue` | ST2 | the first C arrivals enter a payment stage holding a room; G gateway calls at a time |
| `leaky_bucket` | ST3 | cumulative release `min(C, k*(1+floor(t/dt)))`; FIFO head takes an open slot |

**What is real:** the Hotel Booking Demand dataset (Antonio, de Almeida & Nunes, *Data in Brief* 22:41–49,
2019; 119,390 bookings) gives arrivals (per creation day), customer cohorts, room types, prices (median
ADR) and payment outcomes (`is_canceled == 0` ⇒ pays); plus traces captured from humans using the live
system. **What is modelled:** payment latency (lognormal) and intra-day arrival spacing (even, as the data
has no time of day). No synthetic arrivals are used outside `pytest`.

## 60-second quick start

**Linux (bash, e.g. Ubuntu 24.04 with python3.12)**

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p data/raw/booking        # real data (not in git)
curl -L -o data/raw/booking/hotel_bookings.csv \
  "https://raw.githubusercontent.com/rfordatascience/tidytuesday/master/data/2020/2020-02-11/hotels.csv"
.venv/bin/python scripts/ingest_booking.py && .venv/bin/python scripts/compute_capacity.py
export BOOKING_ADMIN_TOKEN='pick-a-long-random-string'   # optional; else generated and printed to the server log
.venv/bin/python -m server.live.run --port 3507          # or: bash scripts/run_live.sh
# second terminal, same BOOKING_ADMIN_TOKEN exported: replay the real peak day
.venv/bin/python scripts/replay_live.py --base http://127.0.0.1:3507 --source peak_day --mode virtual_queue --compress-s 150
```

**Windows (PowerShell)**

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
New-Item -ItemType Directory -Force data\raw\booking | Out-Null
Invoke-WebRequest -OutFile data\raw\booking\hotel_bookings.csv `
  "https://raw.githubusercontent.com/rfordatascience/tidytuesday/master/data/2020/2020-02-11/hotels.csv"
.venv\Scripts\python scripts\ingest_booking.py; .venv\Scripts\python scripts\compute_capacity.py
$env:BOOKING_ADMIN_TOKEN = 'pick-a-long-random-string'   # optional; else generated and printed to the server log
.venv\Scripts\python -m server.live.run --port 3507
# second window, same $env:BOOKING_ADMIN_TOKEN set: replay the real peak day
.venv\Scripts\python scripts\replay_live.py --base http://127.0.0.1:3507 --source peak_day --mode virtual_queue --compress-s 150
```

Open `http://<host>:3507/` (Book) and `http://<host>:3507/control.html` (Control Room; paste the admin token).
The server runs **one uvicorn worker** by design: each sale is an in-process asyncio actor.

| Page | What it is |
|---|---|
| `/` Book | phone-first: event card, real room types and prices, live seat map, join → queue position/ETA → held seat with countdown → pay (with a "make this payment fail" demo toggle) → ticket |
| `/control.html` Control Room | live KPIs, 1 Hz charts, consistency panel (invariant counters that must stay 0), create/stop sales, replay a real surge, CSV export |
| `/analysis.html` Trace Analysis | per sale: requests, queue length, payment outcomes, allocations, waits by cohort, fairness, gateway utilisation, independent audit |
| `/compare.html` Compare | same real trace under the 4 modes (live) + DES prediction + validation |
| `/lab.html` Simulator Lab | the BookSim DES views (shootout, sweeps, sensitivity, fairness, custom strategy) |

## Run a sale (humans)

Control Room → *Create a sale*: choose mode, seats C, gateways G, leak k/Δt, hold TTL (default 60 s), max
payment attempts (default 3), modelled latency. It becomes the current sale on the Book page immediately.

## Replay a real surge

Control Room → *Replay real surge*, or from a shell (server running):

```bash
BOOKING_ADMIN_TOKEN=... python scripts/replay_live.py --base http://127.0.0.1:3507 \
    --source peak_day --mode virtual_queue --compress-s 150
BOOKING_ADMIN_TOKEN=... python scripts/run_live_compare.py      # 2 regimes x 4 modes -> results/live/*.json
```

Each real request becomes an independent async HTTP client (`httpx.AsyncClient`) carrying its real cohort,
room type and payment outcome. A real day is compressed to `--compress-s` seconds; humans can book at the same time.
An ad-hoc replay writes its result to `data/live/replays/` (gitignored); only `run_live_compare.py` writes
`results/live/runs/`. `results/live/validation.json` compares each live replay with `engine/booking/sim.py` (the original BookSim DES)
on the same requests, modelled payment durations and parameters.

## Export a trace

- `GET /api/live/sales/{id}/events.csv`: one row per event (append-only log)
- `GET /api/live/sales/{id}/requests.csv`: one row per request (arrival, admit, attempts, outcome, seat, tiers, waits, cohort)
- `python scripts/export_capture.py --base http://127.0.0.1:3507 --sale <id>`: anonymised capture into
  `data/captured/` (replayable with `--source captured:data/captured/<id>_requests_anon.csv`)

## Tests

```bash
.venv/bin/python -m pytest -q          # includes 500-client concurrency invariants per mode and live core (virtual time) == DES equivalence
.venv/bin/python scripts/smoke_ui.py   # Playwright: Book flow end to end, Control Room, analysis pages, Simulator Lab
```

On Windows, `tests/test_booking_api.py::test_custom_valid_code_runs_without_fallback` is skipped (the
custom-strategy sandbox relies on POSIX fork + rlimits).

## Deploy (course server)

```bash
export BOOKING_ADMIN_TOKEN='...'; bash scripts/deploy_sys1.sh     # ssh -p 2507 student@10.1.75.40
```

Bash on the deploying machine; the server runs Ubuntu 24.04 with `python3.12` (`python3.12-venv` installed).
The script copies the code and dataset, builds the processed trace on the server, and starts **one** uvicorn
worker on container port 3000 (`APP_PORT` overrides; public port 3507, `EXTERNAL_PORT`) with `setsid nohup`, so it survives logout. The log goes to
`~/rtbs/data/live/server.log` (gitignored). The admin token is sent over SSH stdin, never on a command line.
Then open `http://10.1.75.40:3507/`.

Gitignored files the running app needs (the script stops with a clear message if they are missing):

| File | Needed for | Without it |
|---|---|---|
| `data/processed/hotel_requests.parquet` | real trace: replay, Simulator Lab runs, room prices | *Replay real surge* and `replay_live.py` fail; Lab simulations return an error; prices fall back to the CSV |
| `data/raw/booking/hotel_bookings.csv` | source of the parquet (built on the server by `ingest_booking.py`); price fallback | the parquet cannot be built, so deploy stops |

Created at runtime, no action needed: `data/live/live.db` (event store), `results/cache.duckdb` (Lab cache),
`data/live/server.log`. On a server you can also run `DETACH=1 bash scripts/run_live.sh`.

## Layout

- `server/live/`: live engine (`core.py` state machine, `actor.py` asyncio actor, `store.py` SQLite WAL, `api.py`, `analysis.py`, `virtual.py`)
- `engine/booking/`: the DES (strategies, sweeps, trace analysis)
- `scripts/`: ingest, replay, compare, export, deploy, smoke test
- `results/live/`: live compare/validation results; `results/booking/`: DES results
- `docs/`: architecture/methodology diagrams, `VIVA_QA.md`, `DEMO_SCRIPT.md`, `BUILD_LOG.md`
- `report/`: ACM report (`main.tex`)

## Honest limitations

Payment latency is modelled, not measured. Intra-day arrival times are unobserved (evenly spaced).
Cancellation is used as a proxy for non-payment. Capacity is inferred from peak occupancy. One process
holds the live state (scale-out needs a shared store and sticky routing per sale; see the report).
