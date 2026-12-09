"""Restart safety: rebuild the paper account from MongoDB when the program starts.

If the trader is stopped and started again in the middle of the day (crash,
Ctrl+C, PC restart), this makes it carry on exactly where it was:

* TODAY's open paper positions are loaded back, with their entry price,
  quantity, stop-loss and target, so exits keep working.
* Today's trade count and booked (realised) P&L are reloaded, so the
  "max trades per day" and "daily loss limit" rules still hold.
* Positions from a PREVIOUS day are never carried over. Intraday trades must
  not stay open overnight, so each one is closed at its last known price with
  reason "STALE_PREVIOUS_DAY", dated that day's square-off time (so it counts
  in that day's P&L, not today's), and a warning is written to the audit log.

The positions collection is the main source. As a safety net, today's filled
ENTRY orders that have no finished trade are also restored, in case the program
stopped between saving the order and saving the position.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from autotrade.db.models import PaperOrder, Position
from autotrade.db.repositories import Repositories
from autotrade.engine.market_hours import ist_datetime
from autotrade.execution.costs import order_charges
from autotrade.execution.fills import Direction
from autotrade.execution.paper_executor import OpenPaperPosition, PaperExecutor
from autotrade.timeutils import ensure_utc, ist_today

logger = logging.getLogger(__name__)

STALE_REASON = "STALE_PREVIOUS_DAY"


class RecoveryReport(BaseModel):
    restored: list[str] = Field(default_factory=list)  # today's open positions, loaded back
    stale_closed: list[str] = Field(default_factory=list)  # previous-day positions, closed
    fixed: list[str] = Field(default_factory=list)  # marked OPEN but already had a closing trade
    flagged: list[str] = Field(default_factory=list)  # marked OPEN but entry order not found
    trades_today: int = 0
    realised_pnl_today: float = 0.0


def _direction(order: PaperOrder) -> Direction:
    return "LONG" if order.side == "BUY" else "SHORT"


def _entry_order(repos: Repositories, position: Position) -> PaperOrder | None:
    if position.entry_order_id:
        return repos.paper_orders.get(position.entry_order_id)
    return repos.paper_orders.find_latest_entry(position.symbol)  # records before this field existed


def _is_closed(repos: Repositories, order: PaperOrder) -> bool:
    return any(t.entry_order_id == order.paper_order_id
               for t in repos.paper_trades.find_for_order(order.paper_order_id))


def _rebuild(executor: PaperExecutor, order: PaperOrder, position: Position | None) -> OpenPaperPosition:
    direction = _direction(order)
    fill = order.fill_price or order.reference_price or 0.0
    if position is not None and position.stop_loss is not None and position.target is not None:
        stop_loss, target = position.stop_loss, position.target
    else:
        stop_loss, target = executor.risk.stop_and_target(direction, fill)
    last = position.last_price if position is not None and position.last_price else fill
    assert order.filled_at is not None
    return OpenPaperPosition(
        symbol=order.symbol, direction=direction, quantity=order.quantity,
        entry_order_id=order.paper_order_id, signal_id=order.signal_id,
        entry_time=order.filled_at, entry_price=fill, stop_loss=stop_loss, target=target,
        last_price=last, entry_charges=order_charges(order.side, order.quantity, fill, executor.rates),
        planned_entry_price=order.reference_price,
        strategy_version_id=_signal_version(executor, order.signal_id),
    )


def _signal_version(executor: PaperExecutor, signal_id: str | None) -> str | None:
    """The strategy version of the signal that opened a reloaded position (journal)."""
    if not signal_id:
        return None
    try:
        signal = executor.repos.signals.get(signal_id)
    except Exception:  # MongoDB trouble: the reference is just left empty
        return None
    return signal.strategy_version_id if signal else None


def recover_state(executor: PaperExecutor, repos: Repositories, now: datetime) -> RecoveryReport:
    """Load today's open positions and counters; close leftovers from earlier days."""
    now = ensure_utc(now)
    today = ist_today(now)
    report = RecoveryReport()
    handled_orders: set[str] = set()

    for position in repos.positions.find_open():
        order = _entry_order(repos, position)
        if order is None or order.filled_at is None:
            repos.positions.upsert(position.model_copy(update={"status": "CLOSED", "quantity": 0}))
            repos.audit_log.log("recovery_flagged", symbol=position.symbol,
                                reason="position marked OPEN but its entry order was not found")
            report.flagged.append(position.symbol)
            continue
        handled_orders.add(order.paper_order_id)
        if _is_closed(repos, order):
            repos.positions.upsert(position.model_copy(update={"status": "CLOSED", "quantity": 0}))
            report.fixed.append(position.symbol)
            continue

        rebuilt = _rebuild(executor, order, position)
        opened_day = ist_today(order.filled_at)
        executor.restore_position(rebuilt)
        if opened_day == today:
            report.restored.append(position.symbol)
            continue
        # A position from an earlier day: never carry it over.
        closed_at = ist_datetime(opened_day, executor.settings.square_off_time)
        trade = executor.close_position(position.symbol, rebuilt.last_price, STALE_REASON, closed_at)
        repos.audit_log.log("stale_position_closed", symbol=position.symbol,
                            opened_day=opened_day.isoformat(), price=rebuilt.last_price,
                            net_pnl=trade.net_pnl,
                            note="closed at last known price; the real outcome is unknown")
        logger.warning("Closed stale paper position %s from %s", position.symbol, opened_day)
        report.stale_closed.append(position.symbol)

    # Safety net: today's filled entries with no position record and no exit.
    day_start = ist_datetime(today, datetime.min.time())
    for order in repos.paper_orders.find_entries_between(day_start, day_start + timedelta(days=1)):
        if order.paper_order_id in handled_orders or order.symbol in executor.open_positions:
            continue
        if _is_closed(repos, order):
            continue
        rebuilt = _rebuild(executor, order, repos.positions.get(order.symbol))
        executor.restore_position(rebuilt)
        repos.positions.upsert(Position(
            symbol=order.symbol,
            quantity=order.quantity if rebuilt.direction == "LONG" else -order.quantity,
            avg_price=rebuilt.entry_price, stop_loss=rebuilt.stop_loss, target=rebuilt.target,
            last_price=rebuilt.last_price, signal_id=order.signal_id, status="OPEN",
            opened_at=rebuilt.entry_time, entry_order_id=order.paper_order_id,
        ))
        report.restored.append(order.symbol)

    executor.start_day(now)  # reload today's trade count and booked P&L
    report.trades_today = executor.trades_today
    report.realised_pnl_today = round(executor.realised_pnl_today, 2)
    repos.audit_log.log("state_recovered", **report.model_dump())
    return report
