#!/usr/bin/env bash
# Run the Real-Time Booking System: ONE uvicorn worker on 0.0.0.0:${PORT:-3507}.
# One worker is a design decision: each sale's state lives in one in-process
# asyncio actor. Admin token: export BOOKING_ADMIN_TOKEN=...; if unset the server
# generates one and prints it to its log (stderr) only.
#   bash scripts/run_live.sh              # foreground
#   DETACH=1 bash scripts/run_live.sh     # setsid + nohup, survives logout,
#                                         # log in data/live/server.log (gitignored)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
die() { echo "[run_live] ERROR: $*" >&2; exit 1; }
PY=".venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3.12 || command -v python3 || true)"
[ -n "$PY" ] || die "no python found; create the venv first (see README)"
if [ ! -f data/processed/hotel_requests.parquet ]; then
  [ -f data/raw/booking/hotel_bookings.csv ] || die "data/processed/hotel_requests.parquet and \
data/raw/booking/hotel_bookings.csv are both missing; download the CSV (see README), then rerun."
  echo "[run_live] building data/processed/hotel_requests.parquet from the real dataset..."
  "$PY" scripts/ingest_booking.py
  [ -f data/processed/hotel_capacity.json ] || "$PY" scripts/compute_capacity.py
fi
[ -f data/processed/hotel_capacity.json ] || die "data/processed/hotel_capacity.json missing (run scripts/compute_capacity.py)"
if [ "${DETACH:-0}" = "1" ]; then
  mkdir -p data/live
  setsid nohup "$PY" -m server.live.run --host "${HOST:-0.0.0.0}" --port "${PORT:-3507}" \
    > data/live/server.log 2>&1 < /dev/null &
  echo "[run_live] started in background on port ${PORT:-3507}; log: data/live/server.log"
else
  exec "$PY" -m server.live.run --host "${HOST:-0.0.0.0}" --port "${PORT:-3507}"
fi
