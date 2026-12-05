"""BookSim Twin configuration: one pydantic model per component.

Every field has a whitelist (``Literal``) or numeric bounds, and unknown fields
are rejected (``extra="forbid"``), so a bad value is a 422 at the API.

Defaults describe the existing live booking system replayed by
``scripts/replay_live.py`` (peak day, surge 1, ST1, G = 8, hold 10 s, one
payment attempt, payment latency lognormal mean 1 s cv 0.5) placed behind the
infrastructure the spec asks for (2 app servers x 4 workers, queue 64,
service lognormal mean 20 ms cv 0.5, 5 s request timeout, gateway timeout 3 s).
Gateway retries and the circuit breaker are off by default because the live
system has neither; turn them on to study them.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SURGES = (1, 2, 4, 6, 8, 10)
BASE_COMPRESS_S = 150.0          # surge 1 = the replay's 150 s; compress_s = 150 / surge
SANDBOX_MAX_REQUESTS = 50_000

# admission name -> engine.booking / SaleCore mode (``random`` reuses ST1 with a random pick)
ADMISSION_MODES = {"none": "baseline_race", "st1": "virtual_queue", "st2": "payment_queue",
                   "st3": "leaky_bucket", "random": "virtual_queue"}

CHAOS_ACTIONS = ("kill_server", "restore_server", "kill_lb", "restore_lb", "gateway_outage",
                 "gateway_slowdown", "kill_db", "restore_db", "traffic_spike", "decline_payment")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TrafficCfg(_Strict):
    """Real traces only, through the replay's own loaders."""

    source: Literal["peak_day", "default_window"] = "peak_day"
    surge: Literal[1, 2, 4, 6, 8, 10] = 1
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    max_requests: Optional[int] = Field(default=None, ge=1, le=SANDBOX_MAX_REQUESTS)

    @field_validator("surge", mode="before")
    @classmethod
    def _surge_is_int(cls, v: Any) -> Any:
        if type(v) is not int:                 # Literal alone would accept true and 2.0
            raise ValueError("surge must be one of the integers 1, 2, 4, 6, 8, 10")
        return v

    @property
    def compress_s(self) -> float:
        return BASE_COMPRESS_S / self.surge


class SaleCfg(_Strict):
    seats: Optional[int] = Field(default=None, ge=1, le=5000)   # None: ceil(paying / 2), as the replay
    hold_s: float = Field(default=10.0, gt=0, le=600)            # replay rule: 10 s
    max_attempts: int = Field(default=1, ge=1, le=5)             # replay rule: 1 attempt


class AdmissionCfg(_Strict):
    mode: Literal["none", "st1", "st2", "st3", "random"] = "st1"
    leak_k: Optional[int] = Field(default=None, ge=1, le=5000)       # None: ceil(seats / 20)
    leak_dt_s: Optional[float] = Field(default=None, ge=0.05, le=3600)  # None: compress_s / 40


class EdgeCfg(_Strict):
    rate_limiter: Literal["off", "token_bucket"] = "off"
    burst: int = Field(default=10, ge=1, le=1000)
    refill_per_s: float = Field(default=2.0, ge=0.1, le=1000)


class LBCfg(_Strict):
    algorithm: Literal["round_robin", "least_conn", "p2c", "consistent_hash"] = "round_robin"
    health_interval_s: float = Field(default=2.0, ge=0.1, le=60)
    unhealthy_after: int = Field(default=2, ge=1, le=10)


class AppCfg(_Strict):
    servers: int = Field(default=2, ge=1, le=8)
    slots: int = Field(default=4, ge=1, le=100_000)                 # worker slots per server (c)
    queue_cap: int = Field(default=64, ge=1, le=1_000_000)          # K; full -> server_queue_full
    service_mean_ms: float = Field(default=20.0, ge=0, le=10_000)   # modelled CPU time per API call
    service_cv: float = Field(default=0.5, ge=0, le=5)
    service_dist: Literal["lognormal", "exponential"] = "lognormal"
    request_timeout_s: float = Field(default=5.0, ge=0.05, le=3600)
    shedding: Literal["off", "on"] = "off"
    speed_factors: Optional[list[float]] = Field(default=None, max_length=8)  # service-time multiplier per server

    @field_validator("speed_factors")
    @classmethod
    def _speed_bounds(cls, v: Optional[list[float]]) -> Optional[list[float]]:
        if v is not None and any(not (0.1 <= x <= 20.0) for x in v):
            raise ValueError("each speed factor must be in [0.1, 20]")
        return v


class InventoryCfg(_Strict):
    mode: Literal["actor", "cas", "row_lock", "none"] = "actor"
    cas_max_retries: int = Field(default=3, ge=0, le=10)


class GatewayCfg(_Strict):
    G: int = Field(default=8, ge=1, le=512)
    latency_mean_s: float = Field(default=1.0, ge=0.001, le=60)
    latency_cv: float = Field(default=0.5, ge=0, le=5)
    timeout_s: float = Field(default=3.0, ge=0.05, le=600)
    # Provider-side capacity. None (default) = the provider serves every call independently,
    # as the live system's mock gateway and the DES assume: our G payment sessions are the
    # only limit and an abandoned call costs nothing. An integer = the provider works on at
    # most that many calls at once (FIFO queue) and still processes calls whose client has
    # given up (wasted work), which is what makes retry/expiry amplification possible.
    provider_slots: Optional[int] = Field(default=None, ge=1, le=512)
    retry: Literal["none", "immediate", "exp", "exp_jitter"] = "none"
    retry_base_s: float = Field(default=0.2, ge=0.001, le=10)
    retry_cap_s: float = Field(default=5.0, ge=0.01, le=60)
    retry_max: int = Field(default=3, ge=0, le=10)
    breaker: Literal["off", "on"] = "off"
    breaker_threshold: float = Field(default=0.5, ge=0.05, le=1.0)
    breaker_window_s: float = Field(default=5.0, ge=0.5, le=120)
    breaker_min_calls: int = Field(default=5, ge=1, le=1000)
    breaker_half_open_s: float = Field(default=5.0, ge=0.5, le=120)


class DBCfg(_Strict):
    write_mean_ms: float = Field(default=5.0, ge=0, le=10_000)
    write_cv: float = Field(default=0.5, ge=0, le=5)
    read_mean_ms: float = Field(default=2.0, ge=0, le=10_000)
    read_cv: float = Field(default=0.5, ge=0, le=5)


class ClientCfg(_Strict):
    poll_interval_s: float = Field(default=5.0, ge=0, le=60)   # 0 = no status polls (push only)
    hop_ms: float = Field(default=1.0, ge=0, le=1000)           # one-way latency per network hop
    # Modelled user behaviour, off by default: a trace user whose join fails (turned away
    # busy, or an HTTP error) presses refresh after refresh_s * U(0.5, 1.5) seconds, at most
    # refresh_max times. Never on sold_out. Phones (humans) never refresh automatically.
    refresh_s: float = Field(default=0.0, ge=0, le=60)
    refresh_max: int = Field(default=0, ge=0, le=50)


class ChaosItem(_Strict):
    at_s: float = Field(ge=0, le=86_400)
    action: Literal["kill_server", "restore_server", "kill_lb", "restore_lb", "gateway_outage",
                    "gateway_slowdown", "kill_db", "restore_db", "traffic_spike", "decline_payment"]
    args: dict[str, Any] = Field(default_factory=dict)


class RunCfg(_Strict):
    # Hard stop at last arrival + this. The peak-day sale is gateway-bound (G = 8 sessions of
    # ~1 s for 2,509 requests: ~5 min whatever the surge), so the default leaves ample room.
    max_drain_s: float = Field(default=1200.0, ge=10, le=7200)


class TwinConfig(_Strict):
    traffic: TrafficCfg = Field(default_factory=TrafficCfg)
    sale: SaleCfg = Field(default_factory=SaleCfg)
    admission: AdmissionCfg = Field(default_factory=AdmissionCfg)
    edge: EdgeCfg = Field(default_factory=EdgeCfg)
    lb: LBCfg = Field(default_factory=LBCfg)
    app: AppCfg = Field(default_factory=AppCfg)
    inventory: InventoryCfg = Field(default_factory=InventoryCfg)
    gateway: GatewayCfg = Field(default_factory=GatewayCfg)
    db: DBCfg = Field(default_factory=DBCfg)
    client: ClientCfg = Field(default_factory=ClientCfg)
    chaos: list[ChaosItem] = Field(default_factory=list, max_length=50)
    track: list[int] = Field(default_factory=list, max_length=20)   # trace request ids to track
    run: RunCfg = Field(default_factory=RunCfg)

    @model_validator(mode="after")
    def _cross(self) -> "TwinConfig":
        if self.app.speed_factors is not None and len(self.app.speed_factors) != self.app.servers:
            raise ValueError("app.speed_factors must have one entry per server")
        for item in self.chaos:
            validate_chaos(item.action, item.args, self.app.servers)
        return self


# ------------------------------------------------------------------ chaos args
class _NoArgs(_Strict):
    pass


class _ServerArg(_Strict):
    i: int = Field(ge=0, le=7)


class _Duration(_Strict):
    duration_s: float = Field(gt=0, le=3600)


class _Slowdown(_Strict):
    factor: float = Field(ge=1.0, le=100.0)
    duration_s: float = Field(gt=0, le=3600)


class _Spike(_Strict):
    factor: float = Field(ge=1.0, le=10.0)
    duration_s: float = Field(gt=0, le=3600)


class _Rid(_Strict):
    rid: int = Field(ge=0, le=1_000_000_000)


CHAOS_ARGS: dict[str, type[_Strict]] = {
    "kill_server": _ServerArg, "restore_server": _ServerArg,
    "kill_lb": _NoArgs, "restore_lb": _NoArgs, "kill_db": _NoArgs, "restore_db": _NoArgs,
    "gateway_outage": _Duration, "gateway_slowdown": _Slowdown, "traffic_spike": _Spike,
    "decline_payment": _Rid,
}


def validate_chaos(action: str, args: dict[str, Any], servers: int) -> dict[str, Any]:
    """Validate one chaos action against the whitelist; raise ValueError if bad."""
    model = CHAOS_ARGS.get(action)
    if model is None:
        raise ValueError(f"unknown chaos action {action!r}; expected one of {CHAOS_ACTIONS}")
    for k, v in (args or {}).items():
        if type(v) is bool or not isinstance(v, (int, float)):
            raise ValueError(f"chaos argument {k!r} must be a number")
    parsed = model.model_validate(args or {}).model_dump()
    if "i" in parsed and parsed["i"] >= servers:
        raise ValueError(f"server index {parsed['i']} out of range (servers = {servers})")
    if action in ("kill_server", "restore_server") and type((args or {}).get("i")) is not int:
        raise ValueError("server index i must be an integer")
    if action == "decline_payment" and type((args or {}).get("rid")) is not int:
        raise ValueError("request id rid must be an integer")
    return parsed
