"""NIFTY 50 constituent list: load config/nifty50.csv and refresh it from NSE.

The refresh downloads NSE's official constituents CSV, keeps only symbols that
exist as "-EQ" instruments in Angel One's scrip master, and logs and skips the
rest.
"""

from __future__ import annotations

import csv
import io
import logging
from pathlib import Path
from typing import Callable, Iterable

import requests
from pydantic import BaseModel, Field

from autotrade.broker.instruments import Instrument

logger = logging.getLogger(__name__)

DEFAULT_CSV_PATH = Path("config") / "nifty50.csv"
NSE_CONSTITUENT_URLS = (
    "https://archives.nseindia.com/content/indices/ind_nifty50list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv",
)
CSV_COLUMNS = ("symbol", "company_name", "industry", "isin")
EXPECTED_COUNT = 50


class Constituent(BaseModel):
    symbol: str = Field(min_length=1)
    company_name: str = ""
    industry: str = ""
    isin: str = ""


def load_nifty50(path: Path = DEFAULT_CSV_PATH) -> list[Constituent]:
    """Read our saved list (config/nifty50.csv)."""
    with open(path, newline="", encoding="utf-8") as handle:
        rows = [Constituent(**{k: (row.get(k) or "").strip() for k in CSV_COLUMNS})
                for row in csv.DictReader(handle)]
    if not rows:
        raise ValueError(f"{path} has no symbols")
    return rows


def load_nifty50_symbols(path: Path = DEFAULT_CSV_PATH) -> list[str]:
    return [c.symbol for c in load_nifty50(path)]


def parse_nse_constituents_csv(text: str) -> list[Constituent]:
    """Parse NSE's file (columns: Company Name, Industry, Symbol, Series, ISIN Code)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    needed = {"Symbol", "Company Name"}
    if not reader.fieldnames or not needed <= {f.strip() for f in reader.fieldnames}:
        raise ValueError(f"Unexpected NSE CSV header: {reader.fieldnames}")
    result = []
    for raw in reader:
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not row.get("Symbol"):
            continue
        result.append(Constituent(
            symbol=row["Symbol"].upper(),
            company_name=row.get("Company Name", ""),
            industry=row.get("Industry", ""),
            isin=row.get("ISIN Code", ""),
        ))
    return result


def download_nse_constituents(
    urls: Iterable[str] = NSE_CONSTITUENT_URLS, timeout: float = 30.0
) -> str:
    """Try each official NSE URL in turn; return the first CSV text that works."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept": "text/csv"}
    errors = []
    for url in urls:
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
            response.raise_for_status()
            return response.text
        except requests.RequestException as exc:
            logger.warning("Could not download %s: %s", url, exc)
            errors.append(url)
    raise RuntimeError(f"All NSE constituent URLs failed: {errors}")


def filter_known(
    constituents: list[Constituent], equity_map: dict[str, Instrument]
) -> tuple[list[Constituent], list[str]]:
    """Split into (found in scrip master, skipped symbols). Skips are logged."""
    found, skipped = [], []
    for c in constituents:
        if c.symbol in equity_map:
            found.append(c)
        else:
            logger.warning("Skipping %s: no NSE '-EQ' instrument in scrip master", c.symbol)
            skipped.append(c.symbol)
    return found, skipped


def save_nifty50(constituents: list[Constituent], path: Path = DEFAULT_CSV_PATH) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for c in sorted(constituents, key=lambda c: c.symbol):
            writer.writerow(c.model_dump())
    tmp.replace(path)


def refresh_nifty50(
    equity_map: dict[str, Instrument],
    path: Path = DEFAULT_CSV_PATH,
    downloader: Callable[[], str] = download_nse_constituents,
) -> tuple[list[Constituent], list[str]]:
    """Download → validate against scrip master → save. Returns (saved, skipped)."""
    constituents = parse_nse_constituents_csv(downloader())
    found, skipped = filter_known(constituents, equity_map)
    if not found:
        raise RuntimeError("No NIFTY 50 symbols matched the scrip master; not saving.")
    if len(constituents) != EXPECTED_COUNT:
        logger.warning("NSE list has %d symbols (expected %d)", len(constituents), EXPECTED_COUNT)
    save_nifty50(found, path)
    logger.info("Saved %d symbols to %s (%d skipped)", len(found), path, len(skipped))
    return found, skipped
