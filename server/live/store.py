"""Append-only SQLite (WAL) event store with derived bookings/payments tables.

All database work runs on one dedicated thread (``sqlite3`` connections are
single-thread objects); the asyncio actors hand batches of events to it.

Derived tables are a second line of defence: ``bookings`` has
``UNIQUE(sale_id, seat_id)`` and ``UNIQUE(sale_id, ticket_id)`` so even a bug in
the engine could not persist a double booking; any constraint hit is counted
and surfaced on the consistency panel.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS sales (
    sale_id TEXT PRIMARY KEY,
    name TEXT,
    mode TEXT,
    params TEXT,
    inventory TEXT,
    source TEXT,
    status TEXT,
    created_wall REAL,
    started_wall REAL,
    ended_wall REAL
);
CREATE TABLE IF NOT EXISTS events (
    sale_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    t_wall REAL NOT NULL,
    t_rel REAL NOT NULL,
    type TEXT NOT NULL,
    ticket_id TEXT,
    user_id TEXT,
    seat_id TEXT,
    tier TEXT,
    cohort TEXT,
    payload TEXT,
    PRIMARY KEY (sale_id, seq)
);
CREATE TABLE IF NOT EXISTS bookings (
    sale_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    seat_id TEXT NOT NULL,
    pay_id TEXT NOT NULL,
    t_rel REAL,
    UNIQUE (sale_id, seat_id),
    UNIQUE (sale_id, ticket_id)
);
CREATE TABLE IF NOT EXISTS payments (
    sale_id TEXT NOT NULL,
    pay_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    attempt INTEGER,
    t_start REAL,
    t_end REAL,
    status TEXT,
    refunded INTEGER DEFAULT 0,
    t_refund REAL,
    PRIMARY KEY (sale_id, pay_id)
);
"""

EVENT_COLS = ("sale_id", "seq", "t_wall", "t_rel", "type", "ticket_id", "user_id",
              "seat_id", "tier", "cohort", "payload")


class EventStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self._conn: Optional[sqlite3.Connection] = None
        self.unique_violations: dict[str, int] = {}
        self._pool.submit(self._open).result()

    # ---------------------------------------------------------------- thread
    def _open(self) -> None:
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        conn.commit()
        self._conn = conn

    def _write_events(self, rows: list[dict[str, Any]]) -> None:
        conn = self._conn
        assert conn is not None
        conn.executemany(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [tuple(r[c] if c != "payload" else json.dumps(r["payload"], separators=(",", ":"))
                   for c in EVENT_COLS) for r in rows],
        )
        for r in rows:
            et = r["type"]
            p = r["payload"] or {}
            if et == "pay_start":
                conn.execute(
                    "INSERT OR IGNORE INTO payments(sale_id,pay_id,ticket_id,attempt,t_start,status)"
                    " VALUES (?,?,?,?,?,'pending')",
                    (r["sale_id"], p.get("pay_id"), r["ticket_id"], p.get("attempt"), r["t_rel"]))
            elif et in ("pay_ok", "pay_fail"):
                conn.execute(
                    "UPDATE payments SET status=?, t_end=? WHERE sale_id=? AND pay_id=?",
                    ("ok" if et == "pay_ok" else "fail", r["t_rel"], r["sale_id"], p.get("pay_id")))
            elif et == "refund":
                conn.execute(
                    "UPDATE payments SET refunded=1, t_refund=? WHERE sale_id=? AND pay_id=?",
                    (r["t_rel"], r["sale_id"], p.get("pay_id")))
            elif et == "confirm":
                try:
                    conn.execute(
                        "INSERT INTO bookings VALUES (?,?,?,?,?,?)",
                        (r["sale_id"], p.get("booking_id"), r["ticket_id"], r["seat_id"],
                         p.get("pay_id"), r["t_rel"]))
                except sqlite3.IntegrityError:
                    sid = r["sale_id"]
                    self.unique_violations[sid] = self.unique_violations.get(sid, 0) + 1
        conn.commit()

    def _exec(self, sql: str, args: Iterable[Any] = ()) -> None:
        assert self._conn is not None
        self._conn.execute(sql, tuple(args))
        self._conn.commit()

    def _query(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        assert self._conn is not None
        cur = self._conn.execute(sql, tuple(args))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    # ------------------------------------------------------------------ async
    async def _run(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, fn, *args)

    async def append(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self._run(self._write_events, rows)

    async def execute(self, sql: str, args: Iterable[Any] = ()) -> None:
        await self._run(self._exec, sql, list(args))

    async def query(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return await self._run(self._query, sql, list(args))

    def query_sync(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return self._pool.submit(self._query, sql, list(args)).result()

    async def create_sale(self, sale_id: str, name: str, mode: str, params: dict[str, Any],
                          inventory: dict[str, Any], source: str) -> None:
        inv = {k: v for k, v in inventory.items() if k != "seats"}
        await self.execute(
            "INSERT INTO sales VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sale_id, name, mode, json.dumps(params), json.dumps(inv), source, "created",
             time.time(), None, None))

    async def set_status(self, sale_id: str, status: str) -> None:
        col = {"running": "started_wall", "ended": "ended_wall"}.get(status)
        if col:
            await self.execute(f"UPDATE sales SET status=?, {col}=? WHERE sale_id=?",
                               (status, time.time(), sale_id))
        else:
            await self.execute("UPDATE sales SET status=? WHERE sale_id=?", (status, sale_id))

    async def events(self, sale_id: str) -> list[dict[str, Any]]:
        rows = await self.query("SELECT * FROM events WHERE sale_id=? ORDER BY seq", (sale_id,))
        for r in rows:
            r["payload"] = json.loads(r["payload"]) if r["payload"] else {}
        return rows

    def close(self) -> None:
        def _close() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
        try:
            self._pool.submit(_close).result(timeout=5)
        finally:
            self._pool.shutdown(wait=False)
