"""ESTIMATED implied volatility (IV) of a NIFTY option, for the journal only.

Nothing in trading uses this number. It helps answer "did the option lose
value because volatility dropped?" after a trade.

Model and inputs (Black-Scholes for a European option, which NIFTY index
options are):
  * S  underlying = NIFTY SPOT (index) price at that moment. (Not the futures
       price: our futures contract is monthly, the options are weekly.)
  * K  strike of the option
  * T  time to expiry in YEARS = calendar time until 15:30 IST on the expiry
       date / 365 days
  * r  risk-free rate = OPTIONS_RISK_FREE_RATE_PCT in .env (default 6.5%/year)
  * q  dividend yield = 0 (ignored)
  * premium = the MID price ((bid + ask) / 2) when market depth is available,
       otherwise the last traded price (LTP)
IV is the volatility at which the model price equals the premium, found by
bisection between 0.5% and 300%. If no volatility in that range fits (premium
below its intrinsic value, expiry passed, missing price), the result is None.
Values are stored as percentages (e.g. 13.8 = 13.8% per year) and are
labelled "estimated" everywhere.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time
from typing import Literal

from autotrade.timeutils import IST, ensure_utc

OptionKind = Literal["CE", "PE"]
EXPIRY_TIME = time(15, 30)  # NSE index options expire at the close
MIN_VOL, MAX_VOL = 0.005, 3.0
MODEL_NOTE = ("ESTIMATED with Black-Scholes: underlying = NIFTY spot, T = calendar time to 15:30 IST "
              "on expiry / 365, r = OPTIONS_RISK_FREE_RATE_PCT, no dividends, premium = mid "
              "(bid/ask) if available else LTP")


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def expiry_moment(expiry: date) -> datetime:
    return datetime.combine(expiry, EXPIRY_TIME, IST)


def years_to_expiry(at: datetime, expiry: date) -> float:
    seconds = (expiry_moment(expiry) - ensure_utc(at)).total_seconds()
    return seconds / (365.0 * 24 * 3600)


def bs_price(kind: OptionKind, spot: float, strike: float, years: float, rate: float, vol: float) -> float:
    """Black-Scholes price of a European call (CE) or put (PE). rate and vol as decimals."""
    if years <= 0 or vol <= 0:
        intrinsic = spot - strike if kind == "CE" else strike - spot
        return max(intrinsic, 0.0)
    root = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * years) / root
    d2 = d1 - root
    discount = math.exp(-rate * years)
    if kind == "CE":
        return spot * _norm_cdf(d1) - strike * discount * _norm_cdf(d2)
    return strike * discount * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def implied_vol(kind: OptionKind, premium: float | None, spot: float | None, strike: float,
                years: float, rate: float) -> float | None:
    """Volatility (decimal, e.g. 0.138) that makes the model price equal the premium, or None."""
    if not premium or not spot or premium <= 0 or spot <= 0 or strike <= 0 or years <= 0:
        return None
    low, high = MIN_VOL, MAX_VOL
    if not (bs_price(kind, spot, strike, years, rate, low) <= premium <= bs_price(kind, spot, strike, years, rate, high)):
        return None
    for _ in range(100):  # bisection: the price rises with volatility
        mid = (low + high) / 2
        if bs_price(kind, spot, strike, years, rate, mid) < premium:
            low = mid
        else:
            high = mid
        if high - low < 1e-7:
            break
    return (low + high) / 2


def implied_vol_pct(kind: OptionKind, premium: float | None, spot: float | None, strike: float,
                    at: datetime, expiry: date, rate_pct: float) -> float | None:
    """IV in percent (rounded to 0.01), or None if it can't be estimated."""
    vol = implied_vol(kind, premium, spot, strike, years_to_expiry(at, expiry), rate_pct / 100)
    return None if vol is None else round(vol * 100, 2)
