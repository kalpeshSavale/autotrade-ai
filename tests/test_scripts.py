"""Smoke tests for the command-line scripts (no network, no real database)."""

import importlib.util
import logging
from pathlib import Path

import mongomock
import pytest

from autotrade.db.models import Signal
from autotrade.db.repositories import Repositories
from autotrade.execution.paper_executor import PaperExecutor
from tests.live_fakes import DAY, ist

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


@pytest.fixture(autouse=True)
def restore_logging():
    """run_paper_trader adds log handlers to the root logger; undo that after each test."""
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    yield
    for handler in root.handlers[:]:
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"script_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_daily_report_script_prints_the_report(monkeypatch, capsys, settings) -> None:
    client = mongomock.MongoClient(tz_aware=True)
    repos = Repositories.from_db(client[settings.mongodb_db])
    ex = PaperExecutor(settings, repos)
    ex.submit_signal(Signal(symbol="SBIN", timestamp=ist(10, 0), strategy="t", side="LONG", price=1, reason="t"))
    ex.on_tick("SBIN", 100.0, ist(10, 5))
    ex.on_tick("SBIN", 102.0, ist(10, 30))

    script = load_script("daily_report")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script.mongo, "create_client", lambda s: client)
    assert script.main(["--date", DAY.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "PAPER TRADING REPORT" in out and "SBIN" in out and "TARGET" in out


@pytest.mark.parametrize("now, message", [
    (ist(10, 0, day=DAY.replace(day=12)), "weekend"),  # Saturday 12 Dec 2026
    (ist(16, 0), "closed for today"),
])
def test_run_paper_trader_exits_early_when_market_is_closed(monkeypatch, capsys, settings, now, message,
                                                            tmp_path) -> None:
    script = load_script("run_paper_trader")
    monkeypatch.setattr(script, "LOG_DIR", tmp_path)
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script, "unknown_env_keys", lambda: [])  # never look at the real .env
    monkeypatch.setattr(script, "utc_now", lambda: now)
    monkeypatch.setattr(script.mongo, "create_client",
                        lambda s: pytest.fail("must not connect when the market is closed"))
    assert script.main() == 0
    assert message in capsys.readouterr().out
