"""Print a day's paper trades and total P&L after charges.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\daily_report.py                    # today
    .\\.venv\\Scripts\\python.exe scripts\\daily_report.py --date 2026-12-09  # another day
"""

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import get_settings  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.reports.daily_report import format_all_tracks  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paper trading report for one day (IST).")
    parser.add_argument("--date", type=date.fromisoformat, default=None,
                        help="trading date as YYYY-MM-DD (default: today in India)")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass

    settings = get_settings()
    client = mongo.create_client(settings)
    try:
        repos = Repositories.from_db(mongo.get_database(client, settings))
        # Each track separately, with its own totals (equity first, then options).
        print(format_all_tracks(repos, args.date or ist_today()))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
