#!/usr/bin/env bash
# Deploy the Real-Time Booking System to the course server (Ubuntu 24.04, python3.12).
# Run from a machine on the campus network, in the repo root:
#
#   export BOOKING_ADMIN_TOKEN='choose-a-long-random-token'   # optional, recommended
#   bash scripts/deploy_sys1.sh
#
# What it does
# - Copies the working tree (no .git, .venv, local databases, captures, logs)
#   plus the real dataset CSV to ~/$REMOTE_DIR on the server.
# - Creates a python3.12 venv, installs requirements, builds the processed
#   trace on the server if it is not there yet.
# - Starts ONE uvicorn worker (python -m server.live.run) on 0.0.0.0:$APP_PORT
#   (default 3000, inside the container; public URL uses EXTERNAL_PORT, 3507)
#   with setsid + nohup, so it survives logout. Log: ~/$REMOTE_DIR/data/live/server.log
#   (data/live/ is gitignored).
# - The admin token comes from BOOKING_ADMIN_TOKEN and is sent over the SSH
#   stdin, never on a command line and never written to a file. If unset,
#   the server generates one and prints it to its log only.
#
# Gitignored files the running app needs (not in git, so they are checked here)
#   data/processed/hotel_requests.parquet  REQUIRED. Real request trace. Without it:
#       "Replay real surge" and scripts/replay_live.py fail, the Simulator Lab
#       cannot run simulations, and room prices fall back to the raw CSV.
#       Built on the server from the CSV below by scripts/ingest_booking.py.
#   data/raw/booking/hotel_bookings.csv    REQUIRED here (source of the parquet;
#       also the price fallback). Download URL: see README.
# Tracked files it also reads: data/processed/hotel_capacity.json (tiers, seat
# counts), data/processed/traces_metadata.json, results/booking/*.json,
# results/live/*.json. Created automatically at runtime: data/live/live.db
# (event store), results/cache.duckdb (Simulator Lab cache), data/live/server.log.
#
# Overrides: SYS1_USER, SYS1_HOST, SYS1_SSH_PORT, APP_PORT (default 3000, internal),
# EXTERNAL_PORT (default 3507, public), REMOTE_DIR, REMOTE_PYTHON (default python3.12).
# Port mapping: sys1 is a container; public 10.1.75.40:3507 forwards to port 3000 inside it.
set -euo pipefail

SYS1_USER="${SYS1_USER:-student}"
SYS1_HOST="${SYS1_HOST:-10.1.75.40}"
SYS1_SSH_PORT="${SYS1_SSH_PORT:-2507}"
APP_PORT="${APP_PORT:-3000}"
EXTERNAL_PORT="${EXTERNAL_PORT:-3507}"
REMOTE_DIR="${REMOTE_DIR:-rtbs}"
REMOTE_PYTHON="${REMOTE_PYTHON:-python3.12}"
TOKEN="${BOOKING_ADMIN_TOKEN:-}"

cd "$(dirname "${BASH_SOURCE[0]}")/.."

die() { echo "ERROR: $*" >&2; exit 1; }
for f in data/raw/booking/hotel_bookings.csv data/processed/hotel_capacity.json \
         data/processed/traces_metadata.json requirements.txt server/live/run.py; do
  [ -f "$f" ] || die "required file '$f' is missing in $(pwd). For the CSV see README (Hotel Booking Demand dataset)."
done
command -v ssh >/dev/null || die "ssh not found"
command -v tar >/dev/null || die "tar not found"

echo "=== [1/3] Copying code + dataset to $SYS1_USER@$SYS1_HOST:~/$REMOTE_DIR ==="
tar -czf - \
  --exclude ".git" --exclude ".venv" --exclude "__pycache__" --exclude "*.pyc" \
  --exclude "data/live" --exclude "data/captured/raw" --exclude "data/processed/hotel_requests.parquet" \
  --exclude "data/raw/[!b]*" --exclude "data/raw/booking/hotels.csv" --exclude "data/raw/booking/.~lock*" \
  --exclude ".env*" --exclude "*.pem" --exclude "*.key" \
  --exclude "*.db" --exclude "*.duckdb" --exclude "*.log" --exclude "*.bundle" \
  --exclude "report_overleaf.zip" --exclude ".pytest_cache" --exclude "node_modules" \
  . | ssh -p "$SYS1_SSH_PORT" "$SYS1_USER@$SYS1_HOST" "mkdir -p ~/$REMOTE_DIR && tar -xzf - -C ~/$REMOTE_DIR"

echo "=== [2/3] Remote setup and restart (one worker on port $APP_PORT) ==="
{
  # Variables first (token via stdin, not argv), then the fixed remote script.
  printf 'REMOTE_DIR=%q\nAPP_PORT=%q\nREMOTE_PYTHON=%q\nexport BOOKING_ADMIN_TOKEN=%q\n' \
    "$REMOTE_DIR" "$APP_PORT" "$REMOTE_PYTHON" "$TOKEN"
  cat <<'REMOTE'
set -euo pipefail
die() { echo "ERROR (server): $*" >&2; exit 1; }
cd ~/"$REMOTE_DIR"
[ -n "$BOOKING_ADMIN_TOKEN" ] || unset BOOKING_ADMIN_TOKEN
PYBIN="$(command -v "$REMOTE_PYTHON" || command -v python3 || true)"
[ -n "$PYBIN" ] || die "$REMOTE_PYTHON not found (Ubuntu 24.04: sudo apt install python3.12 python3.12-venv)"
if [ ! -x .venv/bin/python ]; then
  "$PYBIN" -m venv .venv </dev/null || die "venv creation failed (Ubuntu 24.04: sudo apt install python3.12-venv)"
fi
.venv/bin/python -m pip install -q --upgrade pip </dev/null >/dev/null 2>&1 || true
.venv/bin/python -m pip install -q -r requirements.txt </dev/null || die "pip install -r requirements.txt failed"
if [ ! -f data/processed/hotel_requests.parquet ]; then
  [ -f data/raw/booking/hotel_bookings.csv ] || die "data/raw/booking/hotel_bookings.csv missing on the server"
  echo "Building data/processed/hotel_requests.parquet from the real dataset..."
  .venv/bin/python scripts/ingest_booking.py </dev/null
  [ -f data/processed/hotel_capacity.json ] || .venv/bin/python scripts/compute_capacity.py </dev/null
fi
for f in data/processed/hotel_requests.parquet data/processed/hotel_capacity.json; do
  [ -f "$f" ] || die "required runtime file '$f' is missing after setup"
done
mkdir -p data/live
command -v pgrep >/dev/null || die "pgrep not found; cannot confirm the old server has exited"
old_server_pids() { pgrep -u "$(id -u)" -f "server\.live\.run" || true; }
OLD_PIDS="$(old_server_pids)"
pkill -f "server.live.run" 2>/dev/null || true
pkill -f "uvicorn server.main:app" 2>/dev/null || true
if command -v fuser >/dev/null; then fuser -k "$APP_PORT/tcp" 2>/dev/null || true; fi
sleep 1
# An old worker that has stopped listening can still hold the DuckDB lock: wait for it to exit.
for i in $(seq 1 20); do
  [ -n "$(old_server_pids)" ] || break
  sleep 0.5
done
LEFT="$(old_server_pids)"
if [ -n "$LEFT" ]; then
  echo "Still running after 10 s, sending kill -9: $(echo $LEFT)"
  kill -9 $LEFT 2>/dev/null || true
  sleep 1
  LEFT="$(old_server_pids)"
  [ -z "$LEFT" ] || die "old server.live.run process(es) still running after kill -9: $(echo $LEFT). Not starting a second worker; stop them on the server, then redeploy."
fi
if [ -n "$OLD_PIDS" ]; then echo "Stopped old server PID(s): $(echo $OLD_PIDS)"; fi
ulimit -n "$(ulimit -Hn)" 2>/dev/null || true
# setsid: new session, so the server is not killed when this SSH session ends.
setsid nohup .venv/bin/python -m server.live.run --host 0.0.0.0 --port "$APP_PORT" \
  > data/live/server.log 2>&1 < /dev/null &
for i in $(seq 1 30); do
  if curl -fs "http://127.0.0.1:$APP_PORT/api/live/config" >/dev/null; then
    echo "Server is up on port $APP_PORT (log: ~/$REMOTE_DIR/data/live/server.log)."
    if [ -z "${BOOKING_ADMIN_TOKEN:-}" ]; then
      echo "Admin token was generated by the server; read it on the server with:"
      echo "  grep 'admin token' ~/$REMOTE_DIR/data/live/server.log"
    fi
    exit 0
  fi
  sleep 1
done
echo "Server did not come up; last log lines:"; tail -n 30 data/live/server.log; exit 1
REMOTE
} | ssh -p "$SYS1_SSH_PORT" "$SYS1_USER@$SYS1_HOST" "bash -s"

echo "=== [3/3] Checking from this machine ==="
if command -v curl >/dev/null && curl -fs --max-time 10 "http://$SYS1_HOST:$EXTERNAL_PORT/api/live/config" >/dev/null; then
  echo "LIVE: Book page  http://$SYS1_HOST:$EXTERNAL_PORT/"
  echo "      Control    http://$SYS1_HOST:$EXTERNAL_PORT/control.html"
else
  echo "WARNING: http://$SYS1_HOST:$EXTERNAL_PORT not reachable from here."
  echo "If the server maps an external port to a different internal one, rerun with APP_PORT=<internal> EXTERNAL_PORT=$EXTERNAL_PORT."
  echo "Tunnel fallback: ssh -N -L 3607:localhost:$APP_PORT -p $SYS1_SSH_PORT $SYS1_USER@$SYS1_HOST  then open http://localhost:3607"
fi
