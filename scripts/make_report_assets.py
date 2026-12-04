"""Generate booking report figures and LaTeX table fragments from results/booking JSON."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

plt.rcParams.update(
    {
        "font.family": "serif",
        "font.size": 8,
        "axes.labelsize": 8,
        "xtick.labelsize": 7,
        "ytick.labelsize": 7,
        "legend.fontsize": 6.5,
        "lines.linewidth": 1.2,
        "grid.alpha": 0.3,
        "grid.linestyle": "--",
    }
)

BASE_DIR = Path(__file__).resolve().parent.parent
BOOKING_RESULTS = BASE_DIR / "results" / "booking"
REPORT_FIG_DIR = BASE_DIR / "report" / "figures"
REPORT_TAB_DIR = BASE_DIR / "report" / "tables"
CLOSED_FORM_TEST = BASE_DIR / "tests" / "test_booking_closed_form.py"

REPORT_FIG_DIR.mkdir(parents=True, exist_ok=True)
REPORT_TAB_DIR.mkdir(parents=True, exist_ok=True)


def _load_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _rho_key(by_rho: dict, rho_target: float) -> str:
    candidates = sorted(by_rho.keys(), key=lambda key: abs(float(key) - float(rho_target)))
    return candidates[0]


def _plot_wait_multiple_ylabel(mean_pay_s: float) -> str:
    return f"Wait / mean payment time ({mean_pay_s:g} s)"


def generate_fig_trace(headline: dict, trace: dict) -> None:
    hotel = headline["default_config"]["hotel"]
    weekly = trace["hotels"][hotel]["requests_per_created_day_weekly"]
    x_vals = np.arange(len(weekly))
    y_vals = np.array([point["requests"] for point in weekly], dtype=float)

    fig, ax = plt.subplots(figsize=(3.3, 2.2))
    ax.plot(x_vals, y_vals, color="#0f766e")
    ax.set_xlabel("Weekly created-day index")
    ax.set_ylabel("Requests per weekly bucket (bookings/day)")
    ax.grid(True)
    fig.tight_layout()
    fig.savefig(REPORT_FIG_DIR / "fig_trace.pdf", dpi=300)
    plt.close(fig)


def generate_fig_sweep(headline: dict, sweep: dict) -> None:
    mean_pay_s = float(headline["default_config"]["pay_mean_s"])
    strategies = sweep["strategies"]

    fig, ax = plt.subplots(figsize=(3.3, 2.3))
    for name in ["baseline_race", "virtual_queue", "payment_queue", "leaky_bucket", "custom"]:
        points = strategies[name]["points"]
        x_vals = np.array([float(point["rho_analytic"]) for point in points], dtype=float)
        y_vals = np.array([float(point["wait_s"]["p99"]) / mean_pay_s for point in points], dtype=float)
        ax.plot(x_vals, y_vals, marker="o", markersize=2.3, label=name)

    detect = headline["detections"]["virtual_queue"]
    inflection = detect["inflection"].get("rho")
    breaking = detect["breaking"].get("rho")
    if inflection is not None:
        ax.axvline(float(inflection), color="#6b7280", linestyle="--", linewidth=0.9)
    if breaking is not None:
        ax.axvline(float(breaking), color="#991b1b", linestyle=":", linewidth=1.0)

    ax.set_xscale("log")
    ax.set_xlabel("Analytic load rho (x)")
    ax.set_ylabel(_plot_wait_multiple_ylabel(mean_pay_s))
    ax.grid(True)
    ax.legend(loc="upper left", ncol=1, frameon=False)
    fig.tight_layout()
    fig.savefig(REPORT_FIG_DIR / "fig_sweep.pdf", dpi=300)
    plt.close(fig)


def generate_fig_shootout(headline: dict, shootout: dict, sensitivity: dict) -> None:
    mean_pay_s = float(headline["default_config"]["pay_mean_s"])
    rho_pick = float(sensitivity["rho"])
    rho_key = _rho_key(shootout["by_rho"], rho_pick)
    row = shootout["by_rho"][rho_key]["strategies"]

    names = list(row.keys())
    wait_mult = np.array([float(row[name]["wait_s"]["p99"]) / mean_pay_s for name in names], dtype=float)

    fig, ax = plt.subplots(figsize=(3.3, 2.3))
    ax.bar(np.arange(len(names)), wait_mult, color="#0369a1")
    ax.set_xticks(np.arange(len(names)))
    ax.set_xticklabels(names, rotation=28, ha="right")
    ax.set_ylabel(_plot_wait_multiple_ylabel(mean_pay_s))
    ax.set_xlabel(f"Strategy at rho={float(rho_key):g}x")
    ax.grid(True, axis="y")
    fig.tight_layout()
    fig.savefig(REPORT_FIG_DIR / "fig_shootout.pdf", dpi=300)
    plt.close(fig)


def generate_fig_sensitivity(headline: dict, sensitivity: dict) -> None:
    mean_pay_s = float(headline["default_config"]["pay_mean_s"])
    rows = sensitivity["pay_deadline_s"]

    labels = []
    fill_ratio = []
    timeout_rate = []
    for row in rows:
        mult = row["multiplier"]
        labels.append("inf" if mult is None else f"{float(mult):g}x")
        pq = row["strategies"]["payment_queue"]
        fill_ratio.append(float(pq["fill_ratio"]))
        timeout_rate.append(float(pq["timeout_rate"]))

    x_vals = np.arange(len(labels))
    fig, ax = plt.subplots(figsize=(3.3, 2.3))
    ax.plot(x_vals, fill_ratio, marker="o", label="fill ratio")
    ax.plot(x_vals, timeout_rate, marker="s", label="timeout rate")
    ax.set_xticks(x_vals)
    ax.set_xticklabels(labels)
    ax.set_ylim(0.0, 1.05)
    ax.set_xlabel(f"Payment deadline (x {mean_pay_s:g} s)")
    ax.set_ylabel("Rate (fraction)")
    ax.grid(True)
    ax.legend(loc="best", frameon=False)
    fig.tight_layout()
    fig.savefig(REPORT_FIG_DIR / "fig_sensitivity.pdf", dpi=300)
    plt.close(fig)


def generate_fig_fairness(shootout: dict) -> None:
    by_rho = shootout["by_rho"]
    strategies = list(next(iter(by_rho.values()))["strategies"].keys())

    fig, ax = plt.subplots(figsize=(3.3, 2.3))
    for name in strategies:
        x_vals = []
        y_vals = []
        for rho_key in sorted(by_rho.keys(), key=lambda k: float(k)):
            x_vals.append(float(rho_key))
            y_vals.append(float(by_rho[rho_key]["strategies"][name]["jain_customer_type_success"]))
        ax.plot(x_vals, y_vals, marker="o", markersize=2.3, label=name)

    ax.set_xscale("log")
    ax.set_ylim(0.0, 1.05)
    ax.set_xlabel("Analytic load rho (x)")
    ax.set_ylabel("Jain fairness index")
    ax.grid(True)
    ax.legend(loc="lower left", frameon=False)
    fig.tight_layout()
    fig.savefig(REPORT_FIG_DIR / "fig_fairness.pdf", dpi=300)
    plt.close(fig)


def _tt(name: str) -> str:
    """Strategy name for a LaTeX table: underscores escaped, typewriter font."""
    return r"\texttt{" + name.replace("_", r"\_") + "}"


def _write_table(path: Path, header: str, rows: list[str], footer: str) -> None:
    with path.open("w", encoding="utf-8") as handle:
        handle.write(header)
        handle.write("\n")
        handle.write("\n".join(rows))
        handle.write("\n")
        handle.write(footer)


def generate_table_headline(headline: dict) -> None:
    default_cfg = headline["default_config"]
    burst = headline["window_burstiness"]
    # The JSON stores the window as "736..742"; print it as a LaTeX en-dash range.
    window_txt = str(default_cfg["window"]).replace("..", "--")

    rows = [
        (
            f"Default setup & hotel={default_cfg['hotel']}, room={default_cfg['room_type']}, "
            f"window={window_txt}, R={default_cfg['R']}, S={default_cfg['S']}, "
            f"C={default_cfg['C']}, G={default_cfg['G']} \\\\" 
        ),
        (
            f"Burstiness & PMR={float(burst['pmr_day']):.3f}, max/day={int(burst['max_per_day'])}, "
            f"mean/day={float(burst['mean_per_day']):.3f} \\\\"
        ),
    ]

    for strategy, marks in headline["detections"].items():
        inflection = marks["inflection"].get("rho")
        breaking = marks["breaking"].get("rho")
        inf_txt = "NA" if inflection is None else f"{float(inflection):.3f}"
        brk_txt = "NA" if breaking is None else f"{float(breaking):.3f}"
        rows.append("{} & inflection={}, breaking={} \\\\".format(_tt(strategy), inf_txt, brk_txt))

    header = """\\small
\\begin{tabular}{ll}
\\toprule
    Item & Value \\\\
\\midrule"""
    footer = """\\bottomrule
\\end{tabular}"""
    _write_table(REPORT_TAB_DIR / "table_headline.tex", header, rows, footer)


def generate_table_shootout(headline: dict, shootout: dict, sensitivity: dict) -> None:
    mean_pay_s = float(headline["default_config"]["pay_mean_s"])
    rho_key = _rho_key(shootout["by_rho"], float(sensitivity["rho"]))
    strategies = shootout["by_rho"][rho_key]["strategies"]

    rows = []
    for name, metrics in strategies.items():
        rows.append(
            "{} & {:.3f} & {:.3f} & {:.3f} & {:.3f} & {:.3f} \\\\".format(
                _tt(name),
                float(metrics["wait_s"]["p99"]) / mean_pay_s,
                float(metrics["fill_ratio"]),
                float(metrics["eligible_reject_rate"]),
                float(metrics["queue_len_mean"]),
                float(metrics["jain_customer_type_success"]),
            )
        )

    header = f"""\\small
\\begin{{tabular}}{{lrrrrr}}
\\toprule
    Strategy & p99 wait / mean pay & fill ratio & eligible reject rate & mean queue & Jain fairness \\\\
\\midrule"""
    footer = """\\bottomrule
\\end{tabular}"""
    _write_table(REPORT_TAB_DIR / "table_shootout.tex", header, rows, footer)


def generate_des_numbers(shootout: dict, sensitivity: dict) -> None:
    """Macros for DES numbers quoted in main.tex prose and captions."""
    rho_key = _rho_key(shootout["by_rho"], float(sensitivity["rho"]))
    lines = [
        "% Generated by scripts/make_report_assets.py from results/booking/*.json -- do not edit.",
        # Offered load at which table_shootout.tex compares the strategies.
        "\\newcommand{{\\desShootRho}}{{{:g}}}".format(float(rho_key)),
    ]
    (REPORT_TAB_DIR / "des_numbers.tex").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _load_closed_form_helper():
    sys.path.insert(0, str(BASE_DIR))
    spec = importlib.util.spec_from_file_location("booking_closed_form", CLOSED_FORM_TEST)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load closed-form helper module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generate_table_closedform(headline: dict, shootout: dict) -> None:
    helper_mod = _load_closed_form_helper()
    run_helper = helper_mod._run_mg1_check

    pay_mean_s = float(headline["default_config"]["pay_mean_s"])
    pay_cv = float(headline["default_config"]["pay_cv"])
    rho_values = [float(rho) for rho in shootout["rhos"] if float(rho) < 1.0]

    rows = []
    for idx, rho in enumerate(rho_values):
        sim_wait, pk_wait = run_helper(rho=rho, pay_mean_s=pay_mean_s, pay_cv=pay_cv, seed=42 + idx)
        rel_err = abs(sim_wait - pk_wait) / pk_wait
        rows.append(
            "{:.3f} & {:.3f} & {:.3f} & {:.3f} \\\\".format(
                rho,
                float(sim_wait) / pay_mean_s,
                float(pk_wait) / pay_mean_s,
                rel_err,
            )
        )

    header = """\\small
\\begin{tabular}{rrrr}
\\toprule
    rho & simulated Wq / mean pay & PK Wq / mean pay & relative error \\\\
\\midrule"""
    footer = """\\bottomrule
\\end{tabular}"""
    _write_table(REPORT_TAB_DIR / "table_closedform.tex", header, rows, footer)


def main() -> None:
    headline = _load_json(BOOKING_RESULTS / "headline_booking.json")
    trace = _load_json(BOOKING_RESULTS / "trace_series.json")
    sweep = _load_json(BOOKING_RESULTS / "sweep.json")
    shootout = _load_json(BOOKING_RESULTS / "shootout.json")
    sensitivity = _load_json(BOOKING_RESULTS / "sensitivity.json")

    generate_fig_trace(headline, trace)
    generate_fig_sweep(headline, sweep)
    generate_fig_shootout(headline, shootout, sensitivity)
    generate_fig_sensitivity(headline, sensitivity)
    generate_fig_fairness(shootout)

    generate_table_headline(headline)
    generate_table_shootout(headline, shootout, sensitivity)
    generate_table_closedform(headline, shootout)
    generate_des_numbers(shootout, sensitivity)


if __name__ == "__main__":
    main()
