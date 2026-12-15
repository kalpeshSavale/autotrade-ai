"""Past equity paper trades that were filled with too much slippage, and what their P&L
would have been with a realistic one. REPORT ONLY: stored trades are never changed.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\slippage_report.py
    .\\.venv\\Scripts\\python.exe scripts\\slippage_report.py --from 2026-12-10 --to 2026-12-15 --slippage 0.05
On the server:
    sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/slippage_report.py'
Default: every trade since 1 Dec 2026, re-priced at 0.05% per fill.
"""

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import get_settings  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.execution.costs import ChargeRates  # noqa: E402
from autotrade.journal.slippage_report import build_slippage_report, format_slippage_report  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Equity trades re-priced with a realistic slippage (read-only).")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=date(2026, 12, 1))
    parser.add_argument("--to", dest="last", type=date.fromisoformat, default=None, help="default: today in India")
    parser.add_argument("--slippage", type=float, default=0.05, help="%% per fill (default 0.05)")
    args = parser.parse_args(argv)
    last = args.last or ist_today()
    if last < args.first:
        parser.error("--to must not be before --from")
    if not 0 <= args.slippage < 5:
        parser.error("--slippage must be between 0 and 5")

    settings = get_settings()
    client = mongo.create_client(settings)
    try:
        repos = Repositories.from_db(mongo.get_database(client, settings))
        print(format_slippage_report(build_slippage_report(repos, args.first, last, args.slippage,
                                                           ChargeRates.from_settings(settings))))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
