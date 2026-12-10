"""Make a hash for PANEL_PASSWORD (so the real password is not stored in .env).

Run (PowerShell, from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\hash_panel_password.py
Type the password twice (it is not shown). Copy the printed line into .env:
    PANEL_PASSWORD=pbkdf2_sha256$...
"""

import getpass
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.panel.auth import hash_password  # noqa: E402

MIN_LENGTH = 8


def main(ask: Callable[[str], str] = getpass.getpass) -> int:
    first = ask("New control panel password: ")
    if len(first) < MIN_LENGTH:
        print(f"Too short: use at least {MIN_LENGTH} characters.")
        return 1
    if ask("Same password again: ") != first:
        print("The two passwords are different. Nothing changed.")
        return 1
    print("Put this line in .env (replacing any old PANEL_PASSWORD line):")
    print(f"PANEL_PASSWORD={hash_password(first)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
