# Slides update: 4 new slides for the BookSim Twin

Insert after the live-system slides. Screenshots are in `docs/screens/` (regenerate with
`.venv/bin/python scripts/twin_screens.py`). Numbers from `scripts/make_twin_assets.py` and
`results/twin_load_test.json`. Plain layout: white background, navy `#0F1B3D` title bar, system font, no
gradients, no icons. Footer on every slide: "Demand: real Hotel Booking Demand trace. Infrastructure:
simulated digital twin. Latencies: modelled."

---

## Slide 1: BookSim Twin: real demand, simulated platform

Image: `docs/screens/stage_running.png` (left, about 60 % width).

- Every dot is one real request from the dataset's busiest day (2,509 requests)
- Tiers: traffic, edge, services, data, payments, audit; each card shows live status
- Runs in real time on the server: model advanced every 50 ms, snapshot at 10 Hz, dots at 60 fps
- Phones scan a QR and become users inside the twin
- Modelled, not measured: server, LB, DB and gateway latencies, capacities and failures

Speaker note: "The live booking system is unchanged. The twin adds what one process cannot show
honestly: load balancing, crashes and retry storms, on the same real demand."

---

## Slide 2: Why it breaks: overload you can see

Image: `docs/screens/node_overloaded.png` (left) and `docs/screens/phone_failure.png` (right, phone frame).

- Naive design (1 server, no waiting room, immediate retries), peak day at 4x
- app-1 queue 64 of 64, utilisation 100 %: 81.54 % of calls fail, 7 of 92 rooms sold
- The phone says why, in plain words: "app-1 is overloaded: its queue was full (HTTP 503)"
- Inspector: queue, utilisation, latency percentiles and a Little's law check (L = lambda W)
- Users who fail press refresh (modelled, same for every design), which deepens the overload

---

## Slide 3: Challenges: break it, explain it, fix it

Table (from `report/tables/twin_numbers.tex`):

| Challenge (real peak day) | Start design | Reference design |
|---|---|---|
| C1 Tatkal surge (4x) | fail: 81.54 % call errors | pass: 0.00 % |
| C2 Double booking (10x, no lock) | fail: 29 violations | pass: 0 |
| C3 Retry storm (gateway outage) | fail: goodput back after 70 s | pass: 8 s |
| C5 Server crash (kill app-1) | fail: 18.96 % call errors | pass: 0.13 % |

- "Why it broke" is computed from the run: first component to saturate, how long the LB kept sending to a
  dead server, top failure reasons, failed invariants
- Chaos on stage: kill a server, LB or DB, gateway outage or slowdown, decline one phone's payment

---

## Slide 4: Same requests, two designs, one worker

Image: `docs/screens/ab_race.png`.

- A/B race: same real trace, same seed, started together; only the design differs
- Our design (waiting room, 3 servers with power of two choices, actor inventory, backoff + jitter +
  breaker): 92 of 92 rooms, 0.00 % errors; naive: 7 of 92, 81.54 % errors
- One uvicorn worker, peak day 4x, 8 servers, speed 4, 100 live viewers and 150 phones:
  tick p99 15.2 ms (budget 20 ms), 9.2 snapshots/s per viewer, live booking API p95 100 ms
- Limits: latencies and capacities are parameters, not measurements; no bots, replicas or autoscaling
