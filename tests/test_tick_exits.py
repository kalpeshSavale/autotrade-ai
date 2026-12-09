"""Bug fix #7: in live mode, stop-loss and target are checked on EVERY tick.

TATASTEEL on 9 Dec: the price broke the 164.21 stop-loss around 14:26 but the
exit was recorded at 14:30 (candle close). Replayed here with fake websocket
ticks through the real pipeline (parse -> candle aggregator -> engine ->
executor): the exit must happen at the FIRST tick at/below the stop, at that
tick's time and price (plus slippage) — not at the candle close.
"""

from datetime import datetime, timedelta

import pytest

from autotrade.config import Settings
from autotrade.data.candle_aggregator import CandleAggregator
from autotrade.db.repositories import Repositories
from autotrade.engine.live_session import LiveSession
from autotrade.engine.reporter import EventReporter
from autotrade.engine.trading_engine import TradingEngine
from autotrade.execution.fills import apply_slippage
from autotrade.execution.paper_executor import PaperExecutor
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import FakeFeed, ScriptedStrategy, ist, quote

TOKEN = "3499"
SYMBOL = "TATASTEEL"


class Day:
    def __init__(self, db, slippage_pct: float) -> None:
        self.settings = Settings(_env_file=None, paper_slippage_pct=slippage_pct, **FAKE_SECRETS)
        self.repos = Repositories.from_db(db)
        self.lines: list[str] = []
        self.executor = PaperExecutor(self.settings, self.repos)
        self.engine = TradingEngine(self.settings, self.repos,
                                    ScriptedStrategy({(SYMBOL, ist(14, 20)): "LONG"}),
                                    self.executor, EventReporter(None, print_fn=self.lines.append))
        self.session = LiveSession(self.engine, CandleAggregator(started_at=ist(14, 15)), FakeFeed(),
                                   {TOKEN: SYMBOL}, self.engine.reporter)
        self.session.start_feed(ist(14, 15))
        self.volume = 1_000_000

    def tick(self, price: float, at: datetime) -> None:
        self.volume += 500
        self.session.handle_messages([quote(TOKEN, price, self.volume, at)], at)
        self.session.step(at)

    def open_position_at(self, entry_price: float) -> None:
        """Signal candle 14:20-14:25, filled by the first tick after 14:25."""
        t = ist(14, 20)
        while t < ist(14, 25):
            self.tick(165.0, t)
            t += timedelta(seconds=10)
        self.tick(entry_price, ist(14, 25, 1))
        self.session.step(ist(14, 25, 4))  # candle closes -> signal -> fill at the 14:25:01 tick
        assert SYMBOL in self.executor.open_positions

    def trade(self):
        trades = self.repos.paper_trades.find_between(ist(0, 0), ist(23, 59))
        assert len(trades) == 1
        return trades[0]


def test_tatasteel_stop_loss_exits_on_the_first_tick_below_the_stop(db) -> None:
    day = Day(db, slippage_pct=0)
    day.open_position_at(165.20)
    position = day.executor.open_positions[SYMBOL]
    assert position.stop_loss == 164.21  # the real 9 Dec stop

    day.tick(164.60, ist(14, 25, 30))
    day.tick(164.22, ist(14, 26, 10))  # just above the stop: still open
    assert SYMBOL in day.executor.open_positions
    day.tick(164.15, ist(14, 26, 40))  # FIRST tick at/below 164.21 -> exit NOW
    assert SYMBOL not in day.executor.open_positions

    trade = day.trade()
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == 164.15  # the tick's price, not the stop or the candle close
    assert trade.exit_time == ist(14, 26, 40)  # the tick's time, not 14:30
    assert any("14:26   EXIT     PAPER TATASTEEL STOP_LOSS @ 164.15" in line for line in day.lines)

    # Later ticks and the 14:30 candle close change nothing (no second exit).
    day.tick(163.80, ist(14, 28))
    day.session.step(ist(14, 30, 4))
    assert day.repos.paper_trades.count() == 1


def test_exit_time_is_the_tick_time_not_candle_close(db) -> None:
    day = Day(db, slippage_pct=0)
    day.open_position_at(165.20)
    day.tick(164.10, ist(14, 26, 40))
    exit_time = day.trade().exit_time
    assert exit_time == ist(14, 26, 40)
    assert exit_time < ist(14, 30)


def test_tick_exit_includes_slippage(db) -> None:
    day = Day(db, slippage_pct=0.05)
    day.open_position_at(165.20)
    position = day.executor.open_positions[SYMBOL]
    trigger = round(position.stop_loss - 0.04, 2)
    day.tick(trigger, ist(14, 27, 5))
    trade = day.trade()
    assert trade.exit_price == apply_slippage(trigger, "SELL", 0.05)  # a bit worse than the tick
    assert trade.exit_time == ist(14, 27, 5)


def test_target_exits_on_the_first_tick_at_or_above_target(db) -> None:
    day = Day(db, slippage_pct=0)
    day.open_position_at(165.20)
    target = day.executor.open_positions[SYMBOL].target  # 167.18
    day.tick(target - 0.01, ist(14, 25, 50))
    assert SYMBOL in day.executor.open_positions
    day.tick(target + 0.02, ist(14, 26, 5))
    trade = day.trade()
    assert (trade.exit_reason, trade.exit_price, trade.exit_time) == \
        ("TARGET", round(target + 0.02, 2), ist(14, 26, 5))


@pytest.mark.parametrize("price", [164.21, 164.0])
def test_tick_exactly_at_or_through_the_stop_exits(db, price) -> None:
    day = Day(db, slippage_pct=0)
    day.open_position_at(165.20)
    day.tick(price, ist(14, 26))
    assert SYMBOL not in day.executor.open_positions
