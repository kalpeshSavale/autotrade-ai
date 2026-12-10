"""Check that everything is set up, and print a PASS/FAIL table.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\check_setup.py
    .\\.venv\\Scripts\\python.exe scripts\\check_setup.py --alert   (also send a Telegram alert on FAIL)

Checks: .env keys exist (values are never printed), MongoDB ping + indexes,
SmartAPI login (read-only), and 5-minute RELIANCE candles for the latest day.
With --alert, a failed check sends a Telegram message listing the failed
check names (no secrets); if MongoDB failed it also says to add this
computer's current public IP in Atlas -> Network Access, and shows that IP.
A rate-limit answer from Angel One on the RELIANCE candle check is a WARN (not a
FAIL) when login and MongoDB pass: the trader pauses history requests by itself.
Exit code is 0 if nothing FAILed (warnings are OK), otherwise 1.
"""

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.alerts.daily_start import failed_checks_message, public_ip, send_now  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.log_redaction import install_log_redaction, short_error  # noqa: E402
from autotrade.setup_check import CheckResult, format_table, run_checks  # noqa: E402


def send_failure_alert(results: list[CheckResult], settings_loader: Callable[[], Any] = get_settings,
                       ip_lookup: Callable[[], str | None] = public_ip,
                       sender: Callable[[Any, str], bool] = send_now) -> str:
    """Send the "checks failed" alert. Returns a one-line status to print. Never raises."""
    text = failed_checks_message(results, ip_lookup=ip_lookup)
    if text is None:
        return "No failed checks: no alert needed."
    try:
        settings = settings_loader()
        install_log_redaction(settings)
    except Exception as exc:  # settings themselves are broken: nothing to send with
        return f"Telegram alert NOT sent (settings could not be loaded: {short_error(exc)})"
    if sender(settings, text):
        return "Telegram alert sent."
    return "Telegram alert NOT sent (Telegram not configured or not reachable)."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that AutoTrade AI is set up.")
    parser.add_argument("--alert", action="store_true",
                        help="send a Telegram alert if any check FAILS")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    results = run_checks()
    print()
    print(format_table(results))
    failed = [r for r in results if r.status == "FAIL"]
    warned = [r for r in results if r.status == "WARN"]
    print()
    if failed:
        print(f"{len(failed)} CHECK(S) FAILED")
    elif warned:
        print(f"ALL CHECKS PASSED ({len(warned)} warning(s): {', '.join(r.name for r in warned)})")
    else:
        print("ALL CHECKS PASSED")
    if failed and args.alert:
        print(send_failure_alert(results))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
