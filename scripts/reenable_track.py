"""Re-enable an options track that was switched off today after an ERROR.

It only clears today's "switched off" (error) state in MongoDB. It refuses if
the manual kill switch is ON, if the track's daily loss limit fired today, or
if the track was switched off by a SAFETY error. The change goes to the audit
log and Telegram. Restart the bot afterwards so the track starts again.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\reenable_track.py --track options_c3 --status
    .\\.venv\\Scripts\\python.exe scripts\\reenable_track.py --track options_c3
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.options.reenable import (TRACKS, ReenableError, refusal, reenable_track,  # noqa: E402
                                        switched_off_today)
from autotrade.timeutils import utc_now  # noqa: E402

ACTOR = "cli"


def open_repos() -> tuple[Any, Any, Callable[[], None]]:
    from autotrade.config import get_settings
    from autotrade.db import mongo
    from autotrade.db.repositories import Repositories

    settings = get_settings()
    client = mongo.create_client(settings)
    return Repositories.from_db(mongo.get_database(client, settings)), settings, client.close


def telegram(settings: Any, text: str) -> None:
    try:
        from autotrade.alerts.daily_start import header, send_now
        send_now(settings, f"{header()}\n{text}")
    except Exception as exc:  # noqa: BLE001 - the change is done; Telegram is a bonus
        print(f"(Telegram message not sent: {type(exc).__name__})")


def main(argv: list[str] | None = None, opener: Callable[[], tuple[Any, Any, Callable[[], None]]] = open_repos,
         now: datetime | None = None, notify: Callable[[Any, str], None] = telegram) -> int:
    parser = argparse.ArgumentParser(description="Re-enable an options track for today (paper only).")
    parser.add_argument("--track", required=True, choices=TRACKS)
    parser.add_argument("--status", action="store_true", help="only show the state, change nothing")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass
    now = now or utc_now()
    repos, settings, close = opener()
    try:
        if args.status:
            off = switched_off_today(repos, args.track, now)
            print(f"{args.track}: " + (f"switched OFF today ({off.get('reason', 'error')})" if off
                                       else "not switched off today"))
            why_not = refusal(repos, settings, args.track, now)
            print("Re-enable: " + ("allowed" if why_not is None else f"not possible — {why_not}"))
            return 0
        message = reenable_track(repos, settings, args.track, actor=ACTOR, now=now)
    except ReenableError as exc:
        print(f"Not done: {exc}")
        return 1
    finally:
        close()
    print(message)
    notify(settings, f"{args.track} re-enabled for today (command line). Restart the bot to start it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
