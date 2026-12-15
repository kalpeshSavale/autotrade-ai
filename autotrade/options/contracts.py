"""Which NIFTY contracts to use today, read from Angel One's scrip master.

Nothing is hardcoded: tokens, expiries, strikes and the LOT SIZE all come
from the scrip master file (the same public file the equity track uses).

* Index (spot)  : the NSE row named NIFTY with instrument type AMXIDX.
* Futures       : the nearest FUTIDX NIFTY contract, but rolled to the next
                  month `roll_days` trading days before expiry (default 2).
* Options       : OPTIDX NIFTY of the nearest expiry; if today IS that expiry
                  day, the next expiry is used instead.
* ATM strike    : the listed strike nearest to the NIFTY spot price.

Scrip master details: expiry looks like "26DEC2024"; option strikes are
stored x100 ("2350000.000000" = 23500); the symbol ends in CE or PE.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable, Literal

from pydantic import BaseModel

from autotrade.broker.instruments import Instrument

OptionType = Literal["CE", "PE"]


class OptionsSetupError(RuntimeError):
    """The scrip master doesn't have what the options track needs."""


class Contract(BaseModel):
    token: str
    trading_symbol: str
    exchange: str = "NFO"
    expiry: date | None = None
    lot_size: int = 1
    tick_size: float = 0.05

    def instrument(self) -> Instrument:
        """As an Instrument, for the (read-only) history API."""
        return Instrument(symbol=self.trading_symbol, trading_symbol=self.trading_symbol,
                          token=self.token, exchange=self.exchange, lot_size=self.lot_size,
                          tick_size=self.tick_size)


class OptionContract(Contract):
    strike: float
    option_type: OptionType


class OptionsUniverse(BaseModel):
    index: Contract  # NIFTY spot
    future: Contract  # signal source
    expiry: date  # options expiry in use
    options: list[OptionContract]  # all strikes, CE and PE, of that expiry
    lot_size: int
    strike_step: float
    expiry_day: bool = False  # is the trading day itself an options expiry day?

    @property
    def strikes(self) -> list[float]:
        return sorted({o.strike for o in self.options})

    def atm_strike(self, spot: float) -> float:
        """Listed strike nearest to spot (the lower one on an exact tie)."""
        if spot <= 0:
            raise ValueError("spot must be positive")
        return min(self.strikes, key=lambda k: (abs(k - spot), k))

    def contract(self, strike: float, option_type: OptionType) -> OptionContract:
        for o in self.options:
            if o.strike == strike and o.option_type == option_type:
                return o
        raise OptionsSetupError(f"No {option_type} at strike {strike:g} for expiry {self.expiry}")

    def strikes_around(self, atm: float, each_side: int) -> list[OptionContract]:
        """CE and PE of the ATM strike and `each_side` strikes above and below."""
        strikes = self.strikes
        i = strikes.index(atm)
        chosen = set(strikes[max(0, i - each_side): i + each_side + 1])
        return [o for o in self.options if o.strike in chosen]

    def by_token(self) -> dict[str, OptionContract]:
        return {o.token: o for o in self.options}


def parse_expiry(text: Any) -> date | None:
    try:
        return datetime.strptime(str(text).strip().upper(), "%d%b%Y").date()
    except ValueError:
        return None


def trading_days_after(today: date, until: date, holidays: Iterable[date] = ()) -> int:
    """Trading days (weekdays, not holidays) AFTER today, up to and including `until`."""
    skip = set(holidays)
    count, day = 0, today
    while day < until:
        day += timedelta(days=1)
        if day.weekday() < 5 and day not in skip:
            count += 1
    return count


def choose_option_expiry(expiries: Iterable[date], today: date, same_day: bool = False) -> date:
    """Nearest expiry from today; on the expiry day itself, the NEXT one
    (`same_day=True`, only for options_c4's "same" mode: the one that expires today)."""
    future = sorted(e for e in set(expiries) if e > today or (same_day and e == today))
    if not future:
        raise OptionsSetupError("No option expiry after today in the scrip master")
    return future[0]


def choose_future(futures: list[Contract], today: date, roll_days: int,
                  holidays: Iterable[date] = ()) -> Contract:
    """Near-month future, rolled to the next one `roll_days` trading days before expiry."""
    for contract in sorted((f for f in futures if f.expiry and f.expiry >= today),
                           key=lambda f: f.expiry):  # type: ignore[arg-type, return-value]
        if trading_days_after(today, contract.expiry, holidays) > roll_days:  # type: ignore[arg-type]
            return contract
    raise OptionsSetupError("No NIFTY futures contract far enough from expiry")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_universe(rows: list[dict[str, Any]], today: date, underlying: str = "NIFTY",
                   roll_days: int = 2, holidays: Iterable[date] = (), same_day_expiry: bool = False
                   ) -> OptionsUniverse:
    name = underlying.upper()
    index_rows = [r for r in rows if r.get("exch_seg") == "NSE" and str(r.get("name", "")).upper() == name
                  and str(r.get("instrumenttype", "")).upper() == "AMXIDX"]
    if not index_rows:
        raise OptionsSetupError(f"{name} index not found in the scrip master")
    # Prefer the row called "Nifty 50" if there are several.
    index_rows.sort(key=lambda r: str(r.get("symbol", "")).upper() != f"{name} 50")
    idx = index_rows[0]
    index = Contract(token=str(idx["token"]), trading_symbol=str(idx.get("symbol", name)), exchange="NSE")

    futures, options = [], []
    for r in rows:
        if r.get("exch_seg") != "NFO" or str(r.get("name", "")).upper() != name:
            continue
        kind = str(r.get("instrumenttype", "")).upper()
        expiry = parse_expiry(r.get("expiry"))
        token, symbol = str(r.get("token", "")).strip(), str(r.get("symbol", "")).strip()
        lot = int(_num(r.get("lotsize"), 0))
        if not token or not symbol or expiry is None or lot <= 0:
            continue
        tick = _num(r.get("tick_size"), 5.0) / 100
        if kind == "FUTIDX":
            futures.append(Contract(token=token, trading_symbol=symbol, expiry=expiry, lot_size=lot,
                                    tick_size=tick))
        elif kind == "OPTIDX" and symbol.upper()[-2:] in ("CE", "PE"):
            strike = _num(r.get("strike"), -1) / 100
            if strike > 0:
                options.append(OptionContract(token=token, trading_symbol=symbol, expiry=expiry,
                                              lot_size=lot, tick_size=tick, strike=strike,
                                              option_type=symbol.upper()[-2:]))  # type: ignore[arg-type]
    if not futures:
        raise OptionsSetupError(f"No {name} futures (FUTIDX) in the scrip master")
    future = choose_future(futures, today, roll_days, holidays)
    expiries = {o.expiry for o in options if o.expiry}
    expiry = choose_option_expiry(expiries, today, same_day_expiry)
    chosen = [o for o in options if o.expiry == expiry]
    lots = {o.lot_size for o in chosen}
    if len(lots) != 1:
        raise OptionsSetupError(f"Expected one lot size for {name} {expiry}, found {sorted(lots)}")
    strikes = sorted({o.strike for o in chosen})
    if len(strikes) < 3:
        raise OptionsSetupError(f"Too few strikes for {name} {expiry}")
    step = min(b - a for a, b in zip(strikes, strikes[1:]))
    return OptionsUniverse(index=index, future=future, expiry=expiry, options=chosen,
                           lot_size=lots.pop(), strike_step=step, expiry_day=today in expiries)
