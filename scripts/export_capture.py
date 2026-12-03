#!/usr/bin/env python3
"""Export a live (human) sale's trace into data/captured/ and make it replayable.

- data/captured/raw/<sale>_events.csv        full event log      (gitignored)
- data/captured/<sale>_requests_anon.csv      anonymised per-request trace (commit this)
- results/live/capture.json                   summary used by the report / Compare page

Anonymisation: user ids are replaced by sequential labels (h0001, ...), dataset
references are dropped, nicknames are never stored by the server at all.
The anonymised CSV is a replay source:
  python scripts/replay_live.py --source captured:data/captured/<sale>_requests_anon.csv

Usage:
  python scripts/export_capture.py --base http://127.0.0.1:3507 --sale S1a2b3c
  python scripts/export_capture.py --base ... --latest-human      # most recent human sale
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import sys

import httpx
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CAP = ROOT / "data" / "captured"
KEEP = ["t_arrival", "customer_type", "is_repeated_guest", "deposit_type", "tier_requested", "tier_assigned",
        "queue_len_at_join", "t_admit", "t_first_pay", "t_end", "attempts", "pay_ok", "refunded", "outcome",
        "wait_admit_s", "wait_pay_s", "source"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:3507")
    ap.add_argument("--sale", default=None)
    ap.add_argument("--latest-human", action="store_true")
    a = ap.parse_args()
    base = a.base.rstrip("/")
    with httpx.Client(timeout=60) as c:
        sale = a.sale
        if sale is None:
            sales = c.get(f"{base}/api/live/sales").json()["sales"]
            humans = [s for s in sales if (s.get("source") or "human") == "human"]
            if not humans:
                sys.exit("no human sale found")
            sale = humans[0]["sale_id"]
        ev = c.get(f"{base}/api/live/sales/{sale}/events.csv")
        ev.raise_for_status()
        rq = c.get(f"{base}/api/live/sales/{sale}/requests.csv")
        rq.raise_for_status()
        analysis = c.get(f"{base}/api/live/sales/{sale}/analysis").json()
    (CAP / "raw").mkdir(parents=True, exist_ok=True)
    (CAP / "raw" / f"{sale}_events.csv").write_text(ev.text, encoding="utf-8")
    df = pd.read_csv(io.StringIO(rq.text))
    df = df[df["source"].fillna("human") == "human"].sort_values("t_arrival").reset_index(drop=True)
    anon = df[[k for k in KEEP if k in df.columns]].copy()
    anon.insert(0, "participant", [f"h{i + 1:04d}" for i in range(len(anon))])
    out = CAP / f"{sale}_requests_anon.csv"
    anon.to_csv(out, index=False, lineterminator="\n")
    summary = {
        "sale_id": sale, "anon_csv": str(out.relative_to(ROOT)).replace("\\", "/"),
        "n_requests": int(len(anon)), "mode": analysis.get("mode"), "params": analysis.get("params"),
        "outcomes": analysis.get("outcomes"), "payments": analysis.get("payments"),
        "allocation": {k: v for k, v in (analysis.get("allocation") or {}).items() if k != "fill_curve"},
        "waits": analysis.get("waits"), "fairness": analysis.get("fairness"), "audit": analysis.get("audit"),
        "duration_s": analysis.get("duration_s"),
    }
    res = ROOT / "results" / "live" / "capture.json"
    res.parent.mkdir(parents=True, exist_ok=True)
    res.write_text(json.dumps(summary, indent=2, default=float) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(anon)} human requests) and {res}")


if __name__ == "__main__":
    main()
