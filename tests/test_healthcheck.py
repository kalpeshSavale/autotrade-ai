"""Server health check (autotrade/ops/healthcheck.py, scripts/healthcheck.py) and the
headless / server parts of the panel launcher. Every outside call is faked."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock

from autotrade.console import disable_quickedit as real_disable_quickedit  # before conftest stubs it
from autotrade.ops import healthcheck as hc
from autotrade.ops.host_lock import HostLock
from autotrade.setup_check import CheckResult
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist
from tests.test_scripts import load_script


def usage(total_gb: float, free_gb: float):
    return lambda path: SimpleNamespace(total=total_gb * 1e9, used=(total_gb - free_gb) * 1e9, free=free_gb * 1e9)


def test_disk_levels() -> None:
    assert hc.check_disk(usage=usage(50, 30)).status == "PASS"
    assert hc.check_disk(usage=usage(50, 5)).status == "WARN"
    assert hc.check_disk(usage=usage(50, 0.5)).status == "FAIL"


def test_memory_levels() -> None:
    assert hc.check_memory(lambda: (1500.0, 4000.0)).status == "PASS"
    assert hc.check_memory(lambda: (300.0, 4000.0)).status == "WARN"
    assert hc.check_memory(lambda: (100.0, 4000.0)).status == "FAIL"
    assert hc.check_memory(lambda: None).status == "SKIP"


def test_linux_meminfo_is_read(tmp_path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:  4096000 kB\nMemFree: 100 kB\nMemAvailable:  2048000 kB\n", encoding="ascii")
    available, total = hc.memory_info("linux", meminfo)
    assert round(available) == 2000 and round(total) == 4000


def fake_run(outputs: dict[str, str]):
    calls: list[list[str]] = []

    def run(command, **kwargs):
        assert kwargs["timeout"] > 0 and kwargs["check"] is False and "shell" not in kwargs
        calls.append(command)
        key = command[-1] if command[0] == "systemctl" else command[3]
        return SimpleNamespace(returncode=0, stdout=outputs.get(key, "") + "\n", stderr="")
    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_time_sync() -> None:
    ok = fake_run({"NTPSynchronized": "yes", "Timezone": "Asia/Kolkata"})
    assert hc.check_time_sync(ok, "linux").status == "PASS"
    assert hc.check_time_sync(fake_run({"NTPSynchronized": "no", "Timezone": "Asia/Kolkata"}), "linux").status == "FAIL"
    assert hc.check_time_sync(fake_run({"NTPSynchronized": "yes", "Timezone": "Etc/UTC"}), "linux").status == "WARN"
    assert hc.check_time_sync(ok, "win32").status == "SKIP"


def test_services(settings) -> None:
    run = fake_run({"autotrade-bot.service": "inactive", "autotrade-bot.timer": "active",
                    "autotrade-panel.service": "active"})
    results = {r.name: r for r in hc.check_services(settings, run, "linux")}
    assert results["Bot service"].status == "PASS"  # inactive before 08:45 is normal
    assert results["08:45 timer"].status == "PASS"
    assert results["Panel service"].status == "PASS"
    assert all(c[:2] == ["systemctl", "is-active"] for c in run.calls)  # only looks, no sudo
    broken = fake_run({"autotrade-bot.service": "failed", "autotrade-bot.timer": "inactive"})
    results = {r.name: r for r in hc.check_services(settings, broken, "linux")}
    assert results["Bot service"].status == "WARN"
    assert results["08:45 timer"].status == "FAIL" and "will NOT start" in results["08:45 timer"].detail
    assert hc.check_services(settings, run, "win32")[0].status == "SKIP"


def test_mongodb_check_shows_the_active_host_and_hides_secrets(settings) -> None:
    client = mongomock.MongoClient(tz_aware=True)
    client.admin.command = lambda name: {"ok": 1}  # type: ignore[method-assign]
    result = hc.check_mongodb(settings, client_factory=lambda s: client)
    assert result.status == "PASS" and "no trader active" in result.detail
    HostLock(client[settings.mongodb_db], host="server", pid=1).acquire()
    assert "'server'" in hc.check_mongodb(settings, client_factory=lambda s: client).detail

    def refuse(s):
        raise ConnectionError(f"cannot reach {FAKE_SECRETS['mongodb_uri']}")
    failed = hc.check_mongodb(settings, client_factory=refuse)
    assert failed.status == "FAIL" and "fake-db-password" not in failed.detail


def test_angel_check_only_connects() -> None:
    assert hc.check_angel(lambda: None).status == "PASS"

    def down():
        raise TimeoutError("timed out")
    result = hc.check_angel(down)
    assert result.status == "FAIL" and "apiconnect.angelone.in" in result.detail


def test_one_crashing_check_never_hides_the_others(settings) -> None:
    def boom():
        raise RuntimeError("bug")
    results = hc.run_healthcheck(settings, disk=boom, memory=lambda: CheckResult(name="Memory", status="PASS"),
                                 time=lambda: CheckResult(name="Time sync", status="PASS"),
                                 mongo=lambda: CheckResult(name="MongoDB", status="PASS"),
                                 angel=lambda: CheckResult(name="Angel One", status="PASS"),
                                 services=lambda: [CheckResult(name="08:45 timer", status="PASS")])
    assert [r.status for r in results] == ["WARN", "PASS", "PASS", "PASS", "PASS", "PASS"]
    assert hc.healthy(results)


def test_telegram_message() -> None:
    good = [CheckResult(name="Disk", status="PASS", detail="20 GB free")]
    text = hc.telegram_message(good, "vps1", ist(8, 40))
    assert "Server OK (vps1)" in text and "08:40" in text
    bad = good + [CheckResult(name="MongoDB", status="FAIL", detail="not reachable")]
    assert "Server PROBLEM" in hc.telegram_message(bad, "vps1") and "FAIL MongoDB" in hc.telegram_message(bad, "vps1")


def test_healthcheck_script_prints_and_sends(monkeypatch, capsys, settings) -> None:
    script = load_script("healthcheck")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    sent: list[str] = []
    results = [CheckResult(name="Disk", status="PASS", detail="ok")]
    assert script.main(["--telegram"], checks=lambda s: results, send=lambda s, t: sent.append(t) or True) == 0
    assert "Health: OK" in capsys.readouterr().out and "Server OK" in sent[0]
    failing = [CheckResult(name="MongoDB", status="FAIL", detail="down")]
    assert script.main([], checks=lambda s: failing, send=lambda s, t: False) == 1


# ---------------------------------------------------------------- panel launcher on the server

def test_panel_binds_to_the_tailscale_address(monkeypatch, settings) -> None:
    script = load_script("run_control_panel")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script, "password_required", lambda s: True)
    seen: list[list[str]] = []
    assert script.main(["--tailscale"], call=lambda cmd, **kw: seen.append(cmd) or 0,
                       find_tailscale=lambda: "100.101.102.103") == 0
    assert seen[0][seen[0].index("--server.address") + 1] == "100.101.102.103"


def test_panel_does_not_start_without_tailscale(monkeypatch, capsys, settings) -> None:
    script = load_script("run_control_panel")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    called: list[object] = []
    code = script.main(["--tailscale"], call=lambda *a, **k: called.append(a), find_tailscale=lambda: None)
    assert code == script.NO_TAILSCALE_EXIT_CODE and not called  # never falls back to 0.0.0.0
    assert "NOT started" in capsys.readouterr().out


def test_tailscale_ip_accepts_only_tailscale_addresses() -> None:
    script = load_script("run_control_panel")
    answer = lambda out: (lambda *a, **k: SimpleNamespace(returncode=0, stdout=out))  # noqa: E731
    assert script.tailscale_ip(answer("100.64.1.2\n")) == "100.64.1.2"
    assert script.tailscale_ip(answer("192.168.1.5\n")) is None
    assert script.tailscale_ip(answer("")) is None

    def missing(*a, **k):
        raise FileNotFoundError("tailscale")
    assert script.tailscale_ip(missing) is None


# ---------------------------------------------------------------- headless (systemd, no console)

def test_windows_only_code_does_nothing_on_linux(monkeypatch) -> None:
    from autotrade import console
    from autotrade.ops import bot_control as bc

    monkeypatch.setattr(console.sys, "platform", "linux")

    class NoKernel:
        def __getattr__(self, name):
            raise AssertionError("Windows console API used on Linux")
    assert real_disable_quickedit(NoKernel()) is False
    command = bc.local_start_command("linux", python="/opt/autotrade/.venv/bin/python")
    assert not any("powershell" in part.lower() for part in command)


def test_console_install_works_without_a_console(monkeypatch) -> None:
    from autotrade import console

    monkeypatch.setattr(console.sys, "stdout", None)
    monkeypatch.setattr(console.sys, "stderr", None)
    _, out, err = console.install_nonblocking_console()
    assert out is None and err is None
