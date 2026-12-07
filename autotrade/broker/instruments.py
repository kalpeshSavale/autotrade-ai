"""Angel One instrument list ("scrip master") → NSE equity symbol-to-token map.

Angel One publishes one big public JSON file listing every instrument. We
download it at most once per day (Indian date) into data_cache/, then build a
lookup such as "RELIANCE" → token "2885", trading symbol "RELIANCE-EQ".

This file is public data and needs no login. The downloaded JSON is treated as
untrusted input: it is only parsed with json.loads and validated.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any, Callable

import requests
from pydantic import BaseModel

from autotrade.timeutils import ist_today

logger = logging.getLogger(__name__)

SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
)
DEFAULT_CACHE_DIR = Path("data_cache")
CACHE_PREFIX = "scrip_master_"
EQ_SUFFIX = "-EQ"


class Instrument(BaseModel):
    """One NSE equity instrument."""

    symbol: str  # e.g. "RELIANCE" (as used by NSE)
    trading_symbol: str  # e.g. "RELIANCE-EQ" (as used by Angel One)
    token: str  # e.g. "2885"
    name: str = ""
    exchange: str = "NSE"
    lot_size: int = 1
    tick_size: float = 0.05  # in rupees


def download_scrip_master(url: str = SCRIP_MASTER_URL, timeout: float = 60.0) -> bytes:
    """Download the raw scrip master JSON bytes."""
    logger.info("Downloading Angel One scrip master...")
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    return response.content


def _parse(raw: bytes) -> list[dict[str, Any]]:
    data = json.loads(raw)
    if not isinstance(data, list) or not data:
        raise ValueError("Scrip master is not a non-empty JSON list")
    return [row for row in data if isinstance(row, dict)]


def cache_path_for(day: date, cache_dir: Path = DEFAULT_CACHE_DIR) -> Path:
    return Path(cache_dir) / f"{CACHE_PREFIX}{day.isoformat()}.json"


def load_scrip_master(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    today: date | None = None,
    downloader: Callable[[], bytes] = download_scrip_master,
) -> list[dict[str, Any]]:
    """Return today's scrip master rows, downloading only if not cached today.

    Older cache files are deleted after a successful download.
    """
    cache_dir = Path(cache_dir)
    day = today or ist_today()
    path = cache_path_for(day, cache_dir)

    if path.exists():
        try:
            return _parse(path.read_bytes())
        except ValueError:
            logger.warning("Cached scrip master %s is corrupt; downloading again", path.name)

    raw = downloader()
    rows = _parse(raw)  # validate before saving
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)  # atomic: never leaves a half-written cache file

    for old in cache_dir.glob(f"{CACHE_PREFIX}*.json"):
        if old != path:
            old.unlink(missing_ok=True)
    logger.info("Scrip master cached: %s (%d rows)", path.name, len(rows))
    return rows


def _to_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_nse_equity_map(rows: list[dict[str, Any]]) -> dict[str, Instrument]:
    """Map NSE symbol (without "-EQ") → Instrument, for NSE "-EQ" rows only."""
    result: dict[str, Instrument] = {}
    for row in rows:
        trading_symbol = str(row.get("symbol", "")).strip()
        token = str(row.get("token", "")).strip()
        if row.get("exch_seg") != "NSE" or not trading_symbol.endswith(EQ_SUFFIX) or not token:
            continue
        symbol = trading_symbol[: -len(EQ_SUFFIX)].upper()
        result[symbol] = Instrument(
            symbol=symbol,
            trading_symbol=trading_symbol,
            token=token,
            name=str(row.get("name", "")),
            lot_size=int(_to_float(row.get("lotsize"), 1)) or 1,
            # Angel One lists tick_size in paise (e.g. "5.000000" = ₹0.05).
            tick_size=_to_float(row.get("tick_size"), 5.0) / 100,
        )
    return result


def load_nse_equity_map(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    today: date | None = None,
    downloader: Callable[[], bytes] = download_scrip_master,
) -> dict[str, Instrument]:
    """Convenience: cached download + NSE equity map in one call."""
    return build_nse_equity_map(load_scrip_master(cache_dir, today, downloader))
