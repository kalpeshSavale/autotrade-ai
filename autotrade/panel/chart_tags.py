"""Price tags at the right axis ("Entry 1532.32", "SL 1523.13", ...) and the visible price range
of one chart panel. Pure functions on numbers, so they can be tested without a browser."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from autotrade.panel.chart_data import ChartData

TAG_HEIGHT = 17  # pixels between two tags


@dataclass
class Tag:
    price: float
    text: str
    color: str
    shift: float = 0.0  # pixels up (+) or down (-) so that tags do not cover each other


def spread(tags: list[Tag], low: float, high: float, pixels: float) -> list[Tag]:
    """Move tags apart that would overlap; the order by price stays. Highest price first."""
    if not tags or high <= low or pixels <= 0:
        return tags
    ordered = sorted(tags, key=lambda t: -t.price)
    real = [(high - t.price) / (high - low) * pixels for t in ordered]  # pixels from the top
    placed: list[float] = []
    for y in real:
        placed.append(max(y, placed[-1] + TAG_HEIGHT) if placed else y)
    overflow = placed[-1] - (pixels - TAG_HEIGHT / 2)
    if overflow > 0:  # too low: push back up
        placed[-1] -= overflow
        for i in range(len(placed) - 2, -1, -1):
            placed[i] = min(placed[i], placed[i + 1] - TAG_HEIGHT)
    for tag, y, at in zip(ordered, real, placed):
        tag.shift = round(y - at, 1)
    return ordered


def price_range(data: ChartData, panel: str, window: tuple[datetime, datetime], focus: str | None
                ) -> tuple[float, float] | None:
    """Lowest and highest price to show: the visible candles, plus every line and fill of the
    selected trade (so its stop and target are never outside the picture)."""
    candles = data.candles if panel == "price" else data.premium
    values: list[float] = []
    if candles is not None and not candles.empty:
        seen = candles[(candles["timestamp"] >= pd.Timestamp(window[0]) - pd.Timedelta(minutes=5))
                       & (candles["timestamp"] <= pd.Timestamp(window[1]))]
        if not seen.empty:
            values += [float(seen["low"].min()), float(seen["high"].max())]
    values += [v for line in data.lines if line.panel == panel and line.key == focus for _, v in line.points]
    values += [m.price for m in data.markers if m.panel == panel and window[0] <= m.at <= window[1]]
    if not values:
        return None
    low, high = min(values), max(values)
    pad = (high - low) * 0.07 or max(abs(high) * 0.001, 0.05)
    return low - pad, high + pad
