"""Paper (simulated) order executor.

Nothing here talks to the broker. "Orders" are just records kept in memory,
filled at the price you pass in. Later phases will add slippage, costs and
MongoDB storage.
"""

from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field


class PaperOrderRequest(BaseModel):
    """A simulated order the strategy wants to make."""

    symbol: str = Field(min_length=1)
    side: Literal["BUY", "SELL"]
    quantity: int = Field(gt=0)
    price: float = Field(gt=0)


class PaperFill(BaseModel):
    """The result of a simulated order. Timestamps are UTC."""

    paper_order_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: int
    price: float
    filled_at: datetime
    mode: Literal["paper"] = "paper"


class PaperExecutor:
    """Fills every simulated order immediately at the requested price."""

    mode: Literal["paper"] = "paper"

    def __init__(self) -> None:
        self._fills: list[PaperFill] = []

    def simulate_order(self, request: PaperOrderRequest) -> PaperFill:
        """Record a simulated fill. No broker call is ever made."""
        fill = PaperFill(
            paper_order_id=f"PAPER-{uuid4().hex[:12]}",
            symbol=request.symbol,
            side=request.side,
            quantity=request.quantity,
            price=request.price,
            filled_at=datetime.now(timezone.utc),
        )
        self._fills.append(fill)
        return fill

    @property
    def fills(self) -> list[PaperFill]:
        """A copy of all simulated fills so far."""
        return list(self._fills)
