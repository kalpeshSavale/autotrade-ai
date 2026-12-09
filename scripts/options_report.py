"""Options journal report (Track C) for a date range: results, breakdowns by exit
reason / CE vs PE / hour / days to expiry, spread and slippage, estimated IV
change, and a loss attribution estimate for every losing trade.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\options_report.py                                  # today
    .\\.venv\\Scripts\\python.exe scripts\\options_report.py --from 2026-12-01 --to 2026-12-31
It only reads MongoDB. Times are India time (IST).
"""

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import get_settings  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.journal.options_report import build_options_report, format_options_report  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Options journal report (paper trading, IST).")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=None,
                        help="first trading date YYYY-MM-DD (default: today in India)")
    parser.add_argument("--to", dest="last", type=date.fromisoformat, default=None,
                        help="last trading date YYYY-MM-DD (default: same as --from)")
    args = parser.parse_args(argv)
    first = args.first or ist_today()
    last = args.last or first
    if last < first:
        parser.error("--to must not be before --from")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass

    settings = get_settings()
    client = mongo.create_client(settings)
    try:
        repos = Repositories.from_db(mongo.get_database(client, settings))
        print(format_options_report(build_options_report(repos, first, last)))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
