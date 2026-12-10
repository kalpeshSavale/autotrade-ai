"""Control-panel helpers: Home status, report tables, redacted logs, the password
check, the watchdog's loop-status file and the panel launcher."""

from __future__ import annotations

import importlib.util
import json
import time
from datetime import timedelta
from pathlib import Path

import pytest

from autotrade.alerts.monitor import LoopWatchdog
from autotrade.config import Settings
from autotrade.db.models import OPTIONS_C3_TRACK, OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.log_redaction import redact_text, register_settings_secrets, uri_password
from autotrade.ops.bot_control import BotStatus
from autotrade.panel import auth
from autotrade.panel.logs_view import stall_dumps, tail, todays_logs
from autotrade.panel.report_tables import comparison_tables, daily_rows, journal_tables, trade_rows
from autotrade.panel.status import collect_home, in_market_hours, loop_text, market_text
from tests.conftest import FAKE_SECRETS
from tests.panel_fakes import DAY, NOW, FakeBot, add_trade, fill, write_logs
from tests.live_fakes import ist

ROOT = Path(__file__).resolve().parent.parent


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"script_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def repos(db) -> Repositories:
    return fill(Repositories.from_db(db))


# ---------------------------------------------------------------- Home

def test_home_status_from_mongodb_and_files(repos, settings, tmp_path) -> None:
    (tmp_path / "history_rate_limit.json").write_text(
        json.dumps({"blocked_until": time.time() + 600}), encoding="utf-8")  # wall clock
    s = collect_home(FakeBot("running", 4242), repos, settings, tmp_path, NOW, ping=lambda: True)
    assert s.bot.state == "running" and s.mongo_ok
    assert s.heartbeat_text == "20 s ago (running)"
    assert s.rate_limit_open and "PAUSED" in s.rate_limit_text
    by_track = {t.track: t for t in s.tracks}
    assert by_track[OPTIONS_TRACK].net_pnl == -616.37 and by_track[OPTIONS_TRACK].trades == 2
    assert by_track[OPTIONS_TRACK].kill_switch == "daily max loss Rs 500.00 reached"
    assert by_track[OPTIONS_C3_TRACK].kill_switch is None  # c3 has no daily limit
    assert s.signals[0]["skip reason"] == "outside the entry window"


def test_home_status_when_mongodb_is_down(repos, settings, tmp_path) -> None:
    def ping() -> bool:
        raise TimeoutError("server selection timed out")

    s = collect_home(FakeBot(), repos, settings, tmp_path, NOW, ping=ping)
    assert not s.mongo_ok and "timed out" in s.mongo_text
    assert s.tracks == [] and s.tracks_error == "MongoDB not reachable"
    s = collect_home(FakeBot(), None, settings, tmp_path, NOW, db_error="MONGODB_URI is not set in .env")
    assert s.mongo_text == "not connected: MONGODB_URI is not set in .env"


def test_main_loop_line() -> None:
    running = BotStatus(backend="x", state="running", pid=7)
    fresh = {"updated_at": (NOW - timedelta(seconds=3)).isoformat(), "pid": 7, "stalled": False,
             "seconds_since_progress": 1}
    assert loop_text(BotStatus(backend="x", state="stopped"), fresh, NOW) == ("not running", False)
    assert loop_text(running, fresh, NOW) == ("running (last progress 1 s ago)", False)
    stalled = {**fresh, "stalled": True, "seconds_since_progress": 75, "top_frame": "candles.py:88 in fetch"}
    text, is_stalled = loop_text(running, stalled, NOW)
    assert is_stalled and "STALLED for 75 s at candles.py:88" in text and "New entries are blocked" in text
    old = {**fresh, "updated_at": (NOW - timedelta(minutes=5)).isoformat()}
    assert "old" in loop_text(running, old, NOW)[0]
    assert "no status from this run" in loop_text(running, {**fresh, "pid": 99}, NOW)[0]


def test_market_hours() -> None:
    assert in_market_hours(NOW) and market_text(NOW) == "Market OPEN"
    assert not in_market_hours(ist(8, 0, day=DAY)) and "Before" in market_text(ist(8, 0, day=DAY))
    assert not in_market_hours(ist(16, 0, day=DAY))


def test_watchdog_writes_the_loop_status_file(tmp_path) -> None:
    clock = {"now": NOW}

    class Alerts:
        def problem(self, *a, **k): pass

        def resolved(self, *a, **k): pass

    path = tmp_path / "loop_status.json"
    dog = LoopWatchdog(Alerts(), clock=lambda: clock["now"], stuck_after=timedelta(seconds=60),
                       status_file=path)
    dog.beat()
    dog.check()
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "running"
    clock["now"] += timedelta(seconds=90)
    dog.check()
    status = json.loads(path.read_text(encoding="utf-8"))
    assert status["stalled"] and status["seconds_since_progress"] == 90 and status["top_frame"]
    dog.stop()
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "stopped"


# ---------------------------------------------------------------- reports

def test_daily_rows_and_trade_list(repos) -> None:
    add_trade(repos, OPTIONS_C3_TRACK, 9, 30, 120.0, 70.0, reason="TIME_STOP")
    rows = daily_rows(repos, DAY - timedelta(days=2), DAY)
    by_track = {r["track"]: r for r in rows}
    assert by_track[OPTIONS_TRACK]["NET P&L"] == -616.37 and by_track[OPTIONS_TRACK]["trades"] == 2
    assert by_track[OPTIONS_C3_TRACK]["NET P&L"] == 120.0
    assert "equity_a" not in by_track  # no trades, entries or skip events that day
    trades = trade_rows(repos, DAY, DAY)
    assert len(trades) == 3 and {t["track"] for t in trades} == {OPTIONS_TRACK, OPTIONS_C3_TRACK}


def test_journal_and_comparison_tables(repos) -> None:
    add_trade(repos, OPTIONS_C3_TRACK, 9, 30, 120.0, 70.0, reason="TIME_STOP")
    journal = journal_tables(repos, DAY, DAY, OPTIONS_TRACK)
    summary = {r["measure"]: r["value"] for r in journal["summary"]}
    assert summary["Closed trades"] == "2" and summary["NET P&L (Rs)"] == "-616.37"
    assert summary["Win rate %"] == "0.0"
    equity = journal_tables(repos, DAY, DAY, "equity_a")
    assert equity["skip reasons"][0]["skip code"] == "TIME_WINDOW"
    compare = comparison_tables(repos, DAY, DAY)
    rows = {r["measure"]: r for r in compare["comparison"]}
    assert rows["Trades (sample size)"]["options_c (SL)"] == "2"
    assert rows["Trades (sample size)"]["options_c3 (no SL)"] == "1"
    assert compare["exit reasons"]


# ---------------------------------------------------------------- logs

def test_logs_are_listed_and_redacted(tmp_path) -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS)
    secrets = ["fake-api-key-123", "fake-pin-9876", "fake-db-password", "C123456"]
    write_logs(tmp_path, secrets)
    (tmp_path / DAY.isoformat()).mkdir()
    (tmp_path / DAY.isoformat() / "app.log").write_text("sdk line\n", encoding="utf-8")
    files = todays_logs(tmp_path, DAY)
    assert [p.name for p in files] == [f"paper_trader_{DAY.isoformat()}.log", "app.log"]
    text = tail(files[0], 50, settings)
    assert "started" in text
    for secret in secrets:
        assert secret not in text
    assert "eyJ" not in text
    assert [p.name for p in stall_dumps(tmp_path)] == ["stall_20261210_131600.log"]
    assert "fake-db-password" not in tail(stall_dumps(tmp_path)[0], 50, settings)


def test_tail_reads_only_the_end_of_big_files(tmp_path) -> None:
    path = tmp_path / "big.log"
    path.write_text("\n".join(f"line {i}" for i in range(10_000)), encoding="utf-8")
    assert tail(path, 3) == "line 9997\nline 9998\nline 9999"
    assert "could not read" in tail(tmp_path / "missing.log")


def test_mongodb_password_alone_is_redacted_in_every_log() -> None:
    uri = "mongodb+srv://bot:S3cret%21pw@cluster0.example.net/?retryWrites=true"
    assert sorted(uri_password(uri)) == ["S3cret!pw", "S3cret%21pw"]
    register_settings_secrets(Settings(_env_file=None, mongodb_uri=uri))
    assert "S3cret" not in redact_text("auth failed for password S3cret!pw")


# ---------------------------------------------------------------- password

def test_password_hash_and_plain() -> None:
    hashed = auth.hash_password("correct horse")
    assert hashed.startswith("pbkdf2_sha256$") and "correct horse" not in hashed
    assert auth.verify_password("correct horse", hashed)
    assert not auth.verify_password("correct horsE", hashed)
    assert auth.verify_password("plain-pw", "plain-pw")  # a plain PANEL_PASSWORD works too
    assert not auth.verify_password("plain-pw ", "plain-pw")
    assert not auth.verify_password("", None) and not auth.verify_password("x", "")
    assert not auth.verify_password("x", "pbkdf2_sha256$notanumber$salt$abc")


def test_password_required_only_when_set(settings) -> None:
    assert not auth.password_required(settings)
    assert auth.password_required(settings.model_copy(update={"panel_password": "x"}))


def test_hash_panel_password_script() -> None:
    script = load_script("hash_panel_password")
    answers = iter(["long enough pw", "long enough pw"])
    assert script.main(ask=lambda prompt: next(answers)) == 0
    assert script.main(ask=lambda prompt: "short") == 1
    answers = iter(["long enough pw", "different pw!!"])
    assert script.main(ask=lambda prompt: next(answers)) == 1


# ---------------------------------------------------------------- launcher

def test_run_control_panel_uses_the_address_and_port_from_settings(monkeypatch, capsys) -> None:
    script = load_script("run_control_panel")
    settings = Settings(_env_file=None, panel_host="100.64.0.5", panel_port=8600)
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    calls = []
    assert script.main([], call=lambda command, **kw: calls.append((command, kw)) or 0) == 0
    command, kwargs = calls[0]
    assert command[1:4] == ["-m", "streamlit", "run"] and command[4].endswith("control_panel.py")
    assert command[command.index("--server.address") + 1] == "100.64.0.5"
    assert command[command.index("--server.port") + 1] == "8600"
    assert command[command.index("--runner.magicEnabled") + 1] == "false"
    assert kwargs["cwd"] == str(ROOT)
    out = capsys.readouterr().out
    assert "http://100.64.0.5:8600" in out and "no PANEL_PASSWORD" in out


def test_default_panel_address_is_this_computer_only() -> None:
    s = Settings(_env_file=None)
    assert (s.panel_host, s.panel_port) == ("127.0.0.1", 8501)
