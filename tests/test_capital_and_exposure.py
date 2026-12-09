"""Bug fix #1: CAPITAL in .env was ignored, so the bot traded with Rs 1,00,000.

Also checks the two money rules for a Rs 20,000 account:
* one position is never worth more than capital / max open positions;
* all open positions together are never worth more than capital.
"""

import random

import pytest

from autotrade.config import Settings
from autotrade.db.models import Signal
from autotrade.db.repositories import Repositories
from autotrade.execution.paper_executor import OpenPaperPosition, PaperExecutor
from autotrade.execution.costs import ChargeBreakdown
from autotrade.risk.risk_manager import AccountSnapshot, RiskManager
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist

CAPITAL = 20_000.0


def write_env(tmp_path, text: str):
    path = tmp_path / "test.env"
    path.write_text("EXECUTION_MODE=paper\n" + text, encoding="utf-8")
    return path


# ---------------------------------------------------------------- reading .env

def test_capital_is_read_from_env_file(tmp_path) -> None:
    settings = Settings(_env_file=write_env(tmp_path, "CAPITAL=20000\n"))
    assert settings.paper_capital == CAPITAL


def test_old_name_paper_capital_still_works(tmp_path) -> None:
    settings = Settings(_env_file=write_env(tmp_path, "PAPER_CAPITAL=30000\n"))
    assert settings.paper_capital == 30_000


def test_lowercase_and_environment_variable(tmp_path, monkeypatch) -> None:
    assert Settings(_env_file=write_env(tmp_path, "capital=15000\n")).paper_capital == 15_000
    monkeypatch.setenv("CAPITAL", "25000")
    assert Settings(_env_file=None).paper_capital == 25_000


def test_capital_wins_over_paper_capital(tmp_path) -> None:
    settings = Settings(_env_file=write_env(tmp_path, "PAPER_CAPITAL=50000\nCAPITAL=20000\n"))
    assert settings.paper_capital == CAPITAL


def test_blank_capital_means_default(tmp_path) -> None:
    assert Settings(_env_file=write_env(tmp_path, "CAPITAL=\n")).paper_capital == 100_000


@pytest.mark.parametrize("bad", ["0", "-5000", "abc"])
def test_invalid_capital_fails_at_startup(tmp_path, bad) -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=write_env(tmp_path, f"CAPITAL={bad}\n"))


def test_keyword_argument_still_works() -> None:
    assert Settings(_env_file=None, paper_capital=12_345).paper_capital == 12_345


# ---------------------------------------------------------------- sizing rules

@pytest.fixture
def small_settings() -> Settings:
    return Settings(_env_file=None, paper_capital=CAPITAL, paper_slippage_pct=0, **FAKE_SECRETS)


@pytest.fixture
def risk(small_settings, db) -> RiskManager:
    repos = Repositories.from_db(db)
    return RiskManager(small_settings, repos.system_state)


def test_single_position_never_exceeds_its_slot(risk, small_settings) -> None:
    slot = CAPITAL / small_settings.max_open_positions
    rng = random.Random(7)
    prices = [rng.uniform(5, 50_000) for _ in range(2_000)] + [6666.66, 6666.67, 0.05, 19_999.99]
    for price in prices:
        for direction in ("LONG", "SHORT"):
            size = risk.size_position(direction, price)
            assert size.quantity >= 0
            assert size.quantity * price <= slot + 1e-6, (price, size)


def test_example_with_20000_capital(risk) -> None:
    # risk rule: 1% of 20,000 = 200; 0.6% of 500 = 3 per share -> 66 shares
    # capital rule: 20,000 / 3 = 6,666 -> 13 shares at Rs 500
    size = risk.size_position("LONG", 500.0)
    assert (size.qty_by_risk, size.qty_by_capital, size.quantity) == (66, 13, 13)


def test_new_position_only_gets_capital_that_is_left(risk) -> None:
    # Rs 18,000 already open (e.g. reloaded after a restart): only Rs 2,000 left.
    size = risk.size_position("LONG", 100.0, open_exposure=18_000)
    assert size.quantity == 20
    assert "only Rs 2,000" in size.explanation


def test_entry_refused_when_capital_is_fully_used(risk) -> None:
    account = AccountSnapshot(open_symbols={"A"}, open_exposure=CAPITAL)
    decision = risk.check_entry("SBIN", "LONG", 100.0, ist(10, 0), account)
    assert not decision.approved
    assert "quantity is 0" in decision.reason


def _signal(symbol: str, minute: int) -> Signal:
    return Signal(symbol=symbol, timestamp=ist(10, minute), strategy="t", side="LONG",
                  price=1, reason="test")


def test_total_open_exposure_never_exceeds_capital(small_settings, db) -> None:
    rng = random.Random(11)
    for _round in range(30):
        db_round = db.client[f"exposure_{_round}"]
        executor = PaperExecutor(small_settings, Repositories.from_db(db_round))
        for n, symbol in enumerate(["A", "B", "C", "D", "E"]):
            executor.submit_signal(_signal(symbol, 5 * n))
            executor.on_tick(symbol, rng.uniform(10, 9_000), ist(10, 5 * n + 5))
            positions = executor.open_positions.values()
            exposure = sum(p.quantity * p.entry_price for p in positions)
            assert exposure <= CAPITAL + 1e-6
            for p in positions:
                assert p.quantity * p.entry_price <= CAPITAL / small_settings.max_open_positions + 1e-6


def test_exposure_cap_after_restart_with_oversized_positions(small_settings, db) -> None:
    """Positions sized with the old Rs 1,00,000 are reloaded: no new entry may push
    the total above Rs 20,000."""
    executor = PaperExecutor(small_settings, Repositories.from_db(db))
    executor.restore_position(OpenPaperPosition(
        symbol="BIG", direction="LONG", quantity=60, entry_order_id="x", signal_id=None,
        entry_time=ist(9, 45), entry_price=300.0, stop_loss=290, target=310, last_price=300,
        entry_charges=ChargeBreakdown()))  # Rs 18,000 in one position
    executor.submit_signal(_signal("SBIN", 0))
    executor.on_tick("SBIN", 100.0, ist(10, 5))
    total = sum(p.quantity * p.entry_price for p in executor.open_positions.values())
    assert executor.open_positions["SBIN"].quantity == 20
    assert total <= CAPITAL
