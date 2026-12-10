"""List, add or remove days that are left OUT of performance statistics (per track).

The trades of an excluded day stay in MongoDB; the reports (journal, options,
comparison, control panel) just skip that day and say so. Every add/remove is
written to the audit log. The same can be done on the control panel's Reports page.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\stats_exclusions.py list
    .\\.venv\\Scripts\\python.exe scripts\\stats_exclusions.py add equity_a 2026-12-09 "why this day is wrong"
    .\\.venv\\Scripts\\python.exe scripts\\stats_exclusions.py remove equity_a 2026-12-09
"""

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.journal.exclusions import TRACKS, ExclusionError, add_exclusion, remove_exclusion  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402

ACTOR = "cli"


def open_repos() -> tuple[Any, Callable[[], None]]:
    from autotrade.config import get_settings
    from autotrade.db import mongo
    from autotrade.db.repositories import Repositories

    settings = get_settings()
    client = mongo.create_client(settings)
    return Repositories.from_db(mongo.get_database(client, settings)), client.close


def main(argv: list[str] | None = None, opener: Callable[[], tuple[Any, Callable[[], None]]] = open_repos,
         today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description="Days left out of performance statistics.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show all excluded days")
    add = sub.add_parser("add", help="exclude a day of one track")
    add.add_argument("track", choices=TRACKS)
    add.add_argument("day", type=date.fromisoformat, help="trading date YYYY-MM-DD (IST)")
    add.add_argument("reason", help="why (shown on every report)")
    remove = sub.add_parser("remove", help="count a day again")
    remove.add_argument("track", choices=TRACKS)
    remove.add_argument("day", type=date.fromisoformat, help="trading date YYYY-MM-DD (IST)")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass

    repos, close = opener()
    try:
        if args.command == "add":
            x = add_exclusion(repos, args.track, args.day, args.reason, actor=ACTOR, today=today or ist_today())
            print(f"Excluded: {x.track} {x.date} ({x.reason}). The data is kept; reports skip this day.")
        elif args.command == "remove":
            x = remove_exclusion(repos, args.track, args.day, actor=ACTOR)
            print(f"Removed: {x.track} {x.date} is counted in the statistics again.")
        else:
            found = repos.stats_exclusions.find()
            if not found:
                print("No excluded days.")
            for x in found:
                print(f"{x.track:<11} {x.date}  {x.reason}  (added by {x.created_by})")
    except ExclusionError as exc:
        print(f"Not done: {exc}")
        return 1
    finally:
        close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
