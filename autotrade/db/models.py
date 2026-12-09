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

# Which paper track a record belongs to. Records saved before tracks existed
# have no "track" field and count as equity.
EQUITY_TRACK = "equity_a"
OPTIONS_TRACK = "options_c"
Track = Literal["equity_a", "options_c"]


def track_query(track: str | None) -> dict[str, Any]:
    """MongoDB filter for one track (None = all tracks)."""
    if track is None:
        return {}
    if track == EQUITY_TRACK:
        return {"track": {"$ne": OPTIONS_TRACK}}  # also matches old records without the field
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
