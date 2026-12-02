# NetSim-RT Assumptions & Network Architecture

## Port Mapping (sys1: 10.1.75.40)
- sys1 runs inside an isolated container/VM environment with NAT port forwarding:
  - External port `2507` -> Internal container port `22` (SSH)
  - External port `3507` -> Internal container port `3000` (FastAPI / NetSim-RT Web App)
  - External port `5507` -> Internal container port `5000`
- External port `3507` is directly reachable from the campus LAN (`http://10.1.75.40:3507`) when uvicorn binds to `0.0.0.0:3000`.
- SSH Tunnel Fallback: `ssh -N -f -L 3607:localhost:3000 -p 2507 student@10.1.75.40` accesses the app at `http://localhost:3607`.

## Trace Assumptions
- NASA-HTTP 1995 & WorldCup98 traces do not record per-request service time. Service time is derived from payload byte size via calibrated transfer model (`transmission_time = bytes / bandwidth + base_latency`), matching empirical HTTP/1.0 server dynamics (Arlitt & Williamson 1996).
- Synthetic data is strictly prohibited in real presets and evaluation; used only in isolated unit tests.

## Booking Trace Assumptions (Hotel Booking Demand, Antonio et al. 2019)
- Intra-day timestamps are unobserved: `created_date` is derived at daily resolution (`arrival_date - lead_time` days), with tie-breaking preserved via original CSV row order. In the booking DES (`engine/booking/model.py`), requests sharing a `created_day` are spaced evenly across `[0, 1)` of that day in dataset order and mapped via `t = (created_day + frac) * 86400 / kappa`.
- User IDs are removed in the public dataset, so fairness is evaluated by booking cohort (`deposit_type`, `customer_type`, `market_segment`, `is_repeated_guest`) rather than individual user identity.
- Booking cancellation (`is_canceled`) is treated as a proxy for payment non-completion / abandoned hold during reservation settlement (`pay_success = (is_canceled == 0)`).
- Payment duration is unobserved in the trace and modeled as a seeded `lognormal(pay_mean_s, pay_cv)` random variable (`np.random.default_rng(seed)`).
- Room-type capacity (`hotel_capacity.json`) is inferred as the observed peak nightly occupancy across non-canceled stays (`arrival_date .. arrival_date + nights - 1`), floored at 1 for room types with zero non-canceled stays (e.g., `P`).
- In the booking DES (`engine/booking/cli.py`), `seats = ceil(S / scarcity)` (default `scarcity = 2.0`, where `S` is the count of `is_canceled == 0` requests in the selected window) models a stylized release pool rather than per-night hotel inventory; `hotel_capacity.json` is retained as a printed reference capacity proxy only.

