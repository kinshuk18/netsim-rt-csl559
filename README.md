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

Deployed (IIT Bhilai campus network only): **http://10.1.75.40:3507/**

| Page | What it is |
|---|---|
| `/twin.html` Twin Stage | the real-time digital twin: the real trace as dots flowing through a simulated platform (edge, load balancer, app servers, booking core, DB, payment gateway, audit), charts, timeline, chaos, challenges |
| `/twin-join.html` | phone page: join the twin as one more user and follow your request in plain words |
| `/twin-race.html` A/B race | two designs, same real requests and seed, side by side |
| `/` Book | phone-first: event card, real room types and prices, live seat map, join → queue position/ETA → held seat with countdown → pay (with a "make this payment fail" demo toggle) → ticket |
| `/control.html` Control Room | live KPIs, 1 Hz charts, consistency panel (invariant counters that must stay 0), create/stop sales, replay a real surge, CSV export |
| `/analysis.html` Trace Analysis | per sale: requests, queue length, payment outcomes, allocations, waits by cohort, fairness, gateway utilisation, independent audit |
| `/compare.html` Compare | same real trace under the 4 modes (live) + DES prediction + validation |
| `/lab.html` Simulator Lab | the BookSim DES views (shootout, sweeps, sensitivity, fairness, custom strategy) |
| `/help.html` How to use | five steps for the live system, five for the Twin Stage |

## BookSim Twin: a real-time digital twin

**Demand is real** (the Hotel Booking Demand trace, peak day 2,509 requests, optionally surged);
**the infrastructure is a simulated digital twin; latencies, failures and user refreshes are modelled.**
Nothing the twin shows is a measurement of real servers.

Each real request is one simulated user. It passes an edge (optional token-bucket rate limiter), a load
balancer (round robin, least connections, power of two choices or consistent hash, with health checks),
1 to 8 app servers (worker slots, bounded queue, optional load shedding), the booking core (no waiting room,
ST1 virtual queue, ST2 payment queue, ST3 leaky bucket; inventory by actor, compare-and-set, row lock or none),
a database primary, a payment gateway (timeouts, retries: none / immediate / exponential / exponential with
jitter, circuit breaker) and an audit ledger that counts invariant violations. Each run is an asyncio task on
the server that advances the discrete-event model every 50 ms (at most 20 ms of work per tick) and streams a
snapshot at 10 Hz over SSE.

How to use it in a demo:

1. Open `/twin.html`, unlock with the admin token (Chaos panel, or reuse the Control Room's), choose
   *Naive* or *Our design*, the real peak day, surge 4x, speed 4x, and press **Start**.
2. Phones scan the QR code on the stage (or open `/twin-join.html`) and press **Join the twin**; the ringed dot
   with their tag is them. *Simulate a declined payment* makes their card fail.
3. Chaos (admin): kill / restore an app server, the LB or the DB, gateway outage or slowdown, traffic spike,
   or *Decline this payment* on a clicked dot. Every action is a mark on the timeline.
4. Challenges panel: C1 Tatkal surge, C2 Double booking, C3 Retry storm, C5 Server crash. Run the start design,
   read *Why it broke*, then *Apply reference design*. `/twin-race.html` races two designs.

API (all under `/api/twin`, parameters whitelisted and bounded): `POST /runs` (stage runs need
`X-Admin-Token`; sandbox runs belong to `X-User-Id`, at most 4 at a time), `POST /runs/{id}/control`
(start, pause, resume, step, speed, stop), `POST /runs/{id}/chaos`, `GET /runs/{id}/stream` (SSE),
`/snapshot`, `/summary`, `/history`, `/request/{rid}`, `POST /runs/{id}/join` (stage runs only, one live
ticket per phone, token bucket per phone, at most 300 phones), `GET /runs/{id}/ticket/{tid}`,
`GET /challenges`, `POST /challenges/{cid}/runs`, `GET /runs/{id}/verdict`, `GET /runs/{id}/perf`.

Load test on one worker: `.venv/bin/python scripts/twin_load_test.py` (100 SSE clients, 150 phones,
peak day x4, 8 servers; writes `results/twin_load_test.json`). Report numbers:
`.venv/bin/python scripts/make_twin_assets.py`. Screenshots: `.venv/bin/python scripts/twin_screens.py`.

## Run a sale (humans)

Control Room → *Create a sale*: choose mode, seats C, gateways G, leak k/Δt, hold TTL (default 60 s), max
payment attempts (default 3), modelled latency. It becomes the current sale on the Book page immediately.

## Replay a real surge

Control Room → *Replay real surge*, or from a shell (server running):

```bash
BOOKING_ADMIN_TOKEN=... python scripts/replay_live.py --base http://127.0.0.1:3507 \
    --source peak_day --mode virtual_queue --compress-s 150
BOOKING_ADMIN_TOKEN=... python scripts/run_live_compare.py      # 2 regimes x 4 modes -> results/live/*.json
python scripts/report_numbers.py > docs/report_numbers.txt      # report numbers and tables -> report/tables/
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
.venv/bin/python scripts/smoke_ui.py   # Playwright: Book flow end to end, Control Room, analysis pages, Simulator Lab, Twin Stage, phone, challenge, race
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
- `server/twin/`: BookSim Twin (`engine.py` model, `runner.py` real-time runs, `api.py`, `config.py` whitelist, `challenges.py`, `phones.py`)
- `engine/booking/`: the DES (strategies, sweeps, trace analysis)
- `scripts/`: ingest, replay, compare, export, deploy, smoke test
- `results/live/`: live compare/validation results; `results/booking/`: DES results
- `docs/`: architecture/methodology diagrams, `VIVA_QA.md`, `VIVA_TWIN.md`, `DEMO_SCRIPT.md`, `SLIDES_UPDATE.md`, `TWIN_PROGRESS.md`, `BUILD_LOG.md`, `screens/`
- `report/`: ACM report (`main.tex`)

## Honest limitations

Payment latency is modelled, not measured. Intra-day arrival times are unobserved (evenly spaced).
Cancellation is used as a proxy for non-payment. Capacity is inferred from peak occupancy. One process
holds the live state (scale-out needs a shared store and sticky routing per sale; see the report).
The Twin Stage's servers, load balancer, database and gateway are simulated: their latencies, capacities and
failures are modelled parameters, and naive users' refresh clicks are a modelled behaviour (1 s, at most 20 times).
