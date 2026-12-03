# BUILD_LOG — Real-Time Booking System

One line per completed step: time (IST) | step | commit | result.

16:15 | RT0.1 | 97b23b4 | .gitattributes (LF) committed first
16:15 | RT0.2 | 98db0c4 | baseline pytest: 65 passed, 2 skipped, 1 fail (sandbox fork timing on Windows) -> skipif(win32); ingest data already present
16:28 | RT1 | a424993 | live engine + 14 tests green (500-client invariants x4 modes, DES==live x4)
16:28 | RT2 | b0a1e9d | Book + Control Room; human booking verified end to end in browser (fail->retry->confirmed)
16:46 | RT3.1 | eadce3e | replay_live.py + run_live_compare.py + Compare page; fixed httpcore O(n^2) pool + sniffio import cost by sharding pools
16:46 | RT4.1 | c05175a | Trace Analysis page, export_capture.py (anonymised)
16:46 | RT5.1 | cfc2812 | run_live.sh, deploy_sys1.sh (APP_PORT default 3000 = previous working NAT mapping to external 3507; override APP_PORT=3507)
16:46 | RT5.2 | e6d8b5b | diagrams regenerated (Graphviz absent on Windows -> matplotlib fallback renderer)
16:46 | RT5.3 | a7e4381 | README + smoke_ui.py extended (Book flow, Control Room)
16:46 | RT6.1 | 663d34a | VIVA_QA (28 Q&As), DEMO_SCRIPT, SUBMISSION_CHECKLIST
16:46 | CUT | - | STRETCH QR code skipped; SHOULD crash recovery skipped (event log complete; rebuild = future work); rate limit done
16:46 | NOTE | - | report template asked for AI % as white text; spec requires visible -> visible "AI-assisted share: AI_PCT%" used, white-text lines removed
16:46 | NOTE | - | no LaTeX toolchain on this machine -> page count not measured; compile on Overleaf
17:07 | NOTE | - | default_window payment_queue: engine flagged confirm_after_expiry=1 (audit 0); gateway answered 4.9 ms before expiry, actor processed 1.5 ms after -> check now uses answer time (answered_at), regression test added, replay re-run
17:17 | RT3.2 | 53d1539 | expiry check on gateway answer time (+regression test); /replay via Popen on loopback; button replay verified on Windows (peak_day vq 92/92, agreement 100%)
17:17 | RT3.3 | e9d79eb | 8 live replays (peak_day + default_window x 4 modes), compare.json + validation.json; violations 0; mean |rel diff| fill 1.5%, p95 wait 2.7%, rejects 8.5%; same outcome 95.4%
17:17 | TEST | - | pytest: 80 passed, 3 skipped (Windows sandbox fork test; 2x 'processed data not in CI'); smoke_ui.py: all PASS
17:17 | RT6.2 | 35e9a39 | report rewritten, live macros/tables generated, escape grep 0, report_overleaf.zip rebuilt; report/main.pdf stale (no LaTeX here)
18:19 | RT7.1 | 1adee76 | test: hold_expire processed before an earlier-answered pay_ok, 2 users / 1 seat, all 4 modes; refund event, B only booking, audit+DB clean; no code change needed
18:19 | RT7.2 | 4ffb41a | validation.json compares live with engine/booking/sim.py (original DES, unchanged since P2b.4); wording made explicit in report/README; no cross_check.json needed
18:19 | RT7.3 | - | identity/path scan: no owner name, no absolute Windows paths in tracked files or commit messages; nothing to change
18:19 | RT7.4 | e99a05a | deploy_sys1.sh: port 3507, python3.12 venv, required-file checks, setsid+nohup, log data/live/server.log, token via ssh stdin (not run against the server from here)
18:19 | RT7.5 | 611c86c | README quick start bash + PowerShell; ad-hoc replays write data/live/replays/
18:19 | RT7.6 | 1bbde51 | capture fallback sentence via \capturedParagraph; no TODO_CAPTURE
18:19 | RT7.7 | 593789a | report: unqualified DES timing removed, bib exact, no collapsed row breaks, no QR/crash claims, zip rebuilt
18:19 | TEST | - | pytest: 84 passed, 3 skipped (Windows sandbox fork test; 2x 'processed data not in CI')
13:22 | RT8.1 | 4a02e51 | css/site.css shared stylesheet, shared header/footer + echarts theme in live-common.js; live.css deleted (only file with gradients)
13:22 | RT8.2 | e69e8bc | Book page redesign (markup/render only; book.js state, API calls, IDs unchanged)
13:22 | RT8.3 | a2ed0f7 | Control Room: KPI strip, captioned charts, consistency table, Operator panel, replay confirm + progress
13:22 | RT8.4 | 90d8cbf | Trace Analysis, Compare, Lab on shared theme; lab style.css light palette, no gradients
13:22 | RT8.5 | a7c7ace | smoke_ui.py: 5 pages x 390x844/1366x768, no console errors, no horizontal scroll; ui_screenshots.py + 9 PNGs
13:22 | TEST | - | pytest: 84 passed, 3 skipped; smoke_ui.py all PASS; emoji grep 0; gradient/backdrop-filter/googleapis/cdn grep 0
13:22 | NOTE | - | smoke test lives in scripts/smoke_ui.py (not tests/), so the diff includes that path
14:05 | RT9.1 | 4b9ac18 | Book without a sale: 'Sale not open yet', flow paragraph, organiser link; tiers not shown (API exposes them only with a sale)
14:05 | RT9.2 | 76cc9c9 | Control Room: locked = token box only; Start demo sale / Replay real peak day; numbers under Advanced parameters
14:05 | RT9.3 | 2e5f083 | Trace Analysis: sale list name + mode + start time, newest first, per-figure empty states
14:05 | RT9.4 | 569b631 | help.html (How to use) in the header
14:05 | RT9.5 | 07f10ad | Compare tables fit 1366 px (no inner or page scroll)
14:05 | RT9.6 | 892033f | report: UI figure (Book confirmed + Control Room replay), report_overleaf.zip rebuilt, escape grep 0
14:05 | RT9.7 | 101d3f9 | screenshots book_no_sale, control_locked, help; desktop shots regenerated (new header tab)
14:05 | TEST | - | pytest: 84 passed, 3 skipped; smoke_ui.py all PASS (6 pages x 2 sizes); emoji grep 0; gradient/backdrop-filter/googleapis/cdn grep 0
