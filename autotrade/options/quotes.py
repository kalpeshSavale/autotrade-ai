"""Websocket messages -> quotes for the options track.

Options are subscribed in SNAP_QUOTE mode, which also carries the best 5
buy and sell prices ("market depth"). From that we take the best BID (what a
seller would get) and best ASK (what a buyer would pay).

Note: the SDK version we use swaps the names "best_5_buy_data" and
"best_5_sell_data". So we do not trust the names: the side with the LOWER
prices is the bids, the side with the HIGHER prices is the asks. If the two
sides overlap or are empty, depth is treated as unavailable (LTP is used).

All prices arrive in paise and are converted to rupees.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from autotrade.timeutils import UTC

PAISE = 100
QUOTE_MODES = (2, 3)  # QUOTE, SNAP_QUOTE
SECONDS_LIMIT = 10**11


class Quote(BaseModel):
    token: str
    exchange_type: int
    ltp: float  # rupees
    cumulative_volume: int = 0
    timestamp: datetime  # exchange time, UTC
    bid: float | None = None
    ask: float | None = None
    # True: a REST LTP while the websocket was down (no bid/ask). Exits filled from it
    # are marked "price source: REST fallback".
    rest: bool = False


def _top_prices(levels: Any) -> list[float]:
    if not isinstance(levels, list):
        return []
    prices = []
    for level in levels:
        if isinstance(level, dict) and isinstance(level.get("price"), (int, float)) and level["price"] > 0:
            prices.append(level["price"] / PAISE)
    return prices


def best_bid_ask(message: dict[str, Any]) -> tuple[float | None, float | None]:
    a = _top_prices(message.get("best_5_buy_data"))
    b = _top_prices(message.get("best_5_sell_data"))
    if not a or not b:
        return None, None
    lower, upper = (a, b) if max(a) <= max(b) else (b, a)
    bid, ask = max(lower), min(upper)
    if ask <= bid:
        return None, None  # crossed / bad book: don't use it
    return round(bid, 2), round(ask, 2)


def parse_message(message: Any) -> Quote | None:
    """Any QUOTE / SNAP_QUOTE packet -> Quote (None if unusable)."""
    if not isinstance(message, dict) or message.get("subscription_mode") not in QUOTE_MODES:
        return None
    paise, millis = message.get("last_traded_price"), message.get("exchange_timestamp")
    exchange_type = message.get("exchange_type")
    token = str(message.get("token", "")).strip()
    if not token or not isinstance(exchange_type, int):
        return None
    if not isinstance(paise, (int, float)) or not isinstance(millis, (int, float)) or paise <= 0 or millis <= 0:
        return None
    volume = message.get("volume_trade_for_the_day")
    seconds = millis / 1000 if millis >= SECONDS_LIMIT else millis
    bid, ask = best_bid_ask(message)
    return Quote(token=token, exchange_type=exchange_type, ltp=round(paise / PAISE, 2),
                 cumulative_volume=int(volume) if isinstance(volume, (int, float)) and volume >= 0 else 0,
                 timestamp=datetime.fromtimestamp(seconds, UTC), bid=bid, ask=ask)
