"""Real-Time Booking System: live, multi-user seat booking engine.

Layout:
- ``core``      pure, deterministic sale state machine (no I/O, no asyncio)
- ``actor``     one asyncio task per sale that owns a ``SaleCore``; every
                mutating command goes through its ``asyncio.Queue``
- ``store``     append-only SQLite (WAL) event log + derived tables
- ``inventory`` tiers/prices/seat counts derived from the real hotel dataset
- ``analysis``  per-sale trace analysis + an independent invariant auditor
- ``api``       FastAPI router mounted at ``/api/live``
"""
