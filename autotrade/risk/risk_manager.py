"""Risk manager: decides IF a paper trade may be opened, and HOW MANY shares.

Rules (all numbers come from Settings / .env):
* Risk at most risk_per_trade_pct of capital per trade (default 1%).
* Stop-loss stop_loss_pct away from entry (0.6%), target target_pct away (1.2%).
* No leverage: one position's value is never more than capital / max_open_positions,
  and the value of ALL open positions together is never more than capital.
* At most max_open_positions open at once (3) and max_trades_per_day entries (8).
* One position per symbol at a time.
* New entries only between entry_start_time and entry_end_time IST (09:30-14:45).
* Everything is squared off at square_off_time IST (15:15).
* Daily loss kill switch: if today's realised + unrealised P&L falls to
  -daily_loss_limit_pct of capital (2%), stop trading for the rest of the day.
* Manual kill switch: set system_state "kill_switch" to true in MongoDB.
* MongoDB unreachable: NO new entries (fail closed). Open positions are still
  managed; kill-switch states already seen are remembered in memory.
* Main loop stalled (no progress for 60 s): NO new entries until it moves again.
* Price feed down for more than 60 s: NO new entries on any track until live prices
  have been healthy for 2 minutes (FEED_DOWN, see engine/feed_health.py).
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from autotrade.config import Settings
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.repo_system import AuditLogRepository, SystemStateRepository
from autotrade.timeutils import IST, ensure_utc, ist_today

logger = logging.getLogger(__name__)

Direction = Literal["LONG", "SHORT"]

MANUAL_KILL_SWITCH_KEY = "kill_switch"
DAILY_LOSS_KILL_SWITCH_KEY = "daily_loss_kill_switch"
DATABASE_DOWN_REASON = ("MongoDB is unavailable: new entries are blocked until it is back "
                        "(open positions are still managed)")
LOOP_STALLED_REASON = ("the main loop is stalled: new entries are blocked until it moves again "
                       "(stop-loss/target/time-stop exits keep running on the tick thread)")
# Matched by journal/skip_codes.py ("price feed is down" -> FEED_DOWN): keep the words.
FEED_DOWN_REASON = ("the price feed is down: new entries are blocked until live prices have been "
                    "healthy for 2 minutes (open positions are checked with REST prices)")


class DatabaseStatus(Protocol):
    @property
    def available(self) -> bool: ...


class AccountSnapshot(BaseModel):
    """What the risk manager needs to know about the paper account right now."""

    open_symbols: set[str] = Field(default_factory=set)  # symbols with an open position
    trades_today: int = Field(default=0, ge=0)  # entries made today
    realised_pnl_today: float = 0.0  # net of charges
    unrealised_pnl: float = 0.0  # open positions at the latest price
    open_exposure: float = Field(default=0.0, ge=0)  # rupees in open positions (qty x entry price)


class PositionSize(BaseModel):
    quantity: int
    stop_loss: float
    target: float
    qty_by_risk: int  # shares allowed by the 1%-risk rule
    qty_by_capital: int  # shares allowed by the no-leverage rule
    explanation: str


class RiskDecision(BaseModel):
    approved: bool
    reason: str
    size: PositionSize | None = None

    @property
    def quantity(self) -> int:
        return self.size.quantity if self.size else 0


class RiskManager:
    def __init__(
        self,
        settings: Settings,
        system_state: SystemStateRepository,
        audit_log: AuditLogRepository | None = None,
        db_status: DatabaseStatus | None = None,
    ) -> None:
        self.settings = settings
        self.system_state = system_state
        self.audit_log = audit_log
        self.db_status = db_status
        # Main-loop health (the stall monitor). None = always OK (tests, backtests).
        self.loop_status: DatabaseStatus | None = None
        # Price feed health (engine/feed_health.py). None = always OK (tests, backtests).
        self.feed_status: DatabaseStatus | None = None
        # Last known kill-switch states, used while MongoDB can't be read.
        self._manual_kill_last = False
        self._daily_loss_day: date | None = None

    def database_ok(self) -> bool:
        return self.db_status is None or self.db_status.available

    def loop_ok(self) -> bool:
        """False while the main loop is stalled: no new entries then (fail closed)."""
        return self.loop_status is None or self.loop_status.available

    def feed_ok(self) -> bool:
        """False while the price feed is down (or not yet healthy for 2 minutes): no new entries."""
        return self.feed_status is None or self.feed_status.available

    # ---------- sizing ----------

    def stop_and_target(self, direction: Direction, entry_price: float) -> tuple[float, float]:
        """Stop-loss and target prices for an entry, rounded to paise."""
        sl = self.settings.stop_loss_pct / 100
        tg = self.settings.target_pct / 100
        if direction == "LONG":
            return round(entry_price * (1 - sl), 2), round(entry_price * (1 + tg), 2)
        return round(entry_price * (1 + sl), 2), round(entry_price * (1 - tg), 2)

    def size_position(self, direction: Direction, entry_price: float,
                      open_exposure: float = 0.0) -> PositionSize:
        """How many shares to trade. The smaller of the two limits wins.
        `open_exposure`: rupees already in open positions; the new position
        only gets what is left of the capital (never more than its slot).

        Example with Rs 1,00,000 capital and entry Rs 500:
          risk rule    : 1% of capital = Rs 1,000; risk per share = 0.6% of 500 = Rs 3
                         -> 1000 / 3 = 333 shares
          capital rule : 1,00,000 / 3 positions = Rs 33,333 -> 33,333 / 500 = 66 shares
          quantity     : min(333, 66) = 66 shares
        """
        if entry_price <= 0:
            raise ValueError("entry_price must be positive")
        s = self.settings
        stop_loss, target = self.stop_and_target(direction, entry_price)
        risk_budget = s.paper_capital * s.risk_per_trade_pct / 100
        risk_per_share = entry_price * s.stop_loss_pct / 100
        qty_by_risk = math.floor(risk_budget / risk_per_share)
        slot_value = s.paper_capital / s.max_open_positions
        capital_left = max(0.0, s.paper_capital - open_exposure)
        max_position_value = min(slot_value, capital_left)
        qty_by_capital = max(0, math.floor(max_position_value / entry_price))
        quantity = max(0, min(qty_by_risk, qty_by_capital))
        explanation = (
            f"risk rule allows {qty_by_risk} (Rs {risk_budget:,.0f} / Rs {risk_per_share:.2f} per share), "
            f"no-leverage rule allows {qty_by_capital} (Rs {max_position_value:,.0f} / Rs {entry_price:.2f})"
        )
        if capital_left < slot_value:
            explanation += (f"; only Rs {capital_left:,.0f} of Rs {s.paper_capital:,.0f} capital "
                            f"is not already in open positions")
        return PositionSize(
            quantity=quantity, stop_loss=stop_loss, target=target,
            qty_by_risk=qty_by_risk, qty_by_capital=qty_by_capital, explanation=explanation,
        )

    # ---------- time windows (IST) ----------

    def in_entry_window(self, now: datetime) -> bool:
        t = ensure_utc(now).astimezone(IST).time()
        return self.settings.entry_start_time <= t <= self.settings.entry_end_time

    def is_square_off_time(self, now: datetime) -> bool:
        return ensure_utc(now).astimezone(IST).time() >= self.settings.square_off_time

    # ---------- kill switches ----------

    def daily_loss_limit(self) -> float:
        """The daily loss limit in rupees (a positive number)."""
        return self.settings.paper_capital * self.settings.daily_loss_limit_pct / 100

    def manual_kill_switch_active(self) -> bool:
        """Fail-safe: anything that looks like "on" counts (true, 1, "yes", ...).
        If MongoDB can't be read, the last value we saw is used."""
        try:
            value = self.system_state.get(MANUAL_KILL_SWITCH_KEY, False)
        except DatabaseUnavailable:
            return self._manual_kill_last
        if isinstance(value, dict):
            value = value.get("active", False)
        if isinstance(value, str):
            active = value.strip().lower() not in ("", "false", "0", "no", "off")
        else:
            active = bool(value)
        self._manual_kill_last = active
        return active

    def kill_switch_flags(self, now: datetime) -> tuple[bool, bool]:
        """(manual switch on, daily loss switch fired today) from memory only:
        no MongoDB read, so it is safe to call very often (used by alerts)."""
        return self._manual_kill_last, self._daily_loss_day == ist_today(now)

    def set_manual_kill_switch(self, active: bool, reason: str = "", actor: str = "user") -> None:
        self.system_state.set(MANUAL_KILL_SWITCH_KEY, {"active": bool(active), "reason": reason})
        self._audit("manual_kill_switch", actor=actor, active=bool(active), reason=reason)

    def daily_loss_switch_active(self, now: datetime) -> bool:
        """True if the daily loss switch already fired TODAY (it stays on all day)."""
        today = ist_today(now)
        if self._daily_loss_day == today:
            return True
        try:
            value = self.system_state.get(DAILY_LOSS_KILL_SWITCH_KEY)
        except DatabaseUnavailable:
            return False  # not fired in this run; the P&L check below still works in memory
        active = isinstance(value, dict) and value.get("trade_date") == today.isoformat()
        if active:
            self._daily_loss_day = today
        return active

    def update_daily_loss(self, account: AccountSnapshot, now: datetime) -> bool:
        """Fire the daily loss switch if today's loss reached the limit. Returns True if active."""
        if self.daily_loss_switch_active(now):
            return True
        pnl = account.realised_pnl_today + account.unrealised_pnl
        limit = self.daily_loss_limit()
        if pnl > -limit:
            return False
        self._daily_loss_day = ist_today(now)
        self.system_state.set(
            DAILY_LOSS_KILL_SWITCH_KEY,
            {"trade_date": ist_today(now).isoformat(), "pnl": round(pnl, 2), "limit": round(limit, 2)},
        )
        logger.warning("Daily loss kill switch fired: P&L %.2f <= -%.2f", pnl, limit)
        self._audit("daily_loss_kill_switch", pnl=round(pnl, 2), limit=round(limit, 2))
        return True

    def kill_switch_reason(self, account: AccountSnapshot, now: datetime) -> str | None:
        """Why trading must stop, or None if it may continue."""
        if self.manual_kill_switch_active():
            return "manual kill switch is ON (system_state.kill_switch)"
        if self.update_daily_loss(account, now):
            return f"daily loss limit of Rs {self.daily_loss_limit():,.2f} reached"
        return None

    # ---------- the two main questions ----------

    def check_entry(
        self, symbol: str, direction: Direction, entry_price: float,
        now: datetime, account: AccountSnapshot,
    ) -> RiskDecision:
        """May we open this trade, and with how many shares?"""
        s = self.settings
        reason: str | None = self.kill_switch_reason(account, now)
        if reason is None and not self.database_ok():
            reason = DATABASE_DOWN_REASON
        if reason is None and not self.loop_ok():
            reason = LOOP_STALLED_REASON
        if reason is None and not self.feed_ok():
            reason = FEED_DOWN_REASON
        if reason is None and not self.in_entry_window(now):
            reason = (f"outside entry window {s.entry_start_time:%H:%M}-{s.entry_end_time:%H:%M} IST "
                      f"(now {ensure_utc(now).astimezone(IST):%H:%M} IST)")
        if reason is None and account.trades_today >= s.max_trades_per_day:
            reason = f"max {s.max_trades_per_day} trades per day reached"
        if reason is None and symbol in account.open_symbols:
            reason = f"already have a position in {symbol}"
        if reason is None and len(account.open_symbols) >= s.max_open_positions:
            reason = f"max {s.max_open_positions} open positions reached"

        size = None
        if reason is None:
            size = self.size_position(direction, entry_price, account.open_exposure)
            if size.quantity <= 0:
                reason = f"quantity is 0 at price {entry_price:.2f}: {size.explanation}"

        if reason is not None:
            logger.info("Skipping %s %s: %s", direction, symbol, reason)
            self._audit("risk_rejected", symbol=symbol, direction=direction,
                        price=entry_price, reason=reason)
            return RiskDecision(approved=False, reason=reason)
        assert size is not None
        return RiskDecision(approved=True, reason=f"approved: {size.explanation}", size=size)

    def _audit(self, event: str, **details: Any) -> None:
        if self.audit_log is not None:
            self.audit_log.log(event, **details)
