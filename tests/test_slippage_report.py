"""Past equity trades re-priced with a realistic slippage (report only)."""

from datetime import date

import pytest

from autotrade.config import Settings
from autotrade.db.models import PaperTrade
from autotrade.db.repositories import Repositories
from autotrade.execution.costs import ChargeRates
from autotrade.journal.slippage_report import build_slippage_report, format_slippage_report, reprice
from tests.live_fakes import ist
from tests.test_scripts import load_script

DEC_11 = date(2026, 12, 11)
RATES = ChargeRates.from_settings(Settings(_env_file=None))


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def trade(symbol="BEL", market=(420.65, 420.0), fills=(422.75, 417.90), quantity=15, charges=17.14,
          net=-89.89, track="equity_a", direction="LONG") -> PaperTrade:
    """Default: the real BEL trade of 11 Dec 2026, filled at 0.5% slippage."""
    return PaperTrade(
        symbol=symbol, direction=direction, quantity=quantity, entry_order_id="E", exit_order_id="X",
        entry_time=ist(11, 35, day=DEC_11), entry_price=fills[0], exit_time=ist(15, 15, day=DEC_11),
        exit_price=fills[1], exit_reason="SQUARE_OFF", stop_loss=380.48, target=507.30,
        gross_pnl=round(net + charges, 2), charges=charges, net_pnl=net,
        planned_entry_price=market[0], planned_exit_price=market[1], track=track)


def test_default_slippage_is_realistic() -> None:
    assert Settings(_env_file=None).paper_slippage_pct == 0.05


def test_real_bel_trade_repriced() -> None:
    new = reprice(trade(), 0.05, RATES)
    assert new.old_slippage_pct == 0.5
    assert (new.new_entry, new.new_exit) == (420.86, 419.79)
    assert new.new_net == pytest.approx((419.79 - 420.86) * 15 - 17.14, abs=0.2)


def test_repricing_at_the_old_slippage_gives_the_stored_result() -> None:
    assert reprice(trade(), 0.5, RATES).new_net == -89.89


def test_short_trade_fills_move_the_other_way() -> None:
    new = reprice(trade(market=(100, 99), fills=(99.5, 99.5), quantity=10, charges=12, net=-12,
                        direction="SHORT"), 0.05, RATES)
    assert new.new_entry == 99.95 and new.new_exit == 99.05 and new.new_net > -12


def test_report_counts_only_affected_equity_trades_and_changes_nothing(repos) -> None:
    repos.paper_trades.insert(trade())
    repos.paper_trades.insert(trade("ITC", market=(100, 100), fills=(100.05, 99.95), net=-20))
    repos.paper_trades.insert(trade("OLD", market=(None, None)))
    repos.paper_trades.insert(trade("NIFTY15DEC2626000CE", track="options_c"))
    before = list(repos.paper_trades.collection.find())
    report = build_slippage_report(repos, DEC_11, DEC_11, 0.05, RATES)
    assert (report.trades, report.unknown) == (3, 1)
    assert [a.trade.symbol for a in report.affected] == ["BEL"]
    text = format_slippage_report(report)
    assert "TOTAL: 1 trades, net Rs -89.89 stored" in text and "1 unknown" in text
    assert list(repos.paper_trades.collection.find()) == before


def test_script_runs(monkeypatch, capsys, settings, mongo_client) -> None:
    Repositories.from_db(mongo_client[settings.mongodb_db]).paper_trades.insert(trade())
    script = load_script("slippage_report")
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script.mongo, "create_client", lambda s: mongo_client)
    assert script.main(["--from", "2026-12-10", "--to", "2026-12-15"]) == 0
    assert "filled with much more than 0.05% slippage: 1" in capsys.readouterr().out
