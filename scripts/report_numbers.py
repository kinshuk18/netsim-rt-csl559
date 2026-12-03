#!/usr/bin/env python3
import json
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
BOOKING = ROOT / "results" / "booking"


def load(name):
    with (BOOKING / name).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def fmt(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value == 0:
            return "0"
        return format(value, ".4g")
    return str(value)


def scalar_items(mapping, keys):
    return " ".join(f"{key}={fmt(mapping.get(key))}" for key in keys)


headline = load("headline_booking.json")
shootout = load("shootout.json")
sweep = load("sweep.json")
sensitivity = load("sensitivity.json")
trace_series = load("trace_series.json")
with (ROOT / "results" / "trace_analysis.json").open("r", encoding="utf-8") as handle:
    trace_analysis = json.load(handle)

print("[default_config]")
print(scalar_items(headline["default_config"], [
    "hotel", "room_type", "window", "R", "S", "C", "G", "pay_mean_s",
    "pay_cv", "scarcity", "kappa", "leak_k", "leak_dt_s", "hold_timeout_s",
    "pay_deadline_s", "slo_wait_s",
]))

print("\n[detections]")
for strategy, detection in headline["detections"].items():
    knee = detection["knee"]
    inflection = detection["inflection"]
    breaking = detection["breaking"]
    knee_status = knee.get("knee_status", "defined" if knee.get("rho") is not None else "undefined")
    print(
        f"{strategy}: knee_status={knee_status} knee_rho={fmt(knee.get('rho'))} "
        f"knee_reason={knee.get('reason')} "
        f"inflection_rho={fmt(inflection.get('rho'))} inflection_reason={inflection.get('reason')} "
        f"breaking_rho={fmt(breaking.get('rho'))} breaking_reason={breaking.get('reason')}"
    )

print("\n[shootout]")
for rho, rho_row in shootout["by_rho"].items():
    print(f"rho={fmt(rho_row.get('rho_analytic', float(rho)))}")
    for strategy, row in rho_row["strategies"].items():
        wait = row["wait_s"]
        print(
            f"{strategy}: success_rate={fmt(row['success_rate'])} "
            f"fill_ratio={fmt(row['fill_ratio'])} time_to_fill_s={fmt(row['time_to_fill_s'])} "
            f"wait_p50={fmt(wait['p50'])} wait_p95={fmt(wait['p95'])} wait_p99={fmt(wait['p99'])} "
            f"eligible_reject_rate={fmt(row['eligible_reject_rate'])} max_queue={fmt(row['max_queue'])} "
            f"queue_len_mean={fmt(row['queue_len_mean'])} "
            f"jain_customer_type={fmt(row['jain_customer_type_success'])}"
        )

print("\n[sensitivity_pay_deadline_s]")
for row in sensitivity["pay_deadline_s"]:
    deadline = row["pay_deadline_s"]
    virtual = row["strategies"]["virtual_queue"]
    payment = row["strategies"]["payment_queue"]
    print(
        f"pay_deadline_s={fmt(deadline)} virtual_queue_fill={fmt(virtual['fill_ratio'])} "
        f"virtual_queue_timed_out={fmt(virtual['timed_out'])} "
        f"payment_queue_fill={fmt(payment['fill_ratio'])} payment_queue_timed_out={fmt(payment['timed_out'])}"
    )

print("\n[sensitivity_leak_k]")
for row in sensitivity["leak_k"]:
    print(f"leak_k={fmt(row['leak_k'])}")
    for strategy in ("virtual_queue", "payment_queue", "leaky_bucket"):
        metric = row["strategies"][strategy]
        print(
            f"{strategy}: fill={fmt(metric['fill_ratio'])} timed_out={fmt(metric['timed_out'])}"
        )

print("\n[sensitivity_top5_windows]")
for row in sensitivity["top5_windows"]:
    print(
        f"window={row['window']} R={fmt(row['R'])} S={fmt(row['S'])} seats_C={fmt(row['seats_C'])} "
        f"cancel_rate={fmt(row['cancel_rate'])} qualifies={fmt(row['qualifies'])}"
    )
    for strategy, metric in row["strategies"].items():
        wait_p99 = metric.get("wait_p99_s")
        print(
            f"{strategy}: fill={fmt(metric['fill_ratio'])} time_to_fill_s={fmt(metric['time_to_fill_s'])} "
            f"wait_p99_s={fmt(wait_p99)} eligible_reject_rate={fmt(metric['eligible_reject_rate'])}"
        )

print("\n[window_burstiness]")
burst = headline["window_burstiness"]
print(scalar_items(burst, ["max_per_day", "mean_per_day", "pmr_day", "note"]))
print("requests_per_created_day=" + " ".join(f"{day}:{fmt(count)}" for day, count in burst["requests_per_created_day"].items()))

print("\n[trace_analysis]")
for hotel, row in trace_analysis.items():
    cancel = row["cancellation_rate"]
    occupancy = row["daily_occupancy_over_capacity_quantiles"]
    deposit = " ".join(
        f"{name}={fmt(rate)}" for name, rate in cancel["by_deposit_type"].items()
    )
    print(
        f"hotel={hotel} n_requests={fmt(row['n_requests'])} "
        f"peak_to_mean={fmt(row['requests_per_day']['peak_to_mean'])} "
        f"cancel_overall={fmt(cancel['overall'])} cancel_by_deposit_type={deposit} "
        f"wait_days_share_gt_0={fmt(row['wait_days']['share_gt_0'])} "
        f"room_mismatch_rate={fmt(row['room_mismatch_rate'])} "
        f"occupancy_p50={fmt(occupancy['p50'])} occupancy_p95={fmt(occupancy['p95'])}"
    )


# ---------------------------------------------------------------- live system
# Live results (real-trace replays through the live API, DES predictions,
# validation, captured human trace). Also writes LaTeX macros and tables so
# every live number in report/main.tex comes from results/live/*.json.
LIVE = ROOT / "results" / "live"
TABLES = ROOT / "report" / "tables"
MODE_TEX = {"baseline_race": "Race", "virtual_queue": "Vq", "payment_queue": "Pq", "leaky_bucket": "Lb"}
MODE_NAME = {"baseline_race": "Race", "virtual_queue": "Virtual queue (ST1)",
             "payment_queue": "Payment queue (ST2)", "leaky_bucket": "Leaky bucket (ST3)"}
REG_TEX = {"peak_day": "Peak", "default_window": "Win"}


def _load_live(name):
    p = LIVE / f"{name}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _t(v, d=1):
    if v is None:
        return "--"
    if isinstance(v, int):
        return f"{v:,}".replace(",", "{,}")
    return f"{v:.{d}f}"


def _pct(v):
    return "--" if v is None else f"{100 * v:.1f}\\%"


def _signed(v):
    return "--" if v is None else f"{100 * v:+.1f}\\%"


compare = _load_live("compare")
validation = _load_live("validation")
capture = _load_live("capture")
macros = ["% Generated by scripts/report_numbers.py from results/live/*.json -- do not edit."]


def mac(name, value):
    macros.append(f"\\newcommand{{\\{name}}}{{{value}}}")


print("\n[live_compare]")
if compare:
    rows_tex = []
    max_inflight = 0
    join_p95 = 0.0
    total_v = 0
    for reg, r in compare["regimes"].items():
        R = REG_TEX[reg]
        tr, pa = r["trace"], r["params"]
        print(f"{reg}: n={tr['n']} paying={tr['paying']} cancel_rate={fmt(tr.get('cancel_rate'))} "
              f"seats={pa['seats']} G={pa['gateways']} compress_s={fmt(pa['compress_s'])} kappa={fmt(pa['kappa'])}")
        mac(f"{R.lower()}N", _t(tr["n"]))
        mac(f"{R.lower()}Paying", _t(tr["paying"]))
        mac(f"{R.lower()}Cancel", _pct(tr.get("cancel_rate")))
        mac(f"{R.lower()}Seats", _t(pa["seats"]))
        mac(f"{R.lower()}Date", str(tr.get("created_date", "")).replace("..", "--"))
        mac(f"{R.lower()}Kappa", _t(pa["kappa"], 0))
        mac("compressS", _t(pa["compress_s"], 0)) if reg == "peak_day" else None
        mac(f"{R.lower()}LeakK", _t(pa["leak_k"]))
        mac(f"{R.lower()}LeakDt", _t(pa["leak_dt_s"], 2))
        rows_tex.append(f"\\midrule\\multicolumn{{9}}{{@{{}}l}}{{\\emph{{{r['label']}}}: "
                        f"$R={_t(tr['n'])}$, $S={_t(tr['paying'])}$, $C={_t(pa['seats'])}$}}\\\\")
        for x in r["rows"]:
            M = MODE_TEX[x["mode"]]
            print(f"  {x['mode']}: " + " ".join(f"{k}={fmt(v)}" for k, v in x.items() if k != "mode"))
            for key, val, d in [("Conf", x["live_confirmed"], 0), ("DesConf", x["des_confirmed"], 0),
                                ("Fill", x["live_fill_time_s"], 1), ("DesFill", x["des_fill_time_s"], 1),
                                ("Wait", x["live_wait_p95_s"], 1), ("DesWait", x["des_wait_p95_s"], 1),
                                ("Rej", x["live_rejects"], 0), ("DesRej", x["des_rejects"], 0),
                                ("Exp", x["live_expired"], 0), ("DesExp", x["des_timed_out"], 0),
                                ("Queue", x["live_max_queue"], 0)]:
                mac(f"live{R}{M}{key}", _t(val, d) if d else _t(int(val)) if val is not None else "--")
            mac(f"live{R}{M}Agree", _pct(x["per_request_agreement"]))
            mac(f"live{R}{M}Util", _pct(x["gateway_utilisation"]))
            mac(f"live{R}{M}Jain", _t(x["jain_live"], 3))
            max_inflight = max(max_inflight, x["max_inflight"])
            join_p95 = max(join_p95, x["client_join_p95_ms"] or 0.0)
            total_v += x["audit_violations"] + x["engine_violations"]
            rows_tex.append(
                f"{MODE_NAME[x['mode']]} & {_t(x['live_confirmed'])}/{_t(x['des_confirmed'])} & "
                f"{_t(x['live_fill_time_s'])}/{_t(x['des_fill_time_s'])} & "
                f"{_t(x['live_wait_p95_s'])}/{_t(x['des_wait_p95_s'])} & "
                f"{_t(x['live_rejects'])}/{_t(x['des_rejects'])} & "
                f"{_t(x['live_expired'])}/{_t(x['des_timed_out'])} & {_t(x['live_max_queue'])} & "
                f"{_pct(x['per_request_agreement'])} & {x['audit_violations'] + x['engine_violations']}\\\\")
        print(f"  headline: {r['headline']}")
    mac("maxInflight", _t(max_inflight))
    mac("joinPninetyfive", _t(join_p95, 0))
    mac("totalViolations", _t(total_v))
    TABLES.mkdir(parents=True, exist_ok=True)
    (TABLES / "table_live_compare.tex").write_text(
        "% Generated by scripts/report_numbers.py\n\\small\\setlength{\\tabcolsep}{3pt}\n"
        "\\begin{tabular}{@{}lrrrrrrrr@{}}\\toprule\n"
        "Mode & Confirmed & Sold out (s) & $p_{95}$ wait (s) & Rejects & Expired & Max queue & Same outcome & Viol.\\\\\n"
        + "\n".join(rows_tex) + "\n\\bottomrule\\end{tabular}\n", encoding="utf-8")
else:
    print("compare.json missing")

print("\n[live_validation]")
if validation:
    s = validation["summary"]
    print(scalar_items(s, ["n_runs", "mean_abs_rel_diff_fill_time", "mean_abs_rel_diff_wait_p95",
                           "mean_abs_rel_diff_rejects", "mean_per_request_agreement"]))
    mac("valRuns", _t(s["n_runs"]))
    mac("valFill", _pct(s["mean_abs_rel_diff_fill_time"]))
    mac("valWait", _pct(s["mean_abs_rel_diff_wait_p95"]))
    mac("valRej", _pct(s["mean_abs_rel_diff_rejects"]))
    mac("valAgree", _pct(s["mean_per_request_agreement"]))
    vrows = []
    for v in validation["runs"]:
        print(f"  {v['regime']} {v['mode']}: fill={fmt(v['fill_time']['rel_diff'])} "
              f"wait_p95={fmt(v['wait_p95']['rel_diff'])} rejects={fmt(v['rejects']['rel_diff'])} "
              f"agreement={fmt(v['per_request_agreement'])}")
        vrows.append(f"{'Peak day' if v['regime'] == 'peak_day' else '7-day window'} & {MODE_NAME[v['mode']]} & "
                     f"{_signed(v['fill_time']['rel_diff'])} & {_signed(v['wait_p95']['rel_diff'])} & "
                     f"{_signed(v['rejects']['rel_diff'])} & {_pct(v['per_request_agreement'])}\\\\")
    (TABLES / "table_validation.tex").write_text(
        "% Generated by scripts/report_numbers.py\n\\small\n\\begin{tabular}{@{}llrrrr@{}}\\toprule\n"
        "Regime & Mode & $\\Delta$ fill time & $\\Delta$ $p_{95}$ wait & $\\Delta$ rejects & Same outcome\\\\\\midrule\n"
        + "\n".join(vrows) + "\n\\bottomrule\\end{tabular}\n", encoding="utf-8")
else:
    print("validation.json missing")

print("\n[live_capture]")
# A capture counts only if results/live/capture.json exists AND its anonymised
# CSV is present under data/captured/. All numbers come from that human-only CSV
# (plus the sale's audit counters); nothing is filled in otherwise.
cap_csv = None
if capture and capture.get("anon_csv"):
    p = ROOT / capture["anon_csv"]
    if p.exists() and p.resolve().parent == (ROOT / "data" / "captured").resolve():
        cap_csv = p
if capture and cap_csv is not None:
    cdf = pd.read_csv(cap_csv)
    n_cap = int(len(cdf))
    conf_cap = int((cdf["outcome"] == "confirmed").sum()) if "outcome" in cdf else 0
    wcol = pd.to_numeric(cdf.get("wait_admit_s"), errors="coerce").dropna() if "wait_admit_s" in cdf else pd.Series(dtype=float)
    w50 = float(wcol.quantile(0.5)) if len(wcol) else None
    w95 = float(wcol.quantile(0.95)) if len(wcol) else None
    viol = sum(v or 0 for v in (capture.get("audit") or {}).values())
    print(f"sale={capture['sale_id']} csv={capture['anon_csv']} n={n_cap} mode={capture['mode']} "
          f"confirmed={conf_cap} wait_admit_p50={fmt(w50)} wait_admit_p95={fmt(w95)} audit_sum={viol}")
    mac("capN", _t(n_cap))
    mac("capMode", MODE_NAME.get(capture["mode"], capture["mode"]))
    mac("capConf", _t(conf_cap))
    mac("capWaitMed", _t(w50) if w50 is not None else "--")
    mac("capWaitPninetyfive", _t(w95) if w95 is not None else "--")
    mac("capViol", _t(viol))
    mac("capturedParagraph",
        r"During the class booking drive, people made \capN{} requests on a \capMode{} sale; \capConf{} rooms "
        r"were confirmed, the median wait for admission was \capWaitMed\,s ($p_{95}$ \capWaitPninetyfive\,s), "
        r"and the sum of the invariant counters was \capViol. The anonymised trace is committed in "
        r"\texttt{data/captured/} and is itself a replay source.")
else:
    print("no capture in data/captured/ -> report states that campus booking-drive data is not included")
    mac("capturedParagraph",
        r"Data from a campus booking drive is not included in this submission; all live results above come "
        r"from replays of the real hotel trace.")
macros = [m for m in macros if m]
(TABLES / "live_numbers.tex").write_text("\n".join(macros) + "\n", encoding="utf-8")
