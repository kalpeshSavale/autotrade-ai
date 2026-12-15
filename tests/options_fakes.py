"""Test helpers for the options track: a mocked scrip master, fake websocket
messages (shaped like SmartWebSocketV2's parsed packets) and a scripted
strategy. Nothing here touches the network."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from autotrade.config import Settings
from autotrade.db.models import Signal
from autotrade.engine.reporter import EventReporter
from autotrade.options.contracts import build_universe
from autotrade.options.profiles import OPTIONS_C, OptionsProfile
from autotrade.options.setup import TRACK_CLASSES
from autotrade.options.track import OptionsTrack
from autotrade.timeutils import UTC, ensure_utc
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import DAY, ist

INDEX_TOKEN = "99926000"
FUT_DEC, FUT_JAN = "52001", "52002"
STRIKES = [23500 + 50 * i for i in range(21)]  # 23500 ... 24500
OPTION_EXPIRIES = [date(2026, 12, 8), date(2026, 12, 15), date(2026, 12, 22), date(2026, 12, 29)]


def option_token(expiry: date, strike: float, option_type: str) -> str:
    return f"{expiry:%m%d}{int(strike)}{1 if option_type == 'CE' else 2}"


def scrip_rows(lot_size: int = 75) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"token": "2885", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "expiry": "", "strike": "-1",
         "lotsize": "1", "instrumenttype": "", "exch_seg": "NSE", "tick_size": "5.0"},
        {"token": INDEX_TOKEN, "symbol": "Nifty 50", "name": "NIFTY", "expiry": "", "strike": "0",
         "lotsize": "1", "instrumenttype": "AMXIDX", "exch_seg": "NSE", "tick_size": "0"},
        {"token": "99926009", "symbol": "Nifty Bank", "name": "BANKNIFTY", "expiry": "", "strike": "0",
         "lotsize": "1", "instrumenttype": "AMXIDX", "exch_seg": "NSE", "tick_size": "0"},
        {"token": FUT_DEC, "symbol": "NIFTY29DEC26FUT", "name": "NIFTY", "expiry": "29DEC2026",
         "strike": "-1", "lotsize": str(lot_size), "instrumenttype": "FUTIDX", "exch_seg": "NFO",
         "tick_size": "10.0"},
        {"token": FUT_JAN, "symbol": "NIFTY26JAN27FUT", "name": "NIFTY", "expiry": "26JAN2027",
         "strike": "-1", "lotsize": str(lot_size), "instrumenttype": "FUTIDX", "exch_seg": "NFO",
         "tick_size": "10.0"},
        # A BANKNIFTY option that must be ignored.
        {"token": "70001", "symbol": "BANKNIFTY15DEC2650000CE", "name": "BANKNIFTY", "expiry": "15DEC2026",
         "strike": "5000000.000000", "lotsize": "30", "instrumenttype": "OPTIDX", "exch_seg": "NFO",
         "tick_size": "5.0"},
    ]
    for expiry in OPTION_EXPIRIES:
        for strike in STRIKES:
            for kind in ("CE", "PE"):
                rows.append({
                    "token": option_token(expiry, strike, kind),
                    "symbol": f"NIFTY{expiry:%d%b%y}{strike}{kind}".upper(),
                    "name": "NIFTY", "expiry": f"{expiry:%d%b%Y}".upper(),
                    "strike": f"{strike * 100:.6f}", "lotsize": str(lot_size),
                    "instrumenttype": "OPTIDX", "exch_seg": "NFO", "tick_size": "5.000000"})
    return rows


def _ms(at: datetime) -> int:
    return int(ensure_utc(at).timestamp() * 1000)


def fut_msg(price: float, at: datetime, volume: int, token: str = FUT_DEC) -> dict[str, Any]:
    return {"subscription_mode": 2, "exchange_type": 2, "token": token,
            "last_traded_price": int(round(price * 100)), "volume_trade_for_the_day": volume,
            "exchange_timestamp": _ms(at)}


def index_msg(price: float, at: datetime) -> dict[str, Any]:
    return {"subscription_mode": 2, "exchange_type": 1, "token": INDEX_TOKEN,
            "last_traded_price": int(round(price * 100)), "volume_trade_for_the_day": 0,
            "exchange_timestamp": _ms(at)}


def opt_msg(token: str, ltp: float, at: datetime, bid: float | None = None,
            ask: float | None = None) -> dict[str, Any]:
    """SNAP_QUOTE packet. Like the real SDK, the buy/sell depth NAMES are swapped."""
    msg = {"subscription_mode": 3, "exchange_type": 2, "token": token,
           "last_traded_price": int(round(ltp * 100)), "volume_trade_for_the_day": 1000,
           "exchange_timestamp": _ms(at)}
    if bid is not None and ask is not None:
        bids = [{"flag": 1, "quantity": 75, "price": int(round((bid - 0.05 * i) * 100)), "no of orders": 3}
                for i in range(5)]
        asks = [{"flag": 0, "quantity": 75, "price": int(round((ask + 0.05 * i) * 100)), "no of orders": 3}
                for i in range(5)]
        msg["best_5_buy_data"], msg["best_5_sell_data"] = asks, bids  # swapped, as in the SDK
    return msg


class ScriptedOptions:
    """Stands in for the strategy: {candle start: ("LONG"/"SHORT"/None, extra flags)}."""

    name = "scripted_options"

    def __init__(self, script: dict[datetime, tuple[str | None, dict[str, bool]]] | None = None) -> None:
        self.script = {ensure_utc(k): v for k, v in (script or {}).items()}

    def evaluate_latest(self, symbol: str, candles: pd.DataFrame, now: datetime | None = None):
        last = candles.iloc[-1]
        start = last["timestamp"].to_pydatetime()
        side, extra = self.script.get(ensure_utc(start), (None, {}))
        flags = {"ready": True, "cross": False, "above_vwap": False, "rsi_ok": False, "volume_ok": False,
                 "all_four": False, "short_cross": False, "below_vwap": False, "short_rsi_ok": False,
                 "short_all_four": False, **extra}
        signal = None
        if side:
            signal = Signal(symbol=symbol, timestamp=start, strategy=self.name, side=side,
                            price=float(last["close"]), reason="scripted test signal")
        return signal, flags


class GroupFeed:
    """Records set_group() calls like MarketFeed."""

    def __init__(self) -> None:
        self.groups: dict[str, tuple[int, int, list[str]]] = {}

    def set_group(self, name: str, mode: int, exchange_type: int, tokens: list[str]) -> None:
        self.groups[name] = (mode, exchange_type, sorted(tokens))


def options_settings(**overrides: Any) -> Settings:
    values = {"options_track_enabled": True, **overrides}
    return Settings(_env_file=None, **FAKE_SECRETS, **values)


class OptRig:
    """An OptionsTrack on mongomock with a scripted strategy, driven by fake messages."""

    def __init__(self, repos, script=None, settings: Settings | None = None, day: date = DAY,
                 profile: OptionsProfile = OPTIONS_C, history: pd.DataFrame | None = None,
                 real_strategy: bool = False, same_day_expiry: bool = False) -> None:
        self.repos = repos
        self.lines: list[str] = []
        self.settings = settings or options_settings()
        self.universe = build_universe(scrip_rows(), day, same_day_expiry=same_day_expiry)
        self.feed = GroupFeed()
        reporter = EventReporter(repos.audit_log, print_fn=self.lines.append,
                                 event_prefix=profile.event_prefix)
        track_class = TRACK_CLASSES.get(profile.track, OptionsTrack)
        self.track = track_class(self.settings, repos, self.universe, reporter, feed=self.feed,
                                 started_at=ist(9, 0, day=day), profile=profile)
        if not real_strategy:
            self.track.strategy = ScriptedOptions(script)  # type: ignore[assignment]
        if history is not None:
            self.track.load_history(history)
        self.track.start(ist(9, 0, day=day))
        self.track.subscribe()
        self.volume = 1_000_000

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def send(self, *messages: dict[str, Any], now: datetime | None = None) -> None:
        at = now or max(datetime.fromtimestamp(m["exchange_timestamp"] / 1000, UTC) for m in messages)
        self.track.on_messages(list(messages), at)

    def futures_candle(self, start: datetime, close: float = 24010.0) -> None:
        """Ticks for one 5-minute futures candle, then close it."""
        for k, price in enumerate((close - 5, close + 3, close - 2, close)):
            self.volume += 1000
            self.send(fut_msg(price, start + timedelta(seconds=10 + 70 * k), self.volume))
        self.track.step(start + timedelta(minutes=5, seconds=4))

    def option(self, strike: float, kind: str):
        return self.universe.contract(strike, kind)  # type: ignore[arg-type]
