"""11 Dec 2026: a rate-limit pause during the options warm-up must never switch a track off.
Also: re-enabling a track that was switched off after an error (script + logic)."""

from __future__ import annotations

import threading
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from autotrade.data.candles import CandleFetchError
from autotrade.db.repositories import Repositories
from autotrade.ops.stop_flag import StopRequested
from autotrade.options import reenable
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C3
from autotrade.options.setup import build_options_track
from autotrade.options.startup_wait import ALERT_TITLE, RateLimitWait
from autotrade.timeutils import ist_today
from scripts import reenable_track as script
from tests.live_fakes import FakeFetcher, ist
from tests.options_fakes import GroupFeed, options_settings, scrip_rows

FUT = "NIFTY29DEC26FUT"


def flat(symbol: str, t: datetime) -> float:
    return 24000.0


class FakeBreaker:
    def seconds_left(self) -> float:
        return 10.0


class PausedFetcher(FakeFetcher):
    """Answers 'paused' (like the circuit breaker) the first `paused` times."""

    def __init__(self, paused: int) -> None:
        super().__init__(flat)
        self.paused = paused
        self.breaker = FakeBreaker()

    def fetch(self, instrument, start, end, interval="FIVE_MINUTE"):
        if self.paused > 0:
            self.paused -= 1
            raise CandleFetchError("Angel One rate limit: history requests paused for another 10s "
                                   "(Angel One rate limit)")
        return super().fetch(instrument, start, end, interval)


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def waiter(clock: FakeClock, lines: list[str], alerts: list[str], **kw) -> RateLimitWait:
    return RateLimitWait(say=lines.append, alert=lambda title, body: alerts.append(title),
                         sleep=clock.sleep, clock=clock, **kw)


def build(repos, fetcher, now, profile=OPTIONS_C, **kw):
    return build_options_track(options_settings(), repos, scrip_rows(), fetcher, MagicMock(), GroupFeed(),
                               now, profile=profile, **kw)


# ---------------------------------------------------------------- start-up waits, never switches off

def test_breaker_pause_during_startup_is_waited_out_and_the_track_starts(db) -> None:
    repos, clock, lines, alerts = Repositories.from_db(db), FakeClock(), [], []
    fetcher = PausedFetcher(paused=3)
    isolated = build(repos, fetcher, ist(9, 9), profile=OPTIONS_C3, waiter=waiter(clock, lines, alerts),
                     clock=lambda: ist(9, 9))
    assert isolated.disabled_reason is None
    assert len(isolated.track.history) == 3 * 75
    assert len(lines) == 3 and "waiting 11s" in lines[0]  # breaker's 10 s + 1
    assert alerts == [ALERT_TITLE]  # ONE Telegram message
    assert sum(clock.slept) >= 33
    assert repos.system_state.get(OPTIONS_C3.disabled_key) is None  # NOT switched off


def test_one_telegram_message_for_all_tracks(db) -> None:
    repos, clock, lines, alerts = Repositories.from_db(db), FakeClock(), [], []
    shared = waiter(clock, lines, alerts)
    build(repos, PausedFetcher(paused=1), ist(9, 9), waiter=shared)
    db.candles.delete_many({})  # the second track must download again
    build(repos, PausedFetcher(paused=1), ist(9, 9), profile=OPTIONS_C3, waiter=shared)
    assert len(lines) == 2 and alerts == [ALERT_TITLE]


def test_a_real_error_still_stops_the_track_from_starting(db) -> None:
    repos, clock, lines, alerts = Repositories.from_db(db), FakeClock(), [], []
    w = waiter(clock, lines, alerts)
    with pytest.raises(Exception, match="history API unavailable"):
        build(repos, FakeFetcher(flat, fail_for={FUT}), ist(9, 9), waiter=w)
    assert w.waits == 0 and lines == [] and alerts == []


def test_a_stop_request_during_the_wait_is_passed_on(db) -> None:
    def stop() -> None:
        raise StopRequested("stop flag")

    w = RateLimitWait(say=lambda _: None, check=stop, sleep=lambda s: None)
    with pytest.raises(StopRequested):
        build(Repositories.from_db(db), PausedFetcher(paused=1), ist(9, 9), waiter=w)


def test_still_rate_limited_after_10_minutes_starts_anyway_and_loads_in_background(db) -> None:
    repos, clock, lines, alerts = Repositories.from_db(db), FakeClock(), [], []
    isolated = build(repos, PausedFetcher(paused=10_000), ist(9, 9), waiter=waiter(clock, lines, alerts))
    track = isolated.track
    try:
        assert isolated.disabled_reason is None
        assert 595 <= clock.t <= 600  # waited 10 minutes, no longer
        assert track.gap_fill is not None
        assert "still being filled" in track._entry_block_reason(ist(10, 0), check_window=False)
    finally:
        track.gap_fill.stop()


def test_enough_candles_in_mongodb_starts_at_once_and_fills_the_gap_in_background(db) -> None:
    repos = Repositories.from_db(db)
    build(repos, FakeFetcher(flat), ist(9, 10))  # saves 3 earlier days of futures candles

    release = threading.Event()

    class SlowFetcher(FakeFetcher):
        def fetch(self, *args, **kw):
            release.wait(10)
            return super().fetch(*args, **kw)

    slow = SlowFetcher(flat)
    isolated = build(repos, slow, ist(10, 0), clock=lambda: ist(10, 0))  # returns although the download is still running
    track = isolated.track
    assert len(track.history) == 3 * 75
    assert track.gap_fill is not None
    assert "still being filled" in track._entry_block_reason(ist(10, 0), check_window=False)
    release.set()
    track.gap_fill._thread.join(5)
    assert slow.calls and slow.calls[0][1] == ist(9, 15)  # only today's gap
    track.step(ist(10, 0, 1))
    assert track.gap_fill is None
    assert len(track.history) == 3 * 75 + 9  # 09:15 .. 09:55 closed
    assert "still being filled" not in (track._entry_block_reason(ist(10, 0), check_window=False) or "")
    saved = repos.candles.find_dataframe(FUT, ist(9, 15), ist(10, 0))
    assert len(saved) == 9


# ---------------------------------------------------------------- re-enable

NOW = ist(10, 0)


def switch_off(repos, profile=OPTIONS_C3, reason="1 error in a row") -> None:
    repos.system_state.set(profile.disabled_key, {"trade_date": ist_today(NOW).isoformat(), "reason": reason})


def test_reenable_clears_only_the_error_state(db) -> None:
    repos = Repositories.from_db(db)
    switch_off(repos)
    repos.system_state.set("other_key", {"x": 1})
    message = reenable.reenable_track(repos, options_settings(), "options_c3", actor="cli", now=NOW)
    assert "re-enabled" in message
    assert reenable.switched_off_today(repos, "options_c3", NOW) is None
    assert repos.system_state.get("other_key") == {"x": 1}
    assert repos.system_state.get(OPTIONS_C3.daily_stop_key) is None
    event = repos.audit_log.recent(event=reenable.AUDIT_EVENT)[0]
    assert event.actor == "cli" and event.details["track"] == "options_c3"
    # the start-up check no longer refuses the track
    build(repos, FakeFetcher(flat), NOW, profile=OPTIONS_C3).track.gap_fill  # no error


def test_reenable_refused_after_kill_switch(db) -> None:
    repos = Repositories.from_db(db)
    switch_off(repos)
    repos.system_state.set("kill_switch", {"active": True, "reason": "test"})
    with pytest.raises(reenable.ReenableError, match="kill switch"):
        reenable.reenable_track(repos, options_settings(), "options_c3", actor="cli", now=NOW)
    assert reenable.switched_off_today(repos, "options_c3", NOW) is not None


def test_reenable_refused_after_daily_loss_limit(db) -> None:
    repos = Repositories.from_db(db)
    switch_off(repos, OPTIONS_C)
    repos.system_state.set(OPTIONS_C.daily_stop_key, {"trade_date": ist_today(NOW).isoformat(), "reason": "loss"})
    with pytest.raises(reenable.ReenableError, match="daily max loss"):
        reenable.reenable_track(repos, options_settings(), "options_c", actor="cli", now=NOW)
    assert reenable.switched_off_today(repos, "options_c", NOW) is not None


def test_reenable_refused_after_safety_error_or_when_nothing_to_clear(db) -> None:
    repos = Repositories.from_db(db)
    with pytest.raises(reenable.ReenableError, match="not switched off"):
        reenable.reenable_track(repos, options_settings(), "options_c3", actor="cli", now=NOW)
    switch_off(repos, reason="safety error: ORDER LOCK")
    with pytest.raises(reenable.ReenableError, match="SAFETY"):
        reenable.reenable_track(repos, options_settings(), "options_c3", actor="cli", now=NOW)


def test_yesterdays_switch_off_does_not_count(db) -> None:
    repos = Repositories.from_db(db)
    repos.system_state.set(OPTIONS_C3.disabled_key, {"trade_date": "2026-12-08", "reason": "x"})
    assert reenable.switched_off_today(repos, "options_c3", NOW) is None


def test_reenable_script(db, capsys) -> None:
    repos = Repositories.from_db(db)
    switch_off(repos)
    sent: list[str] = []
    opener = lambda: (repos, options_settings(), lambda: None)  # noqa: E731
    notify = lambda settings, text: sent.append(text)  # noqa: E731
    assert script.main(["--track", "options_c3", "--status"], opener=opener, now=NOW, notify=notify) == 0
    assert "switched OFF today" in capsys.readouterr().out and sent == []
    assert script.main(["--track", "options_c3"], opener=opener, now=NOW, notify=notify) == 0
    assert "re-enabled" in capsys.readouterr().out and len(sent) == 1
    assert script.main(["--track", "options_c3"], opener=opener, now=NOW, notify=notify) == 1
    assert "Not done" in capsys.readouterr().out
