"""Where the control panel listens: this computer, plus (optionally) Tailscale.

Rules (PAPER TRADING ONLY; the panel never trades):
* Streamlit itself ALWAYS listens on 127.0.0.1 (this computer only).
* If the panel may be reachable through Tailscale, a tiny relay (TcpRelay) listens on
  the Tailscale address (100.x.y.z) and passes the bytes to 127.0.0.1. Streamlit can
  only listen on one address, so this is how the panel gets BOTH addresses.
* NEVER 0.0.0.0, never a LAN (192.168.x) or public address: check_listen_address()
  refuses everything that is not 127.0.0.1 or a Tailscale (100.64.0.0/10) address.
* Reachable via Tailscale = PANEL_PASSWORD is required. Without it the Tailscale
  address is refused (panel_host "auto": this computer only, with a warning;
  a fixed Tailscale address or the server's --tailscale: the panel does not start).
* panel_host "auto": if Tailscale is not up yet (e.g. just after Windows logon) the
  launcher looks again every 30 s and opens the Tailscale address once it appears.
"""

from __future__ import annotations

import ipaddress
import logging
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel

from autotrade.config import TAILSCALE_NETWORK

logger = logging.getLogger(__name__)

LOCALHOST = "127.0.0.1"
WINDOWS_TAILSCALE = Path(r"C:\Program Files\Tailscale\tailscale.exe")
CREATE_NO_WINDOW = 0x08000000  # Windows: no console window flashes for `tailscale ip`
NO_TAILSCALE_EXIT_CODE = 2
NO_PASSWORD_EXIT_CODE = 5

Mode = Literal["local", "tailscale", "refused"]


class BindPlan(BaseModel):
    mode: Mode
    tailscale_ip: str | None = None
    watch_tailscale: bool = False  # "auto" without Tailscale yet: look again later
    message: str = ""
    exit_code: int = 0


def is_tailscale_address(text: str | None) -> bool:
    try:
        address = ipaddress.ip_address(str(text or "").strip())
    except ValueError:
        return False
    return address.version == 4 and address in TAILSCALE_NETWORK


def check_listen_address(host: str) -> str:
    """Only 127.0.0.1 or a Tailscale address may ever be listened on."""
    if host == LOCALHOST or is_tailscale_address(host):
        return host
    raise ValueError(f"refusing to listen on {host!r}: only 127.0.0.1 or a Tailscale address (100.x)")


def tailscale_command(platform: str = sys.platform, which: Callable[[str], str | None] = shutil.which,
                      exists: Callable[[Path], bool] = Path.exists) -> str | None:
    found = which("tailscale")
    if found:
        return found
    if platform == "win32" and exists(WINDOWS_TAILSCALE):
        return str(WINDOWS_TAILSCALE)
    return None


def tailscale_ip(run: Callable[..., Any] = subprocess.run, command: str | None = None,
                 platform: str = sys.platform) -> str | None:
    """This computer's Tailscale IPv4 address, or None (not installed, not running, logged out)."""
    command = command or tailscale_command(platform)
    if not command:
        return None
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10, "check": False}
    if platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        result = run([command, "ip", "-4"], **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(result, "returncode", 0) != 0:
        return None
    for word in (result.stdout or "").split():
        if is_tailscale_address(word):
            return word.strip()
    return None


def plan_binding(panel_host: str, has_password: bool, find_tailscale: Callable[[], str | None],
                 require_tailscale: bool = False) -> BindPlan:
    """Decide where to listen. Streamlit is always on 127.0.0.1; this decides the Tailscale part."""
    if require_tailscale or is_tailscale_address(panel_host):
        # The server (--tailscale) or a fixed Tailscale address in panel_host: must work, else no start.
        if not has_password:
            return BindPlan(mode="refused", exit_code=NO_PASSWORD_EXIT_CODE, message=(
                "REFUSED: the panel would be reachable via Tailscale but PANEL_PASSWORD is not set "
                "in .env. Make one with scripts\\hash_panel_password.py. The panel is NOT started."))
        address = find_tailscale()
        if require_tailscale and not address:
            return BindPlan(mode="refused", exit_code=NO_TAILSCALE_EXIT_CODE, message=(
                "ERROR: no Tailscale address found (is Tailscale installed and logged in? "
                "Run: tailscale up). The panel is NOT started."))
        wanted = address if require_tailscale else panel_host
        if address and address != wanted:
            return BindPlan(mode="refused", exit_code=NO_TAILSCALE_EXIT_CODE, message=(
                f"ERROR: panel_host is {wanted} but this computer's Tailscale address is {address}. "
                "Use panel_host \"auto\". The panel is NOT started."))
        return BindPlan(mode="tailscale", tailscale_ip=wanted, watch_tailscale=address is None,
                        message=f"Tailscale: http://{wanted}:<port>" + ("" if address else " (waiting for Tailscale)"))
    if panel_host != "auto":
        return BindPlan(mode="local", message="This computer only (panel_host 127.0.0.1).")
    address = find_tailscale()
    if not has_password:
        note = (f"Tailscale is running ({address}) but " if address else "")
        return BindPlan(mode="local", message=(
            f"{note}PANEL_PASSWORD is not set: the panel stays on this computer only (127.0.0.1). "
            "To open it from your phone via Tailscale, set PANEL_PASSWORD (scripts\\hash_panel_password.py)."))
    if address:
        return BindPlan(mode="tailscale", tailscale_ip=address, message=f"Tailscale: http://{address}:<port>")
    return BindPlan(mode="local", watch_tailscale=True, message=(
        "Tailscale is not running: this computer only for now; the Tailscale address is "
        "added automatically when Tailscale starts."))


class TcpRelay:
    """Listens on listen_host:port and forwards every connection to 127.0.0.1:target_port."""

    def __init__(self, listen_host: str, port: int, target_port: int | None = None,
                 target_host: str = LOCALHOST) -> None:
        self.listen_host = check_listen_address(listen_host)
        self.port = port
        self.target = (target_host, target_port or port)
        self._server: socket.socket | None = None
        self._stop = threading.Event()

    def start(self) -> "TcpRelay":
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform == "win32":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)  # type: ignore[attr-defined]
        server.bind((self.listen_host, self.port))
        server.listen(32)
        self._server = server
        threading.Thread(target=self._accept_loop, name=f"panel-relay-{self.listen_host}", daemon=True).start()
        return self

    @property
    def address(self) -> tuple[str, int]:
        assert self._server is not None
        return self._server.getsockname()[:2]

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass

    def _accept_loop(self) -> None:
        assert self._server is not None
        while not self._stop.is_set():
            try:
                client, _ = self._server.accept()
            except OSError:
                return  # closed
            try:
                upstream = socket.create_connection(self.target, timeout=10)
                upstream.settimeout(None)
            except OSError as exc:
                logger.warning("Panel relay: Streamlit not reachable (%s)", exc)
                client.close()
                continue
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=_pipe, args=(a, b), daemon=True).start()


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, target):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class TailscaleWatcher:
    """panel_host "auto": open (or move) the Tailscale relay when Tailscale comes up / changes."""

    def __init__(self, port: int, find_tailscale: Callable[[], str | None], every: float = 30.0,
                 relay_factory: Callable[[str, int], Any] = lambda ip, port: TcpRelay(ip, port).start(),
                 say: Callable[[str], None] = print) -> None:
        self.port, self.find, self.every = port, find_tailscale, every
        self.relay_factory, self.say = relay_factory, say
        self.relay: Any = None
        self.ip: str | None = None
        self._stop = threading.Event()

    def check_once(self) -> None:
        address = self.find()
        if address == self.ip:
            return
        if self.relay is not None:
            self.relay.stop()
            self.relay, self.ip = None, None
            self.say("Tailscale address gone: the panel is on this computer only now.")
        if address:
            try:
                self.relay = self.relay_factory(address, self.port)
                self.ip = address
                self.say(f"Tailscale is up: panel also at http://{address}:{self.port}")
            except OSError as exc:
                self.say(f"Could not open the Tailscale address {address}: {exc}")

    def start(self) -> "TailscaleWatcher":
        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.check_once()
                except Exception as exc:  # noqa: BLE001 - never stop the panel
                    logger.warning("Tailscale watcher: %s", exc)
                self._stop.wait(self.every)
        threading.Thread(target=loop, name="tailscale-watcher", daemon=True).start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self.relay is not None:
            self.relay.stop()
