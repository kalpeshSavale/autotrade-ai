"""Worst-case settings validator: one losing trade (stop + slippage buffer + charges, 1 lot)
must fit in each track's daily loss limit. Checked when saving settings, at trader
start-up and by check_setup. options_c3 is exempt; switched-off tracks are not checked."""

from __future__ import annotations

import json

import pytest

import autotrade.config
from autotrade.config import Settings
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C2, OPTIONS_C3
from autotrade.risk.settings_validator import (EQUITY_TRACK, OPTIONS_C2_TRACK, OPTIONS_TRACK, conflict_problems,
                                               equity_risk, options_c2_risk, options_c_risk, track_risks,
                                               worst_case_conflicts)
from autotrade.settings_store import SettingsChangeError, save, validate
from autotrade.setup_check import WORST_CASE_CHECK, check_worst_case
from scripts.run_paper_trader import apply_settings_check
from tests.conftest import FAKE_SECRETS

# The safe defaults set on 13 Dec 2026 (slippage corrected from 0.5 to 0.05 on 15 Dec).
SAFE = {
    "paper_capital": 20000, "risk_per_trade_pct": 1.0, "stop_loss_pct": 0.6, "max_open_positions": 3,
    "daily_loss_limit_pct": 2.0, "paper_slippage_pct": 0.05,
    "options_track_enabled": True, "options_sl_rupees": 250, "options_sl_slippage_buffer_pct": 20,
    "options_daily_max_loss": 500,
    "options_c2_enabled": True, "options_c2_max_loss_rupees": 1500, "options_c2_daily_max_loss": 2000,
    "options_c3_enabled": True,
}


def make(**overrides) -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS, **{**SAFE, **overrides})


# ---------------------------------------------------------------- per track: pass / fail

def test_safe_defaults_pass_every_track():
    s = make()
    risks = {r.track: r for r in track_risks(s)}
    assert set(risks) == {EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C2_TRACK, "options_c4"}
    assert all(r.ok for r in risks.values())
    assert worst_case_conflicts(s) == []
    assert conflict_problems(s) == {}


def test_equity_pass_numbers():
    r = equity_risk(make())
    # position = min(20000 x 1% / 0.6%, 20000 / 3) = 6666.67 -> stop costs about Rs 40
    assert 39 <= r.stop_loss <= 41
    assert r.daily_limit == 400.0
    assert r.ok


def test_equity_fail_when_one_trade_breaks_the_daily_limit():
    # 30% risk, 10% stop, 1 position: whole capital, Rs 2,000 at the stop; limit 1% = Rs 200
    s = make(risk_per_trade_pct=30, stop_loss_pct=10, max_open_positions=1, daily_loss_limit_pct=1)
    r = equity_risk(s)
    assert not r.ok
    assert r.worst_case > 2000
    msg = r.message()
    assert "equity_a" in msg and "Conflicting values" in msg
    assert "STOP_LOSS_PCT = 10" in msg and "DAILY_LOSS_LIMIT_PCT = 1" in msg
    assert "Raise DAILY_LOSS_LIMIT_PCT to at least" in msg and "%" in msg


def test_options_c_pass_numbers():
    r = options_c_risk(make())
    assert r.stop_loss == 250 and r.slippage == 50  # 20% buffer
    assert r.charges > 0
    assert r.worst_case == pytest.approx(300 + r.charges)
    assert r.ok


def test_options_c_fail_old_settings():
    # The values before the reset: Rs 500 stop + 20% buffer + charges > Rs 500 limit.
    r = options_c_risk(make(options_sl_rupees=500))
    assert not r.ok
    msg = r.message()
    assert "options_c:" in msg
    assert "OPTIONS_SL_RUPEES = 500" in msg and "OPTIONS_DAILY_MAX_LOSS = 500" in msg
    assert f"at least Rs {r.worst_case:,.2f}" in msg


def test_options_c_buffer_counts():
    # Rs 400 stop fits Rs 500 without buffer+charges, not with a 30% buffer.
    assert not options_c_risk(make(options_sl_rupees=400, options_sl_slippage_buffer_pct=30)).ok


def test_options_c2_pass_numbers():
    r = options_c2_risk(make())
    assert r.stop_loss == 1500 and r.slippage == 300
    assert r.ok and r.worst_case < 2000


def test_options_c2_fail():
    r = options_c2_risk(make(options_c2_daily_max_loss=1600))
    assert not r.ok
    msg = r.message()
    assert "options_c2:" in msg and "OPTIONS_C2_MAX_LOSS_RUPEES = 1500" in msg
    assert "Raise OPTIONS_C2_DAILY_MAX_LOSS to at least" in msg


def test_options_c3_is_exempt():
    # c3 has no stop and no limit; even with every other track conflicting, c3 is never listed.
    s = make(options_sl_rupees=5000, options_c2_daily_max_loss=100)
    tracks = {r.track for r in track_risks(s, include_disabled=True)}
    assert "options_c3" not in tracks
    assert {r.track for r in worst_case_conflicts(s)} == {OPTIONS_TRACK, OPTIONS_C2_TRACK}


def test_switched_off_tracks_are_not_checked():
    s = make(options_track_enabled=False, options_c2_enabled=False, options_c4_enabled=False, options_sl_rupees=5000,
             options_c2_daily_max_loss=100)
    assert [r.track for r in track_risks(s)] == [EQUITY_TRACK]
    assert worst_case_conflicts(s) == []
    assert len(track_risks(s, include_disabled=True)) == 4


def test_problems_keyed_by_daily_limit_field():
    s = make(options_sl_rupees=500, options_c2_daily_max_loss=1600)
    problems = conflict_problems(s)
    assert set(problems) == {"options_daily_max_loss", "options_c2_daily_max_loss"}


# ---------------------------------------------------------------- saving (panel / file)

@pytest.fixture
def settings_file(monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({k: v for k, v in SAFE.items()}), encoding="utf-8")
    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", path)
    for name, value in FAKE_SECRETS.items():
        monkeypatch.setenv(name.upper(), value)
    return path


def test_save_refuses_a_conflict_and_leaves_the_file_alone(settings_file):
    before = settings_file.read_text(encoding="utf-8")
    with pytest.raises(SettingsChangeError) as err:
        save({"options_sl_rupees": 500})
    assert set(err.value.problems) == {"options_daily_max_loss"}
    assert "Conflicting values" in err.value.problems["options_daily_max_loss"]
    assert "at least Rs" in err.value.problems["options_daily_max_loss"]
    assert settings_file.read_text(encoding="utf-8") == before


def test_save_accepts_a_fix_that_raises_the_limit(settings_file):
    new, _changes = save({"options_sl_rupees": 500, "options_daily_max_loss": 800})
    assert new.options_sl_rupees == 500
    assert json.loads(settings_file.read_text(encoding="utf-8"))["options_daily_max_loss"] == 800


def test_validate_refuses_equity_conflict(settings_file):
    with pytest.raises(SettingsChangeError) as err:
        validate({"risk_per_trade_pct": 30, "stop_loss_pct": 10, "max_open_positions": 1,
                  "daily_loss_limit_pct": 1})
    assert "daily_loss_limit_pct" in err.value.problems


def test_validate_ignores_conflict_on_a_switched_off_track(settings_file):
    assert validate({"options_c2_enabled": False, "options_c2_daily_max_loss": 100}).options_c2_daily_max_loss == 100


# ---------------------------------------------------------------- check_setup

def test_check_setup_pass_warn_fail():
    assert check_worst_case(make()).status == "PASS"
    warn = check_worst_case(make(options_sl_rupees=500))
    assert warn.name == WORST_CASE_CHECK and warn.status == "WARN" and "options_c" in warn.detail
    fail = check_worst_case(make(risk_per_trade_pct=30, stop_loss_pct=10, max_open_positions=1,
                                 daily_loss_limit_pct=1))
    assert fail.status == "FAIL"


# ---------------------------------------------------------------- trader start-up

class FakeAlerts:
    def __init__(self):
        self.sent, self.disabled = [], []

    def send(self, title, lines=(), **_):
        self.sent.append((title, list(lines)))

    def options_disabled(self, reason, track="options_c"):
        self.disabled.append((track, reason))


def test_startup_all_ok_keeps_every_profile():
    alerts = FakeAlerts()
    profiles = [OPTIONS_C, OPTIONS_C2, OPTIONS_C3]
    allowed, refusal = apply_settings_check(make(), profiles, alerts)
    assert allowed == profiles and refusal is None
    assert alerts.sent == [] and alerts.disabled == []


def test_startup_options_conflict_drops_only_that_track(capsys):
    alerts = FakeAlerts()
    allowed, refusal = apply_settings_check(make(options_sl_rupees=500), [OPTIONS_C, OPTIONS_C2, OPTIONS_C3], alerts)
    assert refusal is None
    assert allowed == [OPTIONS_C2, OPTIONS_C3]  # c3 exempt, c2 fine
    assert alerts.disabled and alerts.disabled[0][0] == OPTIONS_TRACK
    assert "settings conflict" in alerts.disabled[0][1]
    assert "NOT started" in capsys.readouterr().out


def test_startup_equity_conflict_refuses_to_start(capsys):
    alerts = FakeAlerts()
    s = make(risk_per_trade_pct=30, stop_loss_pct=10, max_open_positions=1, daily_loss_limit_pct=1)
    _allowed, refusal = apply_settings_check(s, [OPTIONS_C], alerts)
    assert refusal and "equity_a" in refusal
    assert alerts.sent[0][0] == "Trader NOT started: settings conflict"
    assert "REFUSED (settings)" in capsys.readouterr().out
