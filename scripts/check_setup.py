"""Check that everything is set up, and print a PASS/FAIL table.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\check_setup.py
    .\\.venv\\Scripts\\python.exe scripts\\check_setup.py --alert   (also send a Telegram alert on FAIL)

Checks: .env keys exist (values are never printed), MongoDB ping + indexes,
SmartAPI login (read-only), and 5-minute RELIANCE candles for the latest day.
With --alert, a failed check sends a Telegram message listing the failed
check names (no secrets); if MongoDB failed it also says to add this
computer's current public IP in Atlas -> Network Access, and shows that IP.
MongoDB Atlas IP auto-update: the public IP is looked up before the MongoDB test.
If MongoDB is unreachable and ATLAS_PUBLIC_KEY / ATLAS_PRIVATE_KEY / ATLAS_PROJECT_ID
are in .env, that IP is added to Atlas -> Network Access as a TEMPORARY entry (7 days),
the MongoDB test is repeated, and a Telegram message says so (see
autotrade/ops/atlas_access.py). Without the keys, or if Atlas refuses, the reason is
shown and (with --alert) sent with the usual "add it in Atlas" alert.
A rate-limit answer from Angel One on the RELIANCE candle check is a WARN (not a
FAIL) when login and MongoDB pass: the trader pauses history requests by itself.
Exit code is 0 if nothing FAILed (warnings are OK), otherwise 1.
"""

import argparse
import logging
import socket
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.alerts.daily_start import (failed_checks_message, ip_added_message, public_ip,  # noqa: E402
                                          send_now)
from autotrade.ops.atlas_access import AtlasAccessResult, ensure_ip_access  # noqa: E402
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


class AtlasStep:
    """Runs the Atlas IP update for run_checks() and remembers what happened."""

    def __init__(self, ensure: Callable[..., AtlasAccessResult] = ensure_ip_access,
                 ip_lookup: Callable[[], str | None] = public_ip) -> None:
        self.ensure = ensure
        self.ip: str | None = None
        self.result: AtlasAccessResult | None = None
        self.settings: Any = None

        def lookup() -> str | None:
            self.ip = ip_lookup()
            return self.ip
        self.ip_lookup = lookup

    def __call__(self, settings: Any, ip: str | None) -> AtlasAccessResult:
        self.settings = settings
        print(f"MongoDB unreachable: trying to add this computer's public IP ({ip or 'unknown'}) "
              "to the Atlas access list...")
        self.result = self.ensure(settings, ip, host=socket.gethostname())
        print(f"Atlas: {self.result.reason}")
        return self.result

    def report_added(self, sender: Callable[[Any, str], bool] | None = None) -> str | None:
        """Telegram message when an IP was added automatically (always, not only with --alert)."""
        if self.result is None or self.result.outcome != "added":
            return None
        text = ip_added_message(self.result.ip or "?", self.result.delete_after, socket.gethostname())
        sender = sender or send_now
        return "Telegram: IP-added message sent." if sender(self.settings, text) else \
            "Telegram: IP-added message NOT sent (not configured or not reachable)."


def main(argv: list[str] | None = None, atlas: AtlasStep | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that AutoTrade AI is set up.")
    parser.add_argument("--alert", action="store_true",
                        help="send a Telegram alert if any check FAILS")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    atlas = atlas or AtlasStep()
    results = run_checks(atlas_fix=atlas, ip_lookup=atlas.ip_lookup)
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
    added = atlas.report_added()
    if added:
        print(added)
    if failed and args.alert:
        print(send_failure_alert(results, ip_lookup=lambda: atlas.ip or public_ip()))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
