"""Market snapshots for the options journal (OBSERVATION ONLY: nothing here
changes a trading decision, and errors only leave fields empty).

At the signal:  NIFTY spot, futures (signal candle close and last tick), the
                ATM strike at that moment, CE/PE.
At entry/exit:  spot, futures, premium (planned LTP and actual fill), bid, ask,
                spread, ESTIMATED implied volatility, time to expiry.
Per trade:      futures and spot move during the trade, IV change.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from autotrade.options.iv import MODEL_NOTE, expiry_moment, implied_vol_pct
from autotrade.timeutils import IST, ensure_utc

logger = logging.getLogger(__name__)

EXPIRY_DAY = "expiry_day"  # True = the trading day was an options expiry day


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


def _age(at: datetime, stamp: datetime | None) -> float | None:
    return None if stamp is None else round((ensure_utc(at) - ensure_utc(stamp)).total_seconds(), 1)


def expiry_fields(at: datetime, expiry: Any) -> dict[str, Any]:
    """Time left until 15:30 IST on the expiry date, and calendar days (0 = expiry day)."""
    if expiry is None:
        return {}
    left = (expiry_moment(expiry) - ensure_utc(at)).total_seconds()
    return {"expiry": expiry.isoformat(), "time_to_expiry_days": round(left / 86400, 4),
            "time_to_expiry_hours": round(left / 3600, 2),
            "days_to_expiry": (expiry - ensure_utc(at).astimezone(IST).date()).days}


def signal_snapshot(at: datetime, spot: float | None, spot_at: datetime | None, future_close: float,
                    future_tick: float | None, atm_strike: float | None, option_type: str) -> dict[str, Any]:
    try:
        return {"spot": _r(spot), "spot_age_sec": _age(at, spot_at), "future_close": _r(future_close),
                "future_last_tick": _r(future_tick), "atm_strike_at_signal": atm_strike,
                "option_type": option_type}
    except Exception as exc:  # observation only
        logger.warning("Options journal: signal snapshot failed: %s", exc)
        return {"error": str(exc)}


def market_snapshot(contract: Any, at: datetime, planned: float, fill: float, bid: float | None,
                    ask: float | None, spot: float | None, spot_at: datetime | None,
                    future: float | None, future_at: datetime | None, rate_pct: float) -> dict[str, Any]:
    """Everything known about the option and the market at a fill."""
    try:
        at = ensure_utc(at)
        both = bid is not None and ask is not None and ask >= bid
        mid = (bid + ask) / 2 if both else None  # type: ignore[operator]
        spread = (ask - bid) if both else None  # type: ignore[operator]
        premium_for_iv = mid if mid is not None else planned
        iv = implied_vol_pct(contract.option_type, premium_for_iv, spot, contract.strike, at,
                             contract.expiry, rate_pct) if contract.expiry else None
        return {
            "at": at, "spot": _r(spot), "spot_age_sec": _age(at, spot_at),
            "future": _r(future), "future_age_sec": _age(at, future_at),
            "strike": contract.strike, "option_type": contract.option_type, "lot_size": contract.lot_size,
            "premium_planned": _r(planned), "premium_fill": _r(fill),
            "bid": _r(bid), "ask": _r(ask), "mid": _r(mid, 4), "spread": _r(spread),
            "spread_pct": _r(spread / mid * 100, 3) if spread is not None and mid else None,
            "iv_estimated_pct": iv, "iv_price_used": "mid" if mid is not None else "ltp",
            "moneyness_pct": _r((spot - contract.strike) / contract.strike * 100, 3) if spot else None,
            **expiry_fields(at, contract.expiry),
        }
    except Exception as exc:  # observation only
        logger.warning("Options journal: market snapshot failed: %s", exc)
        return {"error": str(exc)}


def trade_moves(entry: dict[str, Any], exit_: dict[str, Any]) -> dict[str, Any]:
    """How the futures, spot and IV changed between entry and exit. Never raises
    (it runs while a paper position is being closed)."""
    try:
        return _trade_moves(entry, exit_)
    except Exception as exc:  # observation only
        logger.warning("Options journal: trade moves failed: %s", exc)
        return {"iv_model": MODEL_NOTE}


def _trade_moves(entry: dict[str, Any], exit_: dict[str, Any]) -> dict[str, Any]:
    def diff(key: str) -> float | None:
        a, b = entry.get(key), exit_.get(key)
        return None if a is None or b is None else b - a

    fut = diff("future")
    return {
        "futures_move": _r(fut),
        "futures_move_pct": _r(fut / entry["future"] * 100, 4) if fut is not None and entry.get("future") else None,
        "spot_move": _r(diff("spot")),
        "iv_change_pct_points": _r(diff("iv_estimated_pct")),
        "iv_model": MODEL_NOTE,
    }
