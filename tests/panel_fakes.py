"""Fakes for the control-panel tests: a bot that only records calls, a filled
mongomock database (10 Dec 2026 options_c trades, a signal, a heartbeat) and a
log folder that contains secret values (they must never be shown)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from autotrade.db.models import EQUITY_TRACK, OPTIONS_TRACK, PaperTrade, Signal
from autotrade.db.repositories import Repositories
from autotrade.engine.live_session import HEARTBEAT_KEY
from autotrade.ops.bot_control import AlreadyRunning, BotStatus
from autotrade.panel.context import PanelContext
from tests.live_fakes import ist

DAY = date(2026, 12, 10)
NOW = ist(11, 0, day=DAY)


class FakeBot:
    name = "fake"

    def __init__(self, state: str = "stopped", pid: int | None = None) -> None:
        self.state, self.pid = state, pid
        self.calls: list[str] = []

    def status(self) -> BotStatus:
        return BotStatus(backend=self.name, state=self.state, pid=self.pid)  # type: ignore[arg-type]

    def start(self) -> str:
        self.calls.append("start")
        if self.state in ("running", "starting"):
            raise AlreadyRunning(f"The paper trader is already {self.state} (PID {self.pid}). "
                                 "Not starting a second copy.")
        self.state = "starting"
        return "Start requested."

    def stop(self) -> str:
        self.calls.append("stop")
        self.state = "stopping"
        return "Stop requested."

    def restart(self) -> str:
        self.calls.append("restart")
        return "Restarted."


def add_trade(repos: Repositories, track: str, hour: int, minute: int, net: float, charges: float,
              reason: str = "STOP_LOSS", symbol: str = "NIFTY15DEC2626000CE", day: date = DAY) -> None:
    entry = ist(hour, minute, day=day)
    repos.paper_trades.insert(PaperTrade(
        symbol=symbol, direction="LONG", quantity=65, entry_order_id="E", exit_order_id="X",
        entry_time=entry, entry_price=192.95, exit_time=entry + timedelta(minutes=3), exit_price=190.45,
        exit_reason=reason, stop_loss=189.10, target=200.0, gross_pnl=round(net + charges, 2),
        charges=charges, net_pnl=net, track=track, details={"option_type": "CE"}))


def fill(repos: Repositories) -> Repositories:
    add_trade(repos, OPTIONS_TRACK, 9, 30, -238.98, 76.48)
    add_trade(repos, OPTIONS_TRACK, 9, 40, -377.39, 71.89, symbol="NIFTY15DEC2625950PE")
    repos.signals.insert(Signal(symbol="RELIANCE", timestamp=ist(10, 0, day=DAY), strategy="ema_vwap_rsi",
                                side="LONG", price=1500.0, reason="EMA cross", track=EQUITY_TRACK,
                                outcome="SKIPPED", skip_code="TIME_WINDOW",
                                skip_reason="outside the entry window"))
    repos.system_state.set(HEARTBEAT_KEY, {"at": NOW - timedelta(seconds=20), "status": "running"})
    return repos


def write_logs(log_dir: Path, secrets: list[str]) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    lines = ["10:00:00 INFO trader: started", *(f"10:00:01 WARNING leaked {s}" for s in secrets),
             "10:00:02 INFO Authorization: Bearer eyJhbGciOiJIUzUxMiJ9.eyJzdWIiOiJDMTIzIn0.c2lnbmF0dXJl"]
    (log_dir / f"paper_trader_{DAY.isoformat()}.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (log_dir / "stall_20261210_131600.log").write_text(
        "Main loop stalled\n" + "\n".join(f"frame with {s}" for s in secrets) + "\n", encoding="utf-8")


def make_context(settings: Any, repos: Repositories | None, log_dir: Path, bot: Any = None,
                 now: datetime = NOW, notes: list[str] | None = None, **kwargs: Any) -> PanelContext:
    sent = notes if notes is not None else []
    return PanelContext(settings=settings, bot=bot or FakeBot(), repos=repos,
                        db_error=None if repos is not None else "not connected",
                        ping=lambda: True, notify=sent.append, log_dir=log_dir, now=lambda: now,
                        public_ip=lambda: "203.0.113.7",
                        **{"login_file": log_dir.parent / "panel_login.json", **kwargs})
