"""Start / stop / status of the paper trader, for the control panel.

Two ways to run the bot, same buttons:

* "systemd" (the Linux server): the bot is the systemd service `autotrade-bot`
  (see deploy/). Start = `systemctl start`, Stop = stop flag + `systemctl stop`
  (systemd sends SIGTERM, which the trader treats as a graceful stop),
  Status = `systemctl is-active` plus the trader's own lock file.
  The panel usually runs as a normal user, so it calls
  `sudo -n /usr/bin/systemctl start|stop --no-block autotrade-bot.service`; the
  sudoers rule in deploy/sudoers-autotrade allows exactly SUDO_COMMANDS below
  (start, stop, restart, status of the bot service) and nothing else.
* "local" (Windows development): Start runs scripts\\start_trading_day.ps1 in a
  new window (setup checks + automatic restarts, exactly like the daily task);
  on other systems it runs the trader directly. Stop = the stop flag.

Rules for both:
* Start is REFUSED if a trader is already running (the single-instance lock,
  logs/paper_trader.lock) or is still starting.
* Stop is graceful: the trader sees the stop flag within a few seconds, writes
  the final report and exits with code 0 (no automatic restart).
* No secrets are passed on any command line; the bot reads .env itself.
* PAPER ONLY: this module only starts/stops the paper trader program.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel

from autotrade.config import PROJECT_ROOT
from autotrade.log_redaction import redact_text
from autotrade.ops.stop_flag import STOP_FLAG_NAME, StopFlag
from autotrade.single_instance import is_running, read_pid

LOG_DIR = PROJECT_ROOT / "logs"
LOCK_FILE_NAME = "paper_trader.lock"
LAUNCHER_PID_NAME = "bot_launcher.pid"
START_SCRIPT = PROJECT_ROOT / "scripts" / "start_trading_day.ps1"
RUNNER_SCRIPT = PROJECT_ROOT / "scripts" / "run_paper_trader.py"
COMMAND_TIMEOUT = 20.0  # seconds for one systemctl call
SYSTEMCTL = "/usr/bin/systemctl"  # exact path: sudoers matches the full command line


def unit_name(service: str) -> str:
    return service if service.endswith(".service") else f"{service}.service"


def sudo_commands(service: str = "autotrade-bot") -> list[list[str]]:
    """The ONLY commands the panel user may run with sudo (deploy/sudoers-autotrade must
    list exactly these; a test checks it). `status --no-pager`: no pager = no shell escape."""
    unit = unit_name(service)
    return [[SYSTEMCTL, "start", "--no-block", unit], [SYSTEMCTL, "stop", "--no-block", unit],
            [SYSTEMCTL, "restart", "--no-block", unit], [SYSTEMCTL, "status", "--no-pager", unit]]

State = Literal["running", "starting", "stopping", "stopped", "failed", "unknown"]


class BotStatus(BaseModel):
    backend: str
    state: State
    pid: int | None = None
    detail: str = ""
    stop_requested: bool = False

    @property
    def active(self) -> bool:
        """Running or on its way (start must be refused)."""
        return self.state in ("running", "starting", "stopping")


class BotControlError(RuntimeError):
    """A start/stop command failed (the message is safe to show)."""


class AlreadyRunning(BotControlError):
    pass


Runner = Callable[..., Any]  # subprocess.run-like: (args, **kwargs) -> CompletedProcess


class BotControl(ABC):
    name = "base"

    def __init__(self, log_dir: Path = LOG_DIR, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.log_dir = Path(log_dir)
        self.flag = StopFlag(self.log_dir / STOP_FLAG_NAME)
        self.lock_file = self.log_dir / LOCK_FILE_NAME
        self._sleep = sleep
        self._clock = clock

    def trader_pid(self) -> int | None:
        """PID of the running trader (its lock is held), else None."""
        return is_running(self.lock_file)

    @abstractmethod
    def status(self) -> BotStatus: ...

    @abstractmethod
    def _start(self) -> str: ...

    @abstractmethod
    def _stop(self) -> str: ...

    def start(self) -> str:
        current = self.status()
        if current.active:
            pid = f" (PID {current.pid})" if current.pid and current.pid > 0 else ""
            raise AlreadyRunning(f"The paper trader is already {current.state}{pid}. Not starting a second copy.")
        self.flag.clear()  # an old stop request must not stop this start
        return self._start()

    def stop(self) -> str:
        current = self.status()
        if not current.active:
            return "The paper trader is not running."
        self.flag.request(by="control panel")
        return self._stop()

    def wait_until_stopped(self, timeout: float = 120.0, poll: float = 2.0) -> bool:
        deadline = self._clock() + timeout
        while self._clock() < deadline:
            if not self.status().active:
                return True
            self._sleep(poll)
        return not self.status().active

    def restart(self, timeout: float = 120.0) -> str:
        messages = []
        if self.status().active:
            messages.append(self.stop())
            if not self.wait_until_stopped(timeout):
                raise BotControlError(f"The paper trader did not stop within {int(timeout)} s; not restarted. "
                                      "Look at the Logs page.")
        messages.append(self.start())
        return " ".join(messages)


# ---------------------------------------------------------------- systemd (Linux server)

SYSTEMD_STATES: dict[str, State] = {
    "active": "running", "reloading": "running", "activating": "starting",
    "deactivating": "stopping", "inactive": "stopped", "failed": "failed",
}


class SystemdBotControl(BotControl):
    name = "systemd"

    def __init__(self, service: str = "autotrade-bot", use_sudo: bool = True,
                 run: Runner = subprocess.run, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.service = service
        self.use_sudo = use_sudo
        self._run = run

    def _systemctl(self, *args: str, privileged: bool = True) -> Any:
        command = (["sudo", "-n"] if self.use_sudo and privileged else []) + [SYSTEMCTL, *args,
                                                                                 unit_name(self.service)]
        try:
            return self._run(command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise BotControlError(f"systemctl {' '.join(args)} failed: {redact_text(str(exc))[:200]}") from exc

    def _checked(self, *args: str) -> None:
        result = self._systemctl(*args)
        if result.returncode != 0:
            error = redact_text((result.stderr or result.stdout or "").strip())[:300]
            raise BotControlError(f"systemctl {' '.join(args)} {self.service} failed "
                                  f"(exit {result.returncode}): {error or 'no details'}")

    def status(self) -> BotStatus:
        pid = self.trader_pid()
        try:
            text = (self._systemctl("is-active", privileged=False).stdout or "").strip().splitlines()
            unit = text[0] if text else "unknown"
        except BotControlError as exc:
            unit, pid_detail = "unknown", str(exc)
        else:
            pid_detail = f"systemd: {unit}"
        state: State = SYSTEMD_STATES.get(unit, "unknown")
        if pid and state in ("stopped", "failed", "unknown"):
            state = "running"  # started by hand outside systemd: still a running trader
        stop_requested = self.flag.is_requested()
        if state == "running" and stop_requested:
            state = "stopping"
        return BotStatus(backend=self.name, state=state, pid=pid, detail=pid_detail,
                         stop_requested=stop_requested)

    def _start(self) -> str:
        self._checked("start", "--no-block")
        return f"Start requested ({self.service}). Setup and warm-up take a few minutes."

    def _stop(self) -> str:
        # The stop flag is already written; SIGTERM from systemd is handled the same way.
        self._checked("stop", "--no-block")
        return "Stop requested. The trader stops cleanly within a few seconds and writes its final report."


# ---------------------------------------------------------------- local (Windows development)

def pid_alive(pid: int | None) -> bool:
    """Is a process with this PID still running? (never kills anything)"""
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    import os

    try:
        os.kill(int(pid), 0)  # signal 0 only checks; it sends nothing
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def local_start_command(platform: str = sys.platform, python: str = sys.executable) -> list[str]:
    if platform == "win32":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(START_SCRIPT)]
    return [python, str(RUNNER_SCRIPT)]


class LocalBotControl(BotControl):
    name = "local"

    def __init__(self, popen: Callable[..., Any] = subprocess.Popen,
                 alive: Callable[[int | None], bool] = pid_alive, platform: str = sys.platform,
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._popen = popen
        self._alive = alive
        self.platform = platform
        self.launcher_file = self.log_dir / LAUNCHER_PID_NAME

    def launcher_pid(self) -> int | None:
        pid = read_pid(self.launcher_file) if self.launcher_file.exists() else None
        return pid if self._alive(pid) else None

    def status(self) -> BotStatus:
        pid = self.trader_pid()
        stop_requested = self.flag.is_requested()
        if pid:
            state: State = "stopping" if stop_requested else "running"
            return BotStatus(backend=self.name, state=state, pid=pid, stop_requested=stop_requested)
        launcher = self.launcher_pid()
        if launcher:
            return BotStatus(backend=self.name, state="stopping" if stop_requested else "starting",
                             pid=launcher, detail="start script running (setup checks / waiting to restart)",
                             stop_requested=stop_requested)
        return BotStatus(backend=self.name, state="stopped", stop_requested=stop_requested)

    def _start(self) -> str:
        command = local_start_command(self.platform)
        kwargs: dict[str, Any] = {"cwd": str(PROJECT_ROOT)}
        self.log_dir.mkdir(parents=True, exist_ok=True)
        output = None
        if self.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)  # its own window
        else:
            output = open(self.log_dir / "bot_console.log", "a", encoding="utf-8")  # noqa: SIM115
            kwargs.update(start_new_session=True, stdout=output, stderr=subprocess.STDOUT)
        try:
            process = self._popen(command, **kwargs)
        except OSError as exc:
            raise BotControlError(f"Could not start the paper trader: {redact_text(str(exc))[:200]}") from exc
        finally:
            if output is not None:
                output.close()  # the child keeps its own copy
        self.launcher_file.write_text(f"{process.pid}\n", encoding="ascii")
        what = "start_trading_day.ps1 (setup checks, then the trader)" if self.platform == "win32" \
            else "the paper trader"
        return f"Started {what}. It needs a few minutes for setup and warm-up."

    def _stop(self) -> str:
        return "Stop requested. The trader stops cleanly within a few seconds and writes its final report."


# ---------------------------------------------------------------- factory

def backend_name(setting: str, platform: str = sys.platform,
                 which: Callable[[str], str | None] = shutil.which) -> str:
    if setting in ("systemd", "local"):
        return setting
    return "systemd" if platform.startswith("linux") and which("systemctl") else "local"


def create_bot_control(settings: Any, **kwargs: Any) -> BotControl:
    name = backend_name(settings.bot_control_backend)
    if name == "systemd":
        return SystemdBotControl(service=settings.bot_service_name,
                                 use_sudo=settings.bot_systemd_use_sudo, **kwargs)
    return LocalBotControl(**kwargs)
