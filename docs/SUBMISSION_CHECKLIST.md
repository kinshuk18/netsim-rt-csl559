# Submission checklist (due 3 Dec 2026, 23:59 IST)

## Code (bundle → GitHub branch `realtime`)
- [ ] `git bundle verify ../realtime.bundle` OK; bundle sent to Kinshuk; pushed to `origin/realtime`
- [ ] `python -m pytest -q` green (Windows: 1 sandbox test skipped, see README)
- [ ] `python scripts/smoke_ui.py` passes (Book flow, Control Room, Trace Analysis, Compare, Simulator Lab)
- [ ] No secrets in the repo (`git grep -i token` shows only env-var names); `data/raw`, `data/processed/*.parquet`, `data/live`, `*.db` not committed

## Deployment (course server)
- [ ] `export BOOKING_ADMIN_TOKEN=...; bash scripts/deploy_sys1.sh`
- [ ] `http://10.1.75.40:3507/` opens on a phone on the campus network
- [ ] Control Room unlocks with the token; a human sale is created and booked end to end

## Classmates booking drive (captured real trace)
- [ ] Create a human sale (e.g. virtual queue, 60 seats, G = 4); share the Book URL; run 10–15 min
- [ ] Optionally press "Replay real surge" during the drive
- [ ] Stop the sale; `python scripts/export_capture.py --base http://10.1.75.40:3507 --sale <id>`
- [ ] Commit only `data/captured/<id>_requests_anon.csv` and `results/live/capture.json`
- [ ] `python scripts/report_numbers.py` (the captured-trace paragraph is generated from the capture; without one it states that drive data is not included)

## Report
- [ ] `report/main.tex` ≤ 10 pages body; replace `AI_PCT` with the agreed percentage
- [ ] `LC_ALL=C.UTF-8 grep -cP '[\x08\x0b\x0c\x0d]|\t[a-zA-Z]' report/main.tex` prints 0
- [ ] `report_overleaf.zip` rebuilt; compiles on Overleaf; PDF uploaded

## Video
- [ ] ≤ 5 min, captions only, follows `docs/DEMO_SCRIPT.md`; uploaded and linked

## Viva
- [ ] Each member has read `docs/VIVA_QA.md` and can run the demo
