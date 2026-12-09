"""Send one Telegram alert (used by scripts\\start_trading_day.ps1).

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\send_alert.py "Paper trader restarted (1 of 5)"

The text gets the usual "HH:MM IST | System | PAPER" first line. The bot
token and chat id are read from .env by the program; they are never printed.
If Telegram is not configured, nothing is sent and the exit code is 1
(the start-up script ignores that and carries on).
"""

import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.alerts.daily_start import header, send_now  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.log_redaction import install_log_redaction, redact_text  # noqa: E402


def main(argv: list[str] | None = None, sender: Callable[[Any, str], bool] = send_now) -> int:
    args = sys.argv[1:] if argv is None else argv
    text = " ".join(args).strip()
    if not text:
        print('Usage: scripts\\send_alert.py "message text"')
        return 2
    settings = get_settings()
    install_log_redaction(settings)
    if sender(settings, f"{header()}\n{text}"):
        print("Telegram alert sent.")
        return 0
    print("Telegram alert NOT sent (Telegram not configured or not reachable).")
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # never show a raw traceback (it could contain the token)
        print(redact_text(f"ERROR: {type(error).__name__}: {error}"))
        raise SystemExit(1)
