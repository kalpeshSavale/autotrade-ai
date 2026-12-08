"""Angel One intraday equity charges (NSE), for paper P&L.

All rates come from Settings (see config.py) so they can be updated in .env.
VERIFY THE RATES against Angel One's charges page before trusting the numbers.

How each charge works (per executed order):
* Brokerage    : brokerage_pct of order value, but never more than Rs 20
                 and never less than Rs 5.
* STT          : Securities Transaction Tax, on the SELL side only.
* Exchange txn : NSE transaction charge, on both sides.
* SEBI fee     : Rs 10 per crore of order value, both sides.
* Stamp duty   : on the BUY side only.
* GST          : 18% on (brokerage + exchange charge + SEBI fee).

The real contract note rounds some items (e.g. STT to the nearest rupee).
We keep full precision and only round the final numbers to paise, so the
paper results are close but may differ by a rupee or two.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from autotrade.config import Settings

Side = Literal["BUY", "SELL"]


class ChargeRates(BaseModel):
    brokerage_pct: float
    brokerage_max_per_order: float
    brokerage_min_per_order: float
    stt_sell_pct: float
    exchange_txn_pct: float
    sebi_fee_per_crore: float
    stamp_duty_buy_pct: float
    gst_pct: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "ChargeRates":
        return cls(**{name: getattr(settings, name) for name in cls.model_fields})


class ChargeBreakdown(BaseModel):
    """Charges in rupees. `total` is the sum of all the others."""

    brokerage: float = 0.0
    stt: float = 0.0
    exchange_txn: float = 0.0
    sebi_fee: float = 0.0
    stamp_duty: float = 0.0
    gst: float = 0.0

    @property
    def total(self) -> float:
        return self.brokerage + self.stt + self.exchange_txn + self.sebi_fee + self.stamp_duty + self.gst

    def __add__(self, other: "ChargeBreakdown") -> "ChargeBreakdown":
        return ChargeBreakdown(**{f: getattr(self, f) + getattr(other, f) for f in ChargeBreakdown.model_fields})

    def rounded(self) -> dict[str, float]:
        """Every item rounded to paise, plus 'total', ready to store or show."""
        values = {f: round(getattr(self, f), 2) for f in ChargeBreakdown.model_fields}
        values["total"] = round(self.total, 2)
        return values


def order_charges(side: Side, quantity: int, price: float, rates: ChargeRates) -> ChargeBreakdown:
    """Charges for ONE executed intraday order."""
    if quantity <= 0 or price <= 0:
        raise ValueError("quantity and price must be positive")
    if side not in ("BUY", "SELL"):
        raise ValueError(f"side must be BUY or SELL, got {side!r}")

    value = quantity * price
    # Percentage of order value, capped at the max, then raised to the min.
    brokerage = min(value * rates.brokerage_pct / 100, rates.brokerage_max_per_order)
    brokerage = max(brokerage, rates.brokerage_min_per_order)
    exchange_txn = value * rates.exchange_txn_pct / 100
    sebi_fee = value * rates.sebi_fee_per_crore / 10_000_000
    return ChargeBreakdown(
        brokerage=brokerage,
        stt=value * rates.stt_sell_pct / 100 if side == "SELL" else 0.0,
        exchange_txn=exchange_txn,
        sebi_fee=sebi_fee,
        stamp_duty=value * rates.stamp_duty_buy_pct / 100 if side == "BUY" else 0.0,
        gst=(brokerage + exchange_txn + sebi_fee) * rates.gst_pct / 100,
    )


def round_trip_charges(
    quantity: int, buy_price: float, sell_price: float, rates: ChargeRates
) -> ChargeBreakdown:
    """Total charges for buying and selling `quantity` shares (either order)."""
    return order_charges("BUY", quantity, buy_price, rates) + order_charges(
        "SELL", quantity, sell_price, rates
    )
