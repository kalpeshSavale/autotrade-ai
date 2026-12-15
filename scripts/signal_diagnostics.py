"""Why were there (no) signals? Entry conditions per 5-minute candle, from stored candles.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\signal_diagnostics.py --from 2026-12-15 --track options_c
    .\\.venv\\Scripts\\python.exe scripts\\signal_diagnostics.py --from 2026-12-14 --to 2026-12-15 --track equity_a
On the server:
    sudo -u autotrade bash -c 'cd /opt/autotrade && .venv/bin/python scripts/signal_diagnostics.py --from 2026-12-15 --track options_c'

Shows every candle with a fresh EMA cross and the condition(s) that failed, how often
each condition failed, and the "near misses" (all but one condition true).
"live seen: yes / no" says whether the live trader recorded the same result for that candle.
--track options_c4 shows its own rules, plus a HINDSIGHT view (an estimate, not real trades) of
what it would have done on the stored candles:
    .\\.venv\\Scripts\\python.exe scripts\\signal_diagnostics.py --from 2026-12-09 --to 2026-12-15 --track options_c4
--all lists every near miss (normally the ones without a cross are cut after 40 lines).
It only READS MongoDB: no broker, no trades, nothing is changed. Times are IST.
"""

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import get_settings  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.journal.signal_diagnostics import DIAGNOSED_TRACKS, build_diagnostics, format_diagnostics  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Signal diagnostics from stored candles (read-only, IST).")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, default=None,
                        help="first trading date YYYY-MM-DD (default: today in India)")
    parser.add_argument("--to", dest="last", type=date.fromisoformat, default=None,
                        help="last trading date YYYY-MM-DD (default: same as --from)")
    parser.add_argument("--track", choices=list(DIAGNOSED_TRACKS), required=True)
    parser.add_argument("--all", action="store_true", help="list every near miss")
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
        print(format_diagnostics(build_diagnostics(repos, settings, first, last, args.track), args.all))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
