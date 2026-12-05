# Re-demo script: BookSim Twin (8 steps, about 6 minutes)

Site: `http://10.1.75.40:3507/` (campus network only). One uvicorn worker.
Rule for every sentence we say: **demand is real** (Hotel Booking Demand trace), **the infrastructure is a
simulated digital twin, latencies are modelled**. Never call a twin number "measured".

## Before the session (10 minutes earlier)

1. Laptop on the projector: open `/twin.html`. In the Chaos panel paste the admin token and press
   *Unlock* (the tag changes from "viewer" to "presenter"). Keep `/twin-race.html` open in a second tab.
2. Check `/api/health` returns 200 and the banner reads "Demand: real Hotel Booking Demand trace.
   Infrastructure: simulated digital twin. Latencies: modelled."
3. Open `/twin-join.html` on one team phone to confirm the campus Wi-Fi reaches the server.
4. Batch check (optional, 20 s on the laptop): `.venv/bin/python scripts/make_twin_assets.py` prints the
   numbers quoted below.

## Presets (all on the real peak day, 2,509 requests, 92 rooms)

| Step | Design | Surge | Speed | Wall time | What happens (batch check with 60 phones) |
|---|---|---|---|---|---|
| Act 1 | Naive | 4x | 1x | about 75 s | app-1 Overloaded; 53 of 60 phones fail with "app-1 is overloaded (HTTP 503)", 7 turned away; 10 of 92 rooms sold (7 without phones), 81.5 % call errors |
| Act 2 | Our design | 2x | 2x | about 2 min (switch to 4x once phones confirm) | 60 of 60 phones confirmed; 92 of 92 rooms sold, 0 call errors |
| Race | Naive vs Our design | 4x | 8x | about 40 s | Our design 92/92 rooms, 0.00 % errors; Naive 7/92, 81.54 % errors |
| Challenge | C5 Server crash, "Instant result" ticked | 1x | n/a | about 3 s | start design FAIL (18.96 % call errors), reference PASS (0.13 %) |

At 4x surge with Our design, phones that join late can meet "Sold out" (41 of 60 confirmed in the batch
check): use 2x for the phone part.

## The 8 steps

| # | Time | Do | Say |
|---|---|---|---|
| 1 | 0:00-0:30 | Stage open, banner visible, QR code in "Phones in the twin" (click it for the big QR). | "Every dot is one real booking request from the hotel dataset's busiest day. The servers, load balancer, database and gateway are a simulated twin; their latencies are modelled. Scan the QR and press Join: your phone becomes one more user inside the twin." |
| 2 | 0:30-1:45 | Design Naive, Surge 4x, Speed 1x, **Start**. Audience joins. | "One server, no waiting room, immediate retries. Watch app-1 go Overloaded: its queue is 64 of 64, red bursts are requests failing there. Your phones say why: app-1 is overloaded, HTTP 503. Users who fail press refresh, which is modelled, and that makes it worse." |
| 3 | 1:45-2:15 | Click the app-1 card (inspector), then click one dot. | "Utilisation 100 %, queue full, and Little's law holds: L equals lambda times W. This dot's path: routed to app-1, queue full, failed." |
| 4 | 2:15-3:30 | Design Our design, Surge 2x, Speed 2x, **Restart**. Audience presses *Try again*. | "Waiting room, three servers with power of two choices, actor inventory, backoff with jitter and a circuit breaker. Your phone shows a waiting-room position and an ETA, then a twin ticket with a QR. Your dot is the ringed one with your tag." Switch speed to 4x once most phones confirmed. |
| 5 | 3:30-4:15 | Chaos: **Kill app-1**, wait for the LB to remove it, **Restore app-1**. Click a phone's dot and press **Decline this payment**. | "The timeline marks the kill. The load balancer keeps sending to app-1 until two health checks fail, then removes it; the other two absorb the load. Declined payment: that phone now says the presenter declined it, and the room goes back." |
| 6 | 4:15-5:00 | Challenges: C5 Server crash, tick *Instant result*, **Run start design**, read *Why it broke*, then **Apply reference design**. | "Start design: two servers, round robin, slow health checks. Why it broke: the LB kept sending requests to app-1 for 10 seconds, then the one survivor drowned. Reference design passes." |
| 7 | 5:00-5:40 | Race tab: Naive vs Our design, Surge 4, Speed 8, **Start race**. | "Same real requests, same seed, only the design differs. Naive sells 7 of 92 with 81 % errors; ours sells all 92 with none." |
| 8 | 5:40-6:00 | Back on the Stage, point at the invariants grid and the banner. | "Invariants stay at zero in our design. The live booking system from before still runs as it was; the twin adds the infrastructure we could not run for real. Numbers in the report come from scripts." |

## Fallback plan

| Problem | Do this |
|---|---|
| Campus Wi-Fi blocks phones | Show the phone page on the laptop in a narrow window (`/twin-join.html`); one team phone on mobile data cannot reach 10.1.75.40, so do not rely on it. |
| Phones get "too many joins from this phone" (429) | Each phone may join twice at once, then once every 10 s; wait 10 s and press *Try again*. |
| "the stage run is not live" (409) on phones | The run finished: press Start / Restart on the Stage. |
| Stage freezes or the server restarts | Reload the page (the Stage re-attaches to the active stage run); if the server is down, run `bash scripts/restart_demo.sh` or the deploy script; meanwhile show `docs/screens/*.png`. |
| Admin token lost | It is the server's `BOOKING_ADMIN_TOKEN`; without it use *Start my own sandbox* (same views, no phones). |
| Anything else breaks | Run the A/B race (sandbox runs, no token needed) and the C5 challenge in sandbox mode with *Instant result*: both are deterministic. |
| Projector too small | Browser zoom 80 %; the Stage fits 1366 px wide without horizontal scroll. |

Screenshots for slides: `docs/screens/stage_running.png`, `node_overloaded.png`, `phone_failure.png`,
`ab_race.png` (regenerate with `.venv/bin/python scripts/twin_screens.py`).
