"""Settings for the control panel: config/settings.json > .env > defaults, the same
validation ranges, secrets and EXECUTION_MODE never in the file, every change in
the audit log and on Telegram, strategy settings locked unless confirmed."""

from __future__ import annotations

import json
from datetime import time
from pathlib import Path

import pytest

import autotrade.config
from autotrade.alerts.telegram import DisabledNotifier, alerts_configured, create_notifier
from autotrade.config import SECRET_SETTINGS, Settings, SettingsFileError, file_settable
from autotrade.db.repositories import Repositories
from autotrade.panel import settings_form
from autotrade.panel.settings_service import LOCAL_RECORD, apply_changes, move_env_settings, telegram_text
from autotrade.settings_store import (SOURCE_DEFAULT, SOURCE_ENV_FILE, SOURCE_ENVIRONMENT, SOURCE_FILE,
                                      SettingChange, SettingsChangeError, field_sources, ignored_file_keys,
                                      save, should_move, validate)
from tests.conftest import FAKE_SECRETS


@pytest.fixture
def files(monkeypatch, tmp_path):
    """A settings.json and a .env in tmp_path, used by Settings() like the real ones."""
    settings_file, env_file = tmp_path / "settings.json", tmp_path / ".env"
    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", settings_file)
    monkeypatch.setitem(Settings.model_config, "env_file", env_file)

    class Files:
        settings, env = settings_file, env_file

        def write_json(self, data: dict) -> None:
            settings_file.write_text(json.dumps(data), encoding="utf-8")

        def write_env(self, text: str) -> None:
            env_file.write_text(text, encoding="utf-8")

        def saved(self) -> dict:
            return json.loads(settings_file.read_text(encoding="utf-8"))

    return Files()


# ---------------------------------------------------------------- precedence

def test_precedence_settings_json_then_env_then_default(files) -> None:
    assert Settings().options_sl_rupees == 250.0  # default
    files.write_env("OPTIONS_SL_RUPEES=300\nCAPITAL=20000\n")
    assert Settings().options_sl_rupees == 300.0  # .env
    files.write_json({"options_sl_rupees": 275})
    s = Settings()
    assert s.options_sl_rupees == 275.0  # settings.json wins
    assert s.paper_capital == 20000.0  # still from .env (old name CAPITAL)
    sources = field_sources(env_path=files.env, environ={})
    assert sources["options_sl_rupees"] == SOURCE_FILE
    assert sources["paper_capital"] == SOURCE_ENV_FILE
    assert sources["options_daily_max_loss"] == SOURCE_DEFAULT


def test_settings_json_beats_environment_variables_too(files, monkeypatch) -> None:
    monkeypatch.setenv("OPTIONS_DAILY_MAX_LOSS", "700")
    assert Settings().options_daily_max_loss == 700.0
    files.write_json({"options_daily_max_loss": 450})
    assert Settings().options_daily_max_loss == 450.0
    assert field_sources(env_path=files.env)["options_daily_max_loss"] == SOURCE_FILE


def test_secrets_and_execution_mode_in_settings_json_are_ignored(files) -> None:
    files.write_env("ANGEL_PIN=from-env-1234\n")
    files.write_json({"angel_pin": "from-json-9999", "execution_mode": "live", "mongodb_uri": "mongodb://x",
                      "no_such_setting": 1, "options_sl_rupees": 260})
    s = Settings()
    assert s.execution_mode == "paper"  # "live" in the file is ignored, never used
    assert s.angel_pin.get_secret_value() == "from-env-1234"
    assert s.mongodb_uri is None
    assert s.options_sl_rupees == 260.0
    assert ignored_file_keys() == ["angel_pin", "execution_mode", "mongodb_uri", "no_such_setting"]


def test_execution_mode_live_in_env_still_fails_closed(files) -> None:
    files.write_env("EXECUTION_MODE=live\n")
    files.write_json({"options_sl_rupees": 260})
    with pytest.raises(Exception, match="not allowed"):
        Settings()


def test_broken_settings_json_stops_with_a_clear_message(files) -> None:
    files.settings.write_text("{not json", encoding="utf-8")
    with pytest.raises(SettingsFileError, match="not valid JSON"):
        Settings()


def test_settings_json_values_get_the_same_range_checks(files) -> None:
    files.write_json({"options_sl_slippage_buffer_pct": 500})  # allowed 0..200
    with pytest.raises(Exception, match="options_sl_slippage_buffer_pct"):
        Settings()


def test_old_non_secret_values_in_env_get_a_move_notice(files) -> None:
    files.write_env("CAPITAL=20000\nANGEL_PIN=1234x\nOPTIONS_TRACK_ENABLED=true\n")
    sources = field_sources(env_path=files.env, environ={})
    assert should_move(sources) == ["options_track_enabled", "paper_capital"]  # never the secret
    environment = field_sources(env_path=None, environ={"STOP_LOSS_PCT": "0.7"})
    assert environment["stop_loss_pct"] == SOURCE_ENVIRONMENT


def test_move_env_settings_copies_values_and_audits(files, db, tmp_path) -> None:
    files.write_env("CAPITAL=20000\n")
    repos = Repositories.from_db(db)
    notes: list[str] = []
    result = move_env_settings(["paper_capital"], Settings(), repos.audit_log, notes.append, tmp_path / "logs")
    assert files.saved() == {"paper_capital": 20000.0}
    assert field_sources(env_path=files.env, environ={})["paper_capital"] == SOURCE_FILE
    assert result.changes[0].name == "paper_capital"
    assert repos.audit_log.recent(event="settings_moved_to_file")
    assert notes and "paper_capital" in notes[0]


# ---------------------------------------------------------------- validation and saving

def test_validate_refuses_bad_values_with_the_setting_name(files) -> None:
    with pytest.raises(SettingsChangeError) as error:
        validate({"options_sl_slippage_buffer_pct": 500, "max_open_positions": 0})
    assert set(error.value.problems) == {"options_sl_slippage_buffer_pct", "max_open_positions"}
    with pytest.raises(SettingsChangeError) as error:
        validate({"entry_end_time": time(15, 30)})  # after the 15:15 square-off
    assert "in order" in error.value.problems[""]


@pytest.mark.parametrize("name", ["execution_mode", *SECRET_SETTINGS])
def test_secrets_and_execution_mode_can_never_be_saved(files, name) -> None:
    with pytest.raises(SettingsChangeError) as error:
        save({name: "paper" if name == "execution_mode" else "x" * 12})
    assert name in error.value.problems
    assert not files.settings.exists()


def test_save_writes_only_changed_values_atomically(files) -> None:
    files.write_json({"options_sl_rupees": 250})
    s, changes = save({"paper_capital": 150000, "options_sl_rupees": 250, "entry_start_time": "09:45"})
    assert [c.name for c in changes] == ["paper_capital", "entry_start_time"]
    assert files.saved() == {"options_sl_rupees": 250, "paper_capital": 150000.0, "entry_start_time": "09:45"}
    assert s.entry_start_time == time(9, 45)
    assert Settings().paper_capital == 150000.0  # the bot reads it at the next start
    assert not list(files.settings.parent.glob("*.tmp"))


def test_save_with_a_bad_value_writes_nothing(files) -> None:
    files.write_json({"options_sl_rupees": 260})
    with pytest.raises(SettingsChangeError):
        save({"paper_capital": 150000, "options_daily_max_loss": -5})
    assert files.saved() == {"options_sl_rupees": 260}


# ---------------------------------------------------------------- audit log + Telegram

def test_every_change_goes_to_audit_log_local_record_and_telegram(files, db, tmp_path) -> None:
    repos = Repositories.from_db(db)
    notes: list[str] = []
    result = apply_changes({"options_track_enabled": True, "options_capital": 25000.0,
                            "options_sl_rupees": 250.0},  # unchanged: not recorded
                           Settings(), repos.audit_log, notes.append, tmp_path / "logs")
    assert [c.name for c in result.changes] == ["options_track_enabled", "options_capital"]
    events = sorted(repos.audit_log.recent(event="settings_changed"), key=lambda e: e.details["setting"])
    assert [(e.details["setting"], e.details["old"], e.details["new"]) for e in events] == [
        ("options_capital", 20000.0, 25000.0), ("options_track_enabled", False, True)]
    assert all(e.actor == "control_panel" and e.timestamp.tzinfo is not None for e in events)
    assert notes == [telegram_text(result.changes)]
    assert notes[0].startswith("Settings changed: ")
    local = (tmp_path / "logs" / LOCAL_RECORD).read_text(encoding="utf-8").splitlines()
    assert len(local) == 2 and json.loads(local[0])["setting"] == "options_track_enabled"


def test_mongodb_down_still_saves_and_keeps_a_local_record(files, tmp_path) -> None:
    result = apply_changes({"alerts_trades": False}, Settings(), None, None, tmp_path / "logs")
    assert files.saved() == {"alerts_trades": False}
    assert any("MongoDB not connected" in w for w in result.warnings)
    assert (tmp_path / "logs" / LOCAL_RECORD).exists()


def test_strategy_settings_need_the_edit_strategy_confirmation(files, db, tmp_path) -> None:
    repos = Repositories.from_db(db)
    with pytest.raises(SettingsChangeError) as error:
        apply_changes({"strategy_ema_fast": 8}, Settings(), repos.audit_log, None, tmp_path)
    assert "Edit strategy" in error.value.problems["strategy_ema_fast"]
    assert not files.settings.exists()
    # unchanged strategy values in the same form are fine without the confirmation
    apply_changes({"strategy_ema_fast": 9, "alerts_trades": False}, Settings(), repos.audit_log, None, tmp_path)

    result = apply_changes({"strategy_ema_fast": 8}, Settings(), repos.audit_log, None, tmp_path,
                           strategy_confirmed=True)
    assert result.strategy_changed
    assert files.saved()["strategy_ema_fast"] == 8
    assert repos.audit_log.recent(event="strategy_settings_changed")[0].details["settings"] == ["strategy_ema_fast"]


def test_telegram_text_mentions_next_start_and_strategy_version() -> None:
    text = telegram_text([SettingChange(name="strategy_ema_fast", old=9, new=8)], strategy_changed=True)
    assert "Fast EMA period [strategy_ema_fast]: 9 -> 8" in text
    assert "next start" in text and "NEW strategy version" in text


# ---------------------------------------------------------------- alerts on/off

def test_alerts_master_switch_turns_telegram_off(settings) -> None:
    on = Settings(_env_file=None, **FAKE_SECRETS, telegram_bot_token="123456789:" + "A" * 35,
                  telegram_chat_id="42")
    assert alerts_configured(on)
    off = on.model_copy(update={"alerts_enabled": False})
    assert not alerts_configured(off)
    assert isinstance(create_notifier(off), DisabledNotifier)


# ---------------------------------------------------------------- the form

def test_every_non_secret_setting_is_in_exactly_one_form_group() -> None:
    placed = [name for g in settings_form.GROUPS for name in g.fields] + settings_form.DISPLAY_ONLY
    settable = [n for n in Settings.model_fields if file_settable(n)]
    assert sorted(placed) == sorted(settable)  # each exactly once, nothing missing
    assert not set(placed) & set(SECRET_SETTINGS)
    assert "execution_mode" not in placed
    assert all(n in settings_form.LABELS for n in placed)


def test_form_ranges_come_from_the_settings_model() -> None:
    buffer = settings_form.field_spec("options_sl_slippage_buffer_pct")
    assert (buffer.kind, buffer.min, buffer.max) == ("float", 0.0, 200.0)
    assert settings_form.range_text(buffer) == "allowed 0 to 200"
    assert settings_form.field_spec("options_entry_start_time").kind == "time"
    assert settings_form.field_spec("options_c3_enabled").kind == "bool"
    assert settings_form.field_spec("bot_control_backend").choices == ["auto", "systemd", "local"]


def test_options_c3_group_offers_no_stop_loss_or_daily_limit_fields() -> None:
    c3 = settings_form.group("options_c3")
    assert c3.fields == ["options_c3_enabled", "options_c3_capital"]
    assert "never" in c3.intro.lower() and "paper-only" in c3.intro.lower()


def test_example_files_exist_for_a_new_installation() -> None:
    root = Path(__file__).resolve().parent.parent
    assert (root / "config" / "settings.example.json").exists()
    assert "config/settings.json" in (root / ".gitignore").read_text(encoding="utf-8")
