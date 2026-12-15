"""Options track start-up, feed subscription groups, startup summary and reports."""

from datetime import datetime

import mongomock
import pytest
from pydantic import SecretStr
from unittest.mock import MagicMock

from autotrade.broker.market_feed import CORRELATION_ID, NSE_CM, QUOTE_MODE, MarketFeed
from autotrade.broker.session import BrokerSession
from autotrade.config import Settings
from autotrade.db.models import OPTIONS_TRACK
from autotrade.db.repositories import Repositories
from autotrade.options.contracts import OptionsSetupError
from autotrade.options.isolation import IsolatedTrack
from autotrade.options.setup import build_options_track, index_ltp_fallback
from autotrade.settings_summary import format_settings_summary, options_charges_warning
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import DAY, FakeFetcher, ist
from tests.options_fakes import INDEX_TOKEN, GroupFeed, OptRig, opt_msg, options_settings, scrip_rows
from tests.test_market_feed_and_login import FakeSocket
from tests.test_options_track import enter


def flat(symbol: str, t: datetime) -> float:
    return 24000.0


# ---------------------------------------------------------------- start-up

def test_build_options_track_from_scrip_master(db) -> None:
    repos = Repositories.from_db(db)
    feed = GroupFeed()
    fetcher = FakeFetcher(flat)
    gateway = MagicMock()
    isolated = build_options_track(options_settings(), repos, scrip_rows(), fetcher, gateway, feed,
                                   ist(9, 10))
    assert isinstance(isolated, IsolatedTrack)
    track = isolated.track
    assert track.future_symbol == "NIFTY29DEC26FUT"
    assert len(track.history) == 3 * 75  # three earlier trading days of futures candles
    assert fetcher.calls[0][0] == "NIFTY29DEC26FUT"
    assert set(feed.groups) == {"options_futures", "options_index"}  # strikes once spot is known
    # Futures candles are saved, so the next start reads them from MongoDB.
    again = FakeFetcher(flat)
    build_options_track(options_settings(), repos, scrip_rows(), again, gateway, GroupFeed(), ist(9, 12))
    assert again.calls == []


def test_build_options_track_fails_cleanly_without_index(db) -> None:
    rows = [r for r in scrip_rows() if r["token"] != INDEX_TOKEN]
    with pytest.raises(OptionsSetupError):
        build_options_track(options_settings(), Repositories.from_db(db), rows, FakeFetcher(flat),
                            MagicMock(), GroupFeed(), ist(9, 10))


def test_spot_fallback_uses_read_only_ltp(db) -> None:
    gateway = MagicMock()
    gateway.ltp_data.return_value = {"status": True, "data": {"ltp": 24033.5}}
    rig = OptRig(Repositories.from_db(db))
    fetch = index_ltp_fallback(gateway, rig.universe.index)
    assert fetch() == 24033.5
    gateway.ltp_data.assert_called_once_with("NSE", "Nifty 50", INDEX_TOKEN)


def test_entry_uses_ltp_fallback_when_spot_feed_is_silent(db) -> None:
    rig = OptRig(Repositories.from_db(db))
    rig.track.spot_fallback = lambda: 24061.0
    rig.track.strategy.script[ist(10, 0)] = ("LONG", {"cross": True})
    rig.futures_candle(ist(10, 0))  # no index tick at all
    c = rig.option(24050, "CE")
    rig.send(opt_msg(c.token, 90.0, ist(10, 5, 6), 89.9, 90.1))
    assert rig.track.executor.position.contract == c


# ---------------------------------------------------------------- feed groups

@pytest.fixture
def feed():
    FakeSocket.instances = []
    session = BrokerSession(gateway=MagicMock(), client_code="C1",
                            jwt_token=SecretStr("Bearer j"), feed_token=SecretStr("f"))
    f = MarketFeed(session, "api", ["3045"], ws_factory=FakeSocket)
    yield f
    f.stop()


def test_groups_are_subscribed_on_connect_after_equity(feed) -> None:
    feed.set_group("options_strikes", 3, 2, ["111", "222"])
    feed.start()
    ws = FakeSocket.instances[0]
    assert ws.opened.wait(2)
    assert ws.subscribed[0] == (CORRELATION_ID, QUOTE_MODE, [{"exchangeType": NSE_CM, "tokens": ["3045"]}])
    assert ws.subscribed[1] == (CORRELATION_ID, 3, [{"exchangeType": 2, "tokens": ["111", "222"]}])


def test_changing_a_group_only_sends_the_difference(feed) -> None:
    feed.set_group("options_strikes", 3, 2, ["111", "222"])
    feed.start()
    ws = FakeSocket.instances[0]
    assert ws.opened.wait(2)
    ws.unsubscribed = []
    ws.unsubscribe = lambda cid, mode, tokens: ws.unsubscribed.append((mode, tokens))
    feed.set_group("options_strikes", 3, 2, ["222", "333"])
    assert ws.subscribed[-1] == (CORRELATION_ID, 3, [{"exchangeType": 2, "tokens": ["333"]}])
    assert ws.unsubscribed == [(3, [{"exchangeType": 2, "tokens": ["111"]}])]


def test_a_failing_group_never_breaks_the_equity_subscription(feed) -> None:
    feed.set_group("options_strikes", 3, 2, ["111"])
    original = FakeSocket.subscribe

    def picky(self, cid, mode, tokens):
        if mode == 3:
            raise RuntimeError("bad group")
        original(self, cid, mode, tokens)

    FakeSocket.subscribe = picky
    try:
        feed.start()
        ws = FakeSocket.instances[0]
        assert ws.opened.wait(2)
        assert ws.subscribed == [(CORRELATION_ID, QUOTE_MODE, [{"exchangeType": NSE_CM, "tokens": ["3045"]}])]
        assert feed.connected
    finally:
        FakeSocket.subscribe = original


# ---------------------------------------------------------------- settings and summary

def test_options_track_is_off_by_default_and_summary_says_so() -> None:
    settings = Settings(_env_file=None, **FAKE_SECRETS, options_c4_enabled=False)  # c4 is on by default
    assert settings.options_track_enabled is False
    assert "Options track (C)  : OFF" in format_settings_summary(settings)
    assert options_charges_warning(settings) is None


def test_options_summary_and_unverified_charges_warning() -> None:
    text = format_settings_summary(options_settings())
    for expected in ["Options capital    : Rs 20,000 (separate from equity)",
                     "Stop / target      : Rs 250 per lot / Rs 625 per lot (2.5x)",
                     "Time stop          : 45 minutes",
                     "Daily max loss     : Rs 500 (after charges)",
                     "Entry window (IST) : 09:30-14:00, forced exit 15:15",
                     "ATM +/- 3", "UNVERIFIED", "OPTIONS_CHARGES_VERIFIED=true", "angelone.in"]:
        assert expected in text, expected
    assert options_charges_warning(options_settings(options_charges_verified=True)) is None


def test_options_settings_from_env_file(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("OPTIONS_TRACK_ENABLED=true\nOPTIONS_CAPITAL=20000\nOPTIONS_SL_RUPEES=300\n"
                   "OPTIONS_TIME_STOP_MIN=\n", encoding="utf-8")
    s = Settings(_env_file=env)
    assert s.options_track_enabled and s.options_sl_rupees == 300 and s.options_time_stop_min == 45


def test_options_times_must_be_in_order() -> None:
    with pytest.raises(ValueError):
        options_settings(options_entry_end_time="15:30")


# ---------------------------------------------------------------- report script

def test_daily_report_script_shows_each_track(monkeypatch, capsys, db) -> None:
    import importlib.util
    from pathlib import Path

    repos = Repositories.from_db(db)
    rig = OptRig(repos)
    c = enter(rig, ist(10, 0))
    rig.send(opt_msg(c.token, 90.0, ist(10, 20), 89.9, 90.1))

    path = Path(__file__).resolve().parent.parent / "scripts" / "daily_report.py"
    spec = importlib.util.spec_from_file_location("script_daily_report_tracks", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    settings = options_settings()
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    client = db.client
    monkeypatch.setattr(script.mongo, "create_client", lambda s: client)
    monkeypatch.setattr(script.mongo, "get_database", lambda c, s: db)
    assert script.main(["--date", DAY.isoformat()]) == 0
    out = capsys.readouterr().out
    equity_part, options_part = out.split("NIFTY OPTIONS (Track C)")
    assert "No paper trades were closed on this day." in equity_part
    assert "STOP_LOSS" in options_part and "Closed trades : 1" in options_part
    assert repos.paper_trades.count({"track": OPTIONS_TRACK}) == 1


_ = mongomock  # (fixture db comes from conftest)
