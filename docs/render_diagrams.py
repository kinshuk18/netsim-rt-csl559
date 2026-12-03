#!/usr/bin/env python3
"""Fallback renderer for docs/architecture.dot and docs/methodology.dot when
Graphviz (``dot``) is not installed (e.g. on Windows dev machines).
Same nodes/edges as the .dot sources, laid out by hand with matplotlib."""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch  # noqa: E402

DOCS = Path(__file__).resolve().parent


def draw(nodes, edges, size, out: Path, clusters=()):
    fig, ax = plt.subplots(figsize=size, dpi=150)
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 100)
    ax.axis("off")
    for (x0, y0, x1, y1, label) in clusters:
        ax.add_patch(FancyBboxPatch((x0, y0), x1 - x0, y1 - y0, boxstyle="round,pad=0.4,rounding_size=1.5",
                                    fc="none", ec="#94a3b8", lw=1, ls="--"))
        ax.text(x0 + 1, y1 - 1.2, label, fontsize=8, color="#475569", va="top")
    for key, (x, y, w, h, label, color) in nodes.items():
        ax.add_patch(FancyBboxPatch((x - w / 2, y - h / 2), w, h, boxstyle="round,pad=0.3,rounding_size=1.2",
                                    fc=color, ec="#1f2937", lw=1.1))
        ax.text(x, y, label, ha="center", va="center", fontsize=7.2, color="#111827")
    for a, b, label, dashed in edges:
        xa, ya, wa, ha, *_ = nodes[a]
        xb, yb, wb, hb, *_ = nodes[b]
        arr = FancyArrowPatch((xa, ya), (xb, yb), arrowstyle="-|>", mutation_scale=9, color="#374151",
                              lw=0.9, ls="--" if dashed else "-", shrinkA=0, shrinkB=0,
                              patchA=None, connectionstyle="arc3,rad=0.0")
        # clip at box borders
        import numpy as np
        d = np.array([xb - xa, yb - ya], float)
        def edge_pt(x, y, w, h, s):
            t = min((w / 2 + 0.6) / abs(d[0]) if d[0] else 1e9, (h / 2 + 0.6) / abs(d[1]) if d[1] else 1e9)
            return x + s * d[0] * t, y + s * d[1] * t
        p0 = edge_pt(xa, ya, wa, ha, 1)
        p1 = edge_pt(xb, yb, wb, hb, -1)
        arr.set_positions(p0, p1)
        ax.add_patch(arr)
        if label:
            ax.text((p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2 + 1.2, label, fontsize=6, color="#374151",
                    ha="center", bbox=dict(fc="white", ec="none", pad=0.5))
    fig.tight_layout()
    fig.savefig(out, facecolor="white")
    plt.close(fig)


def architecture():
    Y, G, B, P, I, W = "#fef3c7", "#dcfce7", "#dbeafe", "#fce7f3", "#e0e7ff", "#f8fafc"
    nodes = {
        "phone": (10, 82, 16, 9, "Book page (phone)\nhumans: join / pay", Y),
        "control": (10, 62, 16, 9, "Control Room\n(admin token)", Y),
        "replay": (10, 40, 16, 11, "replay_live.py\nasync HTTP clients\n(real hotel trace)", B),
        "api": (36, 62, 18, 12, "/api/live router\nauth (hmac), idempotency,\nrate limit, SSE / long-poll", W),
        "actor": (60, 78, 19, 11, "Sale actor (asyncio task)\nasyncio.Queue of commands\nowns SaleCore state", G),
        "core": (84, 78, 22, 13, "SaleCore state machine\nrace | virtual_queue (ST1)\npayment_queue (ST2)\nleaky_bucket (ST3)\nholds, attempts, refunds", G),
        "gw": (84, 56, 17, 10, "Mock payment gateway\nG slots, MODELLED\nlognormal latency", W),
        "db": (60, 52, 19, 11, "SQLite (WAL)\nevents (append-only)\nbookings UNIQUE(seat)", I),
        "analysis": (60, 30, 18, 9, "Trace analysis +\nindependent auditor", W),
        "des": (84, 30, 17, 9, "engine/booking DES\n(same strategies)", I),
        "lab": (84, 10, 15, 7, "Simulator Lab UI", W),
        "data": (11, 14, 19, 9, "Hotel Booking Demand\n119,390 real bookings", P),
    }
    edges = [("phone", "api", "", False), ("control", "api", "", False), ("replay", "api", "HTTP", False),
             ("api", "actor", "command + reply future", False), ("actor", "core", "", False),
             ("core", "gw", "pay_start", False), ("gw", "actor", "pay_result", False),
             ("actor", "db", "event batches", False), ("db", "analysis", "", False),
             ("analysis", "control", "", True), ("data", "replay", "", False), ("data", "des", "", False),
             ("des", "analysis", "prediction", True), ("lab", "des", "", False)]
    clusters = [(26, 3, 96, 92, "FastAPI app — ONE uvicorn worker")]
    draw(nodes, edges, (11, 6.2), DOCS / "architecture.png", clusters)


def methodology():
    G, I, P, Y, W = "#dcfce7", "#e0e7ff", "#fce7f3", "#fef3c7", "#f8fafc"
    nodes = {
        "raw": (50, 94, 46, 6, "Real data: hotel_bookings.csv (119,390 rows)", P),
        "ingest": (50, 84, 52, 6, "Ingest: created_day, cohort, room type, is_canceled", W),
        "select": (50, 74, 60, 6, "Select trace: real peak day (2,509 req) | default 7-day window", W),
        "map": (50, 63, 56, 8, "Time map t = (day + frac) * 86400 / kappa\n(even intra-day spacing; compress to N s)", W),
        "pay": (50, 51, 56, 8, "Payment outcome REAL (is_canceled = 0 => pays)\nlatency MODELLED lognormal(mean, cv)", W),
        "live": (27, 38, 40, 8, "Live replay: async HTTP clients -> live API\n(+ humans booking at the same time)", G),
        "des": (76, 38, 34, 8, "DES prediction: same requests,\nparameters and latencies", I),
        "log": (27, 26, 38, 6, "Event log (SQLite) -> events.csv / requests.csv", W),
        "ana": (27, 14, 40, 8, "Trace analysis: requests, queue, payments,\nallocations, waits, fairness, gateways", W),
        "val": (76, 20, 36, 9, "Validation: live vs DES\n(fill time, p95 wait, rejects)\n+ virtual-time equivalence test", W),
        "cmp": (27, 3, 30, 5, "Compare 4 modes per regime", W),
        "cap": (76, 5, 36, 7, "Captured human trace -> anonymised\nCSV -> replay source", Y),
    }
    edges = [("raw", "ingest", "", False), ("ingest", "select", "", False), ("select", "map", "", False),
             ("map", "pay", "", False), ("pay", "live", "", False), ("pay", "des", "", False),
             ("live", "log", "", False), ("log", "ana", "", False), ("ana", "cmp", "", False),
             ("des", "val", "", False), ("ana", "val", "", False), ("log", "cap", "", True)]
    draw(nodes, edges, (8.5, 8.5), DOCS / "methodology.png")


if __name__ == "__main__":
    architecture()
    methodology()
    print("rendered docs/architecture.png and docs/methodology.png (matplotlib fallback)")
