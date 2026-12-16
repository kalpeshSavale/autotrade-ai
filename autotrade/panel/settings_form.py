"""Which settings the control panel shows, in which group, with what label and help.

Every non-secret setting appears in exactly ONE group (a test checks this), or
in DISPLAY_ONLY (shown, but changed only by editing config/settings.json by hand:
changing them from the panel itself could lock you out of the panel).
Ranges (min/max) come from the Settings model itself, so the form and the bot
always agree; the final check before saving is the Settings model.
"""

from __future__ import annotations

import typing
from datetime import time

from annotated_types import Ge, Gt, Le, Lt
from pydantic import BaseModel

from autotrade.config import Settings

STRATEGY_GROUP = "strategy"


class FieldSpec(BaseModel):
    name: str
    label: str
    help: str
    kind: str  # bool, int, float, time, text, choice
    min: float | None = None
    max: float | None = None
    choices: list[str] = []


class Group(BaseModel):
    key: str
    title: str
    intro: str = ""
    fields: list[str]


# name -> (label, help). Help is one or two plain sentences.
LABELS: dict[str, tuple[str, str]] = {
    # equity_a
    "paper_capital": ("Capital (Rs)", "Pretend money for the equity track. All open positions together never use more."),
    "risk_per_trade_pct": ("Risk per trade (%)", "How much of the capital one trade may lose at its stop-loss. 1.0 = 1%."),
    "stop_loss_pct": ("Stop-loss (%)", "Exit when the price moves this % against the trade."),
    "target_pct": ("Target (%)", "Exit with profit when the price moves this % in favour."),
    "max_open_positions": ("Max open positions", "At most this many stocks held at the same time."),
    "max_trades_per_day": ("Max trades per day", "No new entries after this many trades in one day."),
    "entry_start_time": ("Entries from (IST)", "No new entries before this time."),
    "entry_end_time": ("Entries until (IST)", "No new entries after this time. Must be before square-off."),
    "square_off_time": ("Square-off (IST)", "Every open equity position is closed at this time."),
    "daily_loss_limit_pct": ("Daily loss limit (% of capital)", "After this loss in one day the kill switch stops new equity entries. An entry is also skipped if it and all open positions hitting their stops could pass this limit."),
    "paper_slippage_pct": ("Paper slippage (%)", "Equity track: each simulated fill (entry AND exit) is this much worse than the market price. 0.05 = realistic for NIFTY 50 stocks; 0.5 would cost about 1% per trade."),
    # options_c
    "options_track_enabled": ("Options track C on", "Turn the NIFTY options paper track (with stop-loss) on or off."),
    "options_capital": ("Capital (Rs)", "Pretend money for options track C (separate from equity)."),
    "options_sl_rupees": ("Stop-loss per lot (Rs)", "Premium stop-loss in rupees for one lot."),
    "options_target_multiple": ("Target = stop x", "Target profit as a multiple of the stop-loss (2.5 x Rs 250 = Rs 625)."),
    "options_time_stop_min": ("Time stop (minutes)", "Exit a trade after this many minutes. Also used by the c3 experiment."),
    "options_daily_max_loss": ("Daily max loss (Rs)", "After this loss (after charges) track C takes no new trades today."),
    "options_entry_start_time": ("Entries from (IST)", "No new option entries before this time (also for c3)."),
    "options_entry_end_time": ("Entries until (IST)", "No new option entries after this time (also for c3)."),
    "options_square_off_time": ("Square-off (IST)", "All option positions are closed at this time (also for c3)."),
    "options_slippage_pct": ("Slippage without bid/ask (%)", "Used only when no bid/ask prices are available: LTP +/- this %."),
    "options_sl_slippage_buffer_pct": ("Stop slippage margin (% of stop)", "The pre-entry worst-case check adds this margin for a stop that fills worse (20 = Rs 50 on Rs 250)."),
    # options_c3
    "options_c3_enabled": ("Experiment c3 on", "EXPERIMENT without stop-loss, target or daily limit. Paper only; never a basis for live rules."),
    "options_c3_capital": ("Capital (Rs)", "Pretend money for the c3 experiment."),
    # options_c2
    "options_c2_enabled": ("Track c2 on", "NIFTY options paper track with an automatic ATR stop and a trailing target."),
    "options_c2_capital": ("Capital (Rs)", "Pretend money for track c2 (separate from equity, C and c3)."),
    "options_c2_atr_mult": ("Stop = ATR x", "Futures stop distance as a multiple of ATR(14) on 5-min futures candles."),
    "options_c2_min_stop_pts": ("Min stop (futures pts)", "The futures stop is never closer than this."),
    "options_c2_max_stop_pts": ("Max stop (futures pts)", "The futures stop is never further than this."),
    "options_c2_max_loss_rupees": ("Hard cap per lot (Rs)", "Exit at once when the premium loss reaches this."),
    "options_c2_breakeven_at_r": ("Breakeven at (x R)", "When the gain reaches this many R, the stop moves to breakeven + charges."),
    "options_c2_trail_lock_pct": ("Trail: keep % of peak gain", "After breakeven the stop keeps this % of the best gain so far."),
    "options_c2_time_stop_min": ("Time stop (minutes)", "After this many minutes ..."),
    "options_c2_time_stop_min_r": ("... exit if gain below (x R)", "... the trade exits only while its gain is below this many R."),
    "options_c2_daily_max_loss": ("Daily max loss (Rs)", "After this loss (after charges) c2 takes no new trades today."),
    "options_c2_max_trades_per_day": ("Max trades per day", "No new c2 entries after this many trades in one day."),
    "options_c2_sl_slippage_buffer_pct": ("Stop slippage margin (% of R)", "The pre-entry worst-case check adds this margin to R."),
    # options_c4
    "options_c4_enabled": ("Track c4 on", "NIFTY options paper track: trend continuation entries, stop and trailing like c2."),
    "options_c4_capital": ("Capital (Rs)", "Pretend money for track c4 (separate from all other tracks)."),
    "options_c4_trend_candles": ("Trend: closed candles", "EMA 9 must be on the trend side of EMA 21 for at least this many closed 5-min candles."),
    "options_c4_pullback_candles": ("Pullback: look back (candles)", "The price must have touched EMA 9 in the last N candles (the signal candle counts too)."),
    "options_c4_pullback_pct": ("Pullback: distance (%)", "Coming this close to EMA 9 counts as a touch. 0.05 means 0.05%."),
    "options_c4_rsi_long_min": ("RSI for CALLs: from", "Lowest RSI for a long (CALL) entry."),
    "options_c4_rsi_long_max": ("RSI for CALLs: to", "Highest RSI for a long (CALL) entry."),
    "options_c4_rsi_short_min": ("RSI for PUTs: from", "Lowest RSI for a short (PUT) entry."),
    "options_c4_rsi_short_max": ("RSI for PUTs: to", "Highest RSI for a short (PUT) entry."),
    "options_c4_volume_multiplier": ("Volume at least (x average)", "Candle volume compared with the average of the 20 candles before it."),
    "options_c4_entry_start_time": ("Entries from (IST)", "No new c4 entries before this time."),
    "options_c4_entry_end_time": ("Entries until (IST)", "No new c4 entries after this time."),
    "options_c4_cooldown_candles": ("Wait after an exit (candles)", "Full 5-min candles to wait after a c4 exit before the next entry."),
    "c4_expiry_day_mode": ("On an expiry day", "next_expiry = buy the NEXT weekly expiry; same = buy the contract that expires today; skip = no new c4 trades that day."),
    "options_c4_atr_mult": ("Stop = ATR x", "Futures stop distance as a multiple of ATR(14) on 5-min futures candles."),
    "options_c4_min_stop_pts": ("Min stop (futures pts)", "The futures stop is never closer than this."),
    "options_c4_max_stop_pts": ("Max stop (futures pts)", "The futures stop is never further than this."),
    "options_c4_max_loss_rupees": ("Hard cap per lot (Rs)", "Exit at once when the premium loss reaches this."),
    "options_c4_breakeven_at_r": ("Breakeven at (x R)", "When the gain reaches this many R, the stop moves to breakeven + charges."),
    "options_c4_trail_lock_pct": ("Trail: keep % of peak gain", "After breakeven the stop keeps this % of the best gain so far."),
    "options_c4_time_stop_min": ("Time stop (minutes)", "After this many minutes ..."),
    "options_c4_time_stop_min_r": ("... exit if gain below (x R)", "... the trade exits only while its gain is below this many R."),
    "options_c4_daily_max_loss": ("Daily max loss (Rs)", "After this loss (after charges) c4 takes no new trades today."),
    "options_c4_max_trades_per_day": ("Max trades per day", "No new c4 entries after this many trades in one day."),
    "options_c4_sl_slippage_buffer_pct": ("Stop slippage margin (% of R)", "The pre-entry worst-case check adds this margin to R."),
    # alerts
    "alerts_enabled": ("Telegram alerts on", "Master switch. Off = no Telegram messages at all (trading is not affected)."),
    "alerts_trades": ("Message for every trade", "A Telegram message for every paper entry and exit."),
    # charges
    "brokerage_pct": ("Equity brokerage (% of order)", "Brokerage as % of the order value, within the min/max below."),
    "brokerage_max_per_order": ("Equity brokerage max (Rs/order)", "Brokerage is never more than this per order."),
    "brokerage_min_per_order": ("Equity brokerage min (Rs/order)", "Brokerage is never less than this per order."),
    "stt_sell_pct": ("Equity STT, sell side (%)", "Securities Transaction Tax on the sell side."),
    "exchange_txn_pct": ("Equity exchange charge (%)", "NSE transaction charge, both sides."),
    "sebi_fee_per_crore": ("Equity SEBI fee (Rs/crore)", "SEBI fee per Rs 1 crore of turnover."),
    "stamp_duty_buy_pct": ("Equity stamp duty, buy (%)", "Stamp duty on the buy side."),
    "gst_pct": ("Equity GST (%)", "GST on brokerage + exchange charge + SEBI fee."),
    "options_brokerage_per_order": ("Options brokerage (Rs/order)", "Flat brokerage per option order."),
    "options_stt_sell_pct": ("Options STT, sell (%)", "STT on premium, sell side (0.15% from 1 April 2026)."),
    "options_exchange_txn_pct": ("Options exchange charge (%)", "Exchange transaction charge on premium, both sides."),
    "options_sebi_fee_per_crore": ("Options SEBI fee (Rs/crore)", "SEBI fee per Rs 1 crore of premium turnover."),
    "options_stamp_duty_buy_pct": ("Options stamp duty, buy (%)", "Stamp duty on premium, buy side."),
    "options_gst_pct": ("Options GST (%)", "GST on brokerage + exchange charge + SEBI fee."),
    "options_charges_verified": ("Options charges verified", "Tick after checking the option charges with Angel One; removes the start-up warning."),
    # advanced
    "history_requests_per_second": ("History requests / second", "Angel One candle downloads per second (max 3)."),
    "history_requests_per_minute": ("History requests / minute", "Angel One candle downloads per minute (max 180)."),
    "history_rate_limit_pause_seconds": ("Rate-limit pause (s)", "After 'exceeding access rate' ALL candle downloads pause this long."),
    "history_resume_interval_seconds": ("Slow resume interval (s)", "After the pause: at most one request every this many seconds ..."),
    "history_resume_window_seconds": ("Slow resume window (s)", "... for this long."),
    "catch_up_background_under_minutes": ("Gentle catch-up under (min)", "Mid-day gaps shorter than this are filled one symbol at a time in the background."),
    "broker_timeout_seconds": ("Angel One time limit (s)", "Every Angel One call gives up after this many seconds."),
    "mongodb_server_selection_timeout_ms": ("MongoDB server selection (ms)", "How long to look for a MongoDB server."),
    "mongodb_connect_timeout_ms": ("MongoDB connect (ms)", "Time limit for opening a MongoDB connection."),
    "mongodb_socket_timeout_ms": ("MongoDB socket (ms)", "Time limit for one MongoDB answer."),
    "stall_alert_seconds": ("Stall alert after (s)", "Main loop without progress this long: thread dump, alert, new entries blocked."),
    "stall_exit_minutes": ("Stall exit after (min)", "... and after this many minutes the trader exits to be restarted (0 = never)."),
    "options_strikes_each_side": ("Strikes each side of ATM", "Option strikes watched on each side of the at-the-money strike."),
    "options_futures_roll_days": ("Futures roll (trading days)", "Switch to next month's NIFTY futures this many trading days before expiry."),
    "options_underlying": ("Options underlying", "Index the options are on."),
    "options_risk_free_rate_pct": ("Risk-free rate (%)", "Only for the estimated implied volatility in the journal. Never affects trading."),
    "log_level": ("Log level", "How much detail goes to the log file."),
    "display_timezone": ("Display time zone", "Times on screen. MongoDB always stores UTC."),
    "mongodb_db": ("MongoDB database name", "The database the bot writes to. Changing it starts with an empty journal."),
    # strategy
    "strategy_ema_fast": ("Fast EMA period", "Fast exponential moving average (candles)."),
    "strategy_ema_slow": ("Slow EMA period", "Slow exponential moving average (candles)."),
    "strategy_rsi_period": ("RSI period", "Candles used for the RSI."),
    "strategy_volume_avg_period": ("Volume average period", "Candles used for the average volume."),
    "strategy_rsi_long_min": ("RSI long min", "Longs only when the RSI is at least this ..."),
    "strategy_rsi_long_max": ("RSI long max", "... and at most this."),
    "strategy_rsi_short_min": ("RSI short min", "Shorts only when the RSI is at least this ..."),
    "strategy_rsi_short_max": ("RSI short max", "... and at most this."),
    "strategy_volume_multiplier": ("Volume multiplier", "Volume must be this many times its average."),
    "strategy_warmup_bars": ("Warm-up candles", "Candles needed before the first signal."),
    "allow_short": ("Allow short trades", "Allow sell-first paper trades (equity)."),
    # display only
    "panel_host": ("Panel address", "auto = this computer + its Tailscale address (needs PANEL_PASSWORD); 127.0.0.1 = this computer only."),
    "panel_port": ("Panel port", "Port of the panel (default 8501)."),
    "panel_remember_days": ("Remember a device (days)", "How long \"Remember this device\" skips the panel password (1 to 90)."),
    "bot_control_backend": ("Bot control", "systemd (Linux server), local (Windows) or auto."),
    "bot_service_name": ("systemd service", "Name of the bot's systemd service."),
    "bot_systemd_use_sudo": ("Use sudo for systemctl", "The panel calls 'sudo -n systemctl ...' (see deploy/README.md)."),
}

GROUPS: list[Group] = [
    Group(key="equity_a", title="Equity track (equity_a)", fields=[
        "paper_capital", "risk_per_trade_pct", "stop_loss_pct", "target_pct", "max_open_positions",
        "max_trades_per_day", "entry_start_time", "entry_end_time", "square_off_time",
        "daily_loss_limit_pct", "paper_slippage_pct"]),
    Group(key="options_c", title="Options track C (options_c)", fields=[
        "options_track_enabled", "options_capital", "options_sl_rupees", "options_target_multiple",
        "options_time_stop_min", "options_daily_max_loss", "options_entry_start_time",
        "options_entry_end_time", "options_square_off_time", "options_slippage_pct",
        "options_sl_slippage_buffer_pct"]),
    Group(key="options_c3", title="Options EXPERIMENT c3 (no stop-loss)", intro=(
        "options_c3 is an owner-approved PAPER-ONLY experiment: same signals, entry window, "
        "time stop and fills as track C, but no premium stop-loss, no target and no daily loss "
        "limit. Its rules cannot be changed here. Never use its results for live trading rules "
        "without a separate review."), fields=["options_c3_enabled", "options_c3_capital"]),
    Group(key="options_c2", title="Options track c2 (ATR stop + trailing)", intro=(
        "Paper only. Same signals, entry window, 1 lot, fills and charges as track C, but an automatic "
        "stop from the NIFTY futures ATR (or a close beyond the signal candle), a premium hard cap, and a "
        "trailing stop instead of a fixed target. R = the estimated premium loss at the futures stop."),
        fields=["options_c2_enabled", "options_c2_capital", "options_c2_atr_mult", "options_c2_min_stop_pts",
                "options_c2_max_stop_pts", "options_c2_max_loss_rupees", "options_c2_breakeven_at_r",
                "options_c2_trail_lock_pct", "options_c2_time_stop_min", "options_c2_time_stop_min_r",
                "options_c2_daily_max_loss", "options_c2_max_trades_per_day",
                "options_c2_sl_slippage_buffer_pct"]),
    Group(key="options_c4", title="Options track c4 (trend continuation)", intro=(
        "Paper only. Buys an ATM CALL / PUT when a running trend pulls back to EMA 9 and then continues: "
        "no fresh EMA cross is needed. At most 1 entry per trend leg (until the EMAs cross again). "
        "1 lot, fills, charges and exits work like track c2, with these own numbers."),
        fields=["options_c4_enabled", "options_c4_capital", "options_c4_trend_candles",
                "options_c4_pullback_candles", "options_c4_pullback_pct", "options_c4_rsi_long_min",
                "options_c4_rsi_long_max", "options_c4_rsi_short_min", "options_c4_rsi_short_max",
                "options_c4_volume_multiplier", "options_c4_entry_start_time", "options_c4_entry_end_time",
                "options_c4_max_trades_per_day", "options_c4_cooldown_candles", "c4_expiry_day_mode",
                "options_c4_atr_mult", "options_c4_min_stop_pts", "options_c4_max_stop_pts",
                "options_c4_max_loss_rupees", "options_c4_breakeven_at_r", "options_c4_trail_lock_pct",
                "options_c4_time_stop_min", "options_c4_time_stop_min_r", "options_c4_daily_max_loss",
                "options_c4_sl_slippage_buffer_pct"]),
    Group(key="alerts", title="Alerts (Telegram)", fields=["alerts_enabled", "alerts_trades"]),
    Group(key="charges", title="Charges", fields=[
        "brokerage_pct", "brokerage_max_per_order", "brokerage_min_per_order", "stt_sell_pct",
        "exchange_txn_pct", "sebi_fee_per_crore", "stamp_duty_buy_pct", "gst_pct",
        "options_brokerage_per_order", "options_stt_sell_pct", "options_exchange_txn_pct",
        "options_sebi_fee_per_crore", "options_stamp_duty_buy_pct", "options_gst_pct",
        "options_charges_verified"]),
    Group(key="advanced", title="Data, time limits and stall handling", fields=[
        "history_requests_per_second", "history_requests_per_minute", "history_rate_limit_pause_seconds",
        "history_resume_interval_seconds", "history_resume_window_seconds",
        "catch_up_background_under_minutes", "broker_timeout_seconds",
        "mongodb_server_selection_timeout_ms", "mongodb_connect_timeout_ms", "mongodb_socket_timeout_ms",
        "stall_alert_seconds", "stall_exit_minutes", "options_strikes_each_side",
        "options_futures_roll_days", "options_underlying", "options_risk_free_rate_pct",
        "log_level", "display_timezone", "mongodb_db"]),
    Group(key=STRATEGY_GROUP, title="Strategy (EMA / RSI / volume)", intro=(
        "Read-only unless you tick 'Edit strategy'. Any change here creates a NEW strategy "
        "version in the trade journal at the next start."), fields=[
        "strategy_ema_fast", "strategy_ema_slow", "strategy_rsi_period", "strategy_volume_avg_period",
        "strategy_rsi_long_min", "strategy_rsi_long_max", "strategy_rsi_short_min",
        "strategy_rsi_short_max", "strategy_volume_multiplier", "strategy_warmup_bars", "allow_short"]),
]

DISPLAY_ONLY = ["panel_host", "panel_port", "panel_remember_days", "bot_control_backend", "bot_service_name",
                "bot_systemd_use_sudo"]
STRATEGY_FIELDS = next(g.fields for g in GROUPS if g.key == STRATEGY_GROUP)


def group(key: str) -> Group:
    return next(g for g in GROUPS if g.key == key)


def field_spec(name: str) -> FieldSpec:
    info = Settings.model_fields[name]
    label, help_text = LABELS.get(name, (name, ""))
    annotation = info.annotation
    spec = FieldSpec(name=name, label=label, help=help_text, kind="text")
    if annotation is bool:
        spec.kind = "bool"
    elif annotation is int:
        spec.kind = "int"
    elif annotation is float:
        spec.kind = "float"
    elif annotation is time:
        spec.kind = "time"
    elif typing.get_origin(annotation) is typing.Literal:
        spec.kind, spec.choices = "choice", [str(c) for c in typing.get_args(annotation)]
    for rule in info.metadata:
        if isinstance(rule, Ge):
            spec.min = float(rule.ge)
        elif isinstance(rule, Le):
            spec.max = float(rule.le)
        elif isinstance(rule, (Gt, Lt)):
            pass  # strict limits: checked by the Settings model when saving
    return spec


def range_text(spec: FieldSpec) -> str:
    def num(v: float) -> str:
        return f"{v:g}"
    if spec.min is not None and spec.max is not None:
        return f"allowed {num(spec.min)} to {num(spec.max)}"
    if spec.min is not None:
        return f"at least {num(spec.min)}"
    if spec.max is not None:
        return f"at most {num(spec.max)}"
    return ""
