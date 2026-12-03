"""Tests for knee detection boundary handling in engine/booking/sweep.py."""

from __future__ import annotations

import numpy as np

from engine.booking.sweep import _detect_knee


def _make_points(x_rho: np.ndarray, y_p99: np.ndarray) -> list[dict]:
    return [
        {
            "rho_analytic": float(x),
            "kappa": float(x),
            "wait_s": {"p99": float(y)},
        }
        for x, y in zip(x_rho, y_p99)
    ]


def test_convex_increasing_curve_gives_interior_knee() -> None:
    x_rho = np.linspace(0.1, 20.0, 24)
    y_p99 = np.exp(0.35 * x_rho) - 1.0
    points = _make_points(x_rho, y_p99)

    knee = _detect_knee(x_rho, y_p99, points)

    assert knee["rho"] is not None
    assert float(x_rho[0]) < float(knee["rho"]) < float(x_rho[-1])


def test_saturating_concave_curve_gives_none_knee() -> None:
    x_rho = np.linspace(0.1, 20.0, 24)
    y_p99 = 300.0 * (1.0 - np.exp(-1.5 * (x_rho - x_rho[0])))
    points = _make_points(x_rho, y_p99)

    knee = _detect_knee(x_rho, y_p99, points)

    assert knee["rho"] is None
    assert knee.get("knee_status") == "undefined"
    assert "boundary artifact" in knee["reason"]
