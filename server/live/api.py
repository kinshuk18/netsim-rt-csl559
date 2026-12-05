"""FastAPI router for the live booking engine, mounted at ``/api/live``."""

from __future__ import annotations

import asyncio
import hmac
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from typing import Any, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from server.live.actor import SaleActor
from server.live.core import MODES, SaleParams, normalize_mode
from server.live.inventory import DATA_SOURCE, build_inventory
from server.live.store import EventStore

BASE_DIR = Path(__file__).resolve().parent.parent.parent
RESULTS_LIVE = BASE_DIR / "results" / "live"
CONSENT = "Your booking actions are logged anonymously for a CSL559 course project."

router = APIRouter(prefix="/api/live", tags=["live"])

# --------------------------------------------------------------------- admin
_ENV_TOKEN = os.environ.get("BOOKING_ADMIN_TOKEN", "").strip()
ADMIN_TOKEN = _ENV_TOKEN or secrets.token_urlsafe(18)
if not _ENV_TOKEN:
    # Server log only (stderr); never written to disk or returned by the API.
    print(f"[live] BOOKING_ADMIN_TOKEN not set; generated admin token for this run: {ADMIN_TOKEN}",
          file=sys.stderr, flush=True)


def _check_admin(token: Optional[str]) -> None:
    if not token:
        raise HTTPException(status_code=401, detail="X-Admin-Token required")
    if not hmac.compare_digest(token.encode(), ADMIN_TOKEN.encode()):
        raise HTTPException(status_code=403, detail="invalid admin token")


def _is_admin(token: Optional[str]) -> bool:
    return bool(token) and hmac.compare_digest(token.encode(), ADMIN_TOKEN.encode())


# ------------------------------------------------------------------- manager
class Manager:
    def __init__(self, db_path: Path):
        self.store = EventStore(db_path)
        self.sales: dict[str, SaleActor] = {}
        self.current: Optional[str] = None
        self.replay_proc: Optional[subprocess.Popen] = None
        self.replay_meta: dict[str, Any] = {}
        self.buckets: dict[str, list[float]] = {}

    def get(self, sale_id: str) -> SaleActor:
        a = self.sales.get(sale_id)
        if a is None:
            raise HTTPException(status_code=404, detail="unknown or not-loaded sale")
        return a

    def by_ticket(self, ticket_id: str) -> SaleActor:
        sale_id = ticket_id.split("-T", 1)[0]
        return self.get(sale_id)

    # Token-bucket rate limit per user (join/pay): burst 10, refill 2/s.
    def allow(self, user_id: str, cap: float = 10.0, rate: float = 2.0) -> bool:
        now = time.monotonic()
        tokens, last = self.buckets.get(user_id, [cap, now])
        tokens = min(cap, tokens + (now - last) * rate)
        if tokens < 1.0:
            self.buckets[user_id] = [tokens, now]
            return False
        self.buckets[user_id] = [tokens - 1.0, now]
        return True


_MANAGER: Optional[Manager] = None


def db_path_default() -> Path:
    return Path(os.environ.get("BOOKING_DB", str(BASE_DIR / "data" / "live" / "live.db")))


def get_manager() -> Manager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = Manager(db_path_default())
    return _MANAGER


async def reset_manager(db_path: Optional[Path] = None) -> Manager:
    """Tests: drop all in-memory sales and point the store at ``db_path``."""
    global _MANAGER
    if _MANAGER is not None:
        for a in _MANAGER.sales.values():
            await a.shutdown()
        _MANAGER.store.close()
    _MANAGER = Manager(db_path or db_path_default())
    return _MANAGER


# ------------------------------------------------------------------- schemas
class CreateSale(BaseModel):
    name: str = Field(default="Flash sale")
    mode: str = Field(default="virtual_queue")
    hotel: str = Field(default="City Hotel")
    seats: int = Field(default=60, ge=1, le=5000)
    gateways: int = Field(default=8, ge=1, le=512)
    leak_k: Optional[int] = Field(default=None, ge=1)
    leak_dt_s: float = Field(default=10.0, gt=0)
    hold_timeout_s: float = Field(default=60.0, gt=0)
    max_attempts: int = Field(default=3, ge=1, le=10)
    pay_mean_s: float = Field(default=1.5, gt=0)
    pay_cv: float = Field(default=0.5, ge=0)
    fail_rate: float = Field(default=0.0, ge=0, le=1)
    pay_slots: Optional[int] = Field(default=None, ge=1)
    seed: int = Field(default=42)
    source: str = Field(default="human")
    autostart: bool = Field(default=True)


class JoinBody(BaseModel):
    user_id: str = Field(min_length=4, max_length=64)
    tier: Optional[str] = None
    seat_id: Optional[str] = None
    cohort: Optional[dict[str, Any]] = None
    # Replay-only fields (honoured only with a valid X-Admin-Token):
    real_outcome: Optional[bool] = None
    req_ref: Optional[str] = None


class PayBody(BaseModel):
    user_id: str = Field(min_length=4, max_length=64)
    force_fail: bool = False
    # Replay-only (admin): the DES-sampled modelled latency for this request.
    duration_s: Optional[float] = Field(default=None, gt=0, le=600)


class UserBody(BaseModel):
    user_id: str = Field(min_length=4, max_length=64)


async def create_sale(m: Manager, body: CreateSale) -> SaleActor:
    params = SaleParams(
        mode=body.mode, seats=body.seats, gateways=body.gateways, leak_k=body.leak_k,
        leak_dt_s=body.leak_dt_s, hold_timeout_s=body.hold_timeout_s,
        max_attempts=body.max_attempts, pay_mean_s=body.pay_mean_s, pay_cv=body.pay_cv,
        fail_rate=body.fail_rate, pay_slots=body.pay_slots, seed=body.seed)
    inv = build_inventory(body.hotel, body.seats)
    sale_id = "S" + secrets.token_hex(3)
    actor = SaleActor(sale_id, body.name, params, inv, m.store, source=body.source)
    m.sales[sale_id] = actor
    await m.store.create_sale(sale_id, body.name, params.mode, params.to_dict(), inv, body.source)
    if body.autostart:
        await actor.start()
        m.current = sale_id
    return actor


# --------------------------------------------------------------------- public
@router.get("/config")
def live_config() -> dict[str, Any]:
    return {"consent": CONSENT, "data_source": DATA_SOURCE, "modes": list(MODES),
            "payment_latency": "modelled (lognormal mean/cv), not measured"}


@router.get("/current")
def current_sale() -> Any:
    m = get_manager()
    if m.current and m.current in m.sales:
        return m.sales[m.current].snapshot(include_seats=True)
    return JSONResponse({"sale_id": None})


@router.get("/sales")
async def list_sales() -> Any:
    m = get_manager()
    rows = await m.store.query(
        "SELECT sale_id,name,mode,source,status,created_wall,started_wall,ended_wall,params "
        "FROM sales ORDER BY created_wall DESC")
    for r in rows:
        r["params"] = json.loads(r["params"]) if r["params"] else {}
        r["loaded"] = r["sale_id"] in m.sales
        if r["loaded"]:
            k = m.sales[r["sale_id"]].snapshot()["kpi"]
            r["kpi"] = {x: k[x] for x in ("requests", "sold", "seats")}
    return {"sales": rows, "current": m.current}


@router.get("/sales/{sale_id}")
def sale_snapshot(sale_id: str, seats: bool = True) -> Any:
    return get_manager().get(sale_id).snapshot(include_seats=seats)


@router.get("/sales/{sale_id}/series")
def sale_series(sale_id: str) -> Any:
    a = get_manager().get(sale_id)
    return {"sale_id": sale_id, "series": a.series}


@router.post("/sales/{sale_id}/join")
async def join(sale_id: str, body: JoinBody,
               idempotency_key: Optional[str] = Header(default=None),
               x_admin_token: Optional[str] = Header(default=None)) -> Any:
    m = get_manager()
    a = m.get(sale_id)
    admin = _is_admin(x_admin_token)
    if not admin and not m.allow(body.user_id):
        raise HTTPException(status_code=429, detail="rate limited")
    kw: dict[str, Any] = {"user_id": body.user_id, "tier": body.tier, "seat_id": body.seat_id}
    if admin:
        kw.update(cohort=body.cohort, source="replay", real_outcome=body.real_outcome,
                  req_ref=body.req_ref)
    else:
        kw.update(cohort={"customer_type": "Live human", "is_repeated_guest": 0,
                          "deposit_type": "Live"}, source="human")
    key = f"join:{body.user_id}:{idempotency_key}" if idempotency_key else None
    res = await a.call("join", idem_key=key, **kw)
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=res.get("error", "join failed"))
    tv = a.ticket_view(res["ticket"]["ticket_id"])
    return {**res, "ticket": tv}


def _ticket_actor(ticket_id: str, user_id: Optional[str]) -> SaleActor:
    a = get_manager().by_ticket(ticket_id)
    t = a.core.tickets.get(ticket_id)
    if t is None:
        raise HTTPException(status_code=404, detail="unknown ticket")
    if user_id is not None and t.user_id != user_id:
        raise HTTPException(status_code=403, detail="ticket belongs to another user")
    return a


@router.get("/tickets/{ticket_id}")
def ticket(ticket_id: str) -> Any:
    a = _ticket_actor(ticket_id, None)
    return a.ticket_view(ticket_id)


@router.get("/tickets/{ticket_id}/wait")
async def ticket_wait(ticket_id: str, status: str = Query(default="waiting"),
                      timeout: float = Query(default=25.0, gt=0, le=60)) -> Any:
    """Long-poll: return as soon as the ticket's status differs from ``status``."""
    a = _ticket_actor(ticket_id, None)
    deadline = asyncio.get_running_loop().time() + timeout
    while a.core.tickets[ticket_id].status == status:
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            break
        await a.wait_ticket(ticket_id, left)
    return a.ticket_view(ticket_id)


@router.post("/tickets/{ticket_id}/pay")
async def pay(ticket_id: str, body: PayBody,
              idempotency_key: Optional[str] = Header(default=None),
              x_admin_token: Optional[str] = Header(default=None)) -> Any:
    m = get_manager()
    a = _ticket_actor(ticket_id, body.user_id)
    admin = _is_admin(x_admin_token)
    if not admin and not m.allow(body.user_id):
        raise HTTPException(status_code=429, detail="rate limited")
    kw: dict[str, Any] = {"ticket_id": ticket_id, "force_fail": body.force_fail}
    if admin and body.duration_s is not None:
        kw["duration_s"] = body.duration_s
    key = f"pay:{ticket_id}:{idempotency_key}" if idempotency_key else None
    res = await a.call("pay_start", idem_key=key, **kw)
    out = dict(res)
    out["ticket"] = a.ticket_view(ticket_id)
    if not res.get("ok"):
        return JSONResponse(out, status_code=409)
    return out


@router.post("/tickets/{ticket_id}/abandon")
async def abandon(ticket_id: str, body: UserBody) -> Any:
    a = _ticket_actor(ticket_id, body.user_id)
    res = await a.call("abandon", ticket_id=ticket_id, reason="user")
    return {**res, "ticket": a.ticket_view(ticket_id)}


# ------------------------------------------------------------------------ SSE
def _sse(data: dict[str, Any], event: str = "message") -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


@router.get("/stream")
async def stream(request: Request, sale_id: Optional[str] = None) -> StreamingResponse:
    """Sale snapshot + seat diffs, at most 4 Hz."""
    m = get_manager()

    async def gen():
        sid = sale_id or m.current
        last_seat_v = -1
        last_v = -1
        idle = 0
        while True:
            if await request.is_disconnected():
                break
            cur = sale_id or m.current
            if cur != sid:
                sid, last_seat_v, last_v = cur, -1, -1
            a = m.sales.get(sid) if sid else None
            if a is None:
                yield _sse({"sale_id": None}, "idle")
                await asyncio.sleep(1.0)
                continue
            if a.core.version != last_v or idle >= 8:
                snap = a.snapshot()
                if last_seat_v < 0:
                    payload = {**snap, "seats": a.core.seat_states(), "full": True}
                else:
                    payload = {**snap, "seat_diff": a.core.seat_diff(last_seat_v)}
                payload["sample"] = a.series[-1] if a.series else None
                last_seat_v = a.core.version
                last_v = a.core.version
                idle = 0
                yield _sse(payload, "sale")
            else:
                idle += 1
            await asyncio.sleep(0.25)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/tickets/{ticket_id}/stream")
async def ticket_stream(ticket_id: str, request: Request) -> StreamingResponse:
    a = _ticket_actor(ticket_id, None)

    async def gen():
        last = None
        while True:
            if await request.is_disconnected():
                break
            view = a.ticket_view(ticket_id)
            sig = (view["status"], view.get("ahead"), view["attempts"], view["paying"])
            if sig != last or view["status"] in ("waiting", "held", "paying"):
                yield _sse(view, "ticket")
                last = sig
            if view["outcome"] is not None:
                await asyncio.sleep(1.0)
            await a.wait_ticket(ticket_id, 1.0)
            await asyncio.sleep(0.25)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------- admin
@router.post("/admin/check")
def admin_check(x_admin_token: Optional[str] = Header(default=None)) -> Any:
    _check_admin(x_admin_token)
    return {"ok": True}


@router.post("/sales")
async def post_sale(body: CreateSale, x_admin_token: Optional[str] = Header(default=None)) -> Any:
    _check_admin(x_admin_token)
    try:
        normalize_mode(body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    m = get_manager()
    actor = await create_sale(m, body)
    return actor.snapshot(include_seats=True)


@router.post("/sales/{sale_id}/start")
async def start_sale(sale_id: str, x_admin_token: Optional[str] = Header(default=None)) -> Any:
    _check_admin(x_admin_token)
    m = get_manager()
    a = m.get(sale_id)
    res = await a.start()
    m.current = sale_id
    return res


@router.post("/sales/{sale_id}/stop")
async def stop_sale(sale_id: str, x_admin_token: Optional[str] = Header(default=None)) -> Any:
    _check_admin(x_admin_token)
    a = get_manager().get(sale_id)
    return await a.stop()


@router.post("/sales/{sale_id}/current")
async def make_current(sale_id: str, x_admin_token: Optional[str] = Header(default=None)) -> Any:
    _check_admin(x_admin_token)
    m = get_manager()
    m.get(sale_id)
    m.current = sale_id
    return {"ok": True, "current": sale_id}


# -------------------------------------------------------------------- exports
async def _events_for(sale_id: str) -> list[dict[str, Any]]:
    m = get_manager()
    if sale_id in m.sales:
        await m.sales[sale_id].flush()
    return await m.store.events(sale_id)


@router.get("/sales/{sale_id}/events.csv")
async def events_csv(sale_id: str) -> PlainTextResponse:
    from server.live.analysis import events_frame

    df = events_frame(await _events_for(sale_id))
    buf = io.StringIO()
    df.to_csv(buf, index=False, lineterminator="\n")
    return PlainTextResponse(buf.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{sale_id}_events.csv"'})


@router.get("/sales/{sale_id}/requests.csv")
async def requests_csv(sale_id: str) -> PlainTextResponse:
    from server.live.analysis import requests_frame

    df = requests_frame(await _events_for(sale_id))
    buf = io.StringIO()
    df.to_csv(buf, index=False, lineterminator="\n")
    return PlainTextResponse(buf.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{sale_id}_requests.csv"'})


@router.get("/sales/{sale_id}/analysis")
async def sale_analysis(sale_id: str) -> Any:
    from server.live.analysis import analyze_sale

    m = get_manager()
    rows = await m.store.query("SELECT * FROM sales WHERE sale_id=?", (sale_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="unknown sale")
    meta = rows[0]
    meta["params"] = json.loads(meta["params"]) if meta["params"] else {}
    meta["inventory"] = json.loads(meta["inventory"]) if meta["inventory"] else {}
    return analyze_sale(await _events_for(sale_id), meta)


@router.get("/results/{name}")
def live_results(name: str) -> Any:
    if name not in ("compare", "validation", "capture"):
        raise HTTPException(status_code=404, detail="unknown result")
    p = RESULTS_LIVE / f"{name}.json"
    if not p.exists():
        return JSONResponse({"available": False, "path": str(p.relative_to(BASE_DIR))})
    return json.loads(p.read_text(encoding="utf-8"))


# --------------------------------------------------------------------- replay
class ReplayBody(BaseModel):
    source: str = Field(default="peak_day")   # peak_day | default_window | captured:<file>
    mode: Literal["race", "st1", "st2", "st3",   # or the long engine names, as older callers send
                  "baseline_race", "virtual_queue", "payment_queue", "leaky_bucket"] = "st1"
    surge: Literal[1, 2, 4] = 1                # when sent: compress_s = 150 / surge
    compress_s: float = Field(default=150.0, gt=5, le=3600)
    seats: Optional[int] = Field(default=None, ge=1)
    gateways: int = Field(default=8, ge=1)
    hold_timeout_s: float = Field(default=10.0, gt=0)
    pay_mean_s: float = Field(default=1.0, gt=0)
    pay_cv: float = Field(default=0.5, ge=0)

    @field_validator("surge", mode="before")
    @classmethod
    def _surge_is_int(cls, v: Any) -> Any:
        if type(v) is not int:                 # Literal alone would accept true and 2.0
            raise ValueError("surge must be the integer 1, 2 or 4")
        return v


@router.post("/replay")
async def start_replay(body: ReplayBody, request: Request,
                       x_admin_token: Optional[str] = Header(default=None)) -> Any:
    """Spawn ``scripts/replay_live.py`` as a separate process against this server."""
    _check_admin(x_admin_token)
    m = get_manager()
    if m.replay_proc is not None and m.replay_proc.poll() is None:
        raise HTTPException(status_code=409, detail="a replay is already running")
    mode = normalize_mode(body.mode)
    compress_s = body.compress_s
    surge: Optional[int] = body.surge
    if "surge" in body.model_fields_set:
        compress_s = 150.0 / body.surge
        if "compress_s" in body.model_fields_set and body.compress_s != compress_s:
            raise HTTPException(status_code=422, detail="send surge or compress_s, not conflicting values of both")
    elif "compress_s" in body.model_fields_set:
        surge = None                           # a custom compression is not a surge level
    # Talk to this very process over loopback: the external URL may be NAT-mapped
    # (e.g. 3507 -> 3000) and not reachable from inside the server.
    server_addr = request.scope.get("server")
    if server_addr and server_addr[1]:
        base = f"http://127.0.0.1:{server_addr[1]}"
    else:
        base = str(request.base_url).rstrip("/")
    args = [sys.executable, str(BASE_DIR / "scripts" / "replay_live.py"), "--base", base,
            "--source", body.source, "--mode", mode,
            "--compress-s", str(compress_s), "--gateways", str(body.gateways),
            "--hold-timeout-s", str(body.hold_timeout_s), "--pay-mean-s", str(body.pay_mean_s),
            "--pay-cv", str(body.pay_cv), "--make-current", "--no-save"]
    if body.seats:
        args += ["--seats", str(body.seats)]
    if surge != 1:
        label = f"{surge}x surge" if surge else f"custom {str(compress_s).removesuffix('.0')} s"
        args += ["--name", f"Replay {body.source} · {mode} · {label}"]
    env = dict(os.environ)
    env["BOOKING_ADMIN_TOKEN"] = ADMIN_TOKEN
    log_path = BASE_DIR / "data" / "live" / "replay_last.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Plain Popen (non-blocking spawn) works on every event loop and OS; asyncio's
    # create_subprocess_exec is unavailable on the Windows selector loop.
    with open(log_path, "wb") as logf:
        m.replay_proc = subprocess.Popen(args, cwd=str(BASE_DIR), env=env,
                                         stdout=logf, stderr=subprocess.STDOUT)
    m.replay_meta = {"started_wall": time.time(), **body.model_dump(), "mode": mode, "surge": surge,
                     "compress_s": compress_s}
    return {"ok": True, "pid": m.replay_proc.pid, "replay": m.replay_meta}


@router.get("/replay/status")
def replay_status() -> Any:
    m = get_manager()
    p = m.replay_proc
    rc = None if p is None else p.poll()
    running = p is not None and rc is None
    log_path = BASE_DIR / "data" / "live" / "replay_last.log"
    tail = ""
    if log_path.exists():
        tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-8:])
    return {"running": running, "returncode": rc,
            "meta": m.replay_meta, "log_tail": tail}
