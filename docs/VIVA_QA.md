# Viva Q&A — Real-Time Booking System

Numbers quoted here come from `results/live/*.json`, `results/booking/*.json` and `docs/report_numbers.txt`.

## Architecture and concurrency

**1. Why an actor model instead of locks?**
Each sale has exactly one owner: an asyncio task holding the `SaleCore`. Every mutating command (join,
pay_start, pay_result, expire, release_tick, abandon, stop) is put on that task's `asyncio.Queue`
with a reply future, and the actor applies commands one at a time. No two commands ever interleave on
the same state, so there is nothing to lock and no lock ordering to get wrong. With locks we would need a
lock per seat plus one for the queue and the gateway counters, and every code path that touches several
of them would need careful ordering to avoid deadlock. The actor turns the concurrency problem into a
sequential one, which is also what makes the state machine testable in virtual time.

**2. How is double booking impossible?**
Three layers. (a) By construction: a seat becomes `sold` only inside `pay_result` for the ticket that
holds it, and commands are serialised by the actor, so two confirms can never race. (b) Checked in the
engine: before selling, the core checks the seat is not already sold and counts any violation (the
consistency panel shows it). (c) In storage: `bookings` has `UNIQUE(sale_id, seat_id)` and
`UNIQUE(sale_id, ticket_id)`; a constraint hit is counted as `db_unique_violation`. The test suite runs
500 concurrent clients per mode and 200 concurrent holds on one seat (exactly one succeeds).

**3. How do you guarantee "confirmed only after successful payment"?**
The only code path that confirms is the success branch of `pay_result` for the ticket's current
in-flight payment id. The auditor re-checks from the event log that every `confirm` is preceded by exactly
one non-late `pay_ok` with the same `pay_id`.

**4. What happens when a payment succeeds after the hold expired?**
The expiry command releases the seat and clears the ticket's in-flight payment id. When the late gateway
result arrives its `pay_id` no longer matches, so the engine records `pay_ok` (late) and immediately a
`refund` event; the payments table marks it `refunded=1`. The auditor counts late successes without a
refund (`unrefunded_late_payment`), which must be 0. There is a unit test for exactly this path.

**5. How does idempotency work?**
`join` and `pay` accept an `Idempotency-Key` header. The key is checked *inside* the actor loop, so two
concurrent requests with the same key are serialised: the first executes, the second gets the cached
result (`idempotent_replay: true`) and causes no second event. Tested with two concurrent identical joins
and two concurrent identical payments.

**6. Why only one uvicorn worker?**
Sale state lives in process memory (the actor). Two workers would each have their own copy and could
both sell the same seat. One worker on asyncio handles our load: thousands of concurrent long-polls.
It is a deliberate design decision, not an accident; the event log in SQLite is the durable record.

**7. What breaks at 10× load and how would you scale?**
First the single process CPU (JSON encoding, HTTP parsing) and the single SQLite writer. Scale-out plan:
(1) shard by sale: route every request for a sale to the worker that owns it (sticky routing on
`sale_id`, e.g. consistent hashing at the load balancer); (2) move the event log to a shared store
(PostgreSQL, or a log like Kafka) and keep the UNIQUE constraints there; (3) fan out SSE through a pub/sub
(Redis) so read traffic scales independently of the owner; (4) for one huge sale, partition seats into
blocks owned by different actors with a coordinator for the queue. Load balancing is **not implemented**.

**8. How does real-time push work?**
Server-Sent Events: `/api/live/stream` sends the sale snapshot plus seat diffs at most 4 times per second;
`/api/live/tickets/{id}/stream` pushes ticket changes. The client falls back to polling if SSE fails.
Replay clients use a long-poll endpoint (`/tickets/{id}/wait`) that returns when the ticket's status changes.

**9. How do the four modes differ in the live engine?**
Race: no queue; join is admitted only if a seat and a session are free now, else `reject_busy` (humans
pick a seat; the first hold wins). Virtual queue (ST1): FIFO, at most G concurrent payment sessions,
seat held when the session starts. Payment queue (ST2): the first C arrivals hold seats in a payment
stage; gateways bound concurrent calls; failure/expiry promotes the next waiter; once all seats are
confirmed the rest are rejected. Leaky bucket (ST3): cumulative release `min(C, k(1+floor(t/Δt)))`,
the FIFO head takes an open slot, a failed payment returns the slot.

**10. How is FIFO fairness checked?**
The core counts an inversion if it admits a ticket that joined after the last admitted one; the auditor
independently checks at every `admit` that no earlier-joined ticket is still waiting. Both must be 0.

## Data and methodology

**11. What is real data here?**
The Hotel Booking Demand dataset (Antonio, de Almeida & Nunes 2019): 119,390 real bookings. We use the
creation day (arrival date minus lead time) as the arrival stream, customer type / repeat guest /
deposit type as cohorts, room types as tiers, median real ADR as prices, the inferred capacity per room
type for tier proportions, and `is_canceled` as the payment outcome. Plus traces captured from people
using our live system. Nothing else is invented; synthetic arrivals appear only in pytest.

**12. What is modelled, and why?**
Payment latency (lognormal mean/cv) because the dataset has no payment timing; and intra-day spacing
(even) because the dataset has only dates. Both are labelled "modelled" wherever shown.

**13. Why is cancellation a payment proxy?**
The dataset records whether a booking was eventually honoured, not whether a card payment succeeded.
A cancelled booking did not turn into revenue, which is the closest observable analogue of a payment that
did not complete. It is imperfect: non-refundable group bookings are cancelled 99.8% of the time at the
City Hotel, so on the peak day (mostly such groups) most "payments" fail. We state this limitation.

**14. How does replay compression work?**
Same mapping as the DES: `t = (created_day + frac) * 86400 / kappa`, requests of one creation day spaced
evenly in dataset order. We choose `kappa = span / N` so the trace lasts N seconds (150 s by default).
Each request then becomes an independent async HTTP client that joins at its time.

**15. Why does the replay pass the payment duration to the gateway?**
The replay samples the modelled latency exactly as the DES does (same seed) and sends it with the pay
request (admin-only field). DES and live then see identical inputs, so any difference is caused by the
real system: HTTP round trips, event-loop scheduling and timer jitter.

**16. What are the gaps between DES and live?**
(1) Time: the live system adds client RTT and actor queueing to every step; ties at equal timestamps are
broken by arrival order on the wire, not by DES priorities. (2) Concurrency of the client: replay clients
pay "immediately" after being admitted, i.e. after one long-poll round trip. (3) Timers: asyncio timers
fire with millisecond jitter. Race mode is the most sensitive because admission depends on the exact
instant a gateway frees up. In virtual time the gap disappears: the same core gives identical per-request
outcomes to the DES (test `test_des_equivalence_real_slice`, 400 real requests × 4 modes).

**17. Why the peak day and the 7-day window?**
They are two demand regimes from the same data: the peak creation day (2,509 requests, City Hotel,
room A, mostly non-refundable groups, ~93% non-payers) is an extreme surge with low conversion; the
default window (1,796 requests, ~50% payers) is the simulator's headline scenario with moderate overload.

**18. How are seats chosen for a replay?**
C = ceil(paying / 2) (the simulator's scarcity rule), split across the hotel's three largest room types in
proportion to inferred capacity. A request gets its requested type if free, else any free type; the
requested-vs-assigned table reports the mismatch, like the dataset's own reserved vs assigned room.

## Engineering

**19. What does the consistency panel show?**
Ten invariant counters: oversell, double booking, confirm without exactly one payment, confirm after
expiry, late payment not refunded, ticket with two outcomes, gateways over G, leaky bucket over release,
FIFO inversions, DB UNIQUE violations. They are maintained by the engine and must stay 0; the Trace
Analysis page re-derives them independently from the event log.

**20. How is the admin protected?**
Admin routes need `X-Admin-Token`, compared with `hmac.compare_digest` (constant time). Missing → 401,
wrong → 403. The token comes from `BOOKING_ADMIN_TOKEN`; if unset, a random one is generated at startup and
printed only to the server log. No secret is in the repository.

**21. Can a user cheat the replay fields?**
No. Real outcome, cohort and modelled duration are honoured only with a valid admin token; human joins are
always tagged as the "Live human" cohort. A test checks this. Ticket actions also require the owning
random user id, and a per-user token bucket limits join/pay (429).

**22. How are traces stored and exported?**
Append-only `events(sale_id, seq, t_wall, t_rel, type, ticket_id, user_id, seat_id, tier, cohort,
payload)` in SQLite WAL, written in batches by a single DB thread. `events.csv` exports it raw;
`requests.csv` derives one row per request. `export_capture.py` anonymises a human sale
(sequential participant ids, no nicknames, which the server never stores).

**23. How do you test concurrency?**
pytest drives the real ASGI app with `httpx.AsyncClient`: 500 concurrent clients per mode join, wait,
pay (25% forced failures, retries) and the test checks the invariants, the event-log audit and the DB
constraints. Plus: 200 racers on one seat, idempotency races, admin auth, hold-expiry refund.

**24. What happens if the server crashes?**
The event log survives (SQLite WAL). Rebuilding an unfinished sale by replaying its events into a fresh
core is designed (events are complete and ordered) but **not implemented** (cut for time); after a restart
the sale's trace remains analysable and exportable.

**25. Why SQLite and not PostgreSQL?**
One process, append-heavy workload, zero ops on the course server. WAL mode lets readers (exports,
analysis) run while the actor's batches are written. For scale-out we would move to PostgreSQL.

**26. Why vanilla JS and vendored ECharts?**
The course server may have no internet, so nothing is loaded from a CDN; ECharts is vendored. No build
step keeps deployment to "copy files and run".

**27. What did the live human trace show?**
Only if a drive was captured: `results/live/capture.json` plus `data/captured/<sale>_requests_anon.csv`, and the
report numbers come from that CSV. Without a capture the report says plainly that campus booking-drive data
is not included; no numbers are filled in.

**28. What is the main systems lesson?**
Under surge, admission control converts rejections into waiting. Race mode wastes capacity on whoever
happens to click when a slot is free; queues keep gateways busy and sell out, at the price of waiting time.
The leaky bucket bounds load downstream but its schedule caps throughput. Payment-queue semantics matter
only when holds expire: holding a seat while waiting for a gateway burns hold time.
