"""The "effective settings" block printed when the paper trader starts.

It shows the values the bot will REALLY use (after reading .env and filling
in defaults), so a typo in .env is visible at once. It never shows secrets:
only whether each secret is set.

It also lists names in .env that the bot does not recognise. In the first
live session CAPITAL=20000 was silently ignored this way; now such a line
would be printed as a warning (names only, never values).
"""

from __future__ import annotations

from pathlib import Path

from dotenv import dotenv_values

from autotrade.config import ENV_ALIASES, Settings

SECRET_FIELDS = ("angel_api_key", "angel_client_code", "angel_pin", "angel_totp_secret", "mongodb_uri")


def known_env_names() -> set[str]:
    names = {name.upper() for name in Settings.model_fields}
    for aliases in ENV_ALIASES.values():
        names.update(a.upper() for a in aliases)
    return names


def unknown_env_keys(env_path: Path = Path(".env")) -> list[str]:
    """Names in .env that no setting reads (values are never read out or shown)."""
    if not env_path.exists():
        return []
    keys = {k.strip().upper() for k in dotenv_values(env_path).keys() if k}
    return sorted(keys - known_env_names())


def _rupees(value: float) -> str:
    return f"Rs {value:,.0f}" if float(value).is_integer() else f"Rs {value:,.2f}"


def format_settings_summary(settings: Settings, unknown_keys: list[str] | None = None,
                            move_keys: list[str] | None = None) -> str:
    s = settings
    risk_rupees = s.paper_capital * s.risk_per_trade_pct / 100
    per_position = s.paper_capital / s.max_open_positions
    loss_limit = s.paper_capital * s.daily_loss_limit_pct / 100
    present = [name.upper() for name in SECRET_FIELDS if getattr(s, name)]
    missing = [name.upper() for name in SECRET_FIELDS if not getattr(s, name)]
    lines = [
        "EFFECTIVE SETTINGS (config/settings.json > .env > defaults)",
        f"  Mode               : {s.execution_mode.upper()} (simulation only, no real orders)",
        f"  Capital            : {_rupees(s.paper_capital)}",
        f"  Risk per trade     : {s.risk_per_trade_pct:g}% = {_rupees(risk_rupees)}",
        f"  Stop-loss / target : {s.stop_loss_pct:g}% / {s.target_pct:g}%",
        f"  Max open positions : {s.max_open_positions} (at most {_rupees(per_position)} each; "
        f"all together at most {_rupees(s.paper_capital)})",
        f"  Max trades per day : {s.max_trades_per_day}",
        f"  Daily loss limit   : {s.daily_loss_limit_pct:g}% = {_rupees(loss_limit)}",
        f"  Entry window (IST) : {s.entry_start_time:%H:%M}-{s.entry_end_time:%H:%M}, "
        f"square-off {s.square_off_time:%H:%M}",
        f"  Short selling      : {'ON' if s.allow_short else 'OFF'}",
        f"  Paper slippage     : {s.paper_slippage_pct:g}% per fill",
        f"  Strategy           : EMA {s.strategy_ema_fast}/{s.strategy_ema_slow}, "
        f"RSI {s.strategy_rsi_period} long {s.strategy_rsi_long_min:g}-{s.strategy_rsi_long_max:g}, "
        f"volume > {s.strategy_volume_multiplier:g}x avg({s.strategy_volume_avg_period})",
        f"  History API limit  : {s.history_requests_per_second}/second, "
        f"{s.history_requests_per_minute}/minute",
        f"  MongoDB database   : {s.mongodb_db}",
        f"  Secrets in .env    : {', '.join(present) or 'none'} set"
        + (f"; MISSING: {', '.join(missing)}" if missing else ""),
    ]
    lines.append(format_alerts_line(s))
    lines += format_options_summary(s)
    lines += format_options_c2_summary(s)
    lines += format_options_c3_summary(s)
    lines += format_options_c4_summary(s)
    for key in unknown_keys or []:
        lines.append(f"  WARNING: .env has '{key}', which the bot does not use (check the spelling)")
    if move_keys:
        lines.append(f"  NOTE: move to config/settings.json (control panel > Settings): "
                     f"{', '.join(k.upper() for k in move_keys)} are still set in .env")
    return "\n".join(lines)


def format_alerts_line(settings: Settings) -> str:
    """Whether Telegram alerts are on. Never shows the token or the chat id."""
    from autotrade.alerts.telegram import alerts_configured

    if not alerts_configured(settings):
        return ("  Telegram alerts    : OFF (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env; "
                "scripts\\telegram_setup.py helps)")
    return (f"  Telegram alerts    : ON (bot token and chat id set; entry/exit messages "
            f"{'ON' if settings.alerts_trades else 'OFF'})")


CHARGES_PAGE_HINT = ("Check Angel One's official charges page (angelone.in -> Pricing / "
                     "'Brokerage charges', the F&O OPTIONS column) and NSE's current "
                     "transaction-charge rate, then set OPTIONS_CHARGES_VERIFIED=true in .env.")


def options_charges_warning(settings: Settings) -> str | None:
    """Startup warning while the options charges have not been checked by a person."""
    any_options = (settings.options_track_enabled or settings.options_c2_enabled or settings.options_c3_enabled
                   or settings.options_c4_enabled)
    if not any_options or settings.options_charges_verified:
        return None
    return ("WARNING: OPTIONS CHARGES ARE UNVERIFIED — options P&L may be off. " + CHARGES_PAGE_HINT)


def format_options_summary(settings: Settings) -> list[str]:
    s = settings
    if not s.options_track_enabled:
        return ["  Options track (C)  : OFF (set OPTIONS_TRACK_ENABLED=true for a paper dry run)"]
    stop = s.options_sl_rupees
    lines = [
        "  --- OPTIONS PAPER TRACK (C): NIFTY, BUY-ONLY, 1 lot, paper ---",
        f"  Options capital    : {_rupees(s.options_capital)} (separate from equity)",
        f"  Underlying         : {s.options_underlying} futures signal -> ATM CALL (long) / PUT (short)",
        f"  Stop / target      : {_rupees(stop)} per lot / {_rupees(stop * s.options_target_multiple)} "
        f"per lot ({s.options_target_multiple:g}x)",
        f"  Time stop          : {s.options_time_stop_min} minutes",
        f"  Daily max loss     : {_rupees(s.options_daily_max_loss)} (after charges), then stop for the day",
        f"  Entry window (IST) : {s.options_entry_start_time:%H:%M}-{s.options_entry_end_time:%H:%M}, "
        f"forced exit {s.options_square_off_time:%H:%M}",
        f"  Strikes subscribed : ATM +/- {s.options_strikes_each_side}; futures roll "
        f"{s.options_futures_roll_days} trading days before expiry",
        f"  Fill slippage      : {s.options_slippage_pct:g}% (only when no bid/ask is available)",
        f"  Options charges    : brokerage {_rupees(s.options_brokerage_per_order)}/order, STT "
        f"{s.options_stt_sell_pct:g}% sell, exchange {s.options_exchange_txn_pct:g}%, stamp "
        f"{s.options_stamp_duty_buy_pct:g}% buy, GST {s.options_gst_pct:g}% — "
        f"{'verified' if s.options_charges_verified else 'UNVERIFIED'}",
    ]
    warning = options_charges_warning(s)
    if warning:
        lines.append(f"  {warning}")
    return lines


def format_options_c2_summary(settings: Settings) -> list[str]:
    """The options_c2 block (automatic ATR stop + trailing target)."""
    s = settings
    if not s.options_c2_enabled:
        return ["  Options C2         : OFF (OPTIONS_C2_ENABLED=true runs the ATR-stop + trailing paper track)"]
    lines = [
        "  --- OPTIONS C2: automatic ATR stop + trailing target, paper only ---",
        f"  C2 capital         : {_rupees(s.options_c2_capital)} (separate from equity, C and C3)",
        "  C2 signals         : the same NIFTY futures signals as Track C -> ATM CALL / PUT, 1 lot, BUY-ONLY",
        f"  C2 stop            : futures ATR(14, 5-min) x {s.options_c2_atr_mult:g}, kept within "
        f"{s.options_c2_min_stop_pts:g}-{s.options_c2_max_stop_pts:g} pts, or a close beyond the signal candle",
        f"  C2 hard cap        : premium loss {_rupees(s.options_c2_max_loss_rupees)} per lot",
        f"  C2 trailing        : breakeven + charges at {s.options_c2_breakeven_at_r:g}R, then keep "
        f"{s.options_c2_trail_lock_pct:g}% of the peak gain; no fixed target",
        f"  C2 time stop       : after {s.options_c2_time_stop_min} minutes, only if the gain is below "
        f"{s.options_c2_time_stop_min_r:g}R",
        f"  C2 daily limits    : max loss {_rupees(s.options_c2_daily_max_loss)} (after charges, with the "
        f"pre-entry check), max {s.options_c2_max_trades_per_day} trades",
        f"  C2 entry window    : {s.options_entry_start_time:%H:%M}-{s.options_entry_end_time:%H:%M} IST; "
        f"forced exit {s.options_square_off_time:%H:%M}; same fills and charges as Track C",
    ]
    if not s.options_track_enabled:
        warning = options_charges_warning(s)
        if warning:
            lines.append(f"  {warning}")
    return lines


def format_options_c3_summary(settings: Settings) -> list[str]:
    """The options_c3 EXPERIMENT block (no stop-loss, no daily limit)."""
    s = settings
    if not s.options_c3_enabled:
        return ["  Options C3 (EXPERIMENT): OFF (OPTIONS_C3_ENABLED=true runs the no-stop-loss paper "
                "experiment)"]
    lines = [
        "  --- OPTIONS C3 — EXPERIMENT: no stop-loss, no daily limit, paper only ---",
        f"  C3 capital         : {_rupees(s.options_c3_capital)} (separate from equity and Track C)",
        "  C3 signals         : the same NIFTY futures signals as Track C -> ATM CALL / PUT, 1 lot, BUY-ONLY",
        "  C3 stop / target   : NONE (no premium stop-loss, no target)",
        "  C3 daily max loss  : NONE (the track never stops for a loss)",
        f"  C3 exits           : opposite EMA cross, time stop {s.options_time_stop_min} minutes, "
        f"forced exit {s.options_square_off_time:%H:%M}, manual kill switch",
        f"  C3 entry window    : {s.options_entry_start_time:%H:%M}-{s.options_entry_end_time:%H:%M} IST; "
        "same fills and charges as Track C",
        "  C3 is an approved PAPER experiment; never use it for live trading rules without a review.",
    ]
    if not (s.options_track_enabled or s.options_c2_enabled):
        warning = options_charges_warning(s)
        if warning:
            lines.append(f"  {warning}")
    return lines


def format_options_c4_summary(settings: Settings) -> list[str]:
    """The options_c4 block (trend continuation entries, options_c2 exits)."""
    s = settings
    if not s.options_c4_enabled:
        return ["  Options C4         : OFF (OPTIONS_C4_ENABLED=true runs the trend continuation paper track)"]
    lines = [
        "  --- OPTIONS C4: trend continuation entries, stop and trailing like C2, paper only ---",
        f"  C4 capital         : {_rupees(s.options_c4_capital)} (separate from all other tracks)",
        f"  C4 trend           : EMA {s.strategy_ema_fast}/{s.strategy_ema_slow} in trend for "
        f"{s.options_c4_trend_candles} closed candles, close on the trend side of VWAP",
        f"  C4 trigger         : EMA {s.strategy_ema_fast} touched (or within {s.options_c4_pullback_pct:g}%) in the "
        f"last {s.options_c4_pullback_candles} candles, then a close beyond the previous candle",
        f"  C4 filters         : RSI long {s.options_c4_rsi_long_min:g}-{s.options_c4_rsi_long_max:g}, short "
        f"{s.options_c4_rsi_short_min:g}-{s.options_c4_rsi_short_max:g}; volume >= "
        f"{s.options_c4_volume_multiplier:g}x avg({s.strategy_volume_avg_period})",
        f"  C4 stop            : futures ATR(14, 5-min) x {s.options_c4_atr_mult:g}, kept within "
        f"{s.options_c4_min_stop_pts:g}-{s.options_c4_max_stop_pts:g} pts, or a close beyond the signal candle; "
        f"hard cap {_rupees(s.options_c4_max_loss_rupees)} per lot",
        f"  C4 trailing        : breakeven + charges at {s.options_c4_breakeven_at_r:g}R, then keep "
        f"{s.options_c4_trail_lock_pct:g}% of the peak gain; time stop {s.options_c4_time_stop_min} minutes if "
        f"below {s.options_c4_time_stop_min_r:g}R",
        f"  C4 daily limits    : max loss {_rupees(s.options_c4_daily_max_loss)} (after charges, with the "
        f"pre-entry check), max {s.options_c4_max_trades_per_day} trades, {s.options_c4_cooldown_candles} candles "
        f"wait after an exit, 1 entry per trend leg",
        f"  C4 entry window    : {s.options_c4_entry_start_time:%H:%M}-{s.options_c4_entry_end_time:%H:%M} IST; "
        f"forced exit {s.options_square_off_time:%H:%M}; on an expiry day: {s.c4_expiry_day_mode}",
    ]
    if not (s.options_track_enabled or s.options_c2_enabled or s.options_c3_enabled):
        warning = options_charges_warning(s)
        if warning:
            lines.append(f"  {warning}")
    return lines
