"""Start the CONTROL PANEL (web page) for the paper trader.

Windows (PowerShell, from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\run_control_panel.py
Linux server: runs as the systemd service autotrade-panel (see deploy/README.md).

The address and port come from the settings (panel_host / panel_port in
config/settings.json; default 127.0.0.1:8501 = only this computer). On the
server set panel_host to the Tailscale address so only your Tailscale devices
can open it. Then open http://<panel_host>:<panel_port> in a browser.
"""

import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import PROJECT_ROOT, Settings, get_settings  # noqa: E402
from autotrade.log_redaction import redact_text  # noqa: E402
from autotrade.panel.auth import password_required  # noqa: E402

APP = PROJECT_ROOT / "app" / "control_panel.py"


def build_command(settings: Settings, python: str = sys.executable) -> list[str]:
    return [python, "-m", "streamlit", "run", str(APP),
            "--server.address", settings.panel_host, "--server.port", str(settings.panel_port),
            "--server.headless", "true", "--browser.gatherUsageStats", "false",
            "--runner.magicEnabled", "false"]


def main(argv: list[str] | None = None, call: Callable[..., Any] = subprocess.call) -> int:
    settings = get_settings()  # stops here if EXECUTION_MODE is not "paper"
    host, port = settings.panel_host, settings.panel_port
    print(f"AutoTrade AI control panel (PAPER TRADING ONLY): http://{host}:{port}")
    if host in ("0.0.0.0", "::"):
        print("WARNING: panel_host listens on ALL network interfaces. On the server use the "
              "Tailscale address instead.")
    if not password_required(settings):
        print("Note: no PANEL_PASSWORD set; anyone who can reach this address can use the panel.")
    print("Press Ctrl+C to stop the panel (the trading bot keeps running).")
    return int(call(build_command(settings), cwd=str(PROJECT_ROOT)) or 0)


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(0)
    except Exception as error:  # never show a raw traceback (could contain settings)
        print(redact_text(f"ERROR: {type(error).__name__}: {error}"))
        raise SystemExit(1)
