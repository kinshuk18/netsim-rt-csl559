# Viva questions: BookSim Twin (25)

Numbers come from `scripts/make_twin_assets.py` (batch twin runs, default seed) and
`results/twin_load_test.json` (`scripts/twin_load_test.py`). Twin numbers are outputs of a model, not measurements.

### What it is

**1. What is the BookSim Twin, in one sentence?**
A real-time, trace-driven discrete-event model of a booking platform: the real Hotel Booking Demand
requests flow through simulated infrastructure (edge, load balancer, app servers, booking core, database,
payment gateway, audit ledger), animated as dots at 60 frames per second from 10 Hz snapshots.

**2. What is real and what is modelled?**
Real: the arrivals (the peak creation day, 2,509 requests, evenly spaced within the day because the data
has day resolution), customer cohorts and payment outcomes (`is_canceled`). Modelled: every infrastructure
component, service and payment latencies (lognormal), capacities, failures, and the users' refresh
behaviour. The banner on every twin page says so.

**3. Why build a twin when you already have a live system?**
The live system is one process: we cannot show load balancing, server crashes or a retry storm on it
honestly. The twin lets us run those designs on the same real demand, reproducibly, and show why they
break. The live booking system is unchanged and still demonstrable.

**4. Is the twin a simulation or a real system?**
A simulation that runs in real time. Each run is an asyncio task that advances the discrete-event model
to `wall time x speed` every 50 ms, with at most 20 ms of work per tick, and publishes a snapshot over SSE.
Phones that join are injected as sessions into that simulation; nothing is sent to real servers.

**5. What does "surge 4x" mean?**
The same real requests arrive four times faster (the peak day is compressed from 150 s to 37.5 s of sim
time). We never add synthetic requests; outside `pytest` all arrivals are the trace.

### Design and failures

**6. Why does the naive design fail on the real peak day?**
One app server with 4 worker slots and a 64-request queue, no waiting room, and users that refresh after a
failed join (modelled: about 1 s, at most 20 times). At 4x the server's queue fills: 81.54 % of calls fail
(`server_queue_full`, HTTP 503) and only 7 of 92 rooms sell. Our design (ST1 waiting room, 3 servers with
power of two choices, actor inventory, backoff with jitter and a breaker) sells 92 of 92 with 0 call errors.

**7. Isn't the refresh behaviour rigging the result?**
Without refresh, naive users who are turned away leave, so one server is never overloaded on this trace.
Refresh is a modelled behaviour, off by default in the engine, and the same setting is used for both
designs, so the comparison differs only in the design. We say this in the report and on the slides.

**8. What does the load balancer do and why does it matter?**
It picks an app server per call (round robin, least connections, power of two choices, consistent hash)
and removes a server after `unhealthy_after` failed health checks at `health_interval_s`. In C5 the start
design (round robin, check every 5 s, 3 misses) kept sending requests to the dead app-1 for 10 s; our
design (p2c, 2 s, 2 misses) removes it quickly and spreads the rest.

**9. What is power of two choices?**
Pick two servers at random and send to the one with fewer requests in progress. It gets most of the benefit
of least connections without looking at every server, and avoids herding onto one server.

**10. What is a retry storm (C3) and how is it fixed?**
During a 20 s gateway outage, immediate retries multiply the calls to a provider with 12 slots; after the
outage the backlog of retries keeps it saturated, so goodput recovers only 70 s later (metastable failure).
Exponential backoff with full jitter spreads retries and the circuit breaker stops calling a failing
gateway; goodput is back to 80 % within 8 s.

**11. How does the circuit breaker work?**
It opens when at least `breaker_min_calls` calls in a `breaker_window_s` window fail at a rate above
`breaker_threshold`; while open, payments fail fast with `circuit_open`; after `breaker_half_open_s` it lets
trial calls through and closes if they succeed.

**12. How can double booking happen (C2)?**
With inventory `none` (no lock, no unique constraint) two sessions can read the same free room and both
write it: 29 invariant violations (oversell 17, double booking 12) at 10x surge with 64 payment sessions.
Actor inventory (one owner serialises every command for a sale, as in our live engine) gives 0.

**13. What does "Decline this payment" do?**
A whitelisted chaos action `decline_payment {rid}`: the next payment attempt of that request that the
provider answers is declined, in-flight attempts included. The phone shows "The presenter declined your
payment (simulated card)" and the held room is released.

**14. What do the dot colours mean?**
Blue in flight, amber retry (payment attempt > 1 or a user refreshing), red failed with a burst at the
component that failed it, grey turned away (sold out, rate limited, shed, busy), green confirmed (moves to
the audit ledger). Ringed dots with a tag are phones. Faint dots along edges show flow rate, not requests.

**15. Are all requests drawn?**
No: a reservoir sample of up to 300 sessions plus every live phone (up to 150 per snapshot), to keep the
snapshot under 20 KB (19.5 KB measured). The card counters are exact.

### Measurements and correctness

**16. What does the Little's law check in the inspector show?**
For each server, L (time-averaged number of requests in the server since start) next to lambda x W
(completions per second times mean time in the server). They agree because the model conserves requests;
a mismatch would reveal a bookkeeping bug. A test also checks one server against M/M/c (Erlang C) and
Little's law (`test_queueing_mm1_erlang_c_and_little`).

**17. How do you know the twin's numbers are right?**
The engine is tested against the earlier DES (`test_reduces_to_des_on_peak_day`: with the infrastructure
made ideal it reproduces the DES outcomes on the real peak day), against queueing theory, and for
determinism (same seed, same run, however the run is chunked into ticks); invariants are counted by an independent audit ledger, challenge tests assert the start design
fails and the reference passes, and every number in the report is printed by a script.

**18. How does the explainer decide "why it broke"?**
Deterministic rules over the per-second buckets: the first second in which an app server dropped calls
(queue full, shed, timeout) or was 100 % busy with a half-full queue; the gateway when at least max(3, 5 %)
of its calls timed out in a second; the DB when unavailable; the LB when requests had nowhere to go. Plus
chaos events, how long a dead server kept receiving requests, top outcomes and failed invariants.

**19. Is the A/B race fair?**
Both twins use the same real trace, the same seed (42) and the same user model; they are created paused and
started back to back, and each anchors its own clock, so both start at sim t = 0. Only the design differs.

### Real-time engineering

**20. How does one uvicorn worker run all this?**
Engine work is capped at 20 ms per 50 ms tick; the snapshot is serialised once per 100 ms and the same
pre-encoded SSE frame goes to every client; phone tickets are answered from memory. Load test (peak day 4x,
8 servers, speed 4, 100 SSE clients, 150 phones): tick p99 15.2 ms, max 18.0 ms; 9.2 SSE events/s per
client; live API p95 100 ms.

**21. What caused the 68 ms ticks and how did you fix them?**
Generation-2 garbage collection pauses (55-65 ms) over the engine's many objects. We call `gc.freeze()`
every 200 ticks while a real-time run is going, and `gc.unfreeze()` when the last one ends, so finished
engines are still collected.

**22. Why are stage runs capped at speed 4?**
A tick at speed 8 has twice the simulation work of speed 4, and bursts (the start of a surge, the sold-out
moment) then exceeded the 20 ms budget, so the run fell behind wall time. At speed 4 the p99 is 15 ms with
8 servers while also serving 100 SSE clients and 150 phones. Sandbox runs keep speed 8 (one viewer each).

### Security and limits

**23. What stops someone from abusing the stage?**
Stage runs and their chaos need the admin token in the `X-Admin-Token` header (same check as the live
admin; never in URLs or logs). Every parameter is whitelisted and bounded with Pydantic (`extra="forbid"`,
literals, ranges). Phones: stage runs only, one live ticket per phone, a token bucket per phone (2 at once,
then 1 per 10 s), at most 300 phones per run, 409 if the run is not live. Sandboxes: 4 at a time, expire
after 15 min idle (stage: 1 h).

**24. What does the twin not model?**
Network partitions and packet loss, multiple data centres, database replication lag, autoscaling, bots
(C4 was a stretch goal and is not built), real payment providers, and time of day within a day (the dataset
has day resolution). Latencies and capacities are parameters we chose, not measurements of a real platform.

**25. What would you change to make it a true digital twin?**
Feed it measured service times and failure rates from a real deployment (for example our live system's
event log), calibrate the parameters against them, and keep the twin running alongside production to
predict the effect of a design change before deploying it.
