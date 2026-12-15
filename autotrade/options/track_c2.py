"""options_c2: the options paper track with an AUTOMATIC stop and a TRAILING target.

Same as options_c in everything else: the same NIFTY futures signals, ATM CALL/PUT,
exactly 1 lot, BUY-ONLY order lock, max 1 open position, entries 09:30-14:00 IST,
15:15 forced exit, opposite EMA cross exit, manual kill switch, the same fills
(best ask/bid, else LTP +/- slippage) and the same charges. PAPER ONLY.

Different from options_c (the rules themselves are in options/c2_rules.py):
  * no fixed rupee stop and no fixed target. At entry: ATR(14) of the 5-min futures
    candles -> a futures stop (ATR x mult, between min and max points) and the signal
    candle's low (CALL) / high (PUT) as a closing stop; a premium HARD CAP per lot;
    R = the estimated premium loss at the futures stop.
  * the stop moves to breakeven + charges at BREAKEVEN_AT_R x R gain, then trails
    at TRAIL_LOCK_PCT % of the peak gain.
  * time stop after OPTIONS_C2_TIME_STOP_MIN minutes, but only while gain < 0.5 R.
  * its own daily max loss (with the pre-entry worst-case check: R + charges +
    a slippage margin) and at most OPTIONS_C2_MAX_TRADES_PER_DAY entries a day.
  * ANY error switches only options_c2 off for the day (options/setup.py).
Every record carries track="options_c2"; the plan (ATR, stop points, R, every stop
move, peak gain, exit reason) is saved on the position and on the trade.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import Candle
from autotrade.engine.market_hours import ist_clock
from autotrade.engine.reporter import rupees
from autotrade.execution.costs import round_trip_charges
from autotrade.options.c2_rules import (ATR_PERIOD, AUTO_STOP, CANDLE_STOP, C2Plan, atr_at, build_plan,
                                        estimate_risk, signal_candle)
from autotrade.options.contracts import OptionContract
from autotrade.options.executor import LOTS_PER_TRADE, OptionPosition
from autotrade.options.profiles import OPTIONS_C2
from autotrade.options.quotes import Quote
from autotrade.options.track import OptionsTrack, PendingEntry
from autotrade.risk.loss_precheck import worst_case_check
from autotrade.timeutils import IST, ensure_utc

logger = logging.getLogger(__name__)

SAVE_EVERY = timedelta(seconds=15)  # trailing moves are saved to MongoDB at most this often
NO_PLAN = "STOP_STATE_LOST"


class OptionsC2Track(OptionsTrack):
    URGENT_EXITS = (*OptionsTrack.URGENT_EXITS, AUTO_STOP, CANDLE_STOP)
    SETTINGS_PREFIX = "options_c2_"  # options_c4 (a subclass) has its own copy of these settings

    def _own(self, name: str) -> Any:
        """This track's own setting, e.g. _own("atr_mult") = settings.options_c2_atr_mult."""
        return getattr(self.settings, self.SETTINGS_PREFIX + name)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("profile", OPTIONS_C2)
        super().__init__(*args, **kwargs)
        self.plan: C2Plan | None = None
        self._saved_at: datetime | None = None

    # ------------------------------------------------------------ start-up

    def start(self, now: datetime) -> None:
        super().start(now)
        pos = self.executor.position
        if pos is None:
            return
        if pos.plan:
            self.plan = C2Plan.model_validate(pos.plan)
            self.reporter.info(f"{self.tag} restart: stop state reloaded ({self._stops_text(pos)})")
        else:  # should never happen; without its stop state the position must not stay open
            self.close_now(now, NO_PLAN)

    # ------------------------------------------------------------ entries

    def _entry_block_reason(self, now: datetime, check_window: bool = True) -> str | None:
        reason = super()._entry_block_reason(now, check_window)
        limit = self._own("max_trades_per_day")
        if reason is None and self.executor.trades_today >= limit:
            reason = f"max {limit} {self.name} trades per day reached"
        return reason

    def _pre_entry_check(self, contract: OptionContract, planned: float, fill: float, q: Quote,
                         pending: PendingEntry, at: datetime) -> tuple[str | None, dict[str, Any]]:
        s = self.settings
        quantity = contract.lot_size * LOTS_PER_TRADE
        atr_value, candles = atr_at(self.history, pending.known_at)
        if atr_value is None or atr_value <= 0:
            return (f"ATR({ATR_PERIOD}) not available: only {candles} completed futures candles "
                    f"(need {ATR_PERIOD + 1})"), {}
        candle = signal_candle(self.history, pending.known_at)
        if candle is None:
            return "the signal candle is not in the futures history", {}
        if self.last_future is not None:
            futures, source = self.last_future.ltp, "last futures tick"
        else:
            futures, source = pending.signal.price, "signal candle close"
        both = q.bid is not None and q.ask is not None and q.ask >= q.bid
        premium = (q.bid + q.ask) / 2 if both else planned  # type: ignore[operator]
        points = min(max(atr_value * self._own("atr_mult"), self._own("min_stop_pts")), self._own("max_stop_pts"))
        risk = estimate_risk(contract.option_type, premium, pending.spot, contract.strike, at, contract.expiry,
                             s.options_risk_free_rate_pct, points, quantity, self._own("max_loss_rupees"))
        charges = round_trip_charges(quantity, fill, fill, self.executor.rates).total
        plan = build_plan(
            option_type=contract.option_type, quantity=quantity, entry_price=fill, entry_time=at,
            atr_value=atr_value, atr_candles=candles, atr_mult=self._own("atr_mult"),
            min_points=self._own("min_stop_pts"), max_points=self._own("max_stop_pts"),
            futures_entry=futures, futures_source=source, candle=candle, risk=risk,
            hard_cap=self._own("max_loss_rupees"), breakeven_at_r=self._own("breakeven_at_r"),
            breakeven_charges=charges, trail_lock_pct=self._own("trail_lock_pct"),
            time_stop_min=self._own("time_stop_min"), time_stop_min_r=self._own("time_stop_min_r"))
        if self.daily_max_loss is not None:
            stop_premium = max(round(fill - plan.risk_r / quantity, 2), 0.05)
            check = worst_case_check("LONG", fill, stop_premium, quantity, self.executor.realised_pnl_today,
                                     self.daily_max_loss, self.executor.rates, s.options_slippage_pct,
                                     stop_buffer_pct=self._own("sl_slippage_buffer_pct"))
            if check.blocked:
                return check.reason(), {}
        return None, plan.model_dump(mode="json")

    def _after_entry(self, pos: OptionPosition, at: datetime) -> None:
        self.plan = C2Plan.model_validate(pos.plan)
        self._saved_at = at

    def _time_stop_minutes(self) -> int:
        return self._own("time_stop_min")

    def _stops_text(self, pos: OptionPosition) -> str:
        p = self.plan
        if p is None:
            return "stop state unknown"
        clamp = f", clamped to {p.clamped}" if p.clamped else ""
        below = "below" if p.option_type == "CE" else "above"
        return (f"AUTO stop: futures {p.futures_stop:.2f} ({p.stop_points:g} pts = ATR {p.atr:.2f} x "
                f"{p.atr_mult:g}{clamp}) or a 5-min close {below} {p.candle_stop_level:.2f}; hard cap "
                f"{rupees(p.hard_cap_rupees)}; R ~{rupees(p.risk_r)}; no target: breakeven at "
                f"{p.breakeven_at_r:g}R, then trail {p.trail_lock_pct:g}% of the peak gain")

    def _entry_alert_details(self, pos: OptionPosition) -> dict[str, Any]:
        p = self.plan
        if p is None:
            return {}
        return {"stops_text": self._stops_text(pos), "atr": p.atr, "stop_points": p.stop_points,
                "risk_r": p.risk_r}

    # ------------------------------------------------------------ the automatic stop

    def _on_future_tick(self, q: Quote) -> None:
        if self.executor.position is not None and self.plan is not None and self.plan.futures_stop_hit(q.ltp):
            self._request_exit(AUTO_STOP, ensure_utc(q.timestamp))

    def _on_closed_candle(self, candle: Candle, end: datetime) -> None:
        plan = self.plan
        if self.executor.position is None or plan is None or end <= ensure_utc(plan.entry_time):
            return
        if plan.candle_stop_hit(candle.close):
            self._request_exit(CANDLE_STOP, end)

    # ------------------------------------------------------------ exits

    def _check_exits(self, q: Quote, at: datetime) -> None:
        """Every tick of the held option. First rule that fires wins."""
        pos = self.executor.position
        assert pos is not None
        plan = self.plan
        if plan is None:
            self._exit_with_quote(q, at, NO_PLAN)
            return
        moves = plan.see_premium(q.ltp, at)
        if moves:
            self._stop_moved(pos, at, "BREAKEVEN" in moves)
        reason = plan.premium_exit(q.ltp)
        if reason is None and plan.time_stop_due(q.ltp, at):
            reason = "TIME_STOP"
        if reason is None and at.astimezone(IST).time() >= self.settings.options_square_off_time:
            reason = "SQUARE_OFF"
        if reason is None and self.pending_exit is not None:
            reason = self.pending_exit[0]
        if reason is None and self.daily_max_loss is not None and self.executor.daily_pnl() <= -self.daily_max_loss:
            reason = "DAILY_LOSS"
        if reason is not None:
            self._exit_with_quote(q, at, reason)

    def _clock_exit_rules(self, pos: OptionPosition, now: datetime) -> None:
        """Without option ticks: time stop (gain < 0.5R at the last price), 15:15, daily loss."""
        if self.plan is not None and self.plan.time_stop_due(pos.last_price, now):
            self._request_exit("TIME_STOP", now)
        if now.astimezone(IST).time() >= self.settings.options_square_off_time:
            self._request_exit("SQUARE_OFF", now)
        if self.daily_max_loss is not None and self.executor.daily_pnl() <= -self.daily_max_loss:
            self._request_exit("DAILY_LOSS", now)

    def _stop_moved(self, pos: OptionPosition, at: datetime, first_breakeven: bool) -> None:
        plan = self.plan
        assert plan is not None
        pos.plan = plan.model_dump(mode="json")
        if first_breakeven:
            self.reporter.info(f"{self.tag} {ist_clock(at)}   STOP     moved to breakeven + charges "
                               f"{plan.premium_stop:.2f} ({pos.contract.trading_symbol}; peak gain "
                               f"{rupees(plan.peak_gain, True)} >= {plan.breakeven_at_r:g}R)")
        else:
            logger.info("%s trailing stop %s -> %.2f", self.tag, pos.contract.trading_symbol, plan.premium_stop)
        if first_breakeven or self._saved_at is None or at - self._saved_at >= SAVE_EVERY:
            self._saved_at = at
            try:
                self.executor.save_open_position()  # restart safety: the stop survives a restart
            except DatabaseUnavailable:
                pass

    def _close(self, planned: float, fill: float, at: datetime, reason: str, source: str,
               q: Quote | None = None) -> None:
        pos, plan = self.executor.position, self.plan
        if pos is not None and plan is not None:
            plan.exit_reason = reason
            pos.plan = plan.model_dump(mode="json")
        super()._close(planned, fill, at, reason, source, q)
        if plan is not None:
            stop = f"{plan.premium_stop:.2f} ({plan.premium_stop_kind})" if plan.premium_stop else "not moved"
            self.reporter.info(f"{self.tag} trade: R {rupees(plan.risk_r)}, peak gain "
                               f"{rupees(plan.peak_gain, True)}, stop {stop}, {len(plan.stop_moves)} stop "
                               f"records, exit {reason}")
        self.plan = None
