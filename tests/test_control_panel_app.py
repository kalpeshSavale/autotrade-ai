"""The control panel itself (app/control_panel.py), driven by Streamlit's AppTest.

Every page is rendered with a fake context: mongomock with the 10 Dec 2026
options_c trades, a fake bot, and log files / setup results that CONTAIN the
secret values. No page may ever show a secret.
"""

from __future__ import annotations

import json
from datetime import time as dtime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import autotrade.config
from autotrade.config import Settings
from autotrade.db.repositories import Repositories
from autotrade.panel import auth as panel_auth
from autotrade.panel import context as panel_context
from autotrade.panel.auth import hash_password
from autotrade.setup_check import CheckResult
from tests.conftest import FAKE_SECRETS
from tests.panel_fakes import FakeBot, fill, make_context, write_logs

APP = str(Path(__file__).resolve().parent.parent / "app" / "control_panel.py")
PAGES = ["Home", "Charts", "Market Explainer", "Controls", "Settings", "Reports", "Setup", "Logs"]
TELEGRAM_TOKEN = "123456789:AAHfakeTelegramTokenForTests_abcdefghij"
PASSWORD = "correct horse battery"
SECRETS = [
    "fake-api-key-123", "C123456", "fake-pin-9876", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
    "fake-db-password", FAKE_SECRETS["mongodb_uri"], TELEGRAM_TOKEN, "987654321", PASSWORD,
]
JWT_HEADER = "eyJhbGciOiJIUzUxMiJ9"  # the log contains a full JWT in an Authorization header


@pytest.fixture
def secret_settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS, telegram_bot_token=TELEGRAM_TOKEN,
                    telegram_chat_id="987654321", panel_password=PASSWORD)


@pytest.fixture
def panel(monkeypatch, tmp_path, db, settings):
    """A panel with no password; returns a small namespace with the parts."""
    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", tmp_path / "settings.json")
    repos = fill(Repositories.from_db(db))
    notes: list[str] = []
    bot = FakeBot()
    ctx = make_context(settings, repos, tmp_path / "logs", bot=bot, notes=notes)
    monkeypatch.setattr(panel_context, "get_context", lambda: ctx)

    class Panel:
        pass

    p = Panel()
    p.ctx, p.repos, p.notes, p.bot, p.tmp = ctx, repos, notes, bot, tmp_path
    return p


def run_app(page: str | None = None, authed: bool = False) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=60)
    if authed:
        at.session_state["panel_authed"] = True
    at.run()
    assert not at.exception, at.exception
    if page and page != "Home":
        at.sidebar.radio(key="page").set_value(page).run()
        assert not at.exception, at.exception
    return at


def all_text(at: AppTest) -> str:
    """Everything the page sends to the browser (all elements, including tables)."""
    parts: list[str] = []

    def walk(node) -> None:
        proto = getattr(node, "proto", None)
        if proto is not None:
            parts.append(str(proto))
        for child in getattr(node, "children", {}).values():
            walk(child)

    walk(at._tree)  # noqa: SLF001
    for frame in at.dataframe:
        parts.append(frame.value.to_string())
    return "\n".join(parts)


# ---------------------------------------------------------------- password gate

def test_password_gate_needs_the_right_password(monkeypatch, tmp_path, db) -> None:
    monkeypatch.setattr(panel_auth, "WRONG_PASSWORD_DELAY", 0.0)
    settings = Settings(_env_file=None, **FAKE_SECRETS, panel_password=hash_password(PASSWORD))
    ctx = make_context(settings, Repositories.from_db(db), tmp_path / "logs")
    monkeypatch.setattr(panel_context, "get_context", lambda: ctx)

    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert len(at.sidebar.radio) == 0  # no pages before the password
    at.text_input[0].input("wrong password")  # form fields: fill in, then submit in one run
    at.button[0].click().run()
    assert "Wrong password." in [e.value for e in at.error]
    assert len(at.sidebar.radio) == 0

    at.text_input[0].input(PASSWORD)
    at.button[0].click().run()
    assert not at.exception
    assert at.sidebar.radio(key="page").value == "Home"


def test_no_password_setting_means_no_login_page(panel) -> None:
    at = run_app()
    assert at.sidebar.radio(key="page").value == "Home"
    assert len(at.text_input) == 0 or all(t.label != "Password" for t in at.text_input)


# ---------------------------------------------------------------- no page shows a secret

@pytest.mark.parametrize("page", PAGES)
def test_no_page_shows_a_secret(monkeypatch, tmp_path, db, secret_settings, page) -> None:
    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text(json.dumps({"angel_pin": "fake-pin-9876"}), encoding="utf-8")
    write_logs(tmp_path / "logs", SECRETS)
    leaky_check = CheckResult(name="SmartAPI login", status="FAIL",
                              detail="login failed for C123456 with key fake-api-key-123")
    ctx = make_context(secret_settings, fill(Repositories.from_db(db)), tmp_path / "logs",
                       bot=FakeBot("running", 4242), run_checks=lambda: [leaky_check],
                       health_check=lambda: [leaky_check])
    monkeypatch.setattr(panel_context, "get_context", lambda: ctx)

    at = run_app(page, authed=True)
    if page == "Setup":
        at.button(key="run_checks").click().run()
        at.button(key="run_health").click().run()
        assert "PROBLEM: SmartAPI login" in all_text(at)
        at.button(key="public_ip").click().run()
        assert "203.0.113.7" in all_text(at)
    if page == "Logs":
        assert "paper_trader_2026-12-10.log" in all_text(at)
        assert "stall_20261210_131600.log" in all_text(at)
    assert not at.exception
    text = all_text(at)
    for secret in [*SECRETS, JWT_HEADER]:
        assert secret not in text, f"{page} page shows a secret"


# ---------------------------------------------------------------- Home

def test_home_shows_status_pnl_per_track_and_signals(panel) -> None:
    at = run_app()
    text = all_text(at)
    assert "Bot: STOPPED" in text
    assert "Rs -616.37" in text  # options_c on 10 Dec 2026 (journal)
    assert "daily max loss Rs 500.00 reached" in text  # options_c kill switch
    assert "outside the entry window" in text  # last signals with skip reasons
    assert "20 s ago" in text  # heartbeat age
    for label in ("Equity (A)", "Options (C)", "Options C3"):
        assert label in text


# ---------------------------------------------------------------- Controls

def test_start_is_disabled_while_the_bot_runs(panel) -> None:
    panel.bot.state, panel.bot.pid = "running", 4242
    at = run_app("Controls")
    assert at.button(key="start").disabled
    assert "PID 4242" in all_text(at)


def test_stop_needs_confirmation_and_is_audited(panel) -> None:
    panel.bot.state, panel.bot.pid = "running", 4242
    at = run_app("Controls")
    assert at.button(key="stop").disabled  # not confirmed yet
    at.checkbox(key="confirm_stop").check().run()
    at.button(key="stop").click().run()
    assert panel.bot.calls == ["stop"]
    events = panel.repos.audit_log.recent(event="bot_control")
    assert events and events[0].details["action"] == "stop" and events[0].actor == "control_panel"
    assert any("stop requested from the control panel" in n for n in panel.notes)


def test_restart_warns_during_market_hours(panel) -> None:
    at = run_app("Controls")  # fake clock: 11:00 IST on a Thursday
    assert any("market is OPEN" in w.value for w in at.warning)
    assert at.button(key="restart").disabled


def test_kill_switch_on_needs_confirmation(panel) -> None:
    at = run_app("Controls")
    at.text_input(key="kill_reason").input("testing").run()
    at.checkbox(key="confirm_kill").check().run()
    at.button(key="kill").click().run()
    assert panel.repos.system_state.get("kill_switch") == {"active": True, "reason": "testing"}
    assert panel.repos.audit_log.recent(event="manual_kill_switch")[0].actor == "control_panel"
    assert any("kill switch ON" in n for n in panel.notes)


# ---------------------------------------------------------------- Settings

def test_settings_save_writes_file_audit_log_and_telegram(panel) -> None:
    at = run_app("Settings")
    at.number_input(key="setting_paper_capital").set_value(150000.0)
    at.button[[b.label for b in at.button].index("Save Equity track (equity_a)")].click().run()
    assert not at.exception
    saved = json.loads((panel.tmp / "settings.json").read_text(encoding="utf-8"))
    assert saved == {"paper_capital": 150000.0}
    event = panel.repos.audit_log.recent(event="settings_changed")[0]
    assert event.details["setting"] == "paper_capital"
    assert (event.details["old"], event.details["new"]) == (100000.0, 150000.0)
    assert any(n.startswith("Settings changed: Capital (Rs) [paper_capital]: 100000.0 -> 150000.0")
               for n in panel.notes)
    assert any("next start" in i.value for i in at.info)
    assert at.button(key="restart_settings") is not None


def test_settings_out_of_range_is_refused_with_a_message(panel) -> None:
    at = run_app("Settings")
    at.time_input(key="setting_entry_end_time").set_value(dtime(15, 30))  # after square-off 15:15
    at.button[[b.label for b in at.button].index("Save Equity track (equity_a)")].click().run()
    assert not (panel.tmp / "settings.json").exists()
    assert any("Not saved" in e.value for e in at.error)
    assert panel.repos.audit_log.recent(event="settings_changed") == []


def test_strategy_settings_are_read_only_until_confirmed(panel) -> None:
    at = run_app("Settings")
    assert at.number_input(key="setting_strategy_ema_fast").disabled
    at.checkbox(key="edit_strategy").check().run()
    assert not at.number_input(key="setting_strategy_ema_fast").disabled


def test_execution_mode_is_shown_locked_and_never_a_widget(panel) -> None:
    at = run_app("Settings")
    assert "PAPER" in all_text(at) and "locked" in all_text(at)
    keys = [w.key for w in (*at.number_input, *at.text_input, *at.selectbox, *at.checkbox)]
    assert "setting_execution_mode" not in keys
    assert not any(k and k.removeprefix("setting_") in autotrade.config.SECRET_SETTINGS for k in keys)


def test_reenable_track_needs_confirmation_and_is_audited(panel) -> None:
    from autotrade.timeutils import ist_today
    from tests.panel_fakes import NOW
    today = ist_today(NOW).isoformat()
    panel.repos.system_state.set("options_c3_disabled", {"trade_date": today, "reason": "1 error in a row"})
    at = run_app("Controls")
    at.selectbox(key="reenable_track").set_value("options_c3").run()
    assert "switched OFF" in all_text(at)
    assert at.button(key="reenable").disabled  # not confirmed yet
    at.checkbox(key="confirm_reenable").check().run()
    at.button(key="reenable").click().run()
    assert not at.exception, at.exception
    assert panel.repos.system_state.get("options_c3_disabled").get("trade_date") is None
    assert panel.repos.audit_log.recent(event="track_reenabled")[0].actor == "control_panel"
    assert any("options_c3 re-enabled" in n for n in panel.notes)


def test_reenable_track_refused_while_kill_switch_is_on(panel) -> None:
    from autotrade.timeutils import ist_today
    from tests.panel_fakes import NOW
    panel.repos.system_state.set("options_c3_disabled", {"trade_date": ist_today(NOW).isoformat(), "reason": "x"})
    panel.repos.system_state.set("kill_switch", {"active": True, "reason": "test"})
    at = run_app("Controls")
    at.selectbox(key="reenable_track").set_value("options_c3").run()
    at.checkbox(key="confirm_reenable").check().run()
    assert at.button(key="reenable").disabled
    assert "kill switch is ON" in all_text(at)
