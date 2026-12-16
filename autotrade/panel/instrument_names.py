"""Readable instrument names for the panel: "NIFTY 29 DEC FUT · NFO", "NIFTY 22 DEC 25950 PE · NFO",
"HCLTECH · NSE". Made only from the trading symbol, e.g. NIFTY22DEC2625950PE."""

from __future__ import annotations

import re
from datetime import date, datetime

_FUTURE = re.compile(r"([A-Z]+?)(\d{2})([A-Z]{3})(\d{2})FUT")
_OPTION = re.compile(r"([A-Z]+?)(\d{2})([A-Z]{3})(\d{2})(\d+(?:\.\d+)?)(CE|PE)")


def contract_name(symbol: str) -> str:
    """Without the exchange: "NIFTY 22 DEC 25950 PE"; a stock's symbol stays as it is."""
    option = _OPTION.fullmatch(symbol)
    if option:
        name, day, month, _year, strike, kind = option.groups()
        return f"{name} {day} {month} {strike} {kind}"
    future = _FUTURE.fullmatch(symbol)
    if future:
        return f"{future[1]} {future[2]} {future[3]} FUT"
    return symbol


def exchange_of(symbol: str) -> str:
    """NFO for futures and options, NSE for stocks."""
    return "NFO" if _OPTION.fullmatch(symbol) or _FUTURE.fullmatch(symbol) or symbol == "NIFTY futures" else "NSE"


def full_name(symbol: str) -> str:
    return f"{contract_name(symbol)} · {exchange_of(symbol)}"


def expiry_of(symbol: str) -> date | None:
    match = _OPTION.fullmatch(symbol) or _FUTURE.fullmatch(symbol)
    if match is None:
        return None
    try:
        return datetime.strptime("".join(match.groups()[1:4]), "%d%b%y").date()
    except ValueError:
        return None
