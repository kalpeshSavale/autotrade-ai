"""Put records that could not be saved during a MongoDB outage into MongoDB.

When MongoDB was down at the end of a day, the trader wrote the waiting records
(paper orders, trades, position closes, signals, journal lines ...) to
logs\\unsaved_db_writes_<date>.jsonl. This script saves them, in their original
order. Running it twice is safe: a record that is already in MongoDB is skipped.

Run from the project folder (PowerShell):
    # 1. Look first (changes NOTHING; lists what would be written):
    .\\.venv\\Scripts\\python.exe scripts\\replay_unsaved_writes.py logs\\unsaved_db_writes_2026-12-11.jsonl --dry-run
    # 2. Save them, then move the file to logs\\replayed\\:
    .\\.venv\\Scripts\\python.exe scripts\\replay_unsaved_writes.py logs\\unsaved_db_writes_2026-12-11.jsonl --apply

Without a file name, every logs\\unsaved_db_writes_*.jsonl file is processed.
(The paper trader also does this by itself at start-up, before restart recovery.)
This script only touches MongoDB; it never talks to the broker.
"""

import argparse
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.db.replay import (format_result, move_to_replayed, pending_files, position_states,  # noqa: E402
                                 replay_file)

LOG_DIR = Path("logs")


def open_db() -> tuple[Any, Callable[[], None]]:
    from autotrade.config import get_settings
    from autotrade.db import mongo

    settings = get_settings()
    client = mongo.create_client(settings)
    mongo.ping(client)  # fail early, with a clear message, if MongoDB can't be reached
    db = mongo.get_database(client, settings)
    mongo.ensure_indexes(db)
    return db, client.close


def main(argv: list[str] | None = None, opener: Callable[[], tuple[Any, Callable[[], None]]] = open_db,
         log_dir: Path = LOG_DIR) -> int:
    parser = argparse.ArgumentParser(description="Replay MongoDB writes saved during an outage.")
    parser.add_argument("files", nargs="*", type=Path,
                        help="unsaved_db_writes_*.jsonl file(s); default: all in the logs folder")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="only list what would be written")
    mode.add_argument("--apply", action="store_true", help="write the records to MongoDB")
    parser.add_argument("--verbose", action="store_true", help="list every record, not only trading ones")
    parser.add_argument("--keep", action="store_true", help="with --apply: do not move the file afterwards")
    args = parser.parse_args(argv)

    files = list(args.files) or pending_files(log_dir)
    missing = [f for f in files if not f.is_file()]
    if missing:
        print("File not found: " + ", ".join(str(f) for f in missing))
        return 2
    if not files:
        print(f"No unsaved_db_writes_*.jsonl files in {log_dir}. Nothing to do.")
        return 0
    try:
        db, close = opener()
    except Exception as exc:
        print(f"MongoDB could not be reached ({type(exc).__name__}). Nothing was changed. "
              "Run scripts\\check_setup.py first.")
        return 1
    failed = False
    try:
        for path in files:
            result = replay_file(db, path, apply=args.apply)
            print(format_result(result, verbose=args.verbose))
            keys = result.touched_positions()
            if keys:
                print()
                print("Positions in MongoDB " + ("now:" if args.apply else "right now (before --apply):"))
                for line in position_states(db, keys):
                    print("  " + line)
            if result.errors:
                failed = True
                print(f"{result.errors} record(s) could not be replayed (see ERROR lines); the file is kept.")
            elif args.apply and not args.keep:
                print(f"File moved to {move_to_replayed(path)}")
            print()
    finally:
        close()
    if not args.apply:
        print("DRY RUN: nothing was changed. Run again with --apply to save these records.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
