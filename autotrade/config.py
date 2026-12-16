"""Application settings.

WHERE SETTINGS COME FROM (highest priority first):
  1. config/settings.json  - every NON-secret setting (capital, stop-loss, entry
     windows, tracks on/off, ...). The control panel edits this file.
  2. environment variables / .env - secrets (API keys, passwords, MongoDB URI,
     Telegram token). Older non-secret values still in .env keep working; the
     control panel shows them with a "move to settings.json" notice.
  3. the defaults written below.
settings.json can NEVER hold secrets or EXECUTION_MODE: such keys are ignored.
Every value is checked by the same rules (ranges, time order) wherever it comes from.

Secrets are stored as SecretStr so they are hidden ("**********") if a
settings object is ever printed or logged.

SAFETY: EXECUTION_MODE only accepts "paper". Any other value (e.g. "live")
makes Settings() raise a validation error, so the program stops at startup.
"""

import ipaddress
import json
from datetime import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

ALLOWED_EXECUTION_MODE = "paper"
TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")  # Tailscale gives addresses from here

# Phase 4 settings where a blank value in .env means "use the default".
RISK_AND_COST_FIELDS = (
    "paper_capital", "risk_per_trade_pct", "stop_loss_pct", "target_pct",
    "max_open_positions", "max_trades_per_day", "entry_start_time", "entry_end_time",
    "square_off_time", "daily_loss_limit_pct", "paper_slippage_pct",
    "brokerage_pct", "brokerage_max_per_order", "brokerage_min_per_order", "stt_sell_pct", "exchange_txn_pct",
    "sebi_fee_per_crore", "stamp_duty_buy_pct", "gst_pct",
    "history_requests_per_second", "history_requests_per_minute",
)

# Options paper track (Track C) settings where a blank value means "use the default".
OPTIONS_FIELDS = (
    "options_track_enabled", "options_capital", "options_sl_rupees", "options_target_multiple",
    "options_time_stop_min", "options_daily_max_loss", "options_entry_start_time",
    "options_entry_end_time", "options_square_off_time", "options_slippage_pct",
    "options_strikes_each_side", "options_futures_roll_days", "options_underlying",
    "options_brokerage_per_order", "options_stt_sell_pct", "options_exchange_txn_pct",
    "options_sebi_fee_per_crore", "options_stamp_duty_buy_pct", "options_gst_pct",
    "options_charges_verified", "options_risk_free_rate_pct",
    "options_c3_enabled", "options_c3_capital", "options_sl_slippage_buffer_pct",
    *("options_c2_enabled", "options_c2_capital", "options_c2_atr_mult", "options_c2_min_stop_pts",
      "options_c2_max_stop_pts", "options_c2_max_loss_rupees", "options_c2_breakeven_at_r",
      "options_c2_trail_lock_pct", "options_c2_time_stop_min", "options_c2_time_stop_min_r",
      "options_c2_daily_max_loss", "options_c2_max_trades_per_day", "options_c2_sl_slippage_buffer_pct"),
    *("options_c4_enabled", "options_c4_capital", "options_c4_trend_candles", "options_c4_pullback_candles",
      "options_c4_pullback_pct", "options_c4_rsi_long_min", "options_c4_rsi_long_max",
      "options_c4_rsi_short_min", "options_c4_rsi_short_max", "options_c4_volume_multiplier",
      "options_c4_entry_start_time", "options_c4_entry_end_time", "options_c4_cooldown_candles",
      "c4_expiry_day_mode", "options_c4_atr_mult", "options_c4_min_stop_pts", "options_c4_max_stop_pts",
      "options_c4_max_loss_rupees", "options_c4_breakeven_at_r", "options_c4_trail_lock_pct",
      "options_c4_time_stop_min", "options_c4_time_stop_min_r", "options_c4_daily_max_loss",
      "options_c4_max_trades_per_day", "options_c4_sl_slippage_buffer_pct"),
)

# Robustness settings (timeouts, rate-limit pause, stall handling). Blank = default.
ROBUSTNESS_FIELDS = (
    "broker_timeout_seconds", "mongodb_server_selection_timeout_ms", "mongodb_connect_timeout_ms",
    "mongodb_socket_timeout_ms", "history_rate_limit_pause_seconds",
    "history_resume_interval_seconds", "history_resume_window_seconds",
    "catch_up_background_under_minutes", "stall_alert_seconds", "stall_exit_minutes",
)

# Telegram alerts (optional). A blank value means "not set".
ALERT_FIELDS = ("telegram_bot_token", "telegram_chat_id", "alerts_trades", "alerts_enabled")

# Control panel and bot control (server). Blank = default.
PANEL_FIELDS = ("panel_host", "panel_port", "panel_password", "panel_remember_days", "bot_control_backend",
                "bot_service_name", "bot_systemd_use_sudo")

# MongoDB Atlas Administration API key (optional): lets check_setup add this computer's
# new public IP to the Atlas access list by itself (autotrade/ops/atlas_access.py).
ATLAS_FIELDS = ("atlas_public_key", "atlas_private_key", "atlas_project_id")

# Secrets: ONLY in .env, never in config/settings.json, never shown by the control panel.
SECRET_SETTINGS = ("angel_api_key", "angel_client_code", "angel_pin", "angel_totp_secret",
                   "mongodb_uri", "telegram_bot_token", "telegram_chat_id", "panel_password",
                   *ATLAS_FIELDS)
# Never read from settings.json and never editable (paper trading only).
LOCKED_SETTINGS = ("execution_mode",)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# The non-secret settings file. Tests point this somewhere else (or to None = no file).
SETTINGS_FILE: Path | None = PROJECT_ROOT / "config" / "settings.json"


class SettingsFileError(ValueError):
    """config/settings.json exists but can't be read as a JSON object."""


def read_settings_file(path: Path | None) -> dict[str, Any]:
    """The raw JSON object in the settings file ({} if there is no file)."""
    if path is None or not Path(path).exists():
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError) as exc:
        raise SettingsFileError(f"{path} is not valid JSON ({exc}). Fix or delete it.") from exc
    if not isinstance(data, dict):
        raise SettingsFileError(f"{path} must contain a JSON object {{...}}")
    return data


def file_settable(name: str) -> bool:
    """May this setting come from config/settings.json? (not a secret, not EXECUTION_MODE)"""
    return name in Settings.model_fields and name not in SECRET_SETTINGS and name not in LOCKED_SETTINGS


class SettingsFileSource(PydanticBaseSettingsSource):
    """Reads config/settings.json. Secrets, EXECUTION_MODE and unknown keys are IGNORED."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # not used: __call__ returns everything at once

    def __call__(self) -> dict[str, Any]:
        data = read_settings_file(SETTINGS_FILE)
        return {key: value for key, value in data.items() if file_settable(key)}

# .env names that are accepted for a setting besides its own name.
# BUG FIX (first live session): the bot used Rs 1,00,000 because .env said
# CAPITAL=20000, but the setting was only read from PAPER_CAPITAL. Both work now.
ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "paper_capital": ("CAPITAL",),
}


class Settings(BaseSettings):
    """All configuration for AutoTrade AI. Field names map to .env keys."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    execution_mode: Literal["paper"] = "paper"

    angel_api_key: SecretStr | None = None
    # Not a password, but it identifies your account: never shown in repr()/str().
    angel_client_code: str | None = Field(default=None, repr=False)
    angel_pin: SecretStr | None = None
    angel_totp_secret: SecretStr | None = None

    mongodb_uri: SecretStr | None = None
    mongodb_db: str = "autotrade"

    # --- Telegram alerts (optional; both must be set, otherwise alerts are off) ---
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = Field(default=None, repr=False)
    alerts_trades: bool = True  # a message for every paper entry and exit
    alerts_enabled: bool = True  # master switch: False = no Telegram messages at all

    log_level: str = "INFO"
    display_timezone: str = "Asia/Kolkata"

    # --- EMA + VWAP + RSI strategy (Phase 3) ---
    strategy_ema_fast: int = Field(default=9, ge=2)
    strategy_ema_slow: int = Field(default=21, ge=3)
    strategy_rsi_period: int = Field(default=14, ge=2)
    strategy_volume_avg_period: int = Field(default=20, ge=2)
    strategy_rsi_long_min: float = Field(default=55.0, ge=0, le=100)
    strategy_rsi_long_max: float = Field(default=70.0, ge=0, le=100)
    strategy_rsi_short_min: float = Field(default=30.0, ge=0, le=100)  # mirror of 55-70
    strategy_rsi_short_max: float = Field(default=45.0, ge=0, le=100)
    strategy_volume_multiplier: float = Field(default=1.5, gt=0)
    # Candles needed before any signal (EMAs need time to settle after start).
    strategy_warmup_bars: int = Field(default=50, ge=0)
    allow_short: bool = False

    # --- Risk management (Phase 4). Percentages are written as 1.0 = 1%. ---
    # Rupees. Read from CAPITAL or PAPER_CAPITAL in .env (CAPITAL wins if both are set).
    paper_capital: float = Field(
        default=100_000.0, gt=0,
        validation_alias=AliasChoices("capital", "paper_capital"),
    )
    risk_per_trade_pct: float = Field(default=1.0, gt=0, le=100)
    stop_loss_pct: float = Field(default=0.6, gt=0, lt=100)
    target_pct: float = Field(default=1.2, gt=0)
    max_open_positions: int = Field(default=3, ge=1)
    max_trades_per_day: int = Field(default=8, ge=1)
    entry_start_time: time = time(9, 30)  # IST: no new entries before this
    entry_end_time: time = time(14, 45)  # IST: no new entries after this
    square_off_time: time = time(15, 15)  # IST: close everything at/after this
    daily_loss_limit_pct: float = Field(default=2.0, gt=0, le=100)

    # --- Paper fills ---
    # Every simulated EQUITY fill (entry and exit) is moved against us by this much.
    # 0.05 = 0.05%, realistic for NIFTY 50 stocks. config/settings.json wins over
    # this default: from 10 to 15 Dec 2026 it said 0.5, so a 0.6% stop really cost ~1.1%.
    paper_slippage_pct: float = Field(default=0.05, ge=0, lt=5)

    # --- Angel One intraday equity charges ---
    # VERIFY THESE RATES before trusting P&L numbers. They change from time to
    # time. Check Angel One's "charges" page and the latest NSE/SEBI circulars.
    # Values below were believed correct in late 2024.
    # Brokerage per order = 0.1% of order value, at most Rs 20, at least Rs 5.
    brokerage_pct: float = Field(default=0.1, ge=0)  # % of order value ...
    brokerage_max_per_order: float = Field(default=20.0, ge=0)  # ... capped at Rs 20 per order
    brokerage_min_per_order: float = Field(default=5.0, ge=0)  # ... but never below Rs 5
    stt_sell_pct: float = Field(default=0.025, ge=0)  # Securities Transaction Tax, sell side only
    # NSE transaction charge, both sides (Angel One's published intraday rate).
    exchange_txn_pct: float = Field(default=0.00325, ge=0)
    sebi_fee_per_crore: float = Field(default=10.0, ge=0)  # Rs 10 per Rs 1 crore turnover
    stamp_duty_buy_pct: float = Field(default=0.003, ge=0)  # buy side only
    gst_pct: float = Field(default=18.0, ge=0)  # on brokerage + exchange charge + SEBI fee

    # --- Angel One historical-candle API limits (we stay below both) ---
    history_requests_per_second: int = Field(default=2, ge=1, le=3)
    history_requests_per_minute: int = Field(default=90, ge=1, le=180)

    # --- OPTIONS PAPER TRACK (Track C). Paper only; BUYS options, never sells/writes them. ---
    options_track_enabled: bool = False
    options_capital: float = Field(default=20_000.0, gt=0)  # rupees, separate from equity capital
    options_sl_rupees: float = Field(default=250.0, gt=0)  # premium stop-loss per lot, rupees
    options_target_multiple: float = Field(default=2.5, gt=0)  # target = this x the stop
    options_time_stop_min: int = Field(default=45, ge=1)  # exit after this many minutes
    options_daily_max_loss: float = Field(default=500.0, gt=0)  # rupees, after charges
    options_entry_start_time: time = time(9, 30)  # IST
    options_entry_end_time: time = time(14, 0)  # IST
    options_square_off_time: time = time(15, 15)  # IST
    options_slippage_pct: float = Field(default=0.5, ge=0, lt=20)  # used only without bid/ask
    options_strikes_each_side: int = Field(default=3, ge=1, le=10)  # ATM +/- N strikes subscribed
    options_futures_roll_days: int = Field(default=2, ge=0, le=10)  # roll futures N trading days early
    options_underlying: str = "NIFTY"
    # Options charges per executed order. UNVERIFIED until options_charges_verified=true.
    options_brokerage_per_order: float = Field(default=20.0, ge=0)  # flat Rs per order
    # STT on options premium, sell side: 0.15% from 1 April 2026 (Budget 2026; was 0.1%).
    options_stt_sell_pct: float = Field(default=0.15, ge=0)  # % of premium, sell side
    options_exchange_txn_pct: float = Field(default=0.03503, ge=0)  # % of premium, both sides
    options_sebi_fee_per_crore: float = Field(default=10.0, ge=0)
    options_stamp_duty_buy_pct: float = Field(default=0.003, ge=0)  # % of premium, buy side
    options_gst_pct: float = Field(default=18.0, ge=0)
    options_charges_verified: bool = False
    # Journal only (estimated implied volatility); never used for trading decisions.
    options_risk_free_rate_pct: float = Field(default=6.5, ge=0, le=25)

    # --- EXPERIMENTAL OPTIONS PAPER TRACK "options_c3" (owner-approved experiment) ---
    # Same signals, entry window, 1 lot, fills and charges as options_c, but NO premium
    # stop-loss, NO target and NO daily loss limit. Exits: opposite EMA cross, time
    # stop (OPTIONS_TIME_STOP_MIN), forced exit at OPTIONS_SQUARE_OFF_TIME, kill switch.
    # PAPER ONLY. Its results must never be used for live trading rules without a review.
    options_c3_enabled: bool = False
    options_c3_capital: float = Field(default=200_000.0, gt=0)  # rupees, its own paper capital

    # --- Pre-entry worst-case check (options_c only; options_c3 never runs it) ---
    # A stop-loss exit can fill WORSE than the stop price (10 Dec 2026: stop 160.95, filled
    # 160.10 = Rs 55 extra on Rs 250). The worst case of a new trade therefore adds this
    # margin, as a % of the stop amount: 20 -> Rs 250 stop + Rs 50 margin + charges.
    options_sl_slippage_buffer_pct: float = Field(default=20.0, ge=0, le=200)

    # --- OPTIONS PAPER TRACK "options_c2": AUTOMATIC stop + TRAILING target (paper only) ---
    # Same signals, entry window, 1 lot, buy-only lock, fills and charges as options_c.
    # Stop: the NIFTY futures move against the position by ATR(14, 5-min) x ATR_MULT,
    # kept between MIN and MAX points, or a futures candle closes beyond the signal
    # candle's low (CALL) / high (PUT). Hard cap: premium loss of MAX_LOSS_RUPEES per lot.
    # R = estimated premium loss at that stop. At BREAKEVEN_AT_R x R gain the stop moves
    # to breakeven + charges, then trails at TRAIL_LOCK_PCT of the peak gain. No target.
    options_c2_enabled: bool = False
    options_c2_capital: float = Field(default=50_000.0, gt=0)  # rupees, its own paper capital
    options_c2_atr_mult: float = Field(default=1.0, ge=0.25, le=5)
    options_c2_min_stop_pts: float = Field(default=25.0, ge=5, le=500)  # futures points
    options_c2_max_stop_pts: float = Field(default=60.0, ge=5, le=500)  # futures points
    options_c2_max_loss_rupees: float = Field(default=1_500.0, ge=100, le=20_000)  # premium, per lot
    options_c2_breakeven_at_r: float = Field(default=1.0, ge=0.25, le=10)
    options_c2_trail_lock_pct: float = Field(default=50.0, ge=10, le=95)  # % of the peak gain kept
    options_c2_time_stop_min: int = Field(default=45, ge=5, le=330)
    options_c2_time_stop_min_r: float = Field(default=0.5, ge=0, le=10)  # ... exit only below this x R
    options_c2_daily_max_loss: float = Field(default=2_000.0, ge=100, le=100_000)  # after charges
    options_c2_max_trades_per_day: int = Field(default=3, ge=1, le=20)
    options_c2_sl_slippage_buffer_pct: float = Field(default=20.0, ge=0, le=200)  # pre-entry check

    # --- OPTIONS PAPER TRACK "options_c4": TREND CONTINUATION entries (paper only) ---
    # Entry: EMA 9/21 already in trend for TREND_CANDLES closed candles, close on the trend side
    # of VWAP, a pullback to EMA 9 (touched, or within PULLBACK_PCT) in the last PULLBACK_CANDLES
    # candles, and a close beyond the previous candle's high (CALL) / low (PUT).
    # Exits, stop and daily limit work exactly like options_c2, with these own numbers.
    options_c4_enabled: bool = True  # on by default (owner's decision, Dec 2026)
    options_c4_capital: float = Field(default=50_000.0, gt=0)  # rupees, its own paper capital
    options_c4_trend_candles: int = Field(default=2, ge=1, le=20)
    options_c4_pullback_candles: int = Field(default=3, ge=1, le=20)
    options_c4_pullback_pct: float = Field(default=0.05, ge=0, le=2)  # 0.05 = 0.05% of EMA 9
    options_c4_rsi_long_min: float = Field(default=55.0, ge=0, le=100)
    options_c4_rsi_long_max: float = Field(default=72.0, ge=0, le=100)
    options_c4_rsi_short_min: float = Field(default=28.0, ge=0, le=100)
    options_c4_rsi_short_max: float = Field(default=45.0, ge=0, le=100)
    options_c4_volume_multiplier: float = Field(default=1.2, gt=0, le=20)
    options_c4_entry_start_time: time = time(9, 30)  # IST
    options_c4_entry_end_time: time = time(14, 0)  # IST
    options_c4_cooldown_candles: int = Field(default=3, ge=0, le=75)  # full candles after an exit
    # On an options expiry day: "next_expiry" = buy the NEXT weekly expiry, "same" = buy the
    # contract that expires today, "skip" = no new c4 trades that day.
    c4_expiry_day_mode: Literal["next_expiry", "same", "skip"] = "next_expiry"
    options_c4_atr_mult: float = Field(default=1.0, ge=0.25, le=5)
    options_c4_min_stop_pts: float = Field(default=25.0, ge=5, le=500)  # futures points
    options_c4_max_stop_pts: float = Field(default=60.0, ge=5, le=500)  # futures points
    options_c4_max_loss_rupees: float = Field(default=1_500.0, ge=100, le=20_000)  # premium, per lot
    options_c4_breakeven_at_r: float = Field(default=1.0, ge=0.25, le=10)
    options_c4_trail_lock_pct: float = Field(default=50.0, ge=10, le=95)  # % of the peak gain kept
    options_c4_time_stop_min: int = Field(default=45, ge=5, le=330)
    options_c4_time_stop_min_r: float = Field(default=0.5, ge=0, le=10)
    options_c4_daily_max_loss: float = Field(default=2_000.0, ge=100, le=100_000)  # after charges
    options_c4_max_trades_per_day: int = Field(default=3, ge=1, le=20)
    options_c4_sl_slippage_buffer_pct: float = Field(default=20.0, ge=0, le=200)  # pre-entry check

    # --- Network timeouts and stall handling (10 Dec 2026 fixes) ---
    # Every Angel One REST call (login, LTP, candles) gives up after this many seconds.
    broker_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    mongodb_server_selection_timeout_ms: int = Field(default=5_000, ge=500, le=60_000)
    mongodb_connect_timeout_ms: int = Field(default=5_000, ge=500, le=60_000)
    mongodb_socket_timeout_ms: int = Field(default=10_000, ge=1_000, le=120_000)
    # "Access denied because of exceeding access rate" / AB1021: pause ALL history
    # requests this long, then resume slowly (one request per interval for a while).
    history_rate_limit_pause_seconds: float = Field(default=180.0, ge=10, le=1800)
    history_resume_interval_seconds: float = Field(default=3.0, ge=0, le=60)
    history_resume_window_seconds: float = Field(default=120.0, ge=0, le=1800)
    # Mid-day gaps shorter than this are filled from live ticks + one symbol at a
    # time in the background (no bulk history download for all symbols).
    catch_up_background_under_minutes: int = Field(default=30, ge=0, le=375)
    # Main loop without progress for this long: thread dump + alert + new entries blocked.
    stall_alert_seconds: int = Field(default=60, ge=10, le=600)
    # ... and after this many minutes the trader exits with an error so the daily start
    # script restarts it (0 = never). Open positions are reloaded from MongoDB.
    stall_exit_minutes: int = Field(default=10, ge=0, le=120)

    # --- MongoDB Atlas Administration API (optional, SECRETS: .env only) ---
    # Project-level API key with ONLY the "Project Network Access Manager" role.
    atlas_public_key: SecretStr | None = None
    atlas_private_key: SecretStr | None = None
    atlas_project_id: SecretStr | None = None

    # --- Control panel (app/control_panel.py) and bot control ---
    # Where the panel listens (it NEVER listens on 0.0.0.0 or a LAN / public address):
    #   "auto"       this computer (127.0.0.1) + its Tailscale address if Tailscale runs
    #   "127.0.0.1"  this computer only ("localhost" means the same)
    #   "100.x.y.z"  this computer + that Tailscale address
    # Reachable via Tailscale = PANEL_PASSWORD is required (see scripts/run_control_panel.py).
    panel_host: str = "auto"
    panel_port: int = Field(default=8501, ge=1, le=65535)
    # Optional: if set (in .env), the panel asks for this password. Plain text or a
    # hash made by scripts\hash_panel_password.py ("pbkdf2_sha256$...").
    panel_password: SecretStr | None = None
    # "Remember this device": days until the password is asked again (panel/device_login.py).
    panel_remember_days: int = Field(default=30, ge=1, le=90)
    # How the panel starts/stops the bot: "systemd" (Linux server), "local" (Windows
    # dev: runs scripts\start_trading_day.ps1) or "auto" (systemd on Linux, else local).
    bot_control_backend: Literal["auto", "systemd", "local"] = "auto"
    bot_service_name: str = Field(default="autotrade-bot", pattern=r"^[A-Za-z0-9_.@-]+$")
    bot_systemd_use_sudo: bool = True  # "sudo -n systemctl ..." (see deploy/README.md)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # First wins: settings.json > environment > .env > defaults.
        return (init_settings, SettingsFileSource(settings_cls), env_settings, dotenv_settings,
                file_secret_settings)

    @model_validator(mode="after")
    def _check_time_order(self) -> "Settings":
        if not self.entry_start_time < self.entry_end_time < self.square_off_time:
            raise ValueError(
                "Times must be in order: ENTRY_START_TIME < ENTRY_END_TIME < SQUARE_OFF_TIME"
            )
        if not (self.options_entry_start_time < self.options_entry_end_time
                < self.options_square_off_time):
            raise ValueError("Options times must be in order: OPTIONS_ENTRY_START_TIME < "
                             "OPTIONS_ENTRY_END_TIME < OPTIONS_SQUARE_OFF_TIME")
        if self.options_c2_min_stop_pts > self.options_c2_max_stop_pts:
            raise ValueError("OPTIONS_C2_MIN_STOP_PTS must not be more than OPTIONS_C2_MAX_STOP_PTS")
        if not (self.options_c4_entry_start_time < self.options_c4_entry_end_time
                < self.options_square_off_time):
            raise ValueError("Options c4 times must be in order: OPTIONS_C4_ENTRY_START_TIME < "
                             "OPTIONS_C4_ENTRY_END_TIME < OPTIONS_SQUARE_OFF_TIME")
        for low, high in (("options_c4_min_stop_pts", "options_c4_max_stop_pts"),
                          ("options_c4_rsi_long_min", "options_c4_rsi_long_max"),
                          ("options_c4_rsi_short_min", "options_c4_rsi_short_max")):
            if getattr(self, low) > getattr(self, high):
                raise ValueError(f"{low.upper()} must not be more than {high.upper()}")
        if self.brokerage_min_per_order > self.brokerage_max_per_order:
            raise ValueError("BROKERAGE_MIN_PER_ORDER must not be more than BROKERAGE_MAX_PER_ORDER")
        return self

    @field_validator("panel_host", mode="after")
    @classmethod
    def _safe_panel_host(cls, value: str) -> str:
        """Only "auto", this computer, or a Tailscale address: never all interfaces / LAN / internet."""
        text = value.strip().lower()
        if text in ("auto", "localhost", "127.0.0.1"):
            return "127.0.0.1" if text == "localhost" else text
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            address = None
        if address is not None and address.version == 4 and address in TAILSCALE_NETWORK:
            return text
        raise ValueError(f"panel_host={value!r} is not allowed. Use \"auto\", \"127.0.0.1\" or this "
                         "computer's Tailscale address (100.x.y.z). Never 0.0.0.0 or a LAN/public address.")

    @field_validator("execution_mode", mode="before")
    @classmethod
    def _only_paper(cls, value: object) -> str:
        """Reject every execution mode except "paper" (fail closed)."""
        normalised = str(value).strip().lower()
        if normalised != ALLOWED_EXECUTION_MODE:
            raise ValueError(
                f"EXECUTION_MODE={value!r} is not allowed. Phase 1 is paper "
                "trading only; live trading needs a separate reviewed phase."
            )
        return normalised

    @field_validator(
        "mongodb_db", "log_level",
        "strategy_ema_fast", "strategy_ema_slow", "strategy_rsi_period",
        "strategy_volume_avg_period", "strategy_rsi_long_min", "strategy_rsi_long_max",
        "strategy_rsi_short_min", "strategy_rsi_short_max", "strategy_volume_multiplier",
        "strategy_warmup_bars", "allow_short",
        *RISK_AND_COST_FIELDS, *OPTIONS_FIELDS, *ALERT_FIELDS, *ROBUSTNESS_FIELDS, *PANEL_FIELDS,
        *ATLAS_FIELDS, mode="before",
    )
    @classmethod
    def _blank_means_default(cls, value: object, info: ValidationInfo) -> object:
        """Treat an empty value in .env (e.g. `LOG_LEVEL=`) as 'use the default'."""
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load settings once and reuse them. Raises if EXECUTION_MODE != paper."""
    return Settings()
