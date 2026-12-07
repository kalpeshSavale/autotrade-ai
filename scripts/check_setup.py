"""Check that everything is set up, and print a PASS/FAIL table.

Run from the project folder (PowerShell):
    .\\.venv\\Scripts\\python.exe scripts\\check_setup.py

Checks: .env keys exist (values are never printed), MongoDB ping + indexes,
SmartAPI login (read-only), and 5-minute RELIANCE candles for the latest day.
Exit code is 0 if nothing FAILed, otherwise 1.
"""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.setup_check import format_table, run_checks  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    results = run_checks()
    print()
    print(format_table(results))
    failed = [r for r in results if r.status == "FAIL"]
    print()
    print("ALL CHECKS PASSED" if not failed else f"{len(failed)} CHECK(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
