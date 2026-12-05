"""Cross-platform entry point: ``python -m server.live.run --port 3507``.

Runs the whole app (live engine + simulator UI) with exactly ONE uvicorn
worker: the live engine keeps each sale's state in-process (one asyncio actor
per sale), so multiple workers would split that state. Scale-out (shared store
+ sticky sessions per sale) is discussed as future work in the report.
"""

from __future__ import annotations

import argparse
import os


def main() -> None:
    ap = argparse.ArgumentParser(description="Real-Time Booking System server (1 worker)")
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "3507")))
    ap.add_argument("--log-level", default="info")
    args = ap.parse_args()
    import uvicorn

    uvicorn.run("server.main:app", host=args.host, port=args.port, workers=1,
                log_level=args.log_level, timeout_keep_alive=30,
                # SSE streams never finish on their own; without a limit, shutdown waits forever.
                timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
