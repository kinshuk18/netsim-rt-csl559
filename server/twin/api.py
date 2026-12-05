"""BookSim Twin HTTP API, mounted at ``/api/twin``.

POST /runs {config, kind, clock, autostart}   -> {run_id, owner, ...}
POST /runs/{id}/control {action, value}       start | pause | resume | step | speed | stop
POST /runs/{id}/chaos {action, args, at_s}    whitelisted chaos, now or at a sim time
GET  /runs/{id}/snapshot                      < 20 KB: clock, nodes, edges, dots, tracked, ...
GET  /runs/{id}/stream                        SSE snapshots at 10 Hz
GET  /runs/{id}/summary                       full run summary
GET  /runs/{id}/request/{rid}                 one request's trace
GET  /defaults                                default config, reasons, chaos actions
GET  /stage                                   the active (else latest) stage run id
GET  /runs/{id}                               run info: config, label, clock, size
GET  /runs/{id}/history                       per-second series for scrubbing a run
POST /runs/{id}/join {decline}                a phone joins the stage run (X-User-Id)
GET  /runs/{id}/ticket/{ticket_id}            that phone's live status and outcome
GET  /challenges                              the challenges (goals, start and reference designs)
POST /challenges/{cid}/runs {design, custom}  start a challenge run (same auth as POST /runs)
GET  /runs/{id}/verdict                       pass/fail per goal, "Why it broke", reference design
GET  /runs/{id}/perf                          tick and snapshot cost (load test)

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
import time
from typing import Any, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from server.live.api import _check_admin
from server.twin import challenges as ch
from server.twin.config import CHAOS_ACTIONS, SANDBOX_MAX_REQUESTS, TwinConfig
from server.twin.engine import TwinEngine
from server.twin.reasons import REASONS
from server.twin.phones import ticket_view
from server.twin.runner import HUMANS_MAX, REGISTRY, Run, RunError

router = APIRouter(prefix="/api/twin", tags=["twin"])

_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{4,64}$")
_TICKET_RE = re.compile(r"^tk_[0-9a-f]{16}$")
STREAM_HZ = 10.0
JOIN_BURST = 2.0                 # per-user token bucket for phone joins: 2 at once,
JOIN_REFILL_PER_S = 0.1          # then one every 10 s


class CreateRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: TwinConfig = Field(default_factory=TwinConfig)
    kind: Literal["sandbox", "stage"] = "sandbox"
    clock: Literal["realtime", "batch"] = "realtime"
    autostart: bool = False
    label: Optional[str] = Field(default=None, max_length=60, pattern=r"^[A-Za-z0-9 ,.:+()/-]*$")


class Join(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decline: bool = False


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "pause", "resume", "step", "speed", "stop"]
    value: Optional[float] = None


class Chaos(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["kill_server", "restore_server", "kill_lb", "restore_lb", "gateway_outage",
                    "gateway_slowdown", "kill_db", "restore_db", "traffic_spike", "decline_payment"]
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
    run, owner = await _new_run(body.kind, body.config, body.clock, body.autostart, body.label,
                                x_user_id, x_admin_token)
    engine = run.engine
    return {"run_id": run.id, "owner": owner, "kind": run.kind, "clock": run.clock_info(),
            "requests": len(engine.arrivals), "seats": engine.C, "trace": engine.meta}


async def _new_run(kind: str, config: TwinConfig, clock: str, autostart: bool, label: Optional[str],
                   x_user_id: Optional[str], x_admin_token: Optional[str],
                   prepare: Any = None) -> tuple[Run, str]:
    if kind == "stage":
        _check_admin(x_admin_token)
        owner = _user(x_user_id) or "admin"
    else:
        owner = _user(x_user_id) or ("u_" + secrets.token_hex(8))
    try:
        REGISTRY.check_capacity(kind)                 # fail fast before the trace is built
    except RunError as e:
        _raise(e)
    try:
        engine = await asyncio.to_thread(TwinEngine, config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    try:
        run = REGISTRY.add(kind, owner, config, clock, engine)
        run.label = label
        if prepare is not None:
            prepare(run)
        if autostart:
            run.control("start", None)
    except RunError as e:
        _raise(e)
    return run, owner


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
            # Starlette also watches for the disconnect itself; checking every 10th frame is enough.
            if sent % 10 == 0 and await request.is_disconnected():
                break
            run.touch()
            yield run.snapshot_frame()
            sent += 1
            if run.state in ("finished", "expired", "failed", "stopped") or REGISTRY.runs.get(run.id) is not run:
                yield f"event: end\ndata: {json.dumps({'state': run.state})}\n\n"
                break
            if max_events is not None and sent >= max_events:
                break
            await asyncio.sleep(1.0 / STREAM_HZ)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ stage, info, history
@router.get("/stage")
async def stage() -> Any:
    run = REGISTRY.latest_stage()
    if run is None:
        return {"run_id": None}
    return {"run_id": run.id, "state": run.state, "label": run.label, "humans": run.engine.human_counts()}


@router.get("/runs/{run_id}")
async def run_info(run_id: str) -> Any:
    run = _get(run_id)
    e = run.engine
    return {"run_id": run.id, "kind": run.kind, "label": run.label, "clock": run.clock_info(),
            "config": run.cfg.model_dump(), "requests": len(e.arrivals), "seats": e.C, "trace": e.meta,
            "humans_max": HUMANS_MAX if run.kind == "stage" else 0}


@router.get("/runs/{run_id}/history")
async def history(run_id: str) -> Any:
    run = _get(run_id)
    return {"clock": run.clock_info(), **run.engine.history()}


# ------------------------------------------------------------------ phones
def _bucket_take(run: Run, uid: str, now: float) -> bool:
    b = run.join_buckets.get(uid)
    if b is None:
        b = run.join_buckets[uid] = [JOIN_BURST, now]
    tokens = min(JOIN_BURST, b[0] + (now - b[1]) * JOIN_REFILL_PER_S)
    b[1] = now
    if tokens < 1.0:
        b[0] = tokens
        return False
    b[0] = tokens - 1.0
    return True


@router.post("/runs/{run_id}/join")
async def join(run_id: str, body: Join = Join(), x_user_id: Optional[str] = Header(default=None)) -> Any:
    run = _get(run_id)
    uid = _user(x_user_id)
    if uid is None:
        raise HTTPException(status_code=401, detail="X-User-Id required")
    if run.kind != "stage":
        raise HTTPException(status_code=403, detail="phones can join the stage run only")
    if run.state not in ("running", "paused") or run.engine.finished:
        raise HTTPException(status_code=409, detail=f"the stage run is not live (it is {run.state})")
    eng = run.engine
    prev = run.user_ticket.get(uid)
    if prev is not None:
        ps = eng.by_rid.get(run.tickets[prev])
        if ps is not None and ps.alive:
            raise HTTPException(status_code=409, detail="you already have a ticket in progress")
    if len(eng.humans) >= HUMANS_MAX:
        raise HTTPException(status_code=429, detail=f"this run already has {HUMANS_MAX} phones")
    if not _bucket_take(run, uid, time.monotonic()):
        raise HTTPException(status_code=429, detail="too many joins from this phone; wait a few seconds")
    s = eng.add_human("ph-" + uid, decline=body.decline)
    tk = "tk_" + secrets.token_hex(8)
    run.tickets[tk] = s.rid
    run.user_ticket[uid] = tk
    return {"ticket_id": tk, "tag": s.tag, "rid": s.rid, "run_id": run.id}


@router.get("/runs/{run_id}/ticket/{ticket_id}")
async def ticket(run_id: str, ticket_id: str) -> Any:
    if not _TICKET_RE.match(ticket_id):
        raise HTTPException(status_code=404, detail="unknown ticket")
    run = _get(run_id)
    rid = run.tickets.get(ticket_id)
    if rid is None:
        raise HTTPException(status_code=404, detail="unknown ticket")
    view = ticket_view(run.engine, rid, run.id, run.speed)
    if view is None:  # pragma: no cover - rid always exists once issued
        raise HTTPException(status_code=404, detail="unknown ticket")
    view["state"] = run.state
    # Phones poll this about once a second each: serialise directly (FastAPI's generic encoder
    # walking the path list was the expensive part under load).
    return Response(content=json.dumps(view, separators=(",", ":")), media_type="application/json")


# ------------------------------------------------------------------ challenges
class ChallengeRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    design: Literal["start", "reference", "custom"] = "start"
    custom: Optional[ch.CustomDesign] = None
    kind: Literal["sandbox", "stage"] = "sandbox"
    clock: Literal["realtime", "batch"] = "realtime"
    autostart: bool = True


@router.get("/challenges")
async def list_challenges() -> Any:
    return {"challenges": ch.public_list()}


@router.post("/challenges/{cid}/runs")
async def challenge_run(cid: str, body: ChallengeRun = ChallengeRun(), x_user_id: Optional[str] = Header(default=None),
                        x_admin_token: Optional[str] = Header(default=None)) -> Any:
    if cid not in ch.CHALLENGES:
        raise HTTPException(status_code=404, detail="unknown challenge")
    cfg = ch.build_config(cid, body.design, body.custom)
    c = ch.CHALLENGES[cid]
    label = f"{c['title']}: " + ("start design" if body.design == "start" else
                                  "reference design" if body.design == "reference" else "custom design")

    def prepare(run: Run) -> None:
        run.challenge = cid
        run.design = body.design

    run, owner = await _new_run(body.kind, cfg, body.clock, body.autostart, label, x_user_id, x_admin_token, prepare)
    return {"run_id": run.id, "owner": owner, "kind": run.kind, "challenge": cid, "design": body.design,
            "label": label, "clock": run.clock_info(), "requests": len(run.engine.arrivals), "seats": run.engine.C}


@router.get("/runs/{run_id}/verdict")
async def verdict(run_id: str) -> Any:
    run = _get(run_id)
    if run.challenge is None:
        raise HTTPException(status_code=404, detail="this run was not started from a challenge")
    if not run.engine.finished:
        raise HTTPException(status_code=409, detail=f"the run is {run.state}; the verdict needs a finished run")
    if run.verdict is None:
        v = await asyncio.to_thread(ch.verdict, run.challenge, run.design or "start", run.engine)
        v["reference"] = await asyncio.to_thread(ch.reference_result, run.challenge)
        run.verdict = v
    return run.verdict


@router.get("/runs/{run_id}/perf")
async def perf(run_id: str) -> Any:
    return _get(run_id).perf()
