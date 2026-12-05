# BookSim Twin: re-demo progress log

Branch `realtime`, on top of RT11.1 (twin engine core). Updated after every milestone so the
work survives context compaction. Baseline before this session: `pytest -q` 166 passed.

## Status

| Milestone | State |
|---|---|
| M1 Twin Stage page | done: `twin.html`, `js/twin.js`, `js/twin-view.js`, `css/twin.css`, nav item first |
| M2 Phones inside the twin | done: `twin-join.html`, `js/twin-join.js`, `js/qr.js`, join / ticket API |
| M3 Challenges, explainer, A/B race | done: `server/twin/challenges.py`, `js/twin-challenges.js`, `twin-race.html`, `js/twin-race.js` |
| M4 Hardening and verification | done: load test, idle expiry, memory bounds, smoke checks, greps, deploy check |
| M5 Docs, demo script, report | done: help, README, demo script, viva notes, slides notes, screenshots, report at 10 pages |
| M6 Stretch | not done, by decision (out of time); the report lists replicas, bots and autoscaling as not modelled |

## Decisions (made without asking, as instructed)

1. **Naive users refresh (modelled).** On the real peak day the naive design (1 server, no
   waiting room) never overloads: users that are turned away simply leave, so one server sees
   about 60 calls/s against a capacity of 200 calls/s. Added `client.refresh_s` /
   `client.refresh_max` (default 0 = off, so the DES reduction is unchanged): a trace user whose
   join fails (turned away busy, or an HTTP error) presses refresh after `refresh_s * U(0.5, 1.5)`
   seconds, at most `refresh_max` times, never on sold out. All Stage presets use the same user
   model (refresh 1 s, at most 20 times) so the comparison differs only in the design. Phones never
   refresh automatically: the phone shows the failure and its "Try again" button makes a new join.
   Batch results (peak day): naive surge 1: 23/92 rooms sold, 21,303 `server_queue_full` call
   errors; naive surge 4: 7/92; our design surge 1 and 4: 92/92, 0 call errors.
2. **Retry storm on a real trace reproduces (C3 kept).** Peak day, surge 1, `G = 24` payment
   sessions, provider with 12 slots, 3 s timeout, seats = 5,000 cap (so the sale never ends during
   the test), 20 s gateway outage at t = 60 s. Immediate retries: zero gateway goodput for at least
   30 s after recovery. Exponential backoff with jitter plus breaker: back to 80 % of the
   pre-outage goodput within 6 to 8 s. Goodput for C3 = payment calls answered in time per second.
3. **The 68 ms tick was garbage collection, not the sold-out burst.** Every tick over 20 ms lined up
   with a generation-2 GC pause (55-65 ms); re-running the slow sim instant alone took 0.3 ms.
   Fix in `runner.py`: `gc.freeze()` every 200 ticks while a realtime run is running, `gc.unfreeze()`
   when the last realtime loop exits (so finished engines are collected; freezing forever would leak
   them, the engine has reference cycles). Event-burst splitting was not added: it would reorder
   same-time events and risk the DES reduction; the existing budget check already yields every 16
   events. Stage runs are capped at speed 4 (sandbox keeps 8).
4. **No QR library exists in the repo** (BUILD_LOG: the QR stretch was skipped). The Stage QR is a
   small self-written encoder in `server/static/js/qr.js` (byte mode, error correction M,
   versions 1-10); no third-party code.
5. **New engine action `decline_payment {rid}`** (chaos whitelist): the request's next payment
   attempt that the provider answers is declined (in-flight attempts included). Phones joining with
   "Simulate a declined payment" get `pay_ok = false`, exactly like the Book page's toggle.
6. **Additive API only.** New keys in snapshot (`ends`, `timeline`, `humans`, node `tier`,
   `status`, `queue_cap`, `little`, an `audit` node, edge `sale>audit`) and summary
   (`calls_by_kind`, `humans`, `refreshes`, `forced_declines`, `timeline`, `gateway_series`);
   new endpoints `/stage`, `/runs/{id}`, `/runs/{id}/history`, `/runs/{id}/join`,
   `/runs/{id}/ticket/{tid}`. `CreateRun` accepts an optional `label`. `/defaults` lists one more
   chaos action. No existing key changed meaning.

## Test status
- After M1 + M2: `pytest -q` 182 passed (166 + 16 in `tests/test_twin_stage.py`);
  `scripts/smoke_ui.py` all PASS (existing checks; twin checks come in M4).
- Manual Playwright checks (scratch scripts): Stage at 1366x768 draws 250+ request dots with the naive
  preset at surge 4, app-1 turns Overloaded with red bursts, Kill app-1 puts `kill_server` and
  `lb_remove` markers on the timeline, no console errors, no horizontal scroll at 1366 and 390 px.
  Phone on naive surge 4: "app-1 is overloaded: its queue was full (HTTP 503)"; phone on our
  design: Confirmed, twin ticket and QR. The QR encoder decodes 6/6 test strings (versions 1 to 10)
  with an independent decoder (zxing-cpp, installed only in a scratch folder, not a dependency).

## M1/M2 notes
- Node status rules (server side, `engine._decorate`): app server Down if killed; Restarting after a
  restore until the LB health check re-adds it; Overloaded if the last 1 s bucket had queue-full,
  shed or timeout drops, or the queue is at least half full; Degraded if utilisation >= 85 %, any
  drop in the 10 s window, or queue longer than the worker count. Gateway Down during an outage,
  Overloaded when the breaker is open or calls timed out in the last second, Degraded during a
  slowdown or half-open. LB Degraded while a backend is out of rotation. The audit ledger is
  Degraded when any invariant is above 0.
- Dot colours: in flight brand blue, retry amber (gateway attempt > 1, or a user refreshing),
  failed red with a burst at the component that failed it, turned away grey (`rate_limited`,
  `shed`, `sold_out`, `rejected_busy`), confirmed green moving to the audit ledger. Phones are
  larger dots with a white ring and their tag (P1, P2, ...).
- Dots are the engine's sampled sessions (reservoir of 300) plus every live phone (up to 150 per
  snapshot), within the 19.5 KB snapshot budget; secondary dots along edges are decorative and
  proportional to the edge rate; the legend labels them "flow rate, not requests".
- Admin token: the Stage reuses the Control Room's stored token (`localStorage rtbs_admin`), sent
  only in the `X-Admin-Token` header. Sandbox runs belong to this browser's user id.
- `stop` control action added so the presenter can replace the stage run (Start becomes Restart).

## M3 notes
- Challenges (batch results, all on real traces; `tests/test_twin_challenges.py`):

  | Challenge | Start design | Reference design |
  |---|---|---|
  | C1 Tatkal surge (peak day 4x) | FAIL: call errors 81.54 % (join p99 0.46 s, oversell 0) | PASS: errors 0 %, join p99 0.06 s |
  | C2 Double booking (peak day 10x, G 64, inventory none) | FAIL: 29 violations (oversell 17, double booking 12; 109 bookings for 92 rooms) | PASS (actor): 0 |
  | C3 Retry storm (peak day 1x, G 24, provider 12 slots, outage 60-80 s) | FAIL: goodput back to 80 % only 70 s after the outage | PASS: 8 s (backoff + jitter + breaker) |
  | C5 Server crash (peak day 1x, kill app-1 at 30 s) | FAIL: call errors 18.96 % (2 servers rr, slow health checks; the survivor overloads) | PASS: 0.13 % (3 servers p2c); no lost or duplicated bookings in both |
- C5 start design chosen so the crash matters: 2 servers, round robin, health check every 5 s, removed
  after 3 misses. The LB kept sending to the dead app-1 for 10 s (437 `server_down`), then the one
  survivor drowned in waiting-room polls.
- Explainer rules (`challenges.first_saturation`): an app server saturates in the first second with
  queue-full/shed/timeout drops, or 100 % busy with the queue over half full; the gateway when at
  least max(3, 5 % of its calls) time out in a second; the DB when unavailable; the LB when requests
  had nowhere to go. Plus: chaos lines, how long a dead server kept receiving requests, top session
  outcomes, top call errors, refresh count, failed invariants, retry amplification for C3. The
  reference design is batch-run once per challenge (cached) for "How the reference design does it".
- A/B race: two sandbox runs (same trace, seed 42), created paused, speed set, then started with two
  back-to-back control calls (a few ms apart; each run anchors its own clock, so both start at sim
  t = 0). Verdict: fewer invariant violations, then more rooms sold, then fewer call errors.
  Default speed 8 (sandbox limit): naive vs ours at surge 4 finishes in about 36 s of wall time.
- Test status after M3: challenge tests 10 passed; manual Playwright: C1 card FAIL with explainer,
  race verdict "Our design wins: 92 of 92 rooms, 0.00 % call errors ... Naive: 7 rooms, 81.54 %",
  no console errors, no horizontal scroll at 1366 px.

## M4 notes (hardening)
- `scripts/twin_load_test.py` (one uvicorn worker, local laptop; results in `results/twin_load_test.json`):
  stage run on the real peak day x4, 8 app servers, our design, for 45 s at each speed, with 100 SSE
  clients, 150 phone joins (each polling its ticket every 1 s, like `twin-join.html`) and one client
  polling `/api/live/current` every 200 ms.

  | Speed | Tick mean / p99 / max | Snapshot build mean / p99 | Snapshot size | SSE events/s per client | Phone API p95 | Live API p95 / max |
  |---|---|---|---|---|---|---|
  | 1 | 1.9 / 4.7 / 7.0 ms | 7.2 / 14.2 ms | 19.5 KB | 9.21 | 167 ms | 127 / 262 ms |
  | 4 | 6.1 / 15.2 / 18.0 ms | 7.2 / 15.2 ms | 19.5 KB | 9.20 | 95 ms | 100 / 210 ms |

  Tick p99 at speed 4 with 8 servers is under the 20 ms target (the max too, in this run). The live
  API p95 of 100 to 130 ms is the cost of 100 SSE streams plus 150 polling phones on the same event
  loop (alone: about 11 ms); the live booking system itself is unchanged. The speed-1 snapshot max
  of 109 ms in one run is a single outlier (first snapshot after 150 joins); the p99 is 14 ms.
- Fixes made for the load: one shared, pre-encoded SSE frame per 100 ms for all clients (was one
  `json.dumps` per client per frame); disconnect check every 10th frame instead of every frame;
  ticket endpoint returns pre-serialised JSON; phone polling at 1 s (was 500 ms); `gc.freeze()` (see
  decision 3). First load-test run before these: live API p95 202 ms, max 1.13 s at speed 4.
- Memory bounds: per-session trace at most 160 entries (existing); traces of finished sampled
  sessions are now kept only for the last 600 (`TRACE_KEEP`, new; phones and tracked requests keep
  theirs). Naive at surge 4 on the peak day: 600 kept traces instead of 2,115 (94 MB -> 70 MB traced
  allocation including imports; engine state about 25 MB). Other structures are capped: dots 300 +
  150 phones per snapshot, `ends` 240, timeline 400, phones 300 per run, join buckets one per phone,
  stored runs 32, sandbox runs 4 active, tickets at most requests x (refresh_max + 1) + phones.
- Idle expiry is tested with an injected clock (`runner.idle_clock`): a sandbox run expires after
  15 min without access and is purged (404), a stage run after 1 h.
- `scripts/smoke_ui.py` gained the twin checks: Stage dot counter > 0, Kill app-1 gives a
  `kill_server` timeline mark and a Down card, a phone on `twin-join.html` reaches a final state,
  challenge C2 card renders (start design fails), the A/B race renders both twins and the
  scoreboard, no console errors, no horizontal scroll at 1366 px (Stage, race) and 390 px (phone).
- Bug found by the screenshots: a speed chosen before Start was lost (attach reset it to 1x);
  `start()` now keeps the chosen speed. The phone's failure step is now short ("Failed at app-1")
  with the full message only in the red box below it.
- Deploy: `scripts/deploy_sys1.sh` tars the whole working tree minus `.git`, `.venv`, DBs, logs and
  secrets, so every new file in `server/twin/`, `server/static/` and `scripts/` ships; nothing to change.
- Checks: `pytest -q` 194 passed; smoke all PASS; emoji grep 0 lines; gradient/backdrop/CDN grep 0
  lines; `git ls-files --eol | grep -c i/crlf` 0; new and changed files have no CR.

## M5 close-out (final session)
- Health check: no leftover project server (the only uvicorn on the laptop is an unrelated app on
  port 8080). `pytest -q` 194 passed before and after the session, no fix needed.
  `scripts/make_twin_assets.py` re-run: `report/tables/twin_numbers.tex` byte-identical.
- Report fitted to 10 pages (whole PDF, acmart `manuscript,screen,review`, no font, margin or spacing
  change): 0 undefined references, 0 overfull boxes. Measured slack on the last page: two one-line
  paragraphs still fit, a third gives 11 pages, so later edits must not add text without cutting some.
  The Overleaf zip (`scripts/build_overleaf_zip.py`, escape-damage matches 0) also builds to 10 pages.
- Decisions on the report (cut words, not facts):
  - Twin figure 0.85 -> 0.7 `\linewidth` (card labels small in print, readable on screen); the
    architecture and UI figures were not shrunk (their labels are already small).
  - Repeated statements removed only where the fact stays elsewhere: per-mode peak-day confirmations
    for the three queue modes (in Table `tab:live`), the deployed URL and repository in Section 1.2
    (in Appendix B), "up to N clients in flight" in Section 4.2 (in Performance), the human-trace
    export in Section 4.1 (in contributions and Table 1), the virtual-time test detail in Section 4.5
    (in Section 7).
  - Limitations list turned into run-in sentences (same seven items, same wording apart from small
    trims); "Captured human trace" and "Performance" merged into the neighbouring paragraphs.
  - Appendix B: folder map kept, reproduction points to `README.md` for steps (1)-(6); `README.md`
    gained the one missing command (`scripts/report_numbers.py`). Long paths use `\path` so they can
    break; this fixed both overfull boxes.
  - The AI-assisted share is unchanged (10 %); the team must review it before submission.
  - Tried `[tbp]` for the twin challenge table: no gain and it moved above its section, reverted.
- `docs/DEMO_SCRIPT.md` checked against the HTML/JS: button names, presets, Stage speed buttons
  (0.5x/1x/2x/4x, cap 4 in `runner.STAGE_SPEED_MAX`), race Surge 4 / Speed 8, 429 join limits, banner
  text all match; no change needed.
- Commit grouping: `server/twin/api.py` (RT11.2) imports `server/twin/challenges.py` and `twin.html`
  loads `js/twin-challenges.js`, so both go in RT11.2 (earliest group that needs them) to keep every
  commit importable; RT11.3 keeps the race pages and the challenge tests.
- Final checks: `pytest -q` 194 passed; `scripts/smoke_ui.py` 24 PASS, 0 FAIL; emoji and
  gradient/backdrop/CDN greps print nothing; `git ls-files --eol | grep -c i/crlf` 0; no CR in any new
  or changed file; no Co-Authored-By and no personal home path (only `/home/student` on sys1 in two
  old deploy scripts); no hard-coded token literal (the real admin token is not stored on the laptop,
  so its value could not be grepped; the deploy script holds only a placeholder). Team names appear
  only where intended: report authors, README team line, LICENSE, repository URL.

## Open issues
- X-User-Id is ownership, not authentication (unchanged).
- Report has two rows of slack on page 10; Overleaf's acmart version could reflow differently, so
  check the page count after uploading the zip.
- The AI-assisted share (10 %) needs a team review against the twin work done with Claude Code.
- One uvicorn worker serves the live system, the twin runs and every phone; the load test (100 SSE
  clients, 150 phones, speed 4) ran on a laptop, not on sys1, and not over campus Wi-Fi.
- M6 not built: replicas, event-log replay in the twin, autoscaler, bots.
