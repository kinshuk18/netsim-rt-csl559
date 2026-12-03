#!/usr/bin/env python3
"""Print headline_booking.json as a short table plus WARN lines for anomalies."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any

DEFAULT_HEADLINE_PATH = Path("results/booking/headline_booking.json")


def _find_nan_inf(obj: Any, prefix: str = "") -> list[str]:
    warnings: list[str] = []
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        warnings.append(f"WARN: non-finite float ({obj}) at {prefix or 'root'}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            warnings.extend(_find_nan_inf(v, sub))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            warnings.extend(_find_nan_inf(v, f"{prefix}[{idx}]"))
    return warnings


def _fmt_rho(val: Any) -> str:
    if val is None:
        return "null"
    return f"{float(val):.4f}"


def _fmt_name(val: Any) -> str:
    if isinstance(val, list):
        return ",".join(str(x) for x in val)
    return str(val)


def _fmt_num(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, int):
        return str(val)
    return f"{float(val):.4f}"


def collect_warnings(data: dict[str, Any]) -> list[str]:
    """Inspect headline_booking.json for undefined/inconsistent items and NaNs."""
    warnings = _find_nan_inf(data)

    detections = data.get("detections")
    if not isinstance(detections, dict) or not detections:
        warnings.append("WARN: missing or empty detections block")
    else:
        for strat, det in detections.items():
            for kind in ("knee", "inflection", "breaking"):
                entry = det.get(kind) or {}
                if entry.get("rho") is None:
                    reason = entry.get("reason") or "no reason provided"
                    status = entry.get("knee_status", entry.get("status"))
                    if kind == "knee" and status == "undefined":
                        warnings.append(f"INFO: {strat}.{kind} is undefined ({reason})")
                    else:
                        warnings.append(f"WARN: {strat}.{kind} is null ({reason})")
            knee_rho = (det.get("knee") or {}).get("rho")
            inf_rho = (det.get("inflection") or {}).get("rho")
            brk_rho = (det.get("breaking") or {}).get("rho")
            if knee_rho is not None and brk_rho is not None and float(knee_rho) > float(brk_rho):
                warnings.append(
                    f"WARN: {strat} knee rho ({float(knee_rho):.4f}) > breaking rho ({float(brk_rho):.4f})"
                )
            if inf_rho is not None and brk_rho is not None and float(inf_rho) > float(brk_rho):
                warnings.append(
                    f"WARN: {strat} inflection rho ({float(inf_rho):.4f}) > breaking rho ({float(brk_rho):.4f})"
                )

    best_worst = data.get("best_worst") or {}
    for rho_key, metrics_map in best_worst.items():
        for metric_name, entry in metrics_map.items():
            if entry.get("best_val") is None:
                warnings.append(
                    f"WARN: rho={rho_key} {metric_name} best_val is null ({_fmt_name(entry.get('best'))})"
                )
            if entry.get("worst_val") is None:
                warnings.append(
                    f"WARN: rho={rho_key} {metric_name} worst_val is null ({_fmt_name(entry.get('worst'))})"
                )

    return warnings


def main(headline_path: Path = DEFAULT_HEADLINE_PATH) -> int:
    if not headline_path.exists():
        print(f"ERROR: {headline_path} does not exist", file=sys.stderr)
        return 1

    data = json.loads(headline_path.read_text(encoding="utf-8"))
    cfg = data["default_config"]
    print(
        f"Config: {cfg['hotel']} room={cfg['room_type']} win={cfg['window']} "
        f"R={cfg['R']} S={cfg['S']} C={cfg['C']} G={cfg['G']} "
        f"pay={cfg['pay_mean_s']}s(cv={cfg['pay_cv']}) scarcity={cfg['scarcity']} "
        f"kappa={cfg['kappa']} slo_wait={cfg['slo_wait_s']}s"
    )
    print(f"{'strategy':<15} {'knee_rho':>9} {'inf_rho':>9} {'brk_rho':>9}  breaking_reason")
    for strat, det in data["detections"].items():
        k_r = _fmt_rho((det.get("knee") or {}).get("rho"))
        i_r = _fmt_rho((det.get("inflection") or {}).get("rho"))
        b_r = _fmt_rho((det.get("breaking") or {}).get("rho"))
        b_reason = (det.get("breaking") or {}).get("reason", "")
        print(f"{strat:<15} {k_r:>9} {i_r:>9} {b_r:>9}  {b_reason}")

    for rho_key, m_map in data["best_worst"].items():
        print(f"Shootout rho={rho_key}:")
        for m_name, entry in m_map.items():
            print(
                f"  {m_name:<22} best={_fmt_name(entry['best'])}({_fmt_num(entry['best_val'])}) "
                f"| worst={_fmt_name(entry['worst'])}({_fmt_num(entry['worst_val'])})"
            )

    print(f"VQ vs PQ: {data['vq_vs_pq']['statement']}")
    for warn in collect_warnings(data):
        print(warn)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
