"""Tests must never see your real .env: not the file, not its values in the environment,
and no credential may appear in Settings' repr/str."""

import os
import sys
from pathlib import Path

import pytest

from autotrade.config import Settings, get_settings
from tests.conftest import (FAKE_SECRETS, REAL_ENV_FILE, REAL_ENV_GUARD, EnvFileGuard, RealEnvFileRead,
                            settings_env_names)


def test_no_settings_variables_in_the_test_environment() -> None:
    assert settings_env_names() == []
    for name in ("CAPITAL", "PAPER_CAPITAL", "ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN",
                 "MONGODB_URI", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "OPTIONS_TRACK_ENABLED"):
        assert name not in os.environ


def test_settings_in_tests_are_the_code_defaults() -> None:
    s = Settings()  # even without _env_file=None
    assert s.paper_capital == 100_000  # the default, not your .env value
    assert s.angel_api_key is None and s.angel_client_code is None and s.mongodb_uri is None
    assert s.telegram_bot_token is None and s.options_track_enabled is False
    assert get_settings().paper_capital == 100_000


def test_variables_like_vscode_injects_are_removed(monkeypatch) -> None:
    # Simulate VS Code's useEnvFile: the fixture runs before each test, so call it by hand here.
    from tests import conftest

    monkeypatch.setenv("CAPITAL", "20000")
    monkeypatch.setenv("angel_client_code", "Z999")  # any case
    monkeypatch.setenv("OPTIONS_SOMETHING_NEW", "1")
    monkeypatch.setenv("UNRELATED_VARIABLE", "kept")
    assert {"CAPITAL", "OPTIONS_SOMETHING_NEW"} <= {n.upper() for n in conftest.settings_env_names()}
    for name in conftest.settings_env_names():
        monkeypatch.delenv(name)
    assert Settings().paper_capital == 100_000 and Settings().angel_client_code is None
    assert os.environ["UNRELATED_VARIABLE"] == "kept"


def test_the_real_env_file_cannot_be_opened_during_tests() -> None:
    # Works with a real .env (laptop) and without one (the server's staging folder):
    # the guard refuses the open itself, before Windows/Linux looks for the file.
    # (Not through Settings here: it never opens a file that does not exist.)
    assert REAL_ENV_FILE == Path(__file__).resolve().parent.parent / ".env"
    reads = len(REAL_ENV_GUARD.reads)
    with pytest.raises(RealEnvFileRead):
        open(REAL_ENV_FILE, "rb").close()  # never reads the content, even if the guard were broken
    assert len(REAL_ENV_GUARD.reads) == reads + 1
    del REAL_ENV_GUARD.reads[reads:]  # this read was on purpose (and refused): don't fail this test


@pytest.mark.parametrize("exists", [True, False], ids=["env-exists", "env-missing"])
def test_guard_blocks_a_project_env_file_whether_or_not_it_exists(tmp_path, monkeypatch, exists) -> None:
    env = tmp_path / ".env"  # tmp_path plays the project root
    if exists:
        env.write_text("CAPITAL=20000\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    guard = EnvFileGuard(env)
    sys.addaudithook(guard.audit)
    try:
        for path in (env, ".env"):  # full path and relative path
            with pytest.raises(RealEnvFileRead):  # not FileNotFoundError
                open(path, encoding="utf-8").close()
        assert len(guard.reads) == 2
    finally:
        guard.active = False  # audit hooks can't be removed; switch it off
    assert env.exists() is exists


def test_env_file_guard_detects_reads(tmp_path) -> None:
    secret_file = tmp_path / ".env"
    secret_file.write_text("CAPITAL=20000\n", encoding="utf-8")
    guard = EnvFileGuard(secret_file)
    sys.addaudithook(guard.audit)
    try:
        with pytest.raises(RealEnvFileRead):
            secret_file.read_text(encoding="utf-8")
        with pytest.raises(RealEnvFileRead):
            Settings(_env_file=secret_file)
        assert len(guard.reads) == 2
        (tmp_path / "other.env").write_text("X=1\n", encoding="utf-8")
        (tmp_path / "other.env").read_text(encoding="utf-8")  # other files are fine
        assert len(guard.reads) == 2
    finally:
        guard.active = False  # audit hooks can't be removed; switch it off


def test_settings_repr_and_str_never_show_credentials() -> None:
    s = Settings(_env_file=None, **FAKE_SECRETS, telegram_bot_token="123456789:AAfakeTOKENfakeTOKENfakeTOKEN12",
                 telegram_chat_id="555111222")
    text = repr(s) + str(s)
    for value in [*FAKE_SECRETS.values(), "fake-db-password", "C123456", "AAfakeTOKEN", "555111222"]:
        assert value not in text, value
    assert "angel_client_code" not in text  # hidden completely, not just masked


def test_real_app_still_reads_capital_from_a_dotenv_file(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("CAPITAL=20000\nOPTIONS_CAPITAL=15000\n", encoding="utf-8")
    assert Settings(_env_file=env).paper_capital == 20000
    assert Settings(_env_file=env).options_capital == 15000
