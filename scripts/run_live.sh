#!/usr/bin/env bash
# Run the Real-Time Booking System: ONE uvicorn worker on 0.0.0.0:${PORT:-3507}.
# One worker is a design decision: each sale's state lives in one in-process
# asyncio actor. Admin token: export BOOKING_ADMIN_TOKEN=...; if unset the server
# generates one and prints it to its log (stderr) only.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
if [ ! -f data/processed/hotel_requests.parquet ]; then
  echo "[run_live] ingesting the real dataset (data/raw/booking/hotel_bookings.csv)..."
  "$PY" scripts/ingest_booking.py
  "$PY" scripts/compute_capacity.py
fi
exec "$PY" -m server.live.run --host "${HOST:-0.0.0.0}" --port "${PORT:-3507}"
