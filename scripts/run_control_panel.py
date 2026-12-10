"""Start the CONTROL PANEL (web page) for the paper trader.

Windows (PowerShell, from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\run_control_panel.py
Linux server: runs as the systemd service autotrade-panel (see deploy/README.md).

The address and port come from the settings (panel_host / panel_port in
config/settings.json; default 127.0.0.1:8501 = only this computer). On the
server set panel_host to the Tailscale address so only your Tailscale devices
can open it. Then open http://<panel_host>:<panel_port> in a browser.

--tailscale (used by the server's systemd service): listen on this machine's
Tailscale IPv4 address (from `tailscale ip -4`) instead of panel_host. If no
Tailscale address is found the panel does NOT start (it never falls back to
listening on all network interfaces); systemd tries again 10 seconds later.
"""

import argparse
import ipaddress
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import PROJECT_ROOT, Settings, get_settings  # noqa: E402
from autotrade.log_redaction import redact_text  # noqa: E402
from autotrade.panel.auth import password_required  # noqa: E402

APP = PROJECT_ROOT / "app" / "control_panel.py"
TAILSCALE_RANGE = ipaddress.ip_network("100.64.0.0/10")  # Tailscale (CGNAT) addresses
NO_TAILSCALE_EXIT_CODE = 2


def tailscale_ip(run: Callable[..., Any] = subprocess.run) -> str | None:
    """This machine's Tailscale IPv4 address, or None (not installed / not logged in)."""
    try:
        result = run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (result.stdout or "").split():
        try:
            address = ipaddress.ip_address(line.strip())
        except ValueError:
            continue
        if address.version == 4 and address in TAILSCALE_RANGE:
            return str(address)
    return None


def build_command(settings: Settings, python: str = sys.executable) -> list[str]:
    return [python, "-m", "streamlit", "run", str(APP),
            "--server.address", settings.panel_host, "--server.port", str(settings.panel_port),
            "--server.headless", "true", "--browser.gatherUsageStats", "false",
            "--runner.magicEnabled", "false"]


def main(argv: list[str] | None = None, call: Callable[..., Any] = subprocess.call,
         find_tailscale: Callable[[], str | None] = tailscale_ip) -> int:
    parser = argparse.ArgumentParser(description="AutoTrade AI control panel (paper trading only)")
    parser.add_argument("--tailscale", action="store_true",
                        help="listen on this machine's Tailscale address (server)")
    args = parser.parse_args([] if argv is None else argv)
    settings = get_settings()  # stops here if EXECUTION_MODE is not "paper"
    if args.tailscale:
        address = find_tailscale()
        if not address:
            print("ERROR: no Tailscale address found (is Tailscale installed and logged in? "
                  "Run: sudo tailscale up). The panel is NOT started.")
            return NO_TAILSCALE_EXIT_CODE
        settings = settings.model_copy(update={"panel_host": address})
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
