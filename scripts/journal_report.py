"""Trade journal report for a date range: signals, skip reasons, win rate, expectancy,
charges, net P&L, results by hour and by symbol, and average MFE/MAE.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\journal_report.py                                  # today, all tracks
    .\\.venv\\Scripts\\python.exe scripts\\journal_report.py --from 2026-12-01 --to 2026-12-09
    .\\.venv\\Scripts\\python.exe scripts\\journal_report.py --from 2026-12-01 --track equity_a
Days listed in stats_exclusions are left out (the report says which and why);
add --include-excluded to count them. See scripts\\stats_exclusions.py.
It only reads MongoDB. All times are shown in India time (IST).
"""

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import get_settings  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.models import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK,  # noqa: E402
                                 OPTIONS_TRACK)
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.journal.report import build_journal_report, format_journal_report  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402

TRACKS = {"equity_a": [EQUITY_TRACK], "options_c": [OPTIONS_TRACK], "options_c2": [OPTIONS_C2_TRACK],
          "options_c3": [OPTIONS_C3_TRACK], "options_c4": [OPTIONS_C4_TRACK],
          "all": [EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trade journal report (paper trading, IST).")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=None,
                        help="first trading date YYYY-MM-DD (default: today in India)")
    parser.add_argument("--to", dest="last", type=date.fromisoformat, default=None,
                        help="last trading date YYYY-MM-DD (default: same as --from)")
    parser.add_argument("--track", choices=sorted(TRACKS), default="all")
    parser.add_argument("--include-excluded", action="store_true",
                        help="also count days marked as excluded from statistics")
    args = parser.parse_args(argv)
    first = args.first or ist_today()
    last = args.last or (first if args.first else ist_today())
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
        parts = [format_journal_report(build_journal_report(repos, first, last, track,
                                                           args.include_excluded))
                 for track in TRACKS[args.track]]
        print("\n\n".join(parts))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
