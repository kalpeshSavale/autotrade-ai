"""The options paper track (Track C): NIFTY futures signal -> ATM option, paper only.

How a trade happens:
  1. NIFTY FUTURES ticks are built into 5-minute candles. When a candle
     closes, the SAME EMA 9/21 + VWAP + RSI + volume rules as the equity track
     run on it (plus the mirror SHORT rule, enabled ONLY here).
  2. LONG signal -> buy the ATM CALL (CE); SHORT signal -> buy the ATM PUT (PE).
     ATM = the strike nearest to the NIFTY SPOT price at the moment of the fill.
  3. Entry fills at the first option tick AFTER the signal candle closed:
     at the best ASK if market depth is available, else LTP + slippage.
     Planned (LTP) vs actual price and the slippage are recorded.
  4. Exits, checked on EVERY tick of the held option (first one wins):
       STOP_LOSS      premium fell by OPTIONS_SL_RUPEES per lot (default Rs 250)
       TARGET         premium rose by OPTIONS_TARGET_MULTIPLE x the stop (2.5x)
       TIME_STOP      held for OPTIONS_TIME_STOP_MIN minutes (45)
       SQUARE_OFF     15:15 IST
     plus OPPOSITE_CROSS (the futures EMA crosses the other way on a closed
     candle), KILL_SWITCH (manual, stops both tracks) and DAILY_LOSS.
     Exits fill at the best BID if available, else LTP - slippage.

Risk: entries only 09:30-14:00 IST; max 1 open position; exactly 1 lot; daily
max loss (after charges) stops the track for the day; a new entry is skipped
if hitting its stop could take today's loss past the daily max loss (the
pre-entry worst-case check, see risk/loss_precheck.py); no entries while
MongoDB is down; no trade is ever forced.

The SAME class also runs the options_c3 EXPERIMENT (see options/profiles.py):
same signals, window, lot, fills and charges, but NO stop-loss, NO target and
NO daily max loss. Its exits are only OPPOSITE_CROSS, TIME_STOP, SQUARE_OFF
and KILL_SWITCH. Every record it writes carries track="options_c3".

options_c2 (options/track_c2.py) is a subclass: it replaces the fixed stop and
target with an automatic futures-ATR stop and a trailing stop through the small
hooks below (_pre_entry_check, _on_future_tick, _on_closed_candle, ...). For
options_c and options_c3 every hook does exactly what this class always did.

This class never talks to the broker's order system. It only receives
websocket messages and the time, and uses the read-only gateway for an
index price if the spot feed is silent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Callable

import pandas as pd

from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator, QuoteTick
from autotrade.data.candles import CANDLE_COLUMNS
from autotrade.db.guard import DatabaseUnavailable
from autotrade.db.models import Candle, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine.diagnostics import BatchDiagnostics
from autotrade.engine.market_hours import ist_clock
from autotrade.engine.reporter import EventReporter, rupees
from autotrade.execution.costs import ChargeBreakdown
from autotrade.journal.recorder import TradeJournal
from autotrade.options.contracts import OptionContract, OptionsUniverse, OptionType
from autotrade.options.executor import LOTS_PER_TRADE, OptionPosition, OptionsPaperExecutor
from autotrade.options.shared_feed import SharedStrikes
from autotrade.options.profiles import EXPERIMENT_NOTE, OPTIONS_C, OptionsProfile
from autotrade.options.quotes import Quote, parse_message
from autotrade.options.snapshot import EXPIRY_DAY, market_snapshot, signal_snapshot
from autotrade.risk.loss_precheck import worst_case_check
from autotrade.broker.rest_ltp import REST_SOURCE
from autotrade.risk.risk_manager import FEED_DOWN_REASON, LOOP_STALLED_REASON, RiskManager
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiConfig, EmaVwapRsiStrategy
from autotrade.strategy.near_miss import in_window, near_miss_texts
from autotrade.timeutils import IST, ensure_utc, ist_today

logger = logging.getLogger(__name__)

NSE_CM, NSE_FO = 1, 2  # websocket exchange segments
QUOTE_MODE, SNAP_QUOTE_MODE = 2, 3
STRATEGY_NAME = OPTIONS_C.strategy_name
DAILY_STOP_KEY = OPTIONS_C.daily_stop_key
SPOT_MAX_AGE = timedelta(seconds=60)
PENDING_ENTRY_TIMEOUT = timedelta(minutes=3)
PENDING_EXIT_WAIT = timedelta(seconds=20)  # then use the last known quote
KILL_SWITCH_EVERY = timedelta(seconds=30)
HISTORY_BARS = 600


@dataclass
class PendingEntry:
    signal: Signal
    option_type: OptionType
    known_at: datetime  # signal candle close; the fill is the first option tick at/after this
    contract: OptionContract | None = None
    spot: float | None = None


def options_strategy(settings: Settings) -> EmaVwapRsiStrategy:
    """Same rules and numbers as the equity strategy; SHORT enabled for this track only."""
    config = EmaVwapRsiConfig.from_settings(settings).model_copy(update={"allow_short": True})
    return EmaVwapRsiStrategy(config)


class OptionsTrack:
    # Requested exits that fill at once with the last known quote (others wait up to
    # PENDING_EXIT_WAIT for the next option tick first).
    URGENT_EXITS: tuple[str, ...] = ("SQUARE_OFF", "KILL_SWITCH", "TIME_STOP", "DAILY_LOSS")

    def __init__(
        self,
        settings: Settings,
        repos: Repositories,
        universe: OptionsUniverse,
        reporter: EventReporter,
        feed: Any = None,  # MarketFeed (set_group) or None in tests
        spot_fallback: Callable[[], float | None] | None = None,  # read-only LTP of the index
        started_at: datetime | None = None,
        profile: OptionsProfile = OPTIONS_C,
        strikes: SharedStrikes | None = None,  # ONE strike subscription shared by all options tracks
    ) -> None:
        self.profile = profile
        self.name = profile.track  # "options_c" or "options_c3"
        self.tag = profile.tag  # console prefix, e.g. "OPTIONS-C3"
        self.capital = profile.capital(settings)
        self.daily_max_loss = profile.daily_max_loss(settings)  # None = no daily limit
        self.settings = settings
        self.repos = repos
        self.universe = universe
        self.reporter = reporter
        self.feed = feed
        self.spot_fallback = spot_fallback
        self.strategy = options_strategy(settings)
        self.executor = OptionsPaperExecutor(settings, repos, track=profile.track,
                                             use_stops=profile.use_stops)
        self.risk = RiskManager(settings, repos.system_state, None, db_status=getattr(repos, "guard", None))
        self.future_symbol = universe.future.trading_symbol
        self.aggregator = CandleAggregator(started_at=started_at or datetime.now(IST))
        self.history = pd.DataFrame(columns=CANDLE_COLUMNS)
        self.options_by_token = universe.by_token()
        self.spot: Quote | None = None
        self.last_future: Quote | None = None  # latest futures tick (journal: futures price at fills)
        self.quotes: dict[str, Quote] = {}  # option token -> latest quote
        self.pending_entry: PendingEntry | None = None
        self.pending_exit: tuple[str, datetime] | None = None  # (reason, since)
        self.stopped_reason: str | None = None  # set when the track stops for the day
        self.strikes = strikes or SharedStrikes(universe, feed, settings.options_strikes_each_side)
        self._next_kill_check: datetime | None = None
        self.candles_processed = 0
        self.signals_today = 0
        self.journal = TradeJournal(repos)  # replaced by the runner's (run + strategy version)
        # Futures candles still downloading in the background (start-up gap): no entries until in.
        self.gap_fill: Any = None
        self._live_candles: set[pd.Timestamp] = set()  # complete candles built from ticks in this run

    # ------------------------------------------------------------ start-up

    def start(self, now: datetime) -> None:
        """Restart safety: today's options P&L/entries, a held position, the daily stop."""
        now = ensure_utc(now)
        self.executor.load_today(now)
        if self.daily_max_loss is not None:
            state = self._get_state(self.profile.daily_stop_key)
            if isinstance(state, dict) and state.get("trade_date") == ist_today(now).isoformat():
                self.stopped_reason = f"daily max loss reached earlier today ({state.get('reason', '')})"
        try:
            open_positions = self.repos.positions.find_open(track=self.name)
        except DatabaseUnavailable:
            open_positions = []
        for p in open_positions:
            contract = OptionContract.model_validate(p.details["contract"])
            self.executor.restore(OptionPosition(
                contract=contract, quantity=p.quantity, entry_time=p.opened_at, entry_price=p.avg_price,
                planned_entry_price=float(p.details.get("planned_entry_price", p.avg_price)),
                stop_loss=float(p.stop_loss or 0.05) if self.profile.use_stops else None,
                target=float(p.target or p.avg_price) if self.profile.use_stops else None,
                signal_id=p.signal_id, entry_order_id=p.entry_order_id or "",
                entry_charges=ChargeBreakdown(**p.details.get("entry_charges", {})),
                last_price=float(p.last_price or p.avg_price),
                strategy_version_id=p.details.get("strategy_version_id"),
                entry_snapshot=p.details.get("entry_snapshot") or {},
                plan=p.details.get("plan") or {}))
            self.options_by_token.setdefault(contract.token, contract)
            if ist_today(p.opened_at) != ist_today(now):
                self._close(p.last_price or p.avg_price, p.last_price or p.avg_price, now,
                            "STALE_PREVIOUS_DAY", "last known price")
            else:
                self.reporter.info(f"{self.tag} restart: reloaded open paper position {contract.trading_symbol} "
                                   f"x{p.quantity} @ {p.avg_price:.2f}")
            break  # at most one
        self._enforce_daily_limit(now)
        extra = f" — {EXPERIMENT_NOTE}" if self.profile.experiment else ""
        today = " (today is an options expiry day)" if self.universe.expiry_day else ""
        self.reporter.info(
            f"{self.tag} track ready{extra}: signals from {self.future_symbol}; options expiry "
            f"{self.universe.expiry:%d %b %Y}{today}; lot size {self.universe.lot_size}; "
            f"strike step {self.universe.strike_step:g}")

    def load_history(self, frame: pd.DataFrame) -> int:
        frame = frame[CANDLE_COLUMNS].copy()
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        self.history = self._tidy(frame)
        return len(self.history)

    def fill_gap_in_background(self, filler: Any) -> None:
        """Start a BackgroundGapFill (options/startup_wait.py); step() merges its candles."""
        self.gap_fill = filler
        filler.start()

    def _apply_gap_fill(self) -> None:
        """Main loop only: merge the background download into the history."""
        if self.gap_fill is None:
            return
        frame = self.gap_fill.take()
        if frame is None:
            return
        self.gap_fill = None
        if not frame.empty:
            frame = frame[CANDLE_COLUMNS].copy()
            frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
            # Complete candles built live in this run win; everything else (older, or incomplete
            # live candles) is replaced by the downloaded one. MongoDB gets the SAME rows as the
            # history in memory, so stored candles always show what the strategy used.
            frame = frame[~frame["timestamp"].isin(self._live_candles)]
            self.history = self._tidy(pd.concat([self.history, frame], ignore_index=True))
            try:
                self.repos.candles.upsert_dataframe(self.future_symbol, frame)
            except DatabaseUnavailable:
                pass
        self.reporter.info(f"{self.tag}: futures gap filled in the background ({len(frame)} candle(s); "
                           f"{len(self.history)} in history). New entries allowed again.")

    def subscribe(self) -> None:
        """Futures + index (QUOTE) now; strikes once the spot price is known."""
        if self.feed is None:
            return
        self.strikes.subscribe_base()  # same group names for every options track
        self._refresh_strikes()

    # ------------------------------------------------------------ live data

    def on_messages(self, messages: list[dict[str, Any]], now: datetime) -> None:
        for message in messages:
            quote = parse_message(message)
            if quote is not None:
                self._on_quote(quote)
        self._try_fill_entry(ensure_utc(now))

    def _on_quote(self, q: Quote) -> None:
        if q.exchange_type == NSE_FO and q.token == self.universe.future.token:
            self.last_future = q
            self.aggregator.add_tick(QuoteTick(symbol=self.future_symbol, price=q.ltp,
                                               cumulative_volume=q.cumulative_volume, timestamp=q.timestamp))
            self._on_future_tick(q)
        elif q.exchange_type == NSE_CM and q.token == self.universe.index.token:
            self.spot = q
            self._refresh_strikes(now=ensure_utc(q.timestamp))
        elif q.exchange_type == NSE_FO and q.token in self.options_by_token:
            self._on_option_quote(q)

    def _on_option_quote(self, q: Quote) -> None:
        self.quotes[q.token] = q
        pos = self.executor.position
        if pos is not None and pos.contract.token == q.token:
            self.executor.mark_price(q.ltp)
            self._check_exits(q, ensure_utc(q.timestamp))

    # ------------------------------------------------------------ REST fallback (feed down)

    def held_key(self) -> tuple[str, str] | None:
        """(exchange, token) of the held option, for the REST price fallback."""
        pos = self.executor.position
        return (pos.contract.exchange, pos.contract.token) if pos is not None else None

    def on_rest_price(self, token: str, price: float, at: datetime) -> None:
        """REST LTP of the held option while the websocket is down (engine/rest_exits.py):
        the same exit rules as a live tick (stop-loss, target, time stop, square-off,
        pending exits). Exits are marked "price source: REST fallback"."""
        pos = self.executor.position
        if pos is None or pos.contract.token != token or price <= 0:
            return
        self._on_option_quote(Quote(token=token, exchange_type=NSE_FO, ltp=round(price, 2),
                                    timestamp=ensure_utc(at), rest=True))

    def step(self, now: datetime) -> None:
        now = ensure_utc(now)
        self._apply_gap_fill()
        for agg in self.aggregator.close_due(now):
            self._on_candle(agg.candle, partial=agg.partial)
        if self._next_kill_check is None or now >= self._next_kill_check:
            self._next_kill_check = now + KILL_SWITCH_EVERY
            if self.risk.manual_kill_switch_active():
                self._request_exit("KILL_SWITCH", now)
                self._drop_pending("manual kill switch is ON")
        self._enforce_daily_limit(now)
        self._clock_exits(now)
        self._try_fill_entry(now)

    def exit_step(self, now: datetime) -> None:
        """Exit checks only (time stop, 15:15, daily loss, pending exits). Called by the
        tick thread, so exits keep working even while the main loop is busy or stuck."""
        now = ensure_utc(now)
        self._enforce_daily_limit(now)
        self._clock_exits(now)

    def _enforce_daily_limit(self, now: datetime) -> None:
        """The daily stop fires whenever today's booked loss reached the limit, whatever
        caused it (a stop-loss that filled badly, a restart, a missed check ...)."""
        if self.daily_max_loss is None or self.stopped_reason:
            return  # options_c3 has no daily limit
        if self.executor.realised_pnl_today <= -self.daily_max_loss:
            self._stop_for_day(f"loss {rupees(self.executor.realised_pnl_today, True)} after charges", now)

    # ------------------------------------------------------------ signals

    def _on_candle(self, candle: Candle, partial: bool) -> None:
        end = candle.timestamp + timedelta(minutes=5)
        self.candles_processed += 1
        try:
            self.repos.candles.upsert_many([candle])
        except DatabaseUnavailable:
            pass
        row = pd.DataFrame([{c: getattr(candle, c) for c in CANDLE_COLUMNS}])
        row["timestamp"] = pd.to_datetime(row["timestamp"], utc=True)
        self.history = self._tidy(pd.concat([self.history, row], ignore_index=True)
                                  if not self.history.empty else row)
        if not partial:
            self._live_candles.add(row["timestamp"].iloc[0])
        if partial:
            self.reporter.info(f"{self.tag} {ist_clock(end)} — {self.future_symbol} candle incomplete "
                               f"(started mid-candle); no signal from it")
            return
        signal, flags = self.strategy.evaluate_latest(self.future_symbol, self.history, now=end)
        diag = self._diagnostics()
        diag.add(flags)
        self.reporter.emit("candle_batch",
                           f"{self.tag} {ist_clock(end)} — {self.future_symbol} close {candle.close:.2f}, "
                           f"{'signal ' + signal.side if signal else 'no signal'}{diag.text()}"
                           f"{self._status_suffix()}", conditions=diag.as_dict())
        self.journal.batch(self.name, end, 1, diag, 1 if signal else 0)

        # Opposite EMA cross closes the held option (at the next option tick).
        pos = self.executor.position
        if pos is not None and flags and flags.get("ready"):
            if (pos.contract.option_type == "CE" and flags.get("short_cross")) or \
                    (pos.contract.option_type == "PE" and flags.get("cross")):
                self._request_exit("OPPOSITE_CROSS", end)
        self._on_closed_candle(candle, end)
        window_ok = in_window(end, *self._entry_window())
        self.reporter.near_misses(end, self._near_misses(flags, window_ok), f"{self.tag} ")

        if signal is None:
            return
        option_type: OptionType = "CE" if signal.side == "LONG" else "PE"
        signal = self.journal.stamp(signal.model_copy(update={
            "strategy": self.profile.strategy_name,
            "details": self._signal_snapshot(signal, end, option_type)}), self.name)
        self.signals_today += 1
        try:
            self.repos.signals.insert(signal)
        except DatabaseUnavailable:
            pass
        self.reporter.emit("signal", f"{self.tag} {ist_clock(signal.timestamp)}   SIGNAL   {signal.side} "
                                     f"{self.future_symbol} -> buy ATM {'CALL' if option_type == 'CE' else 'PUT'}"
                                     f" — {signal.reason}", signal_id=signal.signal_id, side=signal.side)
        reason = self._entry_block_reason(end, check_window=False)
        if reason is None and self.pending_entry is not None:
            reason = "an entry is already waiting to fill"
        if reason is not None:
            self._skip(signal, reason, end)
            return
        self.pending_entry = PendingEntry(signal=signal, option_type=option_type, known_at=end)

    # ------------------------------------------------------------ entries

    def _entry_block_reason(self, now: datetime, check_window: bool = True) -> str | None:
        t = now.astimezone(IST).time()
        first, last = self._entry_window()
        if self.stopped_reason:
            return f"options track stopped for today: {self.stopped_reason}"
        if self.risk.manual_kill_switch_active():
            return "manual kill switch is ON (system_state.kill_switch)"
        if self.gap_fill is not None:
            return "futures history is still being filled in the background (rate limit)"
        if not self.risk.database_ok():
            return "MongoDB is unavailable: new entries are blocked"
        if not self.risk.loop_ok():
            return LOOP_STALLED_REASON
        if not self.risk.feed_ok():
            return FEED_DOWN_REASON
        if self.executor.position is not None:
            return f"max 1 open options position (holding {self.executor.position.contract.trading_symbol})"
        if self.pending_exit is not None:
            return "an exit is still pending"
        if check_window and not (first <= t <= last):
            return f"outside options entry window {first:%H:%M}-{last:%H:%M} IST (now {t:%H:%M})"
        if self.daily_max_loss is not None and self.executor.daily_pnl() <= -self.daily_max_loss:
            return f"options daily max loss {rupees(self.daily_max_loss)} reached"
        return None

    def _spot_price(self, now: datetime) -> float | None:
        if self.spot is not None and now - ensure_utc(self.spot.timestamp) <= SPOT_MAX_AGE:
            return self.spot.ltp
        if self.spot_fallback is not None:
            try:
                return self.spot_fallback()
            except Exception as exc:
                logger.warning("Options track: index LTP fallback failed: %s", exc)
        return None

    def _try_fill_entry(self, now: datetime) -> None:
        pending = self.pending_entry
        if pending is None or now < pending.known_at:
            return
        reason = self._entry_block_reason(now)
        if reason is not None:
            self._skip(pending.signal, reason, now)
            return
        if now - pending.known_at > PENDING_ENTRY_TIMEOUT:
            why = ("no NIFTY spot price to choose the ATM strike" if pending.contract is None
                   else f"no price for {pending.contract.trading_symbol}")
            self._skip(pending.signal, f"{why} within {int(PENDING_ENTRY_TIMEOUT.total_seconds() // 60)} "
                                       f"minutes of the signal", now)
            return
        # ATM is worked out again on every try, so it is the ATM at the FILL moment.
        spot = self._spot_price(now)
        if spot is not None:
            atm = self.universe.atm_strike(spot)
            pending.contract, pending.spot = self.universe.contract(atm, pending.option_type), spot
            self._refresh_strikes(spot=spot, now=now)
        if pending.contract is None:
            return  # wait for a spot price
        contract = pending.contract
        q = self.quotes.get(contract.token)
        if q is None or ensure_utc(q.timestamp) < pending.known_at:
            return  # wait for the first option tick after the candle closed
        planned = q.ltp
        if q.ask is not None:
            fill, source = q.ask, "best ask"
        else:
            fill = round(planned * (1 + self.settings.options_slippage_pct / 100), 2)
            source = f"LTP + {self.settings.options_slippage_pct:g}% slippage"
        cost = fill * contract.lot_size
        if cost > self.capital:
            self._skip(pending.signal, f"1 lot of {contract.trading_symbol} costs {rupees(cost)}, more "
                                       f"than options capital {rupees(self.capital)}", now)
            return
        at = ensure_utc(q.timestamp)
        precheck, plan = self._pre_entry_check(contract, planned, fill, q, pending, at)
        if precheck is not None:
            self._skip(pending.signal, precheck, now)
            return
        self.pending_entry = None
        pos = self.executor.buy_to_open(
            contract, planned, fill, at, pending.signal, source,
            entry_snapshot=self._fill_snapshot(contract, at, planned, fill, q, spot=pending.spot), plan=plan)
        self._after_entry(pos, at)
        self.journal.entered(pending.signal, at, pos.entry_order_id, contract.trading_symbol)
        time_stop = ist_clock(at + timedelta(minutes=self._time_stop_minutes()))
        stops = self._stops_text(pos)
        self.reporter.emit("entry", (
            f"{self.tag} {ist_clock(at)}   ENTRY    PAPER BUY {contract.trading_symbol} x{pos.quantity} "
            f"(1 lot) @ {fill:.2f} [{source}; planned {planned:.2f}, slippage {fill - planned:+.2f}] "
            f"spot {pending.spot:.2f} -> ATM {contract.strike:g} | {stops}, time stop {time_stop}"),
            symbol=contract.trading_symbol, planned=planned, fill=fill, price=fill,
            direction="BUY", quantity=pos.quantity, stop_loss=pos.stop_loss, target=pos.target,
            at=at, note=f"Spot {pending.spot:.2f} -> ATM {contract.strike:g} {contract.option_type} "
                        f"(1 lot); time stop {time_stop}", **self._entry_alert_details(pos))

    # ------------------------------------------------------------ hooks (options_c2 / options_c4 override them)

    def _entry_window(self) -> tuple[time, time]:
        return self.settings.options_entry_start_time, self.settings.options_entry_end_time

    def _diagnostics(self) -> BatchDiagnostics:
        return BatchDiagnostics()

    def _near_misses(self, flags: dict[str, bool] | None, window_ok: bool) -> list[str]:
        return near_miss_texts(self.future_symbol, flags, window_ok)

    def _pre_entry_check(self, contract: OptionContract, planned: float, fill: float, q: Quote,
                         pending: PendingEntry, at: datetime) -> tuple[str | None, dict[str, Any]]:
        """Last check before the fill: (skip reason or None, plan saved on the position)."""
        return self._worst_case_reason(fill, contract.lot_size * LOTS_PER_TRADE), {}

    def _after_entry(self, pos: OptionPosition, at: datetime) -> None:
        """Called right after a paper entry filled."""

    def _stops_text(self, pos: OptionPosition) -> str:
        return (f"stop {pos.stop_loss:.2f}, target {pos.target:.2f}"
                if pos.stop_loss is not None and pos.target is not None
                else f"NO stop-loss, NO target ({EXPERIMENT_NOTE})")

    def _entry_alert_details(self, pos: OptionPosition) -> dict[str, Any]:
        """Extra details for the entry event (and its Telegram alert)."""
        return {}

    def _time_stop_minutes(self) -> int:
        return self.settings.options_time_stop_min

    def _on_future_tick(self, q: Quote) -> None:
        """Every NIFTY futures tick."""

    def _on_closed_candle(self, candle: Candle, end: datetime) -> None:
        """Every complete 5-minute futures candle, after the opposite-cross check."""

    def _worst_case_reason(self, fill: float, quantity: int) -> str | None:
        """Pre-entry worst-case daily loss check; None = OK. Skipped without a stop or a limit."""
        stop, _ = self.executor.stop_and_target(fill, quantity)
        if stop is None or self.daily_max_loss is None:
            return None
        check = worst_case_check("LONG", fill, stop, quantity, self.executor.realised_pnl_today,
                                 self.daily_max_loss, self.executor.rates, self.settings.options_slippage_pct,
                                 stop_buffer_pct=self.settings.options_sl_slippage_buffer_pct)
        return check.reason() if check.blocked else None

    def _skip(self, signal: Signal, reason: str, at: datetime) -> None:
        if self.pending_entry is not None and self.pending_entry.signal.signal_id == signal.signal_id:
            self.pending_entry = None
        self.journal.skipped(signal, reason, at)
        self.reporter.emit("skipped", f"{self.tag} {ist_clock(at)}   SKIPPED  {signal.side} -> "
                                      f"{'CALL' if signal.side == 'LONG' else 'PUT'} — {reason}",
                           signal_id=signal.signal_id, reason=reason)

    def _drop_pending(self, reason: str) -> None:
        if self.pending_entry is not None:
            self._skip(self.pending_entry.signal, reason, self.pending_entry.known_at)

    # ------------------------------------------------------------ exits

    def _check_exits(self, q: Quote, at: datetime) -> None:
        """Every tick of the held option. First rule that fires wins.
        options_c3 has no stop-loss, target or daily loss rule (they are None)."""
        pos = self.executor.position
        assert pos is not None
        s = self.settings
        reason = None
        if pos.stop_loss is not None and q.ltp <= pos.stop_loss:
            reason = "STOP_LOSS"
        elif pos.target is not None and q.ltp >= pos.target:
            reason = "TARGET"
        elif at >= ensure_utc(pos.entry_time) + timedelta(minutes=s.options_time_stop_min):
            reason = "TIME_STOP"
        elif at.astimezone(IST).time() >= s.options_square_off_time:
            reason = "SQUARE_OFF"
        elif self.pending_exit is not None:
            reason = self.pending_exit[0]
        elif self.daily_max_loss is not None and self.executor.daily_pnl() <= -self.daily_max_loss:
            reason = "DAILY_LOSS"
        if reason is not None:
            self._exit_with_quote(q, at, reason)

    def _clock_exits(self, now: datetime) -> None:
        """Time-based exits when the option is not ticking: use the last known quote."""
        pos = self.executor.position
        if pos is None:
            return
        self._clock_exit_rules(pos, now)
        self._fill_pending_exit(pos, now)

    def _clock_exit_rules(self, pos: OptionPosition, now: datetime) -> None:
        s = self.settings
        if now >= ensure_utc(pos.entry_time) + timedelta(minutes=s.options_time_stop_min):
            self._request_exit("TIME_STOP", now)
        if now.astimezone(IST).time() >= s.options_square_off_time:
            self._request_exit("SQUARE_OFF", now)
        if self.daily_max_loss is not None and self.executor.daily_pnl() <= -self.daily_max_loss:
            self._request_exit("DAILY_LOSS", now)

    def _fill_pending_exit(self, pos: OptionPosition, now: datetime) -> None:
        if self.pending_exit is None:
            return
        reason, since = self.pending_exit
        urgent = reason in self.URGENT_EXITS
        q = self.quotes.get(pos.contract.token)
        if (urgent or now - since >= PENDING_EXIT_WAIT) and q is not None:
            self._exit_with_quote(q, now, reason)
        elif q is None and now - since >= PENDING_EXIT_WAIT:
            self._close(pos.last_price, pos.last_price, now, reason, "last known price (no option quote)")

    def close_now(self, at: datetime, reason: str) -> None:
        """Close the held option at its last known price (used when the track is switched off)."""
        pos = self.executor.position
        if pos is not None:
            self._close(pos.last_price, pos.last_price, ensure_utc(at), reason, "last known price")

    def _request_exit(self, reason: str, at: datetime) -> None:
        if self.executor.position is not None and self.pending_exit is None:
            self.pending_exit = (reason, ensure_utc(at))

    def _exit_with_quote(self, q: Quote, at: datetime, reason: str) -> None:
        planned = q.ltp
        if q.bid is not None:
            fill, source = q.bid, "best bid"
        else:
            fill = round(max(planned * (1 - self.settings.options_slippage_pct / 100), 0.05), 2)
            source = f"LTP - {self.settings.options_slippage_pct:g}% slippage"
        if q.rest:
            source += f"; price source: {REST_SOURCE}"
        self._close(planned, fill, at, reason, source, q)

    def _close(self, planned: float, fill: float, at: datetime, reason: str, source: str,
               q: Quote | None = None) -> None:
        pos = self.executor.position
        assert pos is not None
        trade = self.executor.sell_to_close(
            pos.contract.trading_symbol, planned, fill, at, reason, source,
            exit_snapshot=self._fill_snapshot(pos.contract, at, planned, fill, q))
        self.pending_exit = None
        self.reporter.emit("exit", (
            f"{self.tag} {ist_clock(at)}   EXIT     PAPER SELL {trade.symbol} {reason} @ {fill:.2f} "
            f"[{source}; planned {planned:.2f}] — gross {rupees(trade.gross_pnl, True)}, charges "
            f"{rupees(trade.charges)}, net {rupees(trade.net_pnl, True)} | options P&L today "
            f"{rupees(self.executor.realised_pnl_today, True)}"), symbol=trade.symbol, reason=reason,
            net_pnl=trade.net_pnl, price=fill, quantity=trade.quantity, gross_pnl=trade.gross_pnl,
            charges=trade.charges, at=at)
        self._refresh_strikes(now=at)
        if self.daily_max_loss is None:
            return  # options_c3: no daily limit
        if reason == "DAILY_LOSS" or self.executor.realised_pnl_today <= -self.daily_max_loss:
            self._stop_for_day(f"loss {rupees(self.executor.realised_pnl_today, True)} after charges", at)

    def _stop_for_day(self, reason: str, at: datetime) -> None:
        if self.stopped_reason:
            return
        self.stopped_reason = reason
        self._drop_pending("options daily max loss reached")
        try:
            self.repos.system_state.set(self.profile.daily_stop_key, {"trade_date": ist_today(at).isoformat(),
                                                         "reason": reason})
        except DatabaseUnavailable:
            pass
        self.reporter.warning(f"{self.tag} daily max loss {rupees(self.daily_max_loss or 0)} "
                              f"reached ({reason}): options track stopped for today. Equity is not affected.")

    # ------------------------------------------------------------ journal snapshots (observation only)

    def _signal_snapshot(self, signal: Signal, end: datetime, option_type: str) -> dict[str, Any]:
        spot = self.spot
        try:
            atm = self.universe.atm_strike(spot.ltp) if spot is not None else None
        except Exception:
            atm = None
        return {**signal_snapshot(end, spot.ltp if spot else None, spot.timestamp if spot else None,
                                  signal.price, self.last_future.ltp if self.last_future else None,
                                  atm, option_type), EXPIRY_DAY: self.universe.expiry_day}

    def _fill_snapshot(self, contract: OptionContract, at: datetime, planned: float, fill: float,
                       q: Quote | None, spot: float | None = None) -> dict[str, Any]:
        spot_at = self.spot.timestamp if self.spot is not None else None
        if spot is None and self.spot is not None:
            spot = self.spot.ltp
        elif spot is not None and (self.spot is None or self.spot.ltp != spot):
            spot_at = at  # came from the read-only LTP fallback just now, not the feed
        fut = self.last_future
        return {**market_snapshot(contract, at, planned, fill, q.bid if q else None, q.ask if q else None,
                                  spot, spot_at, fut.ltp if fut else None, fut.timestamp if fut else None,
                                  self.settings.options_risk_free_rate_pct), EXPIRY_DAY: self.universe.expiry_day}

    # ------------------------------------------------------------ subscriptions

    @property
    def subscribed_atm(self) -> float | None:
        return self.strikes.atm

    @property
    def subscribed_tokens(self) -> list[str]:
        return self.strikes.tokens

    def _refresh_strikes(self, spot: float | None = None, force: bool = False,
                         now: datetime | None = None) -> None:
        """Keep the SHARED strike set (ATM +/- N, with hysteresis, at most one ATM move per
        minute) around spot; the held option and the option being bought are added at once."""
        needed = []
        if self.executor.position is not None:
            needed.append(self.executor.position.contract.token)
        pending = self.pending_entry
        if pending is not None and pending.contract is not None:
            needed.append(pending.contract.token)
        self.strikes.require(self.name, needed)
        price = spot if spot is not None else (self.spot.ltp if self.spot else None)
        self.strikes.update(price, now=now, force=force)

    # ------------------------------------------------------------ helpers

    def status(self) -> dict[str, Any]:
        pos = self.executor.position
        return {"position": pos.contract.trading_symbol if pos else None,
                "entries_today": self.executor.trades_today,
                "pnl_today": round(self.executor.realised_pnl_today, 2),
                "stopped": self.stopped_reason, "atm": self.subscribed_atm,
                "future": self.future_symbol, "expiry": self.universe.expiry.isoformat(),
                "experiment": self.profile.experiment}

    def _status_suffix(self) -> str:
        pos = self.executor.position
        if pos is not None:
            return f" | holding {pos.contract.trading_symbol} (last {pos.last_price:.2f})"
        return f" | stopped: {self.stopped_reason}" if self.stopped_reason else ""

    def _get_state(self, key: str) -> Any:
        try:
            return self.repos.system_state.get(key)
        except DatabaseUnavailable:
            return None

    @staticmethod
    def _tidy(frame: pd.DataFrame) -> pd.DataFrame:
        frame = frame.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
        frame = frame.astype({"open": "float64", "high": "float64", "low": "float64",
                              "close": "float64", "volume": "int64"})
        return frame.tail(HISTORY_BARS).reset_index(drop=True)
