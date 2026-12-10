"""EXECUTION_MODE must be locked to "paper". Tests never read the real .env."""

import pytest
from pydantic import ValidationError

from autotrade.config import Settings


def make_settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture(autouse=True)
def clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("EXECUTION_MODE", "MONGODB_DB", "LOG_LEVEL", "ANGEL_PIN"):
        monkeypatch.delenv(key, raising=False)


def test_default_mode_is_paper() -> None:
    assert make_settings().execution_mode == "paper"


@pytest.mark.parametrize("mode", ["live", "LIVE", "real", "production", "", "paper ;live"])
def test_non_paper_mode_fails(mode: str) -> None:
    with pytest.raises(ValidationError, match="paper trading only"):
        make_settings(execution_mode=mode)


def test_live_mode_from_environment_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXECUTION_MODE", "live")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_live_mode_from_env_file_fails(tmp_path) -> None:
    env_file = tmp_path / "test.env"
    env_file.write_text("EXECUTION_MODE=live\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        Settings(_env_file=env_file)


def test_paper_mode_with_spaces_and_case_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXECUTION_MODE", " Paper ")
    assert Settings(_env_file=None).execution_mode == "paper"


def test_secrets_are_hidden_when_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANGEL_PIN", "1234-not-real")
    settings = Settings(_env_file=None)
    assert "1234-not-real" not in repr(settings)
    assert "1234-not-real" not in str(settings)
    assert settings.angel_pin.get_secret_value() == "1234-not-real"


def test_blank_values_fall_back_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONGODB_DB", "")
    monkeypatch.setenv("LOG_LEVEL", "  ")
    settings = Settings(_env_file=None)
    assert settings.mongodb_db == "autotrade"
    assert settings.log_level == "INFO"


def test_options_stt_default_is_budget_2026_rate() -> None:
    # STT on options premium (sell side) is 0.15% from 1 April 2026 (was 0.1%).
    assert Settings(_env_file=None).options_stt_sell_pct == 0.15


def test_env_example_lists_only_secrets_and_no_secret_values() -> None:
    import re
    from pathlib import Path

    from autotrade.config import SECRET_SETTINGS

    example = Path(__file__).resolve().parent.parent / ".env.example"
    values = dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", example.read_text(encoding="utf-8"), re.M))
    expected = {name.upper() for name in SECRET_SETTINGS} | {"EXECUTION_MODE"}
    assert sorted(set(values) ^ expected) == []
    assert values["EXECUTION_MODE"] == "paper"
    for secret in SECRET_SETTINGS:
        assert values[secret.upper()].strip() == "", f"{secret} must have no value in .env.example"


def test_settings_example_json_lists_every_non_secret_setting_with_defaults() -> None:
    import json
    from pathlib import Path

    from autotrade.config import SECRET_SETTINGS
    from autotrade.settings_store import example_file_data

    example = Path(__file__).resolve().parent.parent / "config" / "settings.example.json"
    data = json.loads(example.read_text(encoding="utf-8"))
    assert data == example_file_data()
    assert not set(data) & set(SECRET_SETTINGS)
    assert "execution_mode" not in data
