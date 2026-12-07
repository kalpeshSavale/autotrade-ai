"""Refresh config/nifty50.csv from NSE's official NIFTY 50 constituents list.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\refresh_nifty50.py

Needs no login: both NSE's list and Angel One's scrip master are public.
"""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.broker.instruments import load_nse_equity_map  # noqa: E402
from autotrade.data.nifty50 import DEFAULT_CSV_PATH, refresh_nifty50  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    equity_map = load_nse_equity_map()
    saved, skipped = refresh_nifty50(equity_map, DEFAULT_CSV_PATH)
    print(f"Saved {len(saved)} symbols to {DEFAULT_CSV_PATH}.")
    if skipped:
        print(f"Skipped (not in scrip master): {', '.join(skipped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
