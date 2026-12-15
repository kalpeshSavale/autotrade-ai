"""Pydantic models for everything stored in MongoDB.

Every datetime field uses UtcDatetime: it must carry a timezone and is
converted to UTC before saving. Trading records are locked to mode="paper".
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, Field

from autotrade.timeutils import ensure_utc, utc_now

def _utc_millis(value: datetime) -> datetime:
    """Convert to UTC and round down to milliseconds, which is all MongoDB keeps.
    This way a record read back from the database equals the one we saved."""
    value = ensure_utc(value)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


UtcDatetime = Annotated[datetime, AfterValidator(_utc_millis)]


def _now() -> datetime:
    """Current UTC time, rounded like stored values (defaults skip validators)."""
    return _utc_millis(utc_now())


Side = Literal["BUY", "SELL"]
SignalOutcome = Literal["PENDING", "ENTERED", "SKIPPED"]

# Which paper track a record belongs to. Records saved before tracks existed
# have no "track" field and count as equity.
EQUITY_TRACK = "equity_a"
OPTIONS_TRACK = "options_c"
# EXPERIMENT (paper only): same signals as options_c but NO stop-loss, NO target and
# NO daily loss limit. Never use its results as the basis for live trading rules.
OPTIONS_C3_TRACK = "options_c3"
# Paper track: same signals as options_c, but an AUTOMATIC stop from the futures ATR and a
# TRAILING target instead of a fixed rupee stop and target (see options/track_c2.py).
OPTIONS_C2_TRACK = "options_c2"
OPTIONS_C4_TRACK = "options_c4"
OPTIONS_TRACKS = (OPTIONS_TRACK, OPTIONS_C3_TRACK, OPTIONS_C2_TRACK, OPTIONS_C4_TRACK)
Track = Literal["equity_a", "options_c", "options_c3", "options_c2", "options_c4"]


def track_query(track: str | None) -> dict[str, Any]:
    """MongoDB filter for one track (None = all tracks)."""
    if track is None:
        return {}
    if track == EQUITY_TRACK:
        # Everything that is not an options track; also matches old records without the field.
        return {"track": {"$nin": list(OPTIONS_TRACKS)}}
    return {"track": track}


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:16]}"


class Candle(BaseModel):
    symbol: str
    timestamp: UtcDatetime  # candle start time
    open: float
    high: float
    low: float
    close: float
    volume: int = Field(ge=0)
    interval: str = "FIVE_MINUTE"


class Signal(BaseModel):
    """A trade idea from a strategy. It is NOT an order.

    `timestamp` is the START time of the closed candle that produced it; the
    signal is only known once that candle has closed (start + interval).
    """

    signal_id: str = Field(default_factory=lambda: new_id("SIG"))
    symbol: str
    timestamp: UtcDatetime
    strategy: str
    side: Literal["LONG", "SHORT"]
    price: float = Field(gt=0)  # close of the signal candle
    reason: str = Field(min_length=1)  # human-readable explanation
    indicators: dict[str, float] = Field(default_factory=dict)
    created_at: UtcDatetime = Field(default_factory=_now)
    track: Track = EQUITY_TRACK
    # --- trade journal (missing on records saved before the journal existed) ---
    run_id: str | None = None
    strategy_version_id: str | None = None
    outcome: SignalOutcome | None = None  # PENDING until it is ENTERED or SKIPPED
    skip_reason: str | None = None  # the exact reason text shown on the console
    skip_code: str | None = None  # short category, e.g. TIME_WINDOW, MAX_POSITIONS
    outcome_at: UtcDatetime | None = None
    entry_order_id: str | None = None  # the paper ENTRY order, if ENTERED
    entered_symbol: str | None = None  # what was bought (options: the option contract)
    details: dict[str, Any] = Field(default_factory=dict)  # options: spot/futures at the signal


class PaperOrder(BaseModel):
    """One simulated order (an entry or an exit). Never sent to the broker."""

    paper_order_id: str = Field(default_factory=lambda: new_id("PAPER"))
    symbol: str
    side: Side
    quantity: int = Field(gt=0)
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    limit_price: float | None = None
    status: Literal["OPEN", "FILLED", "CANCELLED", "REJECTED"] = "OPEN"
    signal_id: str | None = None
    purpose: Literal["ENTRY", "EXIT"] | None = None
    reason: str = ""  # e.g. "signal", "STOP_LOSS", "TARGET", "SQUARE_OFF"
    reference_price: float | None = None  # market price before slippage
    fill_price: float | None = None  # price after slippage
    filled_at: UtcDatetime | None = None
    charges: float = 0.0
    created_at: UtcDatetime = Field(default_factory=_now)
    updated_at: UtcDatetime = Field(default_factory=_now)
    mode: Literal["paper"] = "paper"
    track: Track = EQUITY_TRACK
    slippage: float | None = None  # fill price minus planned price, per unit (options track)
    details: dict[str, Any] = Field(default_factory=dict)  # e.g. option strike/expiry, fill source


class PaperTrade(BaseModel):
    """One COMPLETED simulated round trip: entry, exit and the money result."""

    trade_id: str = Field(default_factory=lambda: new_id("TRADE"))
    symbol: str
    direction: Literal["LONG", "SHORT"]
    quantity: int = Field(gt=0)
    entry_order_id: str
    exit_order_id: str
    signal_id: str | None = None
    entry_time: UtcDatetime
    entry_price: float = Field(gt=0)
    exit_time: UtcDatetime
    exit_price: float = Field(gt=0)
    exit_reason: str
    stop_loss: float
    target: float
    gross_pnl: float
    charges: float = Field(ge=0)
    charges_breakdown: dict[str, float] = Field(default_factory=dict)
    net_pnl: float
    mode: Literal["paper"] = "paper"
    track: Track = EQUITY_TRACK
    details: dict[str, Any] = Field(default_factory=dict)
    # --- trade journal (missing on records saved before the journal existed) ---
    run_id: str | None = None
    strategy_version_id: str | None = None
    time_in_trade_sec: float | None = None
    # Planned = market price before slippage; actual = entry_price / exit_price.
    planned_entry_price: float | None = None
    planned_exit_price: float | None = None
    entry_slippage: float | None = None  # actual - planned, per share/unit
    exit_slippage: float | None = None  # actual - planned, per share/unit
    slippage_cost: float | None = None  # rupees lost to slippage on both fills (>0 = cost)
    # MFE / MAE: the best and worst price move while the trade was open, both
    # as positive sizes (MAE 0.8% = the price went 0.8% against the trade at worst).
    best_price: float | None = None
    worst_price: float | None = None
    mfe_pct: float | None = None
    mfe_rupees: float | None = None
    mae_pct: float | None = None
    mae_rupees: float | None = None
    excursion_partial: bool | None = None  # True: prices before a restart were not seen


class StrategyVersion(BaseModel):
    """One unique strategy configuration. Same parameters -> same id (a hash)."""

    strategy_version_id: str  # "SV-" + hash of strategy name + parameters
    params_hash: str
    strategy: str
    track: str
    params: dict[str, Any]
    code_version: str | None = None  # git commit when first seen
    code_versions: list[str] = Field(default_factory=list)  # every commit that ran it
    first_seen_at: UtcDatetime = Field(default_factory=_now)
    last_seen_at: UtcDatetime = Field(default_factory=_now)


class RunStart(BaseModel):
    """One start of the trader during a trading day (the first start, then restarts)."""

    started_at: UtcDatetime
    pid: int | None = None
    code_version: str | None = None
    strategy_version_ids: dict[str, str] = Field(default_factory=dict)
    stopped_at: UtcDatetime | None = None
    end_reason: str | None = None  # None = no clean stop was recorded (e.g. killed)
    ended_with_error: bool | None = None


class TradingRun(BaseModel):
    """One trading day of the paper trader, including every restart."""

    run_id: str  # "RUN-YYYY-MM-DD"
    trade_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    started_at: UtcDatetime
    stopped_at: UtcDatetime | None = None
    restarts: int = 0
    starts: list[RunStart] = Field(default_factory=list)
    strategy_version_ids: dict[str, str] = Field(default_factory=dict)  # track -> latest version
    risk_settings: dict[str, Any] = Field(default_factory=dict)  # effective values, no secrets
    symbols: list[str] = Field(default_factory=list)
    warmup_failed: list[str] = Field(default_factory=list)
    warmup_still_failing: list[str] = Field(default_factory=list)  # at the last stop
    tracks: dict[str, dict[str, Any]] = Field(default_factory=dict)  # per-track extras
    end_reason: str | None = None
    ended_with_error: bool | None = None
    mode: Literal["paper"] = "paper"


class BatchStat(BaseModel):
    """Diagnostic counts for one 5-minute candle batch of one track."""

    track: str
    candle_end: UtcDatetime  # batch time, e.g. 10:35 for the 10:30-10:35 candles
    trade_date: str
    run_id: str | None = None
    strategy_version_id: str | None = None
    candles: int = 0
    evaluated: int = 0  # symbols with enough history to check the rules
    not_ready: int = 0
    conditions: dict[str, int] = Field(default_factory=dict)  # cross, above_vwap, rsi_ok, ...
    signals: int = 0
    entered: int = 0
    skipped: int = 0
    updated_at: UtcDatetime = Field(default_factory=_now)


class Position(BaseModel):
    symbol: str
    quantity: int = 0  # positive = long, negative = short
    avg_price: float = 0.0
    stop_loss: float | None = None
    target: float | None = None
    last_price: float | None = None
    signal_id: str | None = None
    entry_order_id: str | None = None  # the paper ENTRY order (used after a restart)
    realized_pnl: float = 0.0  # net of charges, once closed
    status: Literal["OPEN", "CLOSED"] = "OPEN"
    opened_at: UtcDatetime = Field(default_factory=_now)
    updated_at: UtcDatetime = Field(default_factory=_now)
    mode: Literal["paper"] = "paper"
    track: Track = EQUITY_TRACK
    details: dict[str, Any] = Field(default_factory=dict)  # options: token, lot size, entry time...


class DailySummary(BaseModel):
    trade_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")  # Indian trading date
    trades_count: int = 0
    gross_pnl: float = 0.0
    net_pnl: float = 0.0
    notes: str = ""
    updated_at: UtcDatetime = Field(default_factory=_now)


class AuditEvent(BaseModel):
    timestamp: UtcDatetime = Field(default_factory=_now)
    event: str
    actor: str = "system"
    details: dict[str, Any] = Field(default_factory=dict)


class SystemState(BaseModel):
    key: str
    value: Any = None
    updated_at: UtcDatetime = Field(default_factory=_now)


class StatsExclusion(BaseModel):
    """One trading day of one track left OUT of performance statistics (the data stays).

    Used when a day's results are known to be wrong, e.g. because of a bug. Reports skip
    these days by default and always say which days they skipped and why.
    """

    track: Track
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")  # Indian trading date
    reason: str = Field(min_length=1, max_length=300)
    created_at: UtcDatetime = Field(default_factory=_now)
    created_by: str = "system"
