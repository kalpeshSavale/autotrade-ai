"""Start the CONTROL PANEL (web page) for the paper trader.

Windows (PowerShell, from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\run_control_panel.py
At Windows logon (hidden window): scripts\\register_panel_task.ps1 (docs\\LAPTOP_SETUP.md).
Linux server: runs as the systemd service autotrade-panel with --tailscale (deploy/README.md).

Where it listens (panel_host in config/settings.json, see autotrade/panel/network.py):
  * always http://127.0.0.1:<panel_port> (this computer);
  * "auto" (default): ALSO http://<Tailscale address>:<panel_port> if Tailscale runs and
    PANEL_PASSWORD is set; if Tailscale starts later, that address is added then;
  * "127.0.0.1": this computer only.
It NEVER listens on 0.0.0.0 or a LAN / public address. Reachable via Tailscale =
PANEL_PASSWORD required; without it the Tailscale address is refused.

--tailscale (older server setup): the Tailscale address is required (and the password);
if either is missing the panel does NOT start (systemd tries again 10 seconds later).

--tailscale-serve (the AWS EC2 server, docs/AWS_SETUP.md): Streamlit listens on
127.0.0.1 ONLY and there is no relay; "tailscale serve" publishes it (HTTPS) to your
own Tailscale devices. Because every Tailscale device can then reach it,
PANEL_PASSWORD is REQUIRED: without it the panel does NOT start.
"""

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.config import PROJECT_ROOT, Settings, get_settings  # noqa: E402
from autotrade.log_redaction import redact_text  # noqa: E402
from autotrade.panel.auth import password_required  # noqa: E402
from autotrade.panel.network import (LOCALHOST, NO_PASSWORD_EXIT_CODE, NO_TAILSCALE_EXIT_CODE,  # noqa: E402,F401
                                     TailscaleWatcher, TcpRelay, plan_binding, tailscale_ip)

APP = PROJECT_ROOT / "app" / "panel_server.py"  # control_panel.py + the cookie routes


def build_command(settings: Settings, python: str = sys.executable) -> list[str]:
    """Streamlit always listens on 127.0.0.1 only; Tailscale goes through TcpRelay."""
    return [python, "-m", "streamlit", "run", str(APP),
            "--server.address", LOCALHOST, "--server.port", str(settings.panel_port),
            "--server.headless", "true", "--browser.gatherUsageStats", "false",
            "--runner.magicEnabled", "false"]


def main(argv: list[str] | None = None, popen: Callable[..., Any] = subprocess.Popen,
         find_tailscale: Callable[[], str | None] = tailscale_ip,
         relay_factory: Callable[[str, int], Any] = lambda ip, port: TcpRelay(ip, port).start(),
         watch_every: float = 30.0) -> int:
    parser = argparse.ArgumentParser(description="AutoTrade AI control panel (paper trading only)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tailscale", action="store_true",
                      help="server: the Tailscale address is required (and PANEL_PASSWORD)")
    mode.add_argument("--tailscale-serve", action="store_true",
                      help="server behind 'tailscale serve': 127.0.0.1 only, PANEL_PASSWORD required")
    args = parser.parse_args([] if argv is None else argv)
    settings = get_settings()  # stops here if EXECUTION_MODE is not "paper"
    port = settings.panel_port
    if args.tailscale_serve:
        return serve_locally(settings, port, popen)
    plan = plan_binding(settings.panel_host, password_required(settings), find_tailscale,
                        require_tailscale=args.tailscale)
    if plan.mode == "refused":
        print(plan.message)
        return plan.exit_code

    print("AutoTrade AI control panel (PAPER TRADING ONLY)")
    print(f"  This computer: http://{LOCALHOST}:{port}")
    if plan.message:
        print("  " + plan.message.replace("<port>", str(port)))
    if not password_required(settings):
        print("  Note: no PANEL_PASSWORD set (fine while only this computer can open the panel).")
    relay = watcher = None
    if plan.mode == "tailscale" and plan.tailscale_ip and not plan.watch_tailscale:
        try:
            relay = relay_factory(plan.tailscale_ip, port)
        except OSError as exc:
            print(f"ERROR: cannot listen on the Tailscale address {plan.tailscale_ip}:{port} ({exc}). "
                  "The panel is NOT started.")
            return NO_TAILSCALE_EXIT_CODE
    elif plan.watch_tailscale:
        wanted = plan.tailscale_ip  # a fixed address in panel_host: only that one
        find = find_tailscale if wanted is None else (lambda: wanted if find_tailscale() == wanted else None)
        watcher = TailscaleWatcher(port, find, every=watch_every, relay_factory=relay_factory).start()
    print("Press Ctrl+C to stop the panel (the trading bot keeps running).")
    process = popen(build_command(settings), cwd=str(PROJECT_ROOT))
    try:
        return int(process.wait() or 0)
    finally:
        if relay is not None:
            relay.stop()
        if watcher is not None:
            watcher.stop()


def serve_locally(settings: Settings, port: int, popen: Callable[..., Any]) -> int:
    """--tailscale-serve: Streamlit on 127.0.0.1 only; 'tailscale serve' forwards to it."""
    if not password_required(settings):
        print("REFUSED: 'tailscale serve' makes the panel reachable from your Tailscale devices, but "
              "PANEL_PASSWORD is not set in .env. Make one with scripts/hash_panel_password.py. "
              "The panel is NOT started.")
        return NO_PASSWORD_EXIT_CODE
    print("AutoTrade AI control panel (PAPER TRADING ONLY)")
    print(f"  Listening on http://{LOCALHOST}:{port} only (published by 'tailscale serve'; password on)")
    process = popen(build_command(settings), cwd=str(PROJECT_ROOT))
    return int(process.wait() or 0)


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(0)
    except Exception as error:  # never show a raw traceback (could contain settings)
        print(redact_text(f"ERROR: {type(error).__name__}: {error}"))
        raise SystemExit(1)
