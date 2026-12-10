"""Server health check (used by scripts/healthcheck.py and the control panel).

Checks, each giving PASS / WARN / FAIL / SKIP:
  * Disk        - free space where the project lives
  * Memory      - available RAM
  * Time sync   - the clock is synchronised by NTP (Linux: timedatectl)
  * MongoDB     - the database answers a ping (+ which machine holds the active-host lock)
  * Angel One   - the SmartAPI login server can be reached (a TLS connection only:
                  no login, no data is fetched, nothing is sent)
  * Services    - systemd state of the bot service, its 08:45 timer and the panel
                  (Linux only; SKIP elsewhere)
Never raises and never shows secrets (errors go through short_error / redact).
PAPER ONLY: this module only LOOKS; it never starts, stops or trades anything.
"""

from __future__ import annotations

import ctypes
import shutil
import socket
import ssl
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from autotrade.alerts.daily_start import header
from autotrade.config import PROJECT_ROOT, Settings
from autotrade.log_redaction import short_error
from autotrade.setup_check import CheckResult, redact

ANGEL_HOST = "apiconnect.angelone.in"  # the SmartAPI login / data server
ANGEL_PORT = 443
NETWORK_TIMEOUT = 8.0
DISK_WARN_FREE_PCT, DISK_FAIL_FREE_GB = 15.0, 1.0
MEMORY_WARN_PCT, MEMORY_FAIL_MB = 10.0, 150.0
TIMER_UNIT = "autotrade-bot.timer"
PANEL_UNIT = "autotrade-panel.service"

Run = Callable[..., Any]  # subprocess.run-like


def check_disk(path: Path = PROJECT_ROOT, usage: Callable[[Any], Any] = shutil.disk_usage) -> CheckResult:
    try:
        u = usage(str(path))
    except OSError as exc:
        return CheckResult(name="Disk", status="WARN", detail=f"could not read: {short_error(exc)}")
    free_gb, free_pct = u.free / 1e9, 100.0 * u.free / u.total if u.total else 0.0
    detail = f"{free_gb:.1f} GB free ({free_pct:.0f}%)"
    if free_gb < DISK_FAIL_FREE_GB:
        return CheckResult(name="Disk", status="FAIL", detail=detail + " - almost full")
    return CheckResult(name="Disk", status="WARN" if free_pct < DISK_WARN_FREE_PCT else "PASS", detail=detail)


def memory_info(platform: str = sys.platform, meminfo: Path = Path("/proc/meminfo")) -> tuple[float, float] | None:
    """(available MB, total MB), or None if unknown."""
    try:
        if platform.startswith("linux"):
            values = {}
            for line in meminfo.read_text(encoding="ascii").splitlines():
                key, _, rest = line.partition(":")
                values[key] = float(rest.split()[0]) / 1024.0  # kB -> MB
            return values["MemAvailable"], values["MemTotal"]
        if platform == "win32":
            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                            ("total_page", ctypes.c_ulonglong), ("avail_page", ctypes.c_ulonglong),
                            ("total_virtual", ctypes.c_ulonglong), ("avail_virtual", ctypes.c_ulonglong),
                            ("avail_ext", ctypes.c_ulonglong)]
            status = MemoryStatus()
            status.length = ctypes.sizeof(MemoryStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
                return status.avail / 2**20, status.total / 2**20
    except Exception:  # noqa: BLE001
        return None
    return None


def check_memory(info: Callable[[], tuple[float, float] | None] = memory_info) -> CheckResult:
    values = info()
    if not values:
        return CheckResult(name="Memory", status="SKIP", detail="not available on this system")
    available, total = values
    pct = 100.0 * available / total if total else 0.0
    detail = f"{available:.0f} MB available of {total:.0f} MB ({pct:.0f}%)"
    if available < MEMORY_FAIL_MB:
        return CheckResult(name="Memory", status="FAIL", detail=detail)
    return CheckResult(name="Memory", status="WARN" if pct < MEMORY_WARN_PCT else "PASS", detail=detail)


def _output(run: Run, command: list[str]) -> str:
    result = run(command, capture_output=True, text=True, timeout=NETWORK_TIMEOUT, check=False)
    return (result.stdout or "").strip()


def check_time_sync(run: Run = subprocess.run, platform: str = sys.platform) -> CheckResult:
    if not platform.startswith("linux"):
        return CheckResult(name="Time sync", status="SKIP", detail="checked on the Linux server only")
    try:
        synced = _output(run, ["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
        zone = _output(run, ["timedatectl", "show", "-p", "Timezone", "--value"])
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckResult(name="Time sync", status="WARN", detail=f"timedatectl failed: {short_error(exc)}")
    if synced != "yes":
        return CheckResult(name="Time sync", status="FAIL",
                           detail=f"clock NOT synchronised by NTP (timezone {zone or '?'})")
    if zone != "Asia/Kolkata":
        return CheckResult(name="Time sync", status="WARN", detail=f"NTP OK, but timezone is {zone or '?'}")
    return CheckResult(name="Time sync", status="PASS", detail="NTP synchronised, Asia/Kolkata")


def check_mongodb(settings: Settings, client_factory: Callable[[Settings], Any] | None = None) -> CheckResult:
    from autotrade.db import mongo
    from autotrade.ops.host_lock import read_active_host

    if settings.mongodb_uri is None:
        return CheckResult(name="MongoDB", status="FAIL", detail="MONGODB_URI is not set in .env")
    client = None
    try:
        client = (client_factory or mongo.create_client)(settings)
        if not mongo.ping(client):
            return CheckResult(name="MongoDB", status="FAIL", detail="ping not OK")
        lock = read_active_host(mongo.get_database(client, settings))
        holder = f"; trader active on '{lock.get('host')}'" if lock else "; no trader active"
        return CheckResult(name="MongoDB", status="PASS", detail="reachable" + holder)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(name="MongoDB", status="FAIL",
                           detail=redact(f"not reachable: {short_error(exc)} (Atlas Network Access list?)",
                                         settings))
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def angel_reachable(host: str = ANGEL_HOST, port: int = ANGEL_PORT, timeout: float = NETWORK_TIMEOUT) -> None:
    """Open a TLS connection to the login server and close it. Sends no request."""
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname=host):
            pass


def check_angel(connect: Callable[[], None] = angel_reachable) -> CheckResult:
    try:
        connect()
    except Exception as exc:  # noqa: BLE001
        return CheckResult(name="Angel One", status="FAIL", detail=f"{ANGEL_HOST} not reachable: {short_error(exc)}")
    return CheckResult(name="Angel One", status="PASS", detail=f"{ANGEL_HOST}:443 reachable (no login, no data)")


def unit_state(unit: str, run: Run = subprocess.run) -> str:
    try:
        lines = _output(run, ["systemctl", "is-active", unit]).splitlines()
        return lines[0] if lines else "unknown"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unknown ({short_error(exc)})"


def check_services(settings: Settings, run: Run = subprocess.run, platform: str = sys.platform) -> list[CheckResult]:
    if not platform.startswith("linux"):
        return [CheckResult(name="Services", status="SKIP", detail="systemd is used on the Linux server only")]
    bot_unit = f"{settings.bot_service_name}.service"
    bot = unit_state(bot_unit, run)
    timer = unit_state(TIMER_UNIT, run)
    panel = unit_state(PANEL_UNIT, run)
    return [
        # The bot only runs on market days 08:45-15:30, so "inactive" is normal.
        CheckResult(name="Bot service", status="WARN" if bot == "failed" else "PASS", detail=f"{bot_unit}: {bot}"),
        CheckResult(name="08:45 timer", status="PASS" if timer == "active" else "FAIL",
                    detail=f"{TIMER_UNIT}: {timer}" + ("" if timer == "active" else " - the bot will NOT start")),
        CheckResult(name="Panel service", status="PASS" if panel == "active" else "WARN",
                    detail=f"{PANEL_UNIT}: {panel}"),
    ]


def run_healthcheck(settings: Settings, **overrides: Any) -> list[CheckResult]:
    """All checks. `overrides` replace single checks in tests (disk, memory, time, mongo, angel, services)."""
    checks: list[tuple[str, Callable[[], Any]]] = [
        ("disk", check_disk), ("memory", check_memory), ("time", check_time_sync),
        ("mongo", lambda: check_mongodb(settings)), ("angel", check_angel),
        ("services", lambda: check_services(settings)),
    ]
    results: list[CheckResult] = []
    for key, default in checks:
        try:
            outcome = overrides.get(key, default)()
        except Exception as exc:  # noqa: BLE001 - one broken check never hides the others
            outcome = CheckResult(name=key, status="WARN", detail=f"check crashed: {short_error(exc)}")
        results.extend(outcome if isinstance(outcome, list) else [outcome])
    return results


def healthy(results: list[CheckResult]) -> bool:
    return not any(r.status == "FAIL" for r in results)


def telegram_message(results: list[CheckResult], host: str, now: datetime | None = None) -> str:
    failed = [r for r in results if r.status == "FAIL"]
    warned = [r for r in results if r.status == "WARN"]
    title = "Server OK" if not failed else "Server PROBLEM"
    lines = [header(now), f"{title} ({host})"]
    for r in failed + warned:
        lines.append(f"{r.status} {r.name}: {r.detail}")
    if not failed and not warned:
        lines.append("Disk, memory, time sync, MongoDB, Angel One and services all fine.")
    return "\n".join(lines)
