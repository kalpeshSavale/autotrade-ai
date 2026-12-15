"""Futures volume has ONE unit (quantity), and stored candles = what the live trader used.

The 15 Dec 2026 case: scripts/signal_diagnostics.py said "ALL TRUE -> signal" for 09:55-10:00
(SHORT, volume 1.66x) while the live trader recorded "volume ok: 0". The 14 Dec candles had been
saved again from the history API in LOTS; the live trader had used QUANTITY (1.28x, no signal).
tests/data holds the candles as they were stored and the live trader's own record of that day.
"""

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from autotrade.broker.instruments import Instrument
from autotrade.data.candles import CANDLE_COLUMNS
from autotrade.data.futures_volume import day_in_quantity, fix_stored_lots, quantity_from_history
from autotrade.db.models import OPTIONS_TRACK, BatchStat
from autotrade.db.repositories import Repositories
from autotrade.journal.live_seen import YES
from autotrade.journal.signal_diagnostics import build_diagnostics, format_diagnostics
from autotrade.panel.chart_data import load_candles
from tests.live_fakes import ist
from tests.options_fakes import OptRig, options_settings
from tests.test_candles import END, OK, START, make_fetcher

DATA = Path(__file__).parent / "data"
FUT = "NIFTY29DEC26FUT"
DEC15 = date(2026, 12, 15)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def stored_candles() -> pd.DataFrame:
    frame = pd.read_csv(DATA / "nifty_fut_2026-12-08_to_15.csv")
    frame.insert(0, "timestamp", pd.to_datetime(frame.pop("timestamp_utc"), utc=True))
    return frame[CANDLE_COLUMNS]


def save_dec15(repos: Repositories) -> None:
    repos.candles.upsert_dataframe(FUT, stored_candles())
    for _, row in pd.read_csv(DATA / "live_conditions_2026-12-15.csv").iterrows():
        repos.batch_stats.upsert(BatchStat(
            track=OPTIONS_TRACK, candle_end=pd.Timestamp(row["candle_end_utc"], tz="UTC").to_pydatetime(),
            trade_date="2026-12-15", candles=1, evaluated=int(row["evaluated"]),
            conditions={k: int(v) for k, v in row.items() if k not in ("candle_end_utc", "evaluated")}))


# ---------------------------------------------------------------- the units

def test_history_lots_become_quantity_only_for_futures() -> None:
    frame = pd.DataFrame({"volume": [310, 467]})
    assert quantity_from_history(frame, "NFO", 65)["volume"].tolist() == [20150, 30355]  # real 11 Dec candles
    assert quantity_from_history(frame, "NSE", 1)["volume"].tolist() == [310, 467]
    assert frame["volume"].tolist() == [310, 467]  # the input is not changed


def test_fetcher_returns_futures_volume_in_quantity() -> None:
    future = Instrument(symbol=FUT, trading_symbol=FUT, token="52001", exchange="NFO", lot_size=65)
    fetcher, *_ = make_fetcher([OK])
    assert fetcher.fetch(future, START, END)["volume"].tolist() == [3000 * 65, 1600 * 65]
    stock = Instrument(symbol="RELIANCE", trading_symbol="RELIANCE-EQ", token="2885")
    fetcher, *_ = make_fetcher([OK])
    assert fetcher.fetch(stock, START, END)["volume"].tolist() == [3000, 1600]


def test_stored_days_all_lots_all_quantity_or_mixed() -> None:
    assert day_in_quantity([310, 467]) == [20150, 30355]
    assert day_in_quantity([20150, 30355]) == [20150, 30355]  # already right: unchanged
    assert day_in_quantity([310, 30355, 467, 0]) == [20150, 30355, 30355, 0]  # gap fill in a live day
    assert day_in_quantity([310, 325, 467]) == [20150, 21125, 30355]  # 325 lots is a multiple of 65 by chance


def test_stored_fix_is_per_day_repeatable_and_only_for_the_affected_contracts() -> None:
    frame = pd.DataFrame({"timestamp": [ist(10, 0, day=date(2026, 12, 14)), ist(10, 0, day=DEC15)],
                          "volume": [310, 20150]})
    fixed = fix_stored_lots(FUT, frame)
    assert fixed["volume"].tolist() == [20150, 20150] and frame["volume"].tolist() == [310, 20150]
    assert fix_stored_lots(FUT, fixed)["volume"].tolist() == [20150, 20150]
    assert fix_stored_lots("RELIANCE", frame) is frame
    later = frame.assign(timestamp=[ist(10, 0, day=date(2027, 1, 4)), ist(10, 5, day=date(2027, 1, 4))])
    assert fix_stored_lots("NIFTY26JAN27FUT", later)["volume"].tolist() == [310, 20150]  # after the fix: never touched


# ---------------------------------------------------------------- live = stored

def test_15_dec_stored_candles_now_agree_with_the_live_trader_on_every_candle(repos) -> None:
    save_dec15(repos)
    r = build_diagnostics(repos, options_settings(), DEC15, DEC15, OPTIONS_TRACK)
    assert r.candles == r.live_recorded == 74 and r.live_differs == []
    [short] = [c for c in r.crosses if c.start == ist(9, 55, day=DEC15)]
    assert short.check.side == "SHORT" and short.check.failed == ["volume multiple"]
    assert short.volume_ratio == pytest.approx(1.28, abs=0.005) and short.live_seen == YES
    assert "differ from the stored candles on 0" in format_diagnostics(r)


def test_without_the_unit_fix_the_old_false_signal_comes_back(repos, monkeypatch) -> None:
    """Proves that this data really reproduces the 15 Dec report."""
    monkeypatch.setattr("autotrade.db.repo_market.fix_stored_lots", lambda symbol, frame: frame)
    save_dec15(repos)
    r = build_diagnostics(repos, options_settings(), DEC15, DEC15, OPTIONS_TRACK)
    [short] = [c for c in r.crosses if c.start == ist(9, 55, day=DEC15)]
    assert short.check.failed == [] and short.volume_ratio == pytest.approx(1.66, abs=0.005)
    assert short.live_seen == "no (live failed: volume multiple)"


def test_charts_show_the_same_volumes(repos) -> None:
    save_dec15(repos)
    day = load_candles(repos, FUT, date(2026, 12, 14), warmup=0)
    assert (day["volume"] % 65 == 0).all() and len(day) > 70


class Filler:
    """A finished BackgroundGapFill."""

    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame

    def start(self) -> None: ...

    def take(self) -> pd.DataFrame:
        return self.frame


def test_after_a_gap_fill_memory_and_mongodb_hold_the_same_candles(repos) -> None:
    """A complete live candle wins; everything else is the downloaded candle, in BOTH places."""
    rig = OptRig(repos)
    rig.futures_candle(ist(10, 0))  # complete live candle
    old = ist(9, 50)
    rows = [{"timestamp": t, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 7500}
            for t in (old, old + timedelta(minutes=5), ist(10, 0))]
    rig.track.fill_gap_in_background(Filler(pd.DataFrame(rows)))
    rig.track.step(ist(10, 6))
    memory = rig.track.history
    saved = list(repos.candles.collection.find({"symbol": FUT}).sort("timestamp", 1))  # exactly as stored
    assert memory["close"].tolist() == [1.5, 1.5, 24010.0]
    for column in ("open", "high", "low", "close", "volume"):
        assert memory[column].tolist() == [doc[column] for doc in saved]
