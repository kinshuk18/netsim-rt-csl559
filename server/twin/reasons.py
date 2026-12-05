"""The one failure-reason enum used everywhere in the twin."""

from __future__ import annotations

from enum import Enum


class Reason(str, Enum):
    rate_limited = "rate_limited"
    lb_down = "lb_down"
    no_healthy_backend = "no_healthy_backend"
    server_down = "server_down"
    server_queue_full = "server_queue_full"
    shed = "shed"
    request_timeout = "request_timeout"
    sold_out = "sold_out"
    hold_expired = "hold_expired"
    payment_declined = "payment_declined"
    payment_timeout = "payment_timeout"
    circuit_open = "circuit_open"
    db_unavailable = "db_unavailable"
    cas_conflict_exhausted = "cas_conflict_exhausted"
    # Not in the spec's list: admission=none (the existing baseline_race mode) turns a
    # request away when no seat *and* payment session is free at that instant while
    # seats remain, which is neither sold_out nor an infrastructure failure.
    rejected_busy = "rejected_busy"


REASONS = tuple(r.value for r in Reason)
