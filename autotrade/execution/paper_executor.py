"""Paper (simulated) executor. It NEVER talks to the broker.

THE TIMING RULE (most important thing in this file)
  A signal stamped with candle start time T is only known when that candle
  CLOSES (T + 5 minutes). So the entry is filled at:
    * candle mode: the OPEN of the NEXT candle (start >= T + 5 min), or
    * live/tick mode: the first tick at or after T + 5 min,
  plus slippage. We never fill at the signal candle's own prices.

EXITS
  * Live/tick mode: stop-loss and target are checked on every tick.
  * Candle mode: checked against each candle's high/low; if a candle touches
    both, the stop-loss is assumed to have hit first.
  * Everything is closed at square-off time (15:15 IST) or when a kill switch
    is on.

Every fill is saved to MongoDB with mode="paper": paper_orders (each entry and
exit order), paper_trades (each finished round trip with gross P&L, charges and
net P&L) and positions (current state per symbol).

LISTENER
  An optional `listener(kind, data)` function is told about every "entry",
  "exit" and "skipped" event, so the trading engine can print clear console
  lines. The listener never changes what the executor does.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from pydantic import BaseModel

from autotrade.config import ALLOWED_EXECUTION_MODE, Settings
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import Candle, PaperOrder, PaperTrade, Position, Signal
from autotrade.db.repositories import Repositories
from autotrade.errors import LiveTradingDisabledError
from autotrade.execution.costs import ChargeBreakdown, ChargeRates, order_charges
from autotrade.execution.excursion import PriceRange, excursion, seconds_between, slippage_fields
from autotrade.execution.fills import (Direction, apply_slippage, candle_exit, entry_action,
                                       exit_action, tick_exit)
from autotrade.risk.loss_precheck import worst_case_check
from autotrade.risk.risk_manager import AccountSnapshot, RiskManager
from autotrade.timeutils import IST, UTC, ensure_utc, ist_today

logger = logging.getLogger(__name__)

# listener(kind, data): kind is "entry", "exit" or "skipped".
ExecutionListener = Callable[[str, dict[str, Any]], None]


class PendingEntry(BaseModel):
    signal: Signal
    known_at: datetime  # when the signal candle closed; earliest possible fill


class OpenPaperPosition(BaseModel):
    symbol: str
    direction: Direction
    quantity: int
    entry_order_id: str
    signal_id: str | None
    entry_time: datetime
    entry_price: float
    stop_loss: float
    target: float
    last_price: float
    entry_charges: ChargeBreakdown
    # --- trade journal ---
    planned_entry_price: float | None = None  # market price before slippage
    strategy_version_id: str | None = None
    high_seen: float | None = None  # highest / lowest price seen while open (MFE/MAE)
    low_seen: float | None = None
    excursion_partial: bool = False  # True if reloaded after a restart (earlier prices unseen)
    # Where last_price came from: None = live feed / candles, "REST fallback" = REST LTP
    # while the websocket was down (14 Dec 2026). Saved on the exit as details.price_source.
    last_price_source: str | None = None

    def unrealised_pnl(self) -> float:
        move = self.last_price - self.entry_price
        return (move if self.direction == "LONG" else -move) * self.quantity

    def see(self, *prices: float | None) -> None:
        """Remember the price range while open (for MFE/MAE)."""
        seen = self.price_range()
        seen.add(*prices)
        self.high_seen, self.low_seen = seen.high, seen.low

    def price_range(self) -> PriceRange:
        return PriceRange.starting_at(self.entry_price, self.high_seen, self.low_seen)


class PaperExecutor:
    mode = "paper"

    def __init__(
        self,
        settings: Settings,
        repos: Repositories,
        risk_manager: RiskManager | None = None,
        interval_minutes: int = 5,
        listener: ExecutionListener | None = None,
    ) -> None:
        if settings.execution_mode != ALLOWED_EXECUTION_MODE:
            raise LiveTradingDisabledError("PaperExecutor only runs in paper mode.")
        self.settings = settings
        self.repos = repos
        self.risk = risk_manager or RiskManager(settings, repos.system_state, repos.audit_log,
                                                db_status=getattr(repos, "guard", None))
        self.rates = ChargeRates.from_settings(settings)
        self.interval = timedelta(minutes=interval_minutes)
        self._pending: dict[str, PendingEntry] = {}
        self._open: dict[str, OpenPaperPosition] = {}
        self._day: date | None = None
        self.trades_today = 0
        self.realised_pnl_today = 0.0
        # Today's closed trades, kept in memory too: the 15:31 summary uses them when
        # MongoDB is down (11 Dec 2026).
        self.closed_today: list[PaperTrade] = []
        self.listener = listener
        self.run_id: str | None = None  # set by the trade journal; saved on every trade

    # ------------------------------------------------------------ public API

    @property
    def open_positions(self) -> dict[str, OpenPaperPosition]:
        return dict(self._open)

    @property
    def pending_entries(self) -> dict[str, PendingEntry]:
        return dict(self._pending)

    def submit_signal(self, signal: Signal) -> bool:
        """Queue a signal. It fills on the next candle/tick after its candle closes."""
        if signal.symbol in self._open or signal.symbol in self._pending:
            logger.info("Ignoring signal for %s: already open or waiting to fill", signal.symbol)
            return False
        known_at = signal.timestamp + self.interval
        self._pending[signal.symbol] = PendingEntry(signal=signal, known_at=known_at)
        return True

    def account_snapshot(self) -> AccountSnapshot:
        return AccountSnapshot(
            open_symbols=set(self._open),
            trades_today=self.trades_today,
            realised_pnl_today=self.realised_pnl_today,
            unrealised_pnl=sum(p.unrealised_pnl() for p in self._open.values()),
            open_exposure=sum(p.quantity * p.entry_price for p in self._open.values()),
        )

    def open_risk(self) -> float:
        """Rupees lost if EVERY open position went to its stop-loss now: entry-to-stop loss
        + round-trip charges + exit slippage (risk/loss_precheck.py)."""
        return round(sum(
            worst_case_check(p.direction, p.entry_price, p.stop_loss, p.quantity, 0.0,
                             self.risk.daily_loss_limit(), self.rates,
                             self.settings.paper_slippage_pct).worst_case
            for p in self._open.values()), 2)

    def on_candle(self, candle: Candle) -> list[PaperTrade]:
        """Candle (backtest) mode. Feed candles in time order. Returns trades closed."""
        start = candle.timestamp
        end = start + self.interval
        symbol = candle.symbol
        self._roll_day(start)
        self._mark(symbol, candle.open)

        closed = self._enforce_global_exits(start, include_square_off=True)

        pending = self._pending.get(symbol)
        if pending is not None and start >= pending.known_at:
            # The candle AFTER the signal candle: fill at its open.
            del self._pending[symbol]
            self._try_enter(pending, reference_price=candle.open, now=start)

        position = self._open.get(symbol)
        if position is not None:
            hit = candle_exit(position.direction, position.stop_loss, position.target,
                              candle.open, candle.high, candle.low)
            if hit is not None:
                closed.append(self._exit(position, hit.price, hit.reason, now=end))
            else:
                position.see(candle.high, candle.low)  # held through the whole candle

        self._mark(symbol, candle.close)
        closed += self._enforce_global_exits(end, include_square_off=False)
        return closed

    def on_tick(self, symbol: str, price: float, at: datetime,
                check_kill_switch: bool = True) -> list[PaperTrade]:
        """Live (tick) mode: one traded price. Returns trades closed.
        An open position exits on THIS tick if it reaches its stop-loss or
        target: at this tick's price (plus slippage) and time.
        check_kill_switch=False skips the kill-switch read from MongoDB (the live
        loop checks it every 30 s instead of on every tick); square-off time is
        always checked."""
        at = ensure_utc(at)
        self._roll_day(at)
        self._mark(symbol, price)

        if check_kill_switch:
            closed = self._enforce_global_exits(at, include_square_off=True)
        elif self.risk.is_square_off_time(at):
            closed = self.square_off_all(at, "SQUARE_OFF")
        else:
            closed = []

        pending = self._pending.get(symbol)
        if pending is not None and at >= pending.known_at:
            del self._pending[symbol]
            self._try_enter(pending, reference_price=price, now=at)

        position = self._open.get(symbol)
        if position is not None:
            hit = tick_exit(position.direction, position.stop_loss, position.target, price)
            if hit is not None:
                closed.append(self._exit(position, hit.price, hit.reason, now=at))
        return closed

    def mark_price(self, symbol: str, price: float) -> None:
        """Remember the latest market price of an open position (no database call)."""
        self._mark(symbol, price)

    def check_exit_price(self, symbol: str, price: float, at: datetime, source: str) -> list[PaperTrade]:
        """A price from ANOTHER source than the live feed (the REST fallback while the
        websocket is down): stop-loss / target / square-off of an OPEN position only.
        It never fills a pending entry. The exit is marked with `source`."""
        at = ensure_utc(at)
        position = self._open.get(symbol)
        if position is None:
            return []
        self._roll_day(at)
        self._mark(symbol, price, source)
        if self.risk.is_square_off_time(at):
            return self.square_off_all(at, "SQUARE_OFF")
        hit = tick_exit(position.direction, position.stop_loss, position.target, price)
        return [self._exit(position, hit.price, hit.reason, now=at)] if hit is not None else []

    def check_global_exits(self, now: datetime, include_square_off: bool = True) -> list[PaperTrade]:
        """Kill switch (or square-off time, if include_square_off): close everything.
        Returns trades closed."""
        self._roll_day(now)
        return self._enforce_global_exits(ensure_utc(now), include_square_off=include_square_off)

    def start_day(self, now: datetime) -> None:
        """Reload today's trade count and booked P&L from MongoDB (used after a restart)."""
        self._day = None
        self._roll_day(ensure_utc(now))

    def restore_position(self, position: OpenPaperPosition) -> None:
        """Put back an open position that was rebuilt from MongoDB after a restart."""
        if position.symbol in self._open:
            raise ValueError(f"{position.symbol} already has an open paper position")
        position.excursion_partial = True  # prices before the restart were not seen
        self._open[position.symbol] = position

    def close_position(self, symbol: str, price: float, reason: str, at: datetime) -> PaperTrade:
        """Close one open position at `price` (market price, before slippage)."""
        return self._exit(self._open[symbol], price, reason, ensure_utc(at))

    def square_off_all(self, now: datetime, reason: str = "SQUARE_OFF") -> list[PaperTrade]:
        """Close every open position at its latest known price; drop pending entries."""
        if self._pending:
            logger.info("Dropping %d pending entries (%s)", len(self._pending), reason)
            dropped, self._pending = list(self._pending.values()), {}
            why = ("square-off time reached before it could fill" if reason == "SQUARE_OFF"
                   else f"{reason.replace('_', ' ').lower()} before it could fill")
            for pending in dropped:
                self._notify("skipped", signal=pending.signal, reason=why, at=now)
        return [self._exit(p, p.last_price, reason, now) for p in list(self._open.values())]

    # ------------------------------------------------------------ internals

    def _notify(self, kind: str, **data: Any) -> None:
        if self.listener is not None:
            self.listener(kind, data)

    def _mark(self, symbol: str, price: float, source: str | None = None) -> None:
        if symbol in self._open:
            position = self._open[symbol]
            position.last_price = price
            position.last_price_source = source
            position.see(price)

    def _enforce_global_exits(self, now: datetime, include_square_off: bool) -> list[PaperTrade]:
        account = self.account_snapshot()
        if include_square_off and self.risk.is_square_off_time(now):
            return self.square_off_all(now, "SQUARE_OFF")
        if self.risk.kill_switch_reason(account, now) is not None:
            return self.square_off_all(now, "KILL_SWITCH")
        return []

    def _roll_day(self, now: datetime) -> None:
        """On a new IST day, reload today's counters from MongoDB (survives restarts)."""
        today = ist_today(now)
        if today == self._day:
            return
        day_start = datetime.combine(today, time(0, 0), IST).astimezone(UTC)
        day_end = day_start + timedelta(days=1)
        try:
            trades_today = self.repos.paper_orders.count_entries_between(day_start, day_end)
            trades = self.repos.paper_trades.find_between(day_start, day_end - timedelta(microseconds=1))
        except DatabaseUnavailable:
            # Keep the in-memory counters; try again on the next call. (New entries
            # are blocked while MongoDB is down, so nothing relies on stale counts.)
            logger.warning("Could not reload today's counters: MongoDB unavailable")
            return
        self._day = today
        self.trades_today = trades_today
        self.realised_pnl_today = sum(t.net_pnl for t in trades)
        self.closed_today = list(trades)

    def _try_enter(self, pending: PendingEntry, reference_price: float, now: datetime) -> None:
        signal = pending.signal
        if ist_today(signal.timestamp) != ist_today(now):
            logger.info("Signal %s for %s expired overnight", signal.signal_id, signal.symbol)
            self._notify("skipped", signal=signal, reason="signal expired overnight", at=now)
            return
        direction: Direction = signal.side
        action = entry_action(direction)
        fill = apply_slippage(reference_price, action, self.settings.paper_slippage_pct)
        decision = self.risk.check_entry(signal.symbol, direction, fill, now, self.account_snapshot())
        if not decision.approved or decision.size is None:
            self._notify("skipped", signal=signal, reason=decision.reason, at=now)
            return
        size = decision.size
        # Worst case: if this trade AND all open positions hit their stops, would today
        # go past the daily loss limit?
        check = worst_case_check(direction, fill, size.stop_loss, size.quantity,
                                 self.realised_pnl_today, self.risk.daily_loss_limit(), self.rates,
                                 self.settings.paper_slippage_pct,
                                 open_risk=self.open_risk(), open_positions=len(self._open))
        if check.blocked:
            logger.info("Skipping %s %s: %s", direction, signal.symbol, check.reason())
            self._notify("skipped", signal=signal, reason=check.reason(), at=now)
            return

        charges = order_charges(action, size.quantity, fill, self.rates)
        order = self.repos.paper_orders.insert(PaperOrder(
            symbol=signal.symbol, side=action, quantity=size.quantity, status="FILLED",
            signal_id=signal.signal_id, purpose="ENTRY", reason="signal",
            reference_price=reference_price, fill_price=fill, filled_at=now,
            charges=round(charges.total, 2),
        ))
        position = OpenPaperPosition(
            symbol=signal.symbol, direction=direction, quantity=size.quantity,
            entry_order_id=order.paper_order_id, signal_id=signal.signal_id,
            entry_time=now, entry_price=fill, stop_loss=size.stop_loss, target=size.target,
            last_price=reference_price, entry_charges=charges,
            planned_entry_price=reference_price, strategy_version_id=signal.strategy_version_id,
        )
        position.see(reference_price)
        self._open[signal.symbol] = position
        self.trades_today += 1
        self.repos.positions.upsert(Position(
            symbol=signal.symbol,
            quantity=size.quantity if direction == "LONG" else -size.quantity,
            avg_price=fill, stop_loss=size.stop_loss, target=size.target,
            last_price=reference_price, signal_id=signal.signal_id, status="OPEN", opened_at=now,
            entry_order_id=order.paper_order_id,
        ))
        self.repos.audit_log.log("paper_entry", symbol=signal.symbol, direction=direction,
                                 quantity=size.quantity, price=fill, signal_id=signal.signal_id)
        logger.info("PAPER %s %s x%d @ %.2f (SL %.2f, target %.2f)", direction, signal.symbol,
                    size.quantity, fill, size.stop_loss, size.target)
        self._notify("entry", position=position, signal=signal)

    def _journal_fields(self, pos: OpenPaperPosition, planned_exit: float, fill: float,
                        now: datetime) -> dict[str, Any]:
        """References, time in trade, MFE/MAE and slippage for the PaperTrade."""
        pos.see(planned_exit)
        return {
            "run_id": self.run_id, "strategy_version_id": pos.strategy_version_id,
            "time_in_trade_sec": seconds_between(pos.entry_time, now),
            **excursion(pos.direction, pos.entry_price, pos.price_range(), pos.quantity),
            **slippage_fields(pos.direction, pos.quantity, pos.planned_entry_price, pos.entry_price,
                              planned_exit, fill),
            "excursion_partial": pos.excursion_partial,
        }

    def _exit(self, pos: OpenPaperPosition, reference_price: float, reason: str,
              now: datetime) -> PaperTrade:
        action = exit_action(pos.direction)
        fill = apply_slippage(reference_price, action, self.settings.paper_slippage_pct)
        exit_charges = order_charges(action, pos.quantity, fill, self.rates)
        all_charges = pos.entry_charges + exit_charges
        move = fill - pos.entry_price
        gross = round((move if pos.direction == "LONG" else -move) * pos.quantity, 2)
        charges_total = round(all_charges.total, 2)
        net = round(gross - charges_total, 2)

        order = self.repos.paper_orders.insert(PaperOrder(
            symbol=pos.symbol, side=action, quantity=pos.quantity, status="FILLED",
            signal_id=pos.signal_id, purpose="EXIT", reason=reason,
            reference_price=reference_price, fill_price=fill, filled_at=now,
            charges=round(exit_charges.total, 2),
        ))
        trade = self.repos.paper_trades.insert(PaperTrade(
            symbol=pos.symbol, direction=pos.direction, quantity=pos.quantity,
            entry_order_id=pos.entry_order_id, exit_order_id=order.paper_order_id,
            signal_id=pos.signal_id, entry_time=pos.entry_time, entry_price=pos.entry_price,
            exit_time=now, exit_price=fill, exit_reason=reason,
            stop_loss=pos.stop_loss, target=pos.target, gross_pnl=gross,
            charges=charges_total, charges_breakdown=all_charges.rounded(), net_pnl=net,
            details={"price_source": pos.last_price_source} if pos.last_price_source else {},
            **self._journal_fields(pos, reference_price, fill, now),
        ))
        del self._open[pos.symbol]
        self.realised_pnl_today += net
        self.closed_today.append(trade)
        self.repos.positions.upsert(Position(
            symbol=pos.symbol, quantity=0, avg_price=pos.entry_price, stop_loss=pos.stop_loss,
            target=pos.target, last_price=reference_price, signal_id=pos.signal_id,
            realized_pnl=net, status="CLOSED", opened_at=pos.entry_time,
            entry_order_id=pos.entry_order_id,
        ))
        self.repos.audit_log.log("paper_exit", symbol=pos.symbol, reason=reason, price=fill,
                                 gross_pnl=gross, charges=charges_total, net_pnl=net,
                                 price_source=pos.last_price_source or "live feed")
        logger.info("PAPER EXIT %s %s @ %.2f: gross %.2f, charges %.2f, net %.2f",
                    pos.symbol, reason, fill, gross, charges_total, net)
        self._notify("exit", trade=trade)
        return trade
