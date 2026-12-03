"""Live engine tests: concurrency invariants, idempotency, auth, refunds, DES equivalence.

Synthetic arrivals are used ONLY here (pytest), as allowed by the project rules.
The DES-equivalence test uses a small slice of the real hotel trace.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import random
import sqlite3

import httpx
import pytest

os.environ.setdefault("BOOKING_ADMIN_TOKEN", "test-admin-token")

from server.live import api  # noqa: E402
from server.live.analysis import audit  # noqa: E402
from server.live.core import SaleCore, SaleParams  # noqa: E402
from server.main import app  # noqa: E402

ADMIN = {"X-Admin-Token": api.ADMIN_TOKEN}
PARQUET = Path("data/processed/hotel_requests.parquet")
MODES = ["baseline_race", "virtual_queue", "payment_queue", "leaky_bucket"]


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                             timeout=60.0)


async def _create(c: httpx.AsyncClient, **kw) -> str:
    body = {"mode": "virtual_queue", "seats": 100, "gateways": 8, "pay_mean_s": 0.02,
            "pay_cv": 0.5, "hold_timeout_s": 2.0, "max_attempts": 2, "leak_dt_s": 0.05}
    body.update(kw)
    r = await c.post("/api/live/sales", json=body, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["sale_id"]


async def _client_flow(c: httpx.AsyncClient, sale_id: str, i: int, rng: random.Random) -> str:
    uid = f"user-{i:05d}"
    r = await c.post(f"/api/live/sales/{sale_id}/join", json={"user_id": uid},
                     headers={**ADMIN, "Idempotency-Key": f"j{i}"})
    assert r.status_code == 200, r.text
    t = r.json()["ticket"]
    tid = t["ticket_id"]
    while t["outcome"] is None:
        if t["status"] == "held":
            r = await c.post(f"/api/live/tickets/{tid}/pay",
                             json={"user_id": uid, "force_fail": rng.random() < 0.25},
                             headers={**ADMIN, "Idempotency-Key": f"p{i}-{t['attempts']}"})
            assert r.status_code in (200, 409), r.text
            t = r.json()["ticket"]
            continue
        r = await c.get(f"/api/live/tickets/{tid}/wait", params={"status": t["status"], "timeout": 10})
        t = r.json()
    return t["outcome"]


async def _run_mode(mode: str, tmp: Path, n: int = 500) -> None:
    m = await api.reset_manager(tmp / f"{mode}.db")
    async with _client() as c:
        sale_id = await _create(c, mode=mode)
        rng = random.Random(7)
        outcomes = await asyncio.gather(*[_client_flow(c, sale_id, i, rng) for i in range(n)])
        actor = m.sales[sale_id]
        core = actor.core
        await actor.stop()
        await asyncio.sleep(0.3)  # let late payment results (refunds) land
        await actor.flush()
        events = await m.store.events(sale_id)
        snap = actor.snapshot()
    assert len(outcomes) == n
    confirmed = sum(1 for o in outcomes if o == "confirmed")
    assert confirmed == core.confirmed <= 100
    assert all(v == 0 for v in actor.violations().values()), actor.violations()
    aud = audit(events, seats=100, gateways=8, mode=mode)
    assert all(v == 0 for v in aud.values()), aud
    assert core.max_busy <= 8
    # one terminal outcome per ticket
    assert sum(1 for t in core.tickets.values() if t.outcome is None) == 0
    # second line of defence: DB tables
    con = sqlite3.connect(str(tmp / f"{mode}.db"))
    rows = con.execute("SELECT COUNT(*), COUNT(DISTINCT seat_id), COUNT(DISTINCT ticket_id) "
                       "FROM bookings WHERE sale_id=?", (sale_id,)).fetchone()
    assert rows[0] == rows[1] == rows[2] == confirmed
    bad = con.execute(
        "SELECT b.ticket_id FROM bookings b LEFT JOIN payments p ON p.sale_id=b.sale_id "
        "AND p.ticket_id=b.ticket_id AND p.status='ok' AND p.refunded=0 WHERE b.sale_id=? "
        "GROUP BY b.ticket_id HAVING COUNT(p.pay_id) != 1", (sale_id,)).fetchall()
    assert bad == []
    unref = con.execute("SELECT COUNT(*) FROM payments p WHERE sale_id=? AND status='ok' AND refunded=0 "
                        "AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.sale_id=p.sale_id AND "
                        "b.pay_id=p.pay_id)", (sale_id,)).fetchone()[0]
    assert unref == 0, "a successful payment without a booking was not refunded"
    con.close()
    if mode in ("virtual_queue", "payment_queue", "leaky_bucket"):
        assert snap["kpi"]["sold"] == confirmed
    if mode == "leaky_bucket":
        ticks = [e for e in events if e["type"] == "release_tick"]
        assert ticks and all(e["payload"]["released"] <= 100 for e in ticks)
        k = core.p.leak_k
        for e in ticks:
            step = e["payload"]["step"]
            assert e["payload"]["released"] <= min(100, k * (1 + step))


@pytest.mark.parametrize("mode", MODES)
def test_concurrent_500_invariants(mode: str, tmp_path: Path) -> None:
    asyncio.run(_run_mode(mode, tmp_path))


def test_race_200_holds_one_seat(tmp_path: Path) -> None:
    async def go():
        m = await api.reset_manager(tmp_path / "race.db")
        async with _client() as c:
            sale_id = await _create(c, mode="baseline_race", seats=10, gateways=512,
                                    hold_timeout_s=30)
            seat = m.sales[sale_id].core.seat_states()[0][0]

            async def one(i):
                r = await c.post(f"/api/live/sales/{sale_id}/join",
                                 json={"user_id": f"racer-{i:04d}", "seat_id": seat}, headers=ADMIN)
                return r.json()["ticket"]["status"]
            res = await asyncio.gather(*[one(i) for i in range(200)])
        return res
    res = asyncio.run(go())
    assert sum(1 for s in res if s == "held") == 1
    assert sum(1 for s in res if s == "reject_busy") == 199


def test_idempotency_join_and_pay(tmp_path: Path) -> None:
    async def go():
        m = await api.reset_manager(tmp_path / "idem.db")
        async with _client() as c:
            sale_id = await _create(c, mode="virtual_queue", seats=5, pay_mean_s=0.05)
            body = {"user_id": "idem-user"}
            h = {"Idempotency-Key": "same-key"}
            r1, r2 = await asyncio.gather(
                c.post(f"/api/live/sales/{sale_id}/join", json=body, headers=h),
                c.post(f"/api/live/sales/{sale_id}/join", json=body, headers=h))
            t1, t2 = r1.json()["ticket"]["ticket_id"], r2.json()["ticket"]["ticket_id"]
            ph = {"Idempotency-Key": "pay-key"}
            p1, p2 = await asyncio.gather(
                c.post(f"/api/live/tickets/{t1}/pay", json=body, headers=ph),
                c.post(f"/api/live/tickets/{t1}/pay", json=body, headers=ph))
            await c.get(f"/api/live/tickets/{t1}/wait", params={"status": "paying"})
            actor = m.sales[sale_id]
            await actor.flush()
            ev = await m.store.events(sale_id)
        return t1, t2, p1.status_code, p2.status_code, ev
    t1, t2, s1, s2, ev = asyncio.run(go())
    assert t1 == t2
    assert sum(1 for e in ev if e["type"] == "join") == 1
    assert sum(1 for e in ev if e["type"] == "pay_start") == 1
    assert sum(1 for e in ev if e["type"] == "confirm") == 1
    assert s1 == s2 == 200


def test_admin_auth_required(tmp_path: Path) -> None:
    async def go():
        await api.reset_manager(tmp_path / "auth.db")
        async with _client() as c:
            a = await c.post("/api/live/sales", json={"mode": "virtual_queue"})
            b = await c.post("/api/live/sales", json={"mode": "virtual_queue"},
                             headers={"X-Admin-Token": "wrong"})
            d = await c.post("/api/live/replay", json={})
            e = await c.post("/api/live/sales/Sxxxx/stop", headers={"X-Admin-Token": "nope"})
        return a.status_code, b.status_code, d.status_code, e.status_code
    assert asyncio.run(go()) == (401, 403, 401, 403)


def test_human_cannot_forge_replay_outcome(tmp_path: Path) -> None:
    async def go():
        m = await api.reset_manager(tmp_path / "forge.db")
        async with _client() as c:
            sale_id = await _create(c, seats=3)
            r = await c.post(f"/api/live/sales/{sale_id}/join",
                             json={"user_id": "sneaky-user", "real_outcome": False,
                                   "cohort": {"customer_type": "Contract"}})
            t = m.sales[sale_id].core.tickets[r.json()["ticket"]["ticket_id"]]
        return t
    t = asyncio.run(go())
    assert t.source == "human" and t.real_outcome is None
    assert t.cohort["customer_type"] == "Live human"


def test_hold_expiry_then_late_success_is_refunded() -> None:
    p = SaleParams(mode="virtual_queue", seats=2, gateways=2, hold_timeout_s=5.0, max_attempts=1)
    core = SaleCore("X", p, [("A001", "A"), ("A002", "A")])
    core.start(0.0)
    core.join(0.0, user_id="u1", ticket_id="X-T1")
    core.pay_start(1.0, "X-T1", duration_s=10.0, outcome_ok=True)
    core.expire(5.0, "X-T1", hold_seq=1)
    core.pay_result(11.0, "X-T1", pay_id="X-P000001", ok=True)
    types = [e["type"] for e in core.drain()[0]]
    assert "hold_expire" in types and "refund" in types and "confirm" not in types
    assert core.confirmed == 0 and core.held == 0 and core.busy == 0
    assert core.tickets["X-T1"].outcome == "expired"
    assert all(v == 0 for v in core.violations.values())


def test_answer_before_expiry_processed_late_is_not_a_violation() -> None:
    """Under load the actor may process a gateway answer a few ms after the hold's
    expiry time although the gateway answered before it (seen once in a live
    replay: answered 4.9 ms before expiry, processed 1.5 ms after)."""
    p = SaleParams(mode="payment_queue", seats=1, gateways=1, hold_timeout_s=5.0, max_attempts=1)
    core = SaleCore("Z", p, [("A001", "A")])
    core.start(0.0)
    core.join(0.0, user_id="u1", ticket_id="Z-T1")
    core.pay_start(1.0, "Z-T1", duration_s=3.995, outcome_ok=True)
    core.pay_result(5.002, "Z-T1", pay_id="Z-P000001", ok=True, answered_at=4.995)
    assert core.tickets["Z-T1"].outcome == "confirmed"
    assert all(v == 0 for v in core.violations.values())
    # An answer that really came after the expiry time is still flagged.
    core2 = SaleCore("W", p, [("A001", "A")])
    core2.start(0.0)
    core2.join(0.0, user_id="u1", ticket_id="W-T1")
    core2.pay_start(1.0, "W-T1", duration_s=4.5, outcome_ok=True)
    core2.pay_result(5.5, "W-T1", pay_id="W-P000001", ok=True, answered_at=5.5)
    assert core2.violations["confirm_after_expiry"] == 1


@pytest.mark.parametrize("mode", MODES)
def test_expire_processed_before_early_answer_two_users_one_seat(mode: str, tmp_path: Path) -> None:
    """Opposite ordering to the test above, forced deterministically: A's gateway
    answers OK at t=4.9 (before A's hold expires at 5.0), but the actor processes
    A's hold_expire first, the seat goes to B, and only then A's pay_ok arrives.
    Required: A's payment is refunded (refund event), the seat is never confirmed
    to A after release, B gets exactly one booking, no double booking anywhere
    (engine counters, independent audit, DB UNIQUE constraints)."""
    from server.live.store import EventStore

    p = SaleParams(mode=mode, seats=1, gateways=2, hold_timeout_s=5.0, max_attempts=1, leak_k=1)
    core = SaleCore("R", p, [("A001", "A")])
    core.start(0.0)
    if mode == "leaky_bucket":
        core.release_tick(0.0, step=0)          # idempotent: target stays at 1 seat
    core.join(0.0, user_id="userA", ticket_id="R-TA", seat_id="A001")
    assert core.tickets["R-TA"].status == "held" and core.seats["A001"].ticket_id == "R-TA"
    core.pay_start(1.0, "R-TA", duration_s=3.9, outcome_ok=True)   # gateway answers at 4.9
    # 1) hold_expire is processed first (as if the answer were delayed in the queue)
    core.expire(5.0, "R-TA", hold_seq=1)
    assert core.tickets["R-TA"].outcome == "expired" and core.seats["A001"].state == "available"
    # 2) B takes the released seat
    core.join(5.01, user_id="userB", ticket_id="R-TB", seat_id="A001")
    assert core.tickets["R-TB"].status == "held" and core.seats["A001"].ticket_id == "R-TB"
    # 3) A's early-answered success arrives now
    res = core.pay_result(5.02, "R-TA", pay_id="R-P000001", ok=True, answered_at=4.9)
    assert res.get("late") is True
    assert core.seats["A001"].state == "held" and core.seats["A001"].ticket_id == "R-TB"
    assert core.tickets["R-TA"].outcome == "expired" and core.tickets["R-TA"].booking_id is None
    # 4) B pays and is the only confirmed booking
    core.pay_start(5.5, "R-TB", duration_s=1.0, outcome_ok=True)
    core.pay_result(6.5, "R-TB", pay_id="R-P000002", ok=True, answered_at=6.5)
    assert core.tickets["R-TB"].outcome == "confirmed" and core.confirmed == 1
    assert all(v == 0 for v in core.violations.values()), core.violations

    events = core.drain()[0]
    for i, e in enumerate(events, 1):
        e["seq"], e["t_wall"] = i, 1_000_000.0 + e["t_rel"]
    a_ok = [e for e in events if e["type"] == "pay_ok" and e["ticket_id"] == "R-TA"]
    refunds = [e for e in events if e["type"] == "refund"]
    assert len(a_ok) == 1 and a_ok[0]["payload"]["late"] is True
    assert [(r["ticket_id"], r["payload"]["pay_id"]) for r in refunds] == [("R-TA", "R-P000001")]
    confirms = [e for e in events if e["type"] == "confirm"]
    assert [(c["ticket_id"], c["seat_id"]) for c in confirms] == [("R-TB", "A001")]
    aud = audit(events, seats=1, gateways=2, mode=mode)
    assert all(v == 0 for v in aud.values()), aud

    async def _persist() -> None:
        store = EventStore(tmp_path / "order.db")
        await store.create_sale("R", "order", mode, p.to_dict(), {}, "test")
        await store.append(events)
        store.close()
    asyncio.run(_persist())
    con = sqlite3.connect(str(tmp_path / "order.db"))
    assert con.execute("SELECT ticket_id, seat_id, pay_id FROM bookings").fetchall() == [
        ("R-TB", "A001", "R-P000002")]
    assert con.execute("SELECT pay_id, ticket_id, status, refunded FROM payments ORDER BY pay_id").fetchall() == [
        ("R-P000001", "R-TA", "ok", 1), ("R-P000002", "R-TB", "ok", 0)]
    con.close()


def test_payment_failure_retry_then_success() -> None:
    p = SaleParams(mode="payment_queue", seats=1, gateways=1, hold_timeout_s=60, max_attempts=3)
    core = SaleCore("Y", p, [("A001", "A")])
    core.start(0.0)
    core.join(0.0, user_id="u1", ticket_id="Y-T1")
    core.join(0.1, user_id="u2", ticket_id="Y-T2")
    assert core.tickets["Y-T2"].status == "waiting"
    core.pay_start(1.0, "Y-T1", duration_s=1.0, outcome_ok=False)
    core.pay_result(2.0, "Y-T1", pay_id="Y-P000001", ok=False)
    assert core.tickets["Y-T1"].status == "held"
    core.pay_start(3.0, "Y-T1", duration_s=1.0, outcome_ok=True)
    core.pay_result(4.0, "Y-T1", pay_id="Y-P000002", ok=True)
    assert core.tickets["Y-T1"].outcome == "confirmed"
    assert core.tickets["Y-T2"].outcome == "reject_sold_out"


@pytest.mark.skipif(not PARQUET.exists(), reason="hotel_requests.parquet absent")
@pytest.mark.parametrize("mode", MODES)
def test_des_equivalence_real_slice(mode: str) -> None:
    """DES and the live engine give identical outcomes per request (virtual time)."""
    import pandas as pd

    from engine.booking.model import requests_from_dataframe
    from engine.booking.sim import simulate_booking
    from server.live.virtual import des_config_for, run_virtual

    df = pd.read_parquet(PARQUET)
    sl = df[(df["hotel"] == "City Hotel") & (df["room_type"] == "A")
            & (df["created_day"].between(736, 742))].head(400)
    params = SaleParams(mode=mode, seats=60, gateways=4, pay_mean_s=1.0, pay_cv=0.5,
                        hold_timeout_s=1.5, max_attempts=1, leak_dt_s=4.0, seed=42)
    cfg = des_config_for(params, kappa=2000.0)
    reqs = requests_from_dataframe(sl, cfg)
    des = simulate_booking(reqs, cfg)
    des_out = {r.req_id: r.outcome for r in des.records}
    live = run_virtual(reqs, params)["outcomes"]
    assert set(des_out) == set(live)
    diff = {k: (des_out[k], live[k]) for k in des_out if des_out[k] != live[k]}
    assert not diff, f"{len(diff)} differing outcomes, e.g. {list(diff.items())[:5]}"
    assert des.confirmed == sum(1 for v in live.values() if v == "confirmed")
