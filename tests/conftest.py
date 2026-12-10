"""Shared test fixtures. Nothing here reads the real .env or touches the network.

TEST ISOLATION FROM YOUR REAL .env
Your real settings can reach a test in two ways, and both are blocked here:
1. Environment variables. VS Code's "python.terminal.useEnvFile" setting (and
   some shells) copy every .env line into the environment, and pydantic
   Settings reads environment variables even with Settings(_env_file=None).
   -> `_isolate_from_real_settings` deletes every variable Settings could use
      (all field names, aliases such as CAPITAL, and the ANGEL_/MONGODB_/
      TELEGRAM_/OPTIONS_... families) before each test.
2. The .env file itself (and config/settings.json). -> Settings' env_file is switched off during tests,
   the cached get_settings() is cleared, and an audit hook REFUSES any attempt
   to open the real .env (and records it, so the test that tried fails).
"""

import os
import sys
from pathlib import Path

import mongomock
import mongomock.collection
import pytest

import autotrade.config
from autotrade.config import Settings, get_settings
from autotrade.db import mongo
from autotrade.settings_summary import known_env_names

REAL_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
SETTINGS_ENV_PREFIXES = ("ANGEL_", "MONGODB_", "TELEGRAM_", "OPTIONS_", "ALERTS_", "STRATEGY_",
                         "HISTORY_", "PAPER_", "EXECUTION_", "BROKER_", "CATCH_UP_", "STALL_",
                         "PANEL_", "BOT_", "ATLAS_")


class RealEnvFileRead(RuntimeError):
    """A test tried to open the real .env file."""


class EnvFileGuard:
    """Refuses (and records) every attempt to open one particular file."""

    def __init__(self, path: Path) -> None:
        self.target = os.path.normcase(os.path.abspath(path))
        self.reads: list[str] = []
        self.active = True

    def audit(self, event: str, args: tuple) -> None:
        if event != "open" or not self.active or not args:
            return
        try:
            opened = os.path.normcase(os.path.abspath(os.fsdecode(args[0])))
        except Exception:  # file descriptors, odd objects: not a path
            return
        if opened == self.target:
            self.reads.append(opened)
            raise RealEnvFileRead("a test tried to read the real .env file; tests must use "
                                  "Settings(_env_file=None, ...) or a tmp_path .env")


REAL_ENV_GUARD = EnvFileGuard(REAL_ENV_FILE)
sys.addaudithook(REAL_ENV_GUARD.audit)  # lives for the whole test run


def settings_env_names() -> list[str]:
    """Every environment variable name Settings could read, present in this process."""
    known = known_env_names()
    for field in Settings.model_fields.values():
        alias = field.validation_alias
        choices = getattr(alias, "choices", [alias] if isinstance(alias, str) else [])
        known.update(str(c).upper() for c in choices if isinstance(c, str))
    return [name for name in os.environ
            if name.upper() in known or name.upper().startswith(SETTINGS_ENV_PREFIXES)]


@pytest.fixture(autouse=True)
def _keep_terminal_quickedit(monkeypatch):
    """Tests run the trader's start-up code; never change the console mode of the
    terminal that runs pytest."""
    import autotrade.console
    monkeypatch.setattr(autotrade.console, "disable_quickedit", lambda: False)


@pytest.fixture(autouse=True)
def _isolate_from_real_settings(monkeypatch):
    for name in settings_env_names():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # ... and never the real config/settings.json (tests that need one use tmp_path).
    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", None)
    get_settings.cache_clear()
    reads_before = len(REAL_ENV_GUARD.reads)
    yield
    get_settings.cache_clear()
    assert len(REAL_ENV_GUARD.reads) == reads_before, "this test tried to read the real .env file"

def _patch_mongomock_bulk_update() -> None:
    """Test-only shim: newer pymongo passes `sort=` to bulk updates, which
    mongomock 4.3 doesn't accept. Drop it (we never use sort in bulk writes)."""
    builder = mongomock.collection.BulkOperationBuilder
    original = builder.add_update
    if getattr(original, "_autotrade_patched", False):
        return

    def add_update(self, *args, sort=None, **kwargs):
        return original(self, *args, **kwargs)

    add_update._autotrade_patched = True
    builder.add_update = add_update


_patch_mongomock_bulk_update()

FAKE_SECRETS = {
    "angel_api_key": "fake-api-key-123",
    "angel_client_code": "C123456",
    "angel_pin": "fake-pin-9876",
    "angel_totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
    "mongodb_uri": "mongodb://tester:fake-db-password@localhost:27017/",
}


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS)


@pytest.fixture
def mongo_client():
    client = mongomock.MongoClient(tz_aware=True)
    yield client
    client.close()


@pytest.fixture
def db(mongo_client):
    database = mongo_client["autotrade_test"]
    mongo.ensure_indexes(database)
    return database
