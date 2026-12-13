"""Smoke test for the Charts page, against the REAL MongoDB (READ ONLY).

Builds the chart data exactly like the control panel's Charts page does, and prints
per chart: candles, signals (and skipped), entries, exits and stop-loss / target lines,
or the error. Nothing is written; no secret is printed.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\check_charts.py --date 2026-12-11
    .\\.venv\\Scripts\\python.exe scripts\\check_charts.py --date 2026-12-11 --track options_c2
Exit code 0 = every chart built, 1 = at least one failed.
"""

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import get_settings  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.log_redaction import install_log_redaction, short_error  # noqa: E402
from autotrade.panel.chart_data import TRACKS, ChartData, charts_for_day  # noqa: E402
from autotrade.setup_check import redact  # noqa: E402
from autotrade.timeutils import ist_today  # noqa: E402


def _universe() -> list[str]:
    try:
        from autotrade.data.nifty50 import load_nifty50_symbols
        return load_nifty50_symbols()
    except Exception:  # noqa: BLE001
        return []


def describe(chart: ChartData) -> str:
    if chart.no_data:
        return "No data for this date yet."
    c = chart.counts()
    name = chart.symbol + (f" / {chart.option_symbol}" if chart.option_symbol else "")
    premium = f", premium candles {c['premium_candles']}" if chart.is_options else ""
    text = (f"{name}: candles {c['candles']}{premium}, signals {c['signals']} (+{c['skipped']} skipped), "
            f"entries {c['entries']}, exits {c['exits']}, SL lines {c['sl_lines']}, target lines "
            f"{c['target_lines']}")
    notes = [n for n in chart.notes if not n.startswith("No data")]
    return text + "".join(f"\n      note: {n}" for n in notes)


def check(repos: Repositories, settings: object, tracks: list[str], day: date, say=print) -> int:
    failures = 0
    for track in tracks:
        say(f"[{track}] {day}")
        try:
            charts = charts_for_day(repos, settings, track, day, universe=_universe())  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - report it, then go on with the next track
            failures += 1
            say(f"    ERROR: {redact(short_error(exc, 300), settings, limit=300)}")
            continue
        for chart in charts:
            say(f"    {describe(chart)}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Charts page data from MongoDB (read only).")
    parser.add_argument("--date", type=date.fromisoformat, default=None,
                        help="trading date YYYY-MM-DD (default: today in India)")
    parser.add_argument("--track", choices=TRACKS, default=None, help="one track (default: all four)")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass
    settings = get_settings()
    install_log_redaction(settings)
    client = mongo.create_client(settings)
    try:
        repos = Repositories.from_db(mongo.get_database(client, settings))
        failures = check(repos, settings, [args.track] if args.track else list(TRACKS),
                         args.date or ist_today())
    except Exception as exc:  # noqa: BLE001 - e.g. MongoDB unreachable
        print(f"ERROR: {redact(short_error(exc, 300), settings, limit=300)}")
        return 1
    finally:
        client.close()
    print("OK: every chart was built." if failures == 0 else f"FAILED: {failures} track(s) could not be built.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
