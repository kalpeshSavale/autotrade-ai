"""Starting / stopping the bot: the stop flag (graceful stop), SIGTERM, the
single-instance guard, and both bot-control backends (systemd and local) with
every outside command mocked."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from autotrade.engine.live_session import wait_for_market_open
from autotrade.engine.reporter import EventReporter
from autotrade.ops import bot_control as bc
from autotrade.ops.stop_flag import (STOP_FLAG_NAME, StopFlag, StopRequested, StopWatcher,
                                     install_stop_signals)
from autotrade.single_instance import SingleInstanceLock, is_running
from autotrade.timeutils import utc_now
from tests.live_fakes import ist

ROOT = Path(__file__).resolve().parent.parent


def load_runner():
    spec = importlib.util.spec_from_file_location("script_run_paper_trader", ROOT / "scripts" / "run_paper_trader.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- stop flag

def test_stop_flag_request_info_clear(tmp_path) -> None:
    flag = StopFlag(tmp_path / STOP_FLAG_NAME)
    assert not flag.is_requested() and flag.info() is None
    flag.request(by="control panel", reason="end of test")
    assert flag.is_requested()
    assert flag.info()["by"] == "control panel"
    flag.clear()
    flag.clear()  # twice is fine
    assert not flag.is_requested()


def test_only_an_old_stop_flag_is_cleared_at_start(tmp_path) -> None:
    flag = StopFlag(tmp_path / STOP_FLAG_NAME)
    flag.request()
    assert not flag.clear_if_stale()  # fresh: Stop was pressed while the bot was starting
    assert flag.is_requested()
    assert flag.clear_if_stale(now=utc_now() + timedelta(minutes=16))  # yesterday's
    assert not flag.is_requested()
    flag.path.write_text("garbage", encoding="utf-8")
    assert flag.clear_if_stale() and not flag.is_requested()


def test_stop_watcher_looks_at_the_file_every_few_seconds(tmp_path) -> None:
    clock = {"t": 0.0}
    flag = StopFlag(tmp_path / STOP_FLAG_NAME)
    watcher = StopWatcher(flag, check_every=2.0, clock=lambda: clock["t"])
    assert not watcher.should_stop()
    flag.request(by="control panel")
    clock["t"] = 1.0
    assert not watcher.should_stop()  # not looked again yet
    clock["t"] = 2.5
    assert watcher.should_stop()
    assert watcher.reason == "stop requested (control panel)"
    with pytest.raises(StopRequested):
        watcher.raise_if_stopped()


def test_sigterm_is_a_graceful_stop_and_the_old_handler_comes_back(tmp_path) -> None:
    watcher = StopWatcher(StopFlag(tmp_path / STOP_FLAG_NAME))
    before = signal.getsignal(signal.SIGTERM)
    with install_stop_signals(watcher):
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler) and handler is not before
        handler(signal.SIGTERM, None)  # what `systemctl stop` causes
        assert watcher.should_stop()
        assert "SIGTERM" in watcher.reason
    assert signal.getsignal(signal.SIGTERM) == before


def test_waiting_for_the_market_open_stops_on_request() -> None:
    clock = {"now": ist(8, 0)}
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += timedelta(seconds=seconds)

    asked = iter([False, False, True])
    finished = wait_for_market_open(lambda: clock["now"], sleep, EventReporter(None, print_fn=lambda *_: None),
                                    should_stop=lambda: next(asked))
    assert finished is False
    assert len(sleeps) == 2  # stopped within seconds, not at 09:14


def test_runner_clears_old_flag_keeps_fresh_one_and_removes_it_after_stopping(monkeypatch, tmp_path) -> None:
    runner = load_runner()
    monkeypatch.setattr(runner, "LOG_DIR", tmp_path)
    monkeypatch.setattr(runner, "install_nonblocking_console", lambda: (False, None, None))
    monkeypatch.setattr(runner, "restore_console", lambda *a: None)
    flag = StopFlag(tmp_path / STOP_FLAG_NAME)
    seen = {}

    def fake_run(quickedit_off, watcher):
        seen["stop"] = watcher.should_stop()
        return 0

    monkeypatch.setattr(runner, "run", fake_run)
    flag.path.write_text(json.dumps({"requested_at": (utc_now() - timedelta(hours=20)).isoformat()}),
                         encoding="utf-8")
    assert runner.main([]) == 0
    assert seen["stop"] is False  # yesterday's flag did not stop today's start
    assert not flag.is_requested()

    flag.request(by="control panel")  # pressed Stop while the bot was starting
    assert runner.main([]) == 0
    assert seen["stop"] is True
    assert not flag.is_requested()  # carried out, so removed


# ---------------------------------------------------------------- single-instance guard

def test_is_running_only_looks_and_never_rewrites_the_pid_file(tmp_path) -> None:
    path = tmp_path / "paper_trader.lock"
    assert is_running(path) is None  # no file: nothing running, nothing created
    assert not path.exists()
    holder = SingleInstanceLock(path)
    holder.acquire()
    try:
        assert is_running(path) == os.getpid()
        assert path.read_text(encoding="ascii").strip() == str(os.getpid())
    finally:
        holder.release()
    path.write_text("4242\n", encoding="ascii")
    assert is_running(path) is None
    assert path.read_text(encoding="ascii") == "4242\n"  # untouched


# ---------------------------------------------------------------- local backend (Windows dev)

class FakePopen:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return SimpleNamespace(pid=5555)


def local(tmp_path, platform="win32", alive=None):
    popen = FakePopen()
    control = bc.LocalBotControl(popen=popen, alive=alive or (lambda pid: False), platform=platform,
                                 log_dir=tmp_path)
    return control, popen


def test_local_start_runs_the_daily_start_script_in_its_own_window(tmp_path) -> None:
    control, popen = local(tmp_path)
    StopFlag(tmp_path / STOP_FLAG_NAME).request()  # an old stop request
    message = control.start()
    command, kwargs = popen.calls[0]
    assert command[:5] == ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    assert command[5].endswith("start_trading_day.ps1")
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
    assert (tmp_path / "bot_launcher.pid").read_text(encoding="ascii").strip() == "5555"
    assert not StopFlag(tmp_path / STOP_FLAG_NAME).is_requested()  # cleared for this start
    assert "start_trading_day.ps1" in message


def test_local_start_on_linux_runs_the_trader_in_its_own_session(tmp_path) -> None:
    control, popen = local(tmp_path, platform="linux")
    control.start()
    command, kwargs = popen.calls[0]
    assert command[-1].endswith("run_paper_trader.py")
    assert kwargs["start_new_session"] is True


def test_local_start_is_refused_while_a_trader_holds_the_lock(tmp_path) -> None:
    control, popen = local(tmp_path)
    holder = SingleInstanceLock(tmp_path / "paper_trader.lock")
    holder.acquire()
    try:
        assert control.status().state == "running"
        with pytest.raises(bc.AlreadyRunning, match=f"PID {os.getpid()}"):
            control.start()
    finally:
        holder.release()
    assert popen.calls == []


def test_local_start_is_refused_while_the_start_script_still_runs(tmp_path) -> None:
    control, popen = local(tmp_path, alive=lambda pid: pid == 5555)
    control.start()
    assert control.status().state == "starting"
    with pytest.raises(bc.AlreadyRunning):
        control.start()
    assert len(popen.calls) == 1


def test_local_stop_writes_the_stop_flag(tmp_path) -> None:
    control, _ = local(tmp_path)
    assert control.stop() == "The paper trader is not running."
    assert not StopFlag(tmp_path / STOP_FLAG_NAME).is_requested()
    holder = SingleInstanceLock(tmp_path / "paper_trader.lock")
    holder.acquire()
    try:
        assert "Stop requested" in control.stop()
        assert StopFlag(tmp_path / STOP_FLAG_NAME).info()["by"] == "control panel"
        assert control.status().state == "stopping"
    finally:
        holder.release()


def test_pid_alive_for_this_process_and_a_missing_one() -> None:
    assert bc.pid_alive(os.getpid())
    assert not bc.pid_alive(None) and not bc.pid_alive(0)


# ---------------------------------------------------------------- systemd backend (Linux server)

def systemctl_at(command: list[str]) -> int:
    return command.index(bc.SYSTEMCTL)


class FakeSystemctl:
    def __init__(self, unit_state: str = "inactive", fail: str | None = None) -> None:
        self.unit_state, self.fail = unit_state, fail
        self.commands: list[list[str]] = []

    def __call__(self, command, **kwargs):
        assert kwargs["timeout"] > 0 and kwargs["check"] is False and "shell" not in kwargs
        self.commands.append(command)
        action = command[systemctl_at(command) + 1]
        if action == "is-active":
            return SimpleNamespace(returncode=0 if self.unit_state == "active" else 3,
                                   stdout=self.unit_state + "\n", stderr="")
        if self.fail == action:
            return SimpleNamespace(returncode=1, stdout="", stderr="sudo: a password is required")
        self.unit_state = {"start": "activating", "stop": "deactivating"}.get(action, self.unit_state)
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def systemd(tmp_path, **kwargs):
    fake = FakeSystemctl(**kwargs)
    return bc.SystemdBotControl(service="autotrade-bot", run=fake, log_dir=tmp_path), fake


@pytest.mark.parametrize("unit, state", [("active", "running"), ("activating", "starting"),
                                         ("deactivating", "stopping"), ("inactive", "stopped"),
                                         ("failed", "failed"), ("weird", "unknown")])
def test_systemd_status(tmp_path, unit, state) -> None:
    control, fake = systemd(tmp_path, unit_state=unit)
    assert control.status().state == state
    assert fake.commands == [[bc.SYSTEMCTL, "is-active", "autotrade-bot.service"]]  # status never needs sudo


def test_systemd_start_and_stop_commands(tmp_path) -> None:
    control, fake = systemd(tmp_path)
    assert "Start requested" in control.start()
    assert fake.commands[-1] == ["sudo", "-n", bc.SYSTEMCTL, "start", "--no-block", "autotrade-bot.service"]
    fake.unit_state = "active"
    assert "Stop requested" in control.stop()
    assert fake.commands[-1] == ["sudo", "-n", bc.SYSTEMCTL, "stop", "--no-block", "autotrade-bot.service"]
    assert StopFlag(tmp_path / STOP_FLAG_NAME).is_requested()  # graceful: flag + SIGTERM


def test_systemd_start_is_refused_when_the_service_is_active(tmp_path) -> None:
    control, fake = systemd(tmp_path, unit_state="active")
    with pytest.raises(bc.AlreadyRunning, match="already running"):
        control.start()
    assert not any("start" in c for c in fake.commands)


def test_systemd_start_is_refused_when_a_trader_was_started_by_hand(tmp_path) -> None:
    control, fake = systemd(tmp_path, unit_state="inactive")
    holder = SingleInstanceLock(tmp_path / "paper_trader.lock")
    holder.acquire()
    try:
        with pytest.raises(bc.AlreadyRunning):
            control.start()
    finally:
        holder.release()


def test_systemd_command_failure_is_reported(tmp_path) -> None:
    control, _ = systemd(tmp_path, fail="start")
    with pytest.raises(bc.BotControlError, match="password is required"):
        control.start()


def test_systemd_without_sudo(tmp_path) -> None:
    fake = FakeSystemctl()
    control = bc.SystemdBotControl(service="autotrade-bot", use_sudo=False, run=fake, log_dir=tmp_path)
    control.start()
    assert fake.commands[-1] == [bc.SYSTEMCTL, "start", "--no-block", "autotrade-bot.service"]


def test_restart_stops_waits_then_starts(tmp_path) -> None:
    clock = {"t": 0.0}
    fake = FakeSystemctl(unit_state="active")
    control = bc.SystemdBotControl(service="autotrade-bot", run=fake, log_dir=tmp_path,
                                   sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
                                   clock=lambda: clock["t"])
    original = fake.__call__

    def finish_stop(command, **kwargs):  # systemd finishes stopping after one poll
        result = original(command, **kwargs)
        if fake.unit_state == "deactivating" and clock["t"] > 0:
            fake.unit_state = "inactive"
        return result

    control._run = finish_stop  # noqa: SLF001
    control.restart(timeout=60)
    actions = [c[systemctl_at(c) + 1] for c in fake.commands if "is-active" not in c]
    assert actions == ["stop", "start"]


def test_restart_gives_up_if_the_bot_does_not_stop(tmp_path) -> None:
    clock = {"t": 0.0}
    fake = FakeSystemctl(unit_state="active")
    control = bc.SystemdBotControl(service="autotrade-bot", run=fake, log_dir=tmp_path,
                                   sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
                                   clock=lambda: clock["t"])
    with pytest.raises(bc.BotControlError, match="did not stop"):
        control.restart(timeout=10)
    assert not any("start" in c for c in fake.commands)


# ---------------------------------------------------------------- factory

def test_backend_choice(settings) -> None:
    assert bc.backend_name("auto", "linux", which=lambda name: "/usr/bin/systemctl") == "systemd"
    assert bc.backend_name("auto", "linux", which=lambda name: None) == "local"
    assert bc.backend_name("auto", "win32") == "local"
    assert bc.backend_name("local", "linux") == "local"
    assert isinstance(bc.create_bot_control(settings.model_copy(update={"bot_control_backend": "systemd"})),
                      bc.SystemdBotControl)
    assert isinstance(bc.create_bot_control(settings.model_copy(update={"bot_control_backend": "local"})),
                      bc.LocalBotControl)


def test_service_name_cannot_smuggle_options() -> None:
    from autotrade.config import Settings

    with pytest.raises(Exception):
        Settings(_env_file=None, bot_service_name="autotrade-bot; rm -rf /")
