"""The executor factory only ever returns a paper executor."""

from datetime import timezone

import pytest

from autotrade.errors import LiveTradingDisabledError
from autotrade.execution import factory
from autotrade.execution.paper import PaperExecutor, PaperOrderRequest


def test_factory_returns_paper_executor() -> None:
    executor = factory.create_executor("paper")
    assert isinstance(executor, PaperExecutor)
    assert executor.mode == "paper"


@pytest.mark.parametrize("mode", ["live", "LIVE", "real", "", "angel", "paper-live"])
def test_factory_rejects_non_paper(mode: str) -> None:
    with pytest.raises(LiveTradingDisabledError):
        factory.create_executor(mode)


@pytest.mark.parametrize("mode", [1, True, object()])
def test_factory_rejects_non_string(mode: object) -> None:
    with pytest.raises(LiveTradingDisabledError):
        factory.create_executor(mode)  # type: ignore[arg-type]


def test_factory_uses_settings_when_mode_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSettings:
        execution_mode = "paper"

    monkeypatch.setattr(factory, "get_settings", lambda: FakeSettings())
    assert isinstance(factory.create_executor(), PaperExecutor)


def test_factory_rejects_live_even_if_settings_were_tampered(monkeypatch: pytest.MonkeyPatch) -> None:
    class TamperedSettings:
        execution_mode = "live"

    monkeypatch.setattr(factory, "get_settings", lambda: TamperedSettings())
    with pytest.raises(LiveTradingDisabledError):
        factory.create_executor()


def test_paper_executor_records_fill_in_utc() -> None:
    executor = PaperExecutor()
    fill = executor.simulate_order(
        PaperOrderRequest(symbol="RELIANCE-EQ", side="BUY", quantity=10, price=2500.5)
    )
    assert fill.paper_order_id.startswith("PAPER-")
    assert fill.mode == "paper"
    assert fill.filled_at.tzinfo == timezone.utc
    assert executor.fills == [fill]


def test_paper_order_request_validates_input() -> None:
    with pytest.raises(ValueError):
        PaperOrderRequest(symbol="RELIANCE-EQ", side="BUY", quantity=0, price=100)
    with pytest.raises(ValueError):
        PaperOrderRequest(symbol="RELIANCE-EQ", side="HOLD", quantity=1, price=100)  # type: ignore[arg-type]
