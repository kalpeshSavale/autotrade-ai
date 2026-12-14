"""Options PAPER executor with a hard ORDER LOCK. It NEVER talks to the broker.

The lock (each rule raises OptionsOrderLockError if broken):
* Only two actions exist: BUY_TO_OPEN and SELL_TO_CLOSE. There is no way to
  sell an option you don't hold (no writing / short options), and no way to
  buy to close.
* SELL_TO_CLOSE needs a matching OPEN LONG position in that exact contract,
  and always sells exactly the quantity held.
* Quantity is always exactly 1 lot (lot size from the scrip master). No
  method takes a quantity argument.
* At most 1 open options position at a time.
* EXECUTION_MODE must be "paper".

Every fill is saved with the executor's track label ("options_c", or
"options_c3" for the no-stop-loss experiment): the planned price (LTP at that
moment), the actual simulated fill (best ask/bid, or LTP +/- slippage), and
the slippage between them.

use_stops=False (options_c3 only): positions get NO premium stop-loss and NO
target (stop_loss / target are None). The order lock is exactly the same.
options_c2 also uses use_stops=False: it manages its own automatic stop and trailing
stop, kept in OptionPosition.plan (saved with the position and the trade).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from autotrade.broker.rest_ltp import REST_SOURCE
from autotrade.config import ALLOWED_EXECUTION_MODE, Settings
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import OPTIONS_TRACK, OPTIONS_TRACKS, PaperOrder, PaperTrade, Position, Signal
from autotrade.db.repositories import Repositories
from autotrade.errors import LiveTradingDisabledError
from autotrade.execution.costs import ChargeBreakdown, ChargeRates, order_charges
from autotrade.execution.excursion import PriceRange, excursion, seconds_between, slippage_fields
from autotrade.options.snapshot import trade_moves
from autotrade.options.contracts import OptionContract
from autotrade.timeutils import IST, UTC, ensure_utc, ist_today

logger = logging.getLogger(__name__)

LOTS_PER_TRADE = 1  # fixed by design; never configurable
OrderAction = Literal["BUY_TO_OPEN", "SELL_TO_CLOSE"]
ALLOWED_ACTIONS: tuple[str, ...] = ("BUY_TO_OPEN", "SELL_TO_CLOSE")


class OptionsOrderLockError(LiveTradingDisabledError):
    """An options paper order broke the order lock (e.g. a sell without a held long)."""


def options_charge_rates(settings: Settings) -> ChargeRates:
    """Options charges per executed order. Brokerage is a flat amount per order."""
    return ChargeRates(
        brokerage_pct=0.0,
        brokerage_max_per_order=settings.options_brokerage_per_order,
        brokerage_min_per_order=settings.options_brokerage_per_order,
        stt_sell_pct=settings.options_stt_sell_pct,
        exchange_txn_pct=settings.options_exchange_txn_pct,
        sebi_fee_per_crore=settings.options_sebi_fee_per_crore,
        stamp_duty_buy_pct=settings.options_stamp_duty_buy_pct,
        gst_pct=settings.options_gst_pct,
    )


class OptionPosition(BaseModel):
    contract: OptionContract
    quantity: int
    entry_time: datetime
    entry_price: float
    planned_entry_price: float
    stop_loss: float | None  # premium; None = no stop-loss (options_c3 experiment)
    target: float | None  # premium; None = no target (options_c3 experiment)
    signal_id: str | None
    entry_order_id: str
    entry_charges: ChargeBreakdown
    last_price: float
    # --- trade journal ---
    strategy_version_id: str | None = None
    high_seen: float | None = None  # premium range while open (MFE/MAE)
    low_seen: float | None = None
    excursion_partial: bool = False  # True if reloaded after a restart
    entry_snapshot: dict[str, Any] = Field(default_factory=dict)  # journal: market at the entry fill
    plan: dict[str, Any] = Field(default_factory=dict)  # options_c2: its stop state (empty for c/c3)

    def unrealised_pnl(self) -> float:
        """Rupees, after the entry charges already paid."""
        return (self.last_price - self.entry_price) * self.quantity - self.entry_charges.total

    def see(self, *prices: float | None) -> None:
        seen = self.price_range()
        seen.add(*prices)
        self.high_seen, self.low_seen = seen.high, seen.low

    def price_range(self) -> PriceRange:
        return PriceRange.starting_at(self.entry_price, self.high_seen, self.low_seen)


class OptionsPaperExecutor:
    mode = "paper"

    def __init__(self, settings: Settings, repos: Repositories, track: str = OPTIONS_TRACK,
                 use_stops: bool = True) -> None:
        if settings.execution_mode != ALLOWED_EXECUTION_MODE:
            raise LiveTradingDisabledError("OptionsPaperExecutor only runs in paper mode.")
        if track not in OPTIONS_TRACKS:
            raise ValueError(f"unknown options track {track!r}")
        self.settings = settings
        self.repos = repos
        self.track = track  # saved on every order, trade and position
        self.use_stops = use_stops
        self.rates = options_charge_rates(settings)
        self.position: OptionPosition | None = None
        self.trades_today = 0
        self.realised_pnl_today = 0.0
        self.closed_today: list[PaperTrade] = []  # for the 15:31 summary when MongoDB is down
        self._day: date | None = None
        self.run_id: str | None = None  # set by the trade journal; saved on every trade

    # ------------------------------------------------------------ the only two order actions

    def buy_to_open(self, contract: OptionContract, planned_price: float, fill_price: float,
                    at: datetime, signal: Signal | None, fill_source: str,
                    entry_snapshot: dict[str, Any] | None = None,
                    plan: dict[str, Any] | None = None) -> OptionPosition:
        """BUY exactly 1 lot of `contract` to open a long option position."""
        self._check_mode()
        if self.position is not None:
            raise OptionsOrderLockError(
                f"Order lock: already holding {self.position.contract.trading_symbol}; "
                f"max 1 open options position")
        if contract.option_type not in ("CE", "PE"):
            raise OptionsOrderLockError(f"Order lock: unknown option type {contract.option_type!r}")
        if contract.lot_size <= 0 or planned_price <= 0 or fill_price <= 0:
            raise ValueError("lot size and prices must be positive")
        at = ensure_utc(at)
        quantity = contract.lot_size * LOTS_PER_TRADE
        stop_loss, target = self.stop_and_target(fill_price, quantity)
        charges = order_charges("BUY", quantity, fill_price, self.rates)
        order = self._record("BUY_TO_OPEN", contract, quantity, planned_price, fill_price, at,
                             charges, signal.signal_id if signal else None, "signal", fill_source)
        self.position = OptionPosition(
            contract=contract, quantity=quantity, entry_time=at, entry_price=fill_price,
            planned_entry_price=planned_price, stop_loss=stop_loss, target=target,
            signal_id=signal.signal_id if signal else None, entry_order_id=order.paper_order_id,
            entry_charges=charges, last_price=planned_price,
            strategy_version_id=signal.strategy_version_id if signal else None,
            entry_snapshot=dict(entry_snapshot or {}), plan=dict(plan or {}))
        self.position.see(planned_price)
        self.trades_today += 1
        self._save_position(status="OPEN")
        return self.position

    def sell_to_close(self, trading_symbol: str, planned_price: float, fill_price: float,
                      at: datetime, reason: str, fill_source: str,
                      exit_snapshot: dict[str, Any] | None = None) -> PaperTrade:
        """SELL exactly the held quantity of the held contract, to close it."""
        self._check_mode()
        pos = self.position
        if pos is None or pos.contract.trading_symbol != trading_symbol or pos.quantity <= 0:
            raise OptionsOrderLockError(
                f"Order lock: SELL of {trading_symbol} refused: no matching open long position "
                f"(options are never written/sold short)")
        if planned_price <= 0 or fill_price <= 0:
            raise ValueError("prices must be positive")
        at = ensure_utc(at)
        exit_charges = order_charges("SELL", pos.quantity, fill_price, self.rates)
        order = self._record("SELL_TO_CLOSE", pos.contract, pos.quantity, planned_price, fill_price,
                             at, exit_charges, pos.signal_id, reason, fill_source)
        all_charges = pos.entry_charges + exit_charges
        gross = round((fill_price - pos.entry_price) * pos.quantity, 2)
        charges_total = round(all_charges.total, 2)
        trade = PaperTrade(
            symbol=pos.contract.trading_symbol, direction="LONG", quantity=pos.quantity,
            entry_order_id=pos.entry_order_id, exit_order_id=order.paper_order_id,
            signal_id=pos.signal_id, entry_time=pos.entry_time, entry_price=pos.entry_price,
            exit_time=at, exit_price=fill_price, exit_reason=reason,
            # options_c3 has no stop/target: saved as 0 (PaperTrade needs a number); see details.
            stop_loss=pos.stop_loss or 0.0, target=pos.target or 0.0, gross_pnl=gross, charges=charges_total,
            charges_breakdown=all_charges.rounded(), net_pnl=round(gross - charges_total, 2),
            track=self.track, details={
                **self._contract_details(pos.contract), "stops": self.use_stops, "entry": pos.entry_snapshot,
                "exit": dict(exit_snapshot or {}),
                **trade_moves(pos.entry_snapshot, exit_snapshot or {}),
                **({"plan": pos.plan} if pos.plan else {}),
                **({"price_source": REST_SOURCE} if REST_SOURCE in fill_source else {})},
            run_id=self.run_id, strategy_version_id=pos.strategy_version_id,
            time_in_trade_sec=seconds_between(pos.entry_time, at),
            excursion_partial=pos.excursion_partial,
            **self._excursion(pos, planned_price),
            **slippage_fields("LONG", pos.quantity, pos.planned_entry_price, pos.entry_price,
                              planned_price, fill_price),
        )
        self.repos.paper_trades.insert(trade)
        pos.last_price = planned_price
        self.realised_pnl_today += trade.net_pnl
        self.closed_today.append(trade)
        self._save_position(status="CLOSED", realized=trade.net_pnl)
        self.position = None
        return trade

    def stop_and_target(self, fill_price: float, quantity: int) -> tuple[float | None, float | None]:
        """Premium stop-loss and target for an entry at fill_price (None, None without stops)."""
        if not self.use_stops:
            return None, None
        stop_gap = self.settings.options_sl_rupees / quantity
        stop_loss = round(max(fill_price - stop_gap, 0.05), 2)
        target = round(fill_price + self.settings.options_target_multiple * stop_gap, 2)
        return stop_loss, target

    # ------------------------------------------------------------ state

    def save_open_position(self) -> None:
        """Save the held position again (options_c2: after its stop moved, for restart safety)."""
        if self.position is not None:
            self._save_position(status="OPEN")

    def mark_price(self, price: float) -> None:
        if self.position is not None and price > 0:
            self.position.last_price = price
            self.position.see(price)

    @staticmethod
    def _excursion(pos: OptionPosition, planned_exit: float) -> dict[str, float]:
        pos.see(planned_exit)
        return excursion("LONG", pos.entry_price, pos.price_range(), pos.quantity)

    def daily_pnl(self) -> float:
        """Today's booked P&L + open position (both after charges paid so far)."""
        return self.realised_pnl_today + (self.position.unrealised_pnl() if self.position else 0.0)

    def load_today(self, now: datetime) -> None:
        """Reload today's options entries and booked P&L from MongoDB (restart safety)."""
        today = ist_today(now)
        start = datetime.combine(today, time(0, 0), IST).astimezone(UTC)
        end = start + timedelta(days=1)
        try:
            self.trades_today = self.repos.paper_orders.count_entries_between(start, end, track=self.track)
            trades = self.repos.paper_trades.find_between(start, end - timedelta(microseconds=1),
                                                          track=self.track)
        except DatabaseUnavailable:
            logger.warning("Options track: could not reload today's counters (MongoDB unavailable)")
            return
        self.realised_pnl_today = sum(t.net_pnl for t in trades)
        self.closed_today = list(trades)
        self._day = today

    def restore(self, position: OptionPosition) -> None:
        if self.position is not None:
            raise OptionsOrderLockError("Order lock: a position is already held")
        position.excursion_partial = True  # prices before the restart were not seen
        self.position = position

    # ------------------------------------------------------------ internals

    def _check_mode(self) -> None:
        if self.settings.execution_mode != ALLOWED_EXECUTION_MODE:
            raise LiveTradingDisabledError("Options orders are paper only.")

    @staticmethod
    def _contract_details(contract: OptionContract) -> dict[str, Any]:
        return {"token": contract.token, "strike": contract.strike, "option_type": contract.option_type,
                "expiry": contract.expiry.isoformat() if contract.expiry else None,
                "lot_size": contract.lot_size, "lots": LOTS_PER_TRADE}

    def _record(self, action: OrderAction, contract: OptionContract, quantity: int, planned: float,
                fill: float, at: datetime, charges: ChargeBreakdown, signal_id: str | None,
                reason: str, fill_source: str) -> PaperOrder:
        if action not in ALLOWED_ACTIONS:  # belt and braces: nothing else can be recorded
            raise OptionsOrderLockError(f"Order lock: action {action!r} is not allowed")
        if quantity != contract.lot_size * LOTS_PER_TRADE:
            raise OptionsOrderLockError(f"Order lock: quantity must be exactly 1 lot ({contract.lot_size})")
        order = PaperOrder(
            symbol=contract.trading_symbol, side="BUY" if action == "BUY_TO_OPEN" else "SELL",
            quantity=quantity, status="FILLED", signal_id=signal_id,
            purpose="ENTRY" if action == "BUY_TO_OPEN" else "EXIT", reason=reason,
            reference_price=planned, fill_price=fill, filled_at=at, charges=round(charges.total, 2),
            track=self.track, slippage=round(fill - planned, 2),
            details={**self._contract_details(contract), "action": action, "fill_source": fill_source,
                     "planned_price": planned, "charges_breakdown": charges.rounded()},
        )
        self.repos.paper_orders.insert(order)
        self.repos.audit_log.log("options_paper_fill", track=self.track, action=action,
                                 symbol=contract.trading_symbol,
                                 quantity=quantity, planned=planned, fill=fill, reason=reason)
        logger.info("OPTIONS PAPER [%s] %s %s x%d planned %.2f fill %.2f (%s)", self.track, action,
                    contract.trading_symbol, quantity, planned, fill, fill_source)
        return order

    def _save_position(self, status: Literal["OPEN", "CLOSED"], realized: float = 0.0) -> None:
        pos = self.position
        assert pos is not None
        self.repos.positions.upsert(Position(
            symbol=pos.contract.trading_symbol, quantity=pos.quantity if status == "OPEN" else 0,
            avg_price=pos.entry_price, stop_loss=pos.stop_loss, target=pos.target,
            last_price=pos.last_price, signal_id=pos.signal_id, entry_order_id=pos.entry_order_id,
            realized_pnl=realized, status=status, opened_at=pos.entry_time, track=self.track,
            details={**self._contract_details(pos.contract), "contract": pos.contract.model_dump(mode="json"),
                     "planned_entry_price": pos.planned_entry_price,
                     "strategy_version_id": pos.strategy_version_id,
                     "entry_snapshot": pos.entry_snapshot,
                     "entry_charges": pos.entry_charges.model_dump(),
                     **({"plan": pos.plan} if pos.plan else {})},
        ))
