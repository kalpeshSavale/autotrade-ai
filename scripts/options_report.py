"""Options journal report for a date range: results, breakdowns by exit
reason / CE vs PE / hour / days to expiry, spread and slippage, estimated IV
change, and a loss attribution estimate for every losing trade.
--track picks the track: options_c (Track C, the default), options_c2 (automatic
ATR stop + trailing target), options_c3 (the EXPERIMENT without stop-loss /
daily limit) or options_c4 (trend continuation). --compare prints all four side by side
(trades, win rate, average win/loss, largest win and loss, worst day, expectancy,
charges, net P&L, exit reasons, time in trade, MFE/MAE, with sample sizes).

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\options_report.py                                  # today
    .\\.venv\\Scripts\\python.exe scripts\\options_report.py --from 2026-12-01 --to 2026-12-31
    .\\.venv\\Scripts\\python.exe scripts\\options_report.py --track options_c2
    .\\.venv\\Scripts\\python.exe scripts\\options_report.py --compare --from 2026-12-01
Days listed in stats_exclusions are left out (the report says which and why);
add --include-excluded to count them. See scripts\\stats_exclusions.py.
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
from autotrade.db.models import OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK, OPTIONS_TRACK  # noqa: E402
from autotrade.journal.options_compare import build_comparison, format_comparison  # noqa: E402
from autotrade.journal.options_report import build_options_report, format_options_report  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Options journal report (paper trading, IST).")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=None,
                        help="first trading date YYYY-MM-DD (default: today in India)")
    parser.add_argument("--to", dest="last", type=date.fromisoformat, default=None,
                        help="last trading date YYYY-MM-DD (default: same as --from)")
    parser.add_argument("--track", choices=[OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK, OPTIONS_C4_TRACK],
                        default=OPTIONS_TRACK, help="options_c (default), options_c2 (ATR stop + trailing), "
                                                    "options_c3 (experiment without stop-loss) or "
                                                    "options_c4 (trend continuation)")
    parser.add_argument("--compare", action="store_true",
                        help="show options_c, options_c2, options_c3 and options_c4 side by side")
    parser.add_argument("--include-excluded", action="store_true",
                        help="also count days marked as excluded from statistics")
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
        if args.compare:
            print(format_comparison(build_comparison(repos, first, last, args.include_excluded)))
        else:
            print(format_options_report(build_options_report(repos, first, last, args.track,
                                                             args.include_excluded)))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
