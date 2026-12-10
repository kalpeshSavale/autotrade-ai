"""Server health check: disk, memory, time sync, MongoDB, Angel One, services.

Linux server:   .venv/bin/python scripts/healthcheck.py
Windows:        .\\.venv\\Scripts\\python.exe scripts\\healthcheck.py
Add --telegram to also send the result as a Telegram message ("Server OK" or
"Server PROBLEM"). The autotrade-healthcheck.timer runs that every day at 08:40 IST.
The control panel (Setup page) shows the same checks.

Angel One is only checked for reachability (a TLS connection): no login and no
data request. Exit code 0 = no FAIL, 1 = at least one FAIL.
"""

import argparse
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.alerts.daily_start import send_now  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.log_redaction import install_log_redaction, redact_text  # noqa: E402
from autotrade.ops.healthcheck import healthy, run_healthcheck, telegram_message  # noqa: E402
from autotrade.ops.host_lock import this_host  # noqa: E402
from autotrade.setup_check import format_table  # noqa: E402


def main(argv: list[str] | None = None, checks: Callable[..., list[Any]] = run_healthcheck,
         send: Callable[[Any, str], bool] = send_now) -> int:
    parser = argparse.ArgumentParser(description="AutoTrade AI server health check (paper trading only)")
    parser.add_argument("--telegram", action="store_true", help="also send the result to Telegram")
    args = parser.parse_args([] if argv is None else argv)
    settings = get_settings()  # stops here if EXECUTION_MODE is not "paper"
    install_log_redaction(settings)
    results = checks(settings)
    print(format_table(results))
    ok = healthy(results)
    print("\nHealth: OK" if ok else "\nHealth: PROBLEM (see FAIL lines above)")
    if args.telegram:
        sent = send(settings, telegram_message(results, this_host()))
        print("Telegram message sent." if sent else "Telegram message NOT sent (not configured or failed).")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as error:  # never show a raw traceback (could contain settings)
        print(redact_text(f"ERROR: {type(error).__name__}: {error}"))
        raise SystemExit(1)
