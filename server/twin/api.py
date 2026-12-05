"""BookSim Twin HTTP API, mounted at ``/api/twin``.

POST /runs {config, kind, clock, autostart}   -> {run_id, owner, ...}
POST /runs/{id}/control {action, value}       start | pause | resume | step | speed
POST /runs/{id}/chaos {action, args, at_s}    whitelisted chaos, now or at a sim time
GET  /runs/{id}/snapshot                      < 20 KB: clock, nodes, edges, dots, tracked, ...
GET  /runs/{id}/stream                        SSE snapshots at 10 Hz
GET  /runs/{id}/summary                       full run summary
GET  /runs/{id}/request/{rid}                 one request's trace
GET  /defaults                                default config, reasons, chaos actions

Who may change a run: a sandbox run belongs to the user id that created it
(``X-User-Id`` header; generated and returned when absent) and control/chaos
need that header; a stage run needs the live system's admin token
(``X-Admin-Token``). Reads need only the (unguessable) run id.
Errors: 422 bad values, 404 unknown run, 409 wrong state, 429 run cap,
401/403 missing or wrong owner / admin token.

Every endpoint that touches an engine is ``async def`` on purpose: it then runs
on the event-loop thread, between two ticks of the run's task, never
concurrently with it (a plain ``def`` endpoint would run in a worker thread).
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from typing import Any, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from server.live.api import _check_admin
from server.twin.config import CHAOS_ACTIONS, SANDBOX_MAX_REQUESTS, TwinConfig
from server.twin.engine import TwinEngine
from server.twin.reasons import REASONS
from server.twin.runner import REGISTRY, Run, RunError

router = APIRouter(prefix="/api/twin", tags=["twin"])

_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{4,64}$")
STREAM_HZ = 10.0


class CreateRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: TwinConfig = Field(default_factory=TwinConfig)
    kind: Literal["sandbox", "stage"] = "sandbox"
    clock: Literal["realtime", "batch"] = "realtime"
    autostart: bool = False


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "pause", "resume", "step", "speed"]
    value: Optional[float] = None


class Chaos(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["kill_server", "restore_server", "kill_lb", "restore_lb", "gateway_outage",
                    "gateway_slowdown", "kill_db", "restore_db", "traffic_spike"]
    args: dict[str, Any] = Field(default_factory=dict)
    at_s: Optional[float] = Field(default=None, ge=0, le=86_400)


def _raise(e: RunError) -> None:
    raise HTTPException(status_code=e.status, detail=e.detail)


def _get(run_id: str) -> Run:
    try:
        return REGISTRY.get(run_id)
    except RunError as e:
        _raise(e)
        raise  # unreachable


def _user(x_user_id: Optional[str]) -> Optional[str]:
    if x_user_id is None:
        return None
    if not _USER_RE.match(x_user_id):
        raise HTTPException(status_code=422, detail="X-User-Id must be 4-64 characters of [A-Za-z0-9_.-]")
    return x_user_id


def _authorise(run: Run, x_user_id: Optional[str], x_admin_token: Optional[str]) -> None:
    if run.kind == "stage":
        _check_admin(x_admin_token)
        return
    uid = _user(x_user_id)
    if uid is None:
        raise HTTPException(status_code=401, detail="X-User-Id required (the id returned when the run was created)")
    if not secrets.compare_digest(uid, run.owner or ""):
        raise HTTPException(status_code=403, detail="this sandbox run belongs to another user")


@router.get("/defaults")
async def defaults() -> Any:
    return {"config": TwinConfig().model_dump(), "reasons": list(REASONS), "chaos_actions": list(CHAOS_ACTIONS),
            "sandbox": {"max_active": 4, "idle_expiry_s": 900, "max_requests": SANDBOX_MAX_REQUESTS}}


@router.post("/runs")
async def create_run(body: CreateRun, x_user_id: Optional[str] = Header(default=None),
                     x_admin_token: Optional[str] = Header(default=None)) -> Any:
    if body.kind == "stage":
        _check_admin(x_admin_token)
        owner = _user(x_user_id) or "admin"
    else:
        owner = _user(x_user_id) or ("u_" + secrets.token_hex(8))
    try:
        REGISTRY.check_capacity(body.kind)            # fail fast before the trace is built
    except RunError as e:
        _raise(e)
    try:
        engine = await asyncio.to_thread(TwinEngine, body.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    try:
        run = REGISTRY.add(body.kind, owner, body.config, body.clock, engine)
        if body.autostart:
            run.control("start", None)
    except RunError as e:
        _raise(e)
    return {"run_id": run.id, "owner": owner, "kind": run.kind, "clock": run.clock_info(),
            "requests": len(engine.arrivals), "seats": engine.C, "trace": engine.meta}


@router.post("/runs/{run_id}/control")
async def control(run_id: str, body: Control, x_user_id: Optional[str] = Header(default=None),
                  x_admin_token: Optional[str] = Header(default=None)) -> Any:
    run = _get(run_id)
    _authorise(run, x_user_id, x_admin_token)
    try:
        return run.control(body.action, body.value)
    except RunError as e:
        _raise(e)


@router.post("/runs/{run_id}/chaos")
async def chaos(run_id: str, body: Chaos, x_user_id: Optional[str] = Header(default=None),
                x_admin_token: Optional[str] = Header(default=None)) -> Any:
    run = _get(run_id)
    _authorise(run, x_user_id, x_admin_token)
    if run.state not in ("created", "running", "paused"):
        raise HTTPException(status_code=409, detail=f"run is {run.state}")
    try:
        res = run.engine.chaos(body.action, body.args, body.at_s)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"ok": True, **res, "clock": run.clock_info()}


@router.get("/runs/{run_id}/snapshot")
async def snapshot(run_id: str) -> Any:
    run = _get(run_id)
    return run.engine.snapshot(run.clock_info())


@router.get("/runs/{run_id}/summary")
async def summary(run_id: str) -> Any:
    run = _get(run_id)
    return {"clock": run.clock_info(), **run.engine.summary()}


@router.get("/runs/{run_id}/request/{rid}")
async def request_trace(run_id: str, rid: int) -> Any:
    run = _get(run_id)
    res = run.engine.request(rid)
    if res is None:
        raise HTTPException(status_code=404, detail="unknown request id (or it has not arrived yet)")
    return res


@router.get("/runs/{run_id}/stream")
async def stream(run_id: str, request: Request,
                 max_events: Optional[int] = Query(default=None, ge=1, le=100_000)) -> StreamingResponse:
    """Snapshots as server-sent events at 10 Hz; ends after the run stops."""
    run = _get(run_id)

    async def gen():
        sent = 0
        while True:
            if await request.is_disconnected():
                break
            run.touch()
            snap = run.engine.snapshot(run.clock_info())
            yield f"event: snapshot\ndata: {json.dumps(snap, separators=(',', ':'))}\n\n"
            sent += 1
            if run.state in ("finished", "expired", "failed") or REGISTRY.runs.get(run.id) is not run:
                yield f"event: end\ndata: {json.dumps({'state': run.state})}\n\n"
                break
            if max_events is not None and sent >= max_events:
                break
            await asyncio.sleep(1.0 / STREAM_HZ)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
