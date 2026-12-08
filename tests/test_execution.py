"""The executor factory only ever returns a paper executor."""

import pytest

from autotrade.db.repositories import Repositories
from autotrade.errors import LiveTradingDisabledError
from autotrade.execution import factory
from autotrade.execution.paper_executor import PaperExecutor


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def test_factory_returns_paper_executor(repos, settings) -> None:
    executor = factory.create_executor(repos, "paper", settings)
    assert isinstance(executor, PaperExecutor)
    assert executor.mode == "paper"


@pytest.mark.parametrize("mode", ["live", "LIVE", "real", "", "angel", "paper-live"])
def test_factory_rejects_non_paper(repos, settings, mode: str) -> None:
    with pytest.raises(LiveTradingDisabledError):
        factory.create_executor(repos, mode, settings)


@pytest.mark.parametrize("mode", [1, True, object()])
def test_factory_rejects_non_string(repos, settings, mode: object) -> None:
    with pytest.raises(LiveTradingDisabledError):
        factory.create_executor(repos, mode, settings)  # type: ignore[arg-type]


def test_factory_uses_settings_when_mode_not_given(repos, settings, monkeypatch) -> None:
    monkeypatch.setattr(factory, "get_settings", lambda: settings)
    assert isinstance(factory.create_executor(repos), PaperExecutor)


def test_factory_rejects_live_even_if_settings_were_tampered(repos, settings) -> None:
    tampered = settings.model_copy(update={"execution_mode": "live"})
    with pytest.raises(LiveTradingDisabledError):
        factory.create_executor(repos, settings=tampered)


def test_executor_itself_refuses_non_paper_settings(repos, settings) -> None:
    tampered = settings.model_copy(update={"execution_mode": "live"})
    with pytest.raises(LiveTradingDisabledError):
        PaperExecutor(tampered, repos)
