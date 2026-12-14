"""Where the control panel listens (autotrade/panel/network.py, scripts/run_control_panel.py).

Rules: Streamlit only ever on 127.0.0.1; the Tailscale address (100.x) only through the
relay and only WITH a PANEL_PASSWORD; never 0.0.0.0 or a LAN / public address.
Tailscale and Streamlit are faked (no real processes)."""

from __future__ import annotations

import socket
import threading
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from autotrade.config import Settings
from autotrade.panel import network as net
from tests.test_scripts import load_script

TS_IP = "100.101.102.103"
PASSWORD_HASH = "pbkdf2_sha256$1000$abcd$" + "0" * 64


def settings(**kwargs) -> Settings:
    return Settings(_env_file=None, **kwargs)


# ---------------------------------------------------------------- panel_host setting

@pytest.mark.parametrize("value", ["0.0.0.0", "::", "192.168.1.20", "10.0.0.5", "203.0.113.7", "example.com",
                                   "100.128.0.1"])
def test_panel_host_refuses_all_interfaces_lan_and_public(value) -> None:
    with pytest.raises(ValidationError, match="not allowed"):
        settings(panel_host=value)


@pytest.mark.parametrize("value, stored", [("auto", "auto"), ("127.0.0.1", "127.0.0.1"),
                                           ("localhost", "127.0.0.1"), (TS_IP, TS_IP), ("", "auto")])
def test_panel_host_allowed_values(value, stored) -> None:
    assert settings(panel_host=value).panel_host == stored


def test_listen_address_guard() -> None:
    assert net.check_listen_address("127.0.0.1") == "127.0.0.1"
    assert net.check_listen_address(TS_IP) == TS_IP
    for bad in ("0.0.0.0", "192.168.1.20", "8.8.8.8", ""):
        with pytest.raises(ValueError):
            net.check_listen_address(bad)
    with pytest.raises(ValueError):
        net.TcpRelay("0.0.0.0", 8501)


# ---------------------------------------------------------------- binding plan

def test_without_tailscale_only_this_computer() -> None:
    plan = net.plan_binding("auto", has_password=True, find_tailscale=lambda: None)
    assert plan.mode == "local" and plan.tailscale_ip is None and plan.watch_tailscale


def test_with_tailscale_and_password_both_addresses() -> None:
    plan = net.plan_binding("auto", has_password=True, find_tailscale=lambda: TS_IP)
    assert plan.mode == "tailscale" and plan.tailscale_ip == TS_IP


def test_auto_refuses_tailscale_without_password() -> None:
    plan = net.plan_binding("auto", has_password=False, find_tailscale=lambda: TS_IP)
    assert plan.mode == "local" and plan.tailscale_ip is None and not plan.watch_tailscale
    assert "PANEL_PASSWORD is not set" in plan.message


def test_local_setting_never_uses_tailscale() -> None:
    plan = net.plan_binding("127.0.0.1", has_password=True,
                            find_tailscale=lambda: pytest.fail("must not even look"))
    assert plan.mode == "local"


def test_fixed_tailscale_address_without_password_does_not_start() -> None:
    plan = net.plan_binding(TS_IP, has_password=False, find_tailscale=lambda: TS_IP)
    assert plan.mode == "refused" and plan.exit_code == net.NO_PASSWORD_EXIT_CODE


def test_server_requires_tailscale_and_password() -> None:
    assert net.plan_binding("auto", False, lambda: TS_IP, require_tailscale=True).exit_code == \
        net.NO_PASSWORD_EXIT_CODE
    assert net.plan_binding("auto", True, lambda: None, require_tailscale=True).exit_code == \
        net.NO_TAILSCALE_EXIT_CODE
    assert net.plan_binding("auto", True, lambda: TS_IP, require_tailscale=True).tailscale_ip == TS_IP


# ---------------------------------------------------------------- Tailscale detection

def answer(out: str, code: int = 0):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=code, stdout=out)
    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_tailscale_ip_accepts_only_tailscale_addresses() -> None:
    assert net.tailscale_ip(answer("100.64.1.2\n"), command="tailscale", platform="linux") == "100.64.1.2"
    assert net.tailscale_ip(answer("192.168.1.5\n"), command="tailscale", platform="linux") is None
    assert net.tailscale_ip(answer("", code=1), command="tailscale", platform="linux") is None  # stopped

    def missing(*a, **k):
        raise FileNotFoundError("tailscale")
    assert net.tailscale_ip(missing, command="tailscale", platform="linux") is None


def test_tailscale_ip_on_windows_has_no_console_window() -> None:
    run = answer(TS_IP)
    assert net.tailscale_ip(run, command="tailscale.exe", platform="win32") == TS_IP
    assert run.calls[0][1]["creationflags"] == net.CREATE_NO_WINDOW


def test_tailscale_not_installed() -> None:
    assert net.tailscale_command("win32", which=lambda n: None, exists=lambda p: False) is None
    assert net.tailscale_command("win32", which=lambda n: None, exists=lambda p: True) == str(net.WINDOWS_TAILSCALE)


# ---------------------------------------------------------------- the launcher

class FakeProcess:
    def __init__(self, code: int = 0) -> None:
        self.code = code

    def wait(self) -> int:
        return self.code


def launch(monkeypatch, s: Settings, tailscale: str | None, argv: list[str] | None = None):
    script = load_script("run_control_panel")
    monkeypatch.setattr(script, "get_settings", lambda: s)
    started, relays = [], []

    class FakeRelay:
        def __init__(self, ip, port):
            net.check_listen_address(ip)
            relays.append((ip, port))

        def stop(self):
            pass

    code = script.main(argv or [], popen=lambda cmd, **kw: started.append(cmd) or FakeProcess(),
                       find_tailscale=lambda: tailscale, relay_factory=FakeRelay, watch_every=3600)
    return code, started, relays


def address_of(command: list[str]) -> str:
    return command[command.index("--server.address") + 1]


def test_launcher_laptop_without_tailscale_binds_127_only(monkeypatch, capsys) -> None:
    code, started, relays = launch(monkeypatch, settings(panel_password=PASSWORD_HASH), tailscale=None)
    assert code == 0 and address_of(started[0]) == "127.0.0.1" and relays == []
    assert "http://127.0.0.1:8501" in capsys.readouterr().out


def test_launcher_laptop_with_tailscale_and_password_binds_both(monkeypatch, capsys) -> None:
    code, started, relays = launch(monkeypatch, settings(panel_password=PASSWORD_HASH), tailscale=TS_IP)
    assert code == 0 and address_of(started[0]) == "127.0.0.1"  # Streamlit itself: never the 100.x
    assert relays == [(TS_IP, 8501)]
    assert f"http://{TS_IP}:8501" in capsys.readouterr().out


def test_launcher_refuses_tailscale_without_password(monkeypatch, capsys) -> None:
    code, started, relays = launch(monkeypatch, settings(), tailscale=TS_IP)
    assert code == 0 and relays == [] and address_of(started[0]) == "127.0.0.1"
    assert "PANEL_PASSWORD is not set" in capsys.readouterr().out


def test_launcher_fixed_tailscale_host_without_password_does_not_start(monkeypatch) -> None:
    code, started, relays = launch(monkeypatch, settings(panel_host=TS_IP), tailscale=TS_IP)
    assert code == net.NO_PASSWORD_EXIT_CODE and started == [] and relays == []


def test_launcher_server_mode(monkeypatch) -> None:
    code, started, relays = launch(monkeypatch, settings(panel_password=PASSWORD_HASH), TS_IP, ["--tailscale"])
    assert code == 0 and relays == [(TS_IP, 8501)] and address_of(started[0]) == "127.0.0.1"
    code, started, _ = launch(monkeypatch, settings(), TS_IP, ["--tailscale"])
    assert code == net.NO_PASSWORD_EXIT_CODE and started == []
    code, started, _ = launch(monkeypatch, settings(panel_password=PASSWORD_HASH), None, ["--tailscale"])
    assert code == net.NO_TAILSCALE_EXIT_CODE and started == []


def test_launcher_tailscale_serve_mode_is_127_only_with_password(monkeypatch, capsys) -> None:
    """AWS EC2: 'tailscale serve' publishes 127.0.0.1:8501; no relay on any other address."""
    code, started, relays = launch(monkeypatch, settings(panel_password=PASSWORD_HASH), TS_IP,
                                   ["--tailscale-serve"])
    assert code == 0 and relays == [] and address_of(started[0]) == "127.0.0.1"
    assert "tailscale serve" in capsys.readouterr().out


def test_launcher_tailscale_serve_mode_refuses_without_password(monkeypatch, capsys) -> None:
    code, started, relays = launch(monkeypatch, settings(), None, ["--tailscale-serve"])
    assert code == net.NO_PASSWORD_EXIT_CODE and started == [] and relays == []
    assert "PANEL_PASSWORD is not set" in capsys.readouterr().out


def test_launcher_modes_cannot_be_combined(monkeypatch) -> None:
    with pytest.raises(SystemExit):
        launch(monkeypatch, settings(panel_password=PASSWORD_HASH), TS_IP, ["--tailscale", "--tailscale-serve"])


def test_watcher_adds_tailscale_when_it_comes_up_and_drops_it_when_gone() -> None:
    current = {"ip": None}
    opened, said = [], []

    class Relay:
        def __init__(self, ip, port):
            opened.append(ip)
            self.stopped = False

        def stop(self):
            self.stopped = True

    watcher = net.TailscaleWatcher(8501, lambda: current["ip"], relay_factory=Relay, say=said.append)
    watcher.check_once()
    assert watcher.relay is None
    current["ip"] = TS_IP  # Tailscale started after logon
    watcher.check_once()
    assert opened == [TS_IP] and watcher.ip == TS_IP
    relay = watcher.relay
    current["ip"] = None
    watcher.check_once()
    assert relay.stopped and watcher.relay is None


# ---------------------------------------------------------------- the relay really forwards

def test_relay_forwards_bytes_both_ways() -> None:
    backend = socket.socket()
    backend.bind(("127.0.0.1", 0))
    backend.listen(1)
    backend_port = backend.getsockname()[1]

    def echo():
        conn, _ = backend.accept()
        conn.sendall(b"echo:" + conn.recv(100))
        conn.close()
    threading.Thread(target=echo, daemon=True).start()

    relay = net.TcpRelay("127.0.0.1", 0, target_port=backend_port).start()  # no Tailscale in tests
    try:
        with socket.create_connection(relay.address, timeout=5) as client:
            client.sendall(b"hello")
            assert client.recv(100) == b"echo:hello"
    finally:
        relay.stop()
        backend.close()
