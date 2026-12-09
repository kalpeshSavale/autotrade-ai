"""Bug fix #2: the effective settings are printed at start-up, never secrets."""

from autotrade.config import Settings
from autotrade.settings_summary import format_settings_summary, unknown_env_keys
from tests.conftest import FAKE_SECRETS


def test_summary_shows_effective_values() -> None:
    settings = Settings(_env_file=None, paper_capital=20_000, **FAKE_SECRETS)
    text = format_settings_summary(settings)
    for expected in ["PAPER", "Capital            : Rs 20,000", "Risk per trade     : 1% = Rs 200",
                     "Stop-loss / target : 0.6% / 1.2%", "Max open positions : 3 (at most Rs 6,666.67 each",
                     "Max trades per day : 8", "Daily loss limit   : 2% = Rs 400",
                     "Entry window (IST) : 09:30-14:45, square-off 15:15", "Short selling      : OFF"]:
        assert expected in text, expected


def test_summary_never_contains_secrets() -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS)
    text = format_settings_summary(settings)
    for value in FAKE_SECRETS.values():
        assert value not in text
    assert "fake-db-password" not in text
    assert "ANGEL_API_KEY" in text  # only the NAME, to say it is set


def test_summary_lists_missing_secrets_by_name() -> None:
    text = format_settings_summary(Settings(_env_file=None))
    assert "MISSING: ANGEL_API_KEY" in text


def test_unknown_env_keys_are_reported_by_name_only(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("EXECUTION_MODE=paper\nCAPITAL=20000\nMAX_OPEN_POSITONS=2\n"
                   "risk_per_trade_pct=1\nMY_SECRET_THING=hunter2\n", encoding="utf-8")
    assert unknown_env_keys(env) == ["MAX_OPEN_POSITONS", "MY_SECRET_THING"]
    text = format_settings_summary(Settings(_env_file=None), unknown_env_keys(env))
    assert "MAX_OPEN_POSITONS" in text and "hunter2" not in text


def test_unknown_env_keys_without_file(tmp_path) -> None:
    assert unknown_env_keys(tmp_path / "missing.env") == []
