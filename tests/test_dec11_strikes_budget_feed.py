"""11 Dec 2026 fixes:
* item 4: ATM strike thrashing -> hysteresis, at most one ATM move a minute, ONE shared strike set;
* item 5: one process-wide Angel One request budget and ONE shared index-LTP poller (>= 5 s);
* item 6: price feed reconnect with a new socket + fresh feed token, retrying all day, alert > 2 min."""

import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr

from autotrade.alerts.manager import AlertManager
from autotrade.alerts.monitor import AlertMonitor
from autotrade.broker.api_budget import (ApiBudget, ApiBudgetExceeded, calling_as, install_budget,
                                         installed_budget)
from autotrade.broker.market_feed import FeedSessionRefresher, MarketFeed
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.broker.session import BrokerSession, relogin
from autotrade.config import Settings
from autotrade.engine.reporter import EventReporter
from autotrade.options.contracts import build_universe
from autotrade.options.profiles import OPTIONS_C2, OPTIONS_C3
from autotrade.options.setup import shared_parts
from autotrade.options.shared_feed import (OptionsShared, SharedLtpPoller, SharedStrikes, hysteresis_atm)
from autotrade.options.track import OptionsTrack
from autotrade.options.track_c2 import OptionsC2Track
from tests.conftest import FAKE_SECRETS
from tests.db_fakes import ManualClock
from tests.live_fakes import ist
from tests.options_fakes import GroupFeed, OptRig, index_msg, options_settings, scrip_rows
from tests.test_live_session import make_session

@pytest.fixture
def repos(db):
    from autotrade.db.repositories import Repositories
    return Repositories.from_db(db)


STEP_STRIKES = [25800.0, 25850.0, 25900.0, 25950.0, 26000.0]


# ---------------------------------------------------------------- item 4: hysteresis

@pytest.mark.parametrize("spot,current,expected", [
    (25930, 25900, 25900),  # 5 past the midpoint 25925: stays
    (25934.9, 25900, 25900),
    (25935, 25900, 25950),  # 10 past: moves up
    (25920, 25950, 25950),  # 5 below the midpoint: stays
    (25915, 25950, 25900),  # 10 below: moves down
    (26010, 25900, 26000),  # a big jump goes straight to the nearest strike
    (25930, None, 25950),  # no ATM yet: plain nearest strike
    (25925, None, 25900),  # exact tie: the lower one (as before)
])
def test_hysteresis_atm(spot, current, expected) -> None:
    assert hysteresis_atm(STEP_STRIKES, spot, current) == expected


class CountingFeed(GroupFeed):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def set_group(self, name, mode, exchange_type, tokens) -> None:
        self.calls.append(name)
        super().set_group(name, mode, exchange_type, tokens)


def shared(clock, feed=None) -> SharedStrikes:
    universe = build_universe(scrip_rows(), ist(9, 0).date())
    return SharedStrikes(universe, feed if feed is not None else CountingFeed(), 3, clock=clock)


def test_spot_on_the_midpoint_no_longer_thrashes() -> None:
    """13:15:15-13:15:17 on 11 Dec: spot around the midpoint flipped the ATM several times a second."""
    clock = ManualClock(ist(13, 15, 15))
    strikes = shared(clock)
    strikes.update(24020.0)  # ATM 24000
    for n in range(40):  # 20 ticks a second for two seconds, either side of 24025
        clock.now = ist(13, 15, 15) + timedelta(milliseconds=50 * n)
        strikes.update(24020.0 if n % 2 else 24030.0)
    assert strikes.atm == 24000 and strikes.changes == 0
    assert strikes.feed.calls.count("options_strikes") == 1


def test_atm_moves_at_most_once_a_minute() -> None:
    clock = ManualClock(ist(10, 0))
    strikes = shared(clock)
    strikes.update(24000.0)
    clock.now = ist(10, 0, 30)
    assert strikes.update(24060.0) and strikes.atm == 24050  # first move: allowed
    clock.now = ist(10, 0, 50)
    assert not strikes.update(23990.0) and strikes.atm == 24050  # 20 s later: waits
    clock.now = ist(10, 1, 30)
    assert strikes.update(23990.0) and strikes.atm == 24000  # 60 s after the last move
    assert strikes.changes == 2


def test_needed_contracts_are_added_at_once_even_inside_the_minute() -> None:
    clock = ManualClock(ist(10, 0))
    strikes = shared(clock)
    strikes.update(24000.0)
    far = strikes.universe.contract(24450, "CE").token
    strikes.require("options_c", [far])
    assert far in strikes.tokens
    assert strikes.feed.groups["options_strikes"][2] == strikes.tokens


def make_track(profile, strikes, repos, universe, feed):
    reporter = EventReporter(repos.audit_log, print_fn=lambda _l: None, event_prefix=profile.event_prefix)
    cls = OptionsC2Track if profile is OPTIONS_C2 else OptionsTrack
    track = cls(options_settings(options_c2_enabled=True, options_c3_enabled=True), repos, universe, reporter,
                feed=feed, started_at=ist(9, 0), profile=profile, strikes=strikes)
    track.start(ist(9, 0))
    track.subscribe()
    return track


def test_three_options_tracks_share_one_strike_subscription(repos) -> None:
    rig = OptRig(repos)  # options_c
    feed = CountingFeed()
    rig.track.feed = feed
    strikes = rig.track.strikes
    strikes.feed = feed
    c2 = make_track(OPTIONS_C2, strikes, repos, rig.universe, feed)
    c3 = make_track(OPTIONS_C3, strikes, repos, rig.universe, feed)
    for n in range(30):  # every track sees every index tick, around a midpoint
        at = ist(13, 15, 15) + timedelta(milliseconds=100 * n)
        msg = index_msg(24030.0 if n % 2 else 24020.0, at)
        for track in (rig.track, c2, c3):
            track.on_messages([msg], at)
    assert rig.track.subscribed_atm == c2.subscribed_atm == c3.subscribed_atm == 24000
    assert feed.calls.count("options_strikes") == 1
    assert set(feed.groups) == {"options_futures", "options_index", "options_strikes"}  # no per-track groups
    assert c3.status()["atm"] == 24000


def test_bought_option_is_still_the_nearest_strike(repos) -> None:
    """Hysteresis only affects the SUBSCRIPTION; the contract bought is unchanged."""
    from tests.test_options_track import enter
    rig = OptRig(repos)
    rig.send(index_msg(24020.0, ist(9, 55)))  # subscribed ATM 24000
    contract = enter(rig, ist(10, 0))  # the helper fills at its own spot
    nearest = rig.universe.atm_strike(rig.track.spot.ltp)
    assert contract.strike == nearest
    assert contract.token in rig.feed.groups["options_strikes"][2]


def test_setup_hands_every_track_the_same_shared_parts() -> None:
    universe = build_universe(scrip_rows(), ist(9, 0).date())
    holder = OptionsShared()
    settings = options_settings()
    first = shared_parts(holder, settings, universe, MagicMock(), GroupFeed())
    second = shared_parts(holder, settings, universe, MagicMock(), GroupFeed())
    assert first[0] is second[0] and first[1] is second[1]


# ---------------------------------------------------------------- item 5: request budget

class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_budget_spaces_calls_per_endpoint() -> None:
    t = FakeTime()
    budget = ApiBudget({"candles": [(2, 1.0)]}, total_limits=[(100, 1.0)], clock=t.clock, sleep=t.sleep)
    for _ in range(3):
        budget.acquire("getCandleData", caller="warmup")
    assert sum(t.slept) == pytest.approx(1.0)  # the third waited for the 1-second window
    assert budget.counts[("candles", "warmup")] == 3 and budget.waited["candles"] == 1


def test_budget_is_shared_by_all_endpoints_and_callers() -> None:
    t = FakeTime()
    budget = ApiBudget(total_limits=[(3, 1.0)], clock=t.clock, sleep=t.sleep)
    budget.acquire("getCandleData", caller="warmup-retry")
    budget.acquire("ltpData", caller="options_ltp_fallback")
    budget.acquire("getCandleData", caller="main")
    assert t.slept == []
    budget.acquire("ltpData", caller="restart_open_prices")  # 4th call in the same second: waits
    assert sum(t.slept) == pytest.approx(1.0)
    text = budget.summary()
    assert "candles: 2 [warmup-retry 1, main 1]" in text and "ltp: 2" in text


def test_budget_refuses_instead_of_waiting_too_long() -> None:
    t = FakeTime()
    budget = ApiBudget({"candles": [(1, 60.0)]}, max_wait=5.0, clock=t.clock, sleep=t.sleep)
    budget.acquire("getCandleData")
    with pytest.raises(ApiBudgetExceeded):
        budget.acquire("getCandleData")
    assert budget.refused["candles"] == 1


def test_caller_names_from_context_or_thread() -> None:
    budget = ApiBudget(clock=FakeTime().clock, sleep=lambda s: None)
    with calling_as("options_ltp_fallback"):
        budget.acquire("ltpData")
    worker = threading.Thread(target=lambda: budget.acquire("getCandleData"), name="warmup-retry")
    worker.start()
    worker.join()
    budget.acquire("searchScrip")
    assert set(budget.counts) == {("ltp", "options_ltp_fallback"), ("candles", "warmup-retry"),
                                  ("search", "main")}


@pytest.fixture
def budget_installed():
    budget = ApiBudget(clock=FakeTime().clock, sleep=lambda s: None)
    install_budget(budget)
    yield budget
    install_budget(None)


def test_every_gateway_call_goes_through_the_installed_budget(budget_installed) -> None:
    client = MagicMock()
    client.getCandleData.return_value = {"status": True, "data": []}
    client.getfeedToken.return_value = "feed"
    gateway = ReadOnlyGateway(client=client)
    gateway.get_candle_data({"x": 1})
    gateway.ltp_data("NSE", "NIFTY", "26000")
    gateway.get_feed_token()  # no network call: not counted
    assert installed_budget() is budget_installed
    assert sum(budget_installed.counts.values()) == 2


def test_the_trader_installs_one_budget() -> None:
    from pathlib import Path
    source = (Path(__file__).resolve().parent.parent / "scripts" / "run_paper_trader.py").read_text(encoding="utf-8")
    assert "install_budget(budget)" in source and "budget.log_summary()" in source


def test_shared_ltp_poller_asks_at_most_every_5_seconds() -> None:
    clock = ManualClock(ist(10, 0))
    calls: list[int] = []

    def fetch():
        calls.append(1)
        return 24010.0 + len(calls)

    poller = SharedLtpPoller(fetch, clock=clock)
    tracks = [poller, poller, poller]  # options_c, c2 and c3 hold the same poller
    for n in range(50):  # every track asks on every try for 4.9 seconds
        clock.now = ist(10, 0) + timedelta(milliseconds=98 * n)
        assert all(track() == 24011.0 for track in tracks)
    assert len(calls) == 1
    clock.now = ist(10, 0, 5)
    assert poller() == 24012.0 and len(calls) == 2
    with pytest.raises(ValueError):
        SharedLtpPoller(fetch, min_interval=timedelta(seconds=1))


def test_shared_ltp_poller_failure_and_old_values() -> None:
    clock = ManualClock(ist(10, 0))
    answers = iter([24000.0, RuntimeError("timeout")])

    def fetch():
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value

    poller = SharedLtpPoller(fetch, clock=clock)
    assert poller() == 24000.0
    clock.now = ist(10, 0, 10)
    assert poller() == 24000.0  # failed, but the 10-second-old value is still usable
    clock.now = ist(10, 1, 30)
    assert poller() is None  # too old (and no new request within 5 s of the last)


def test_api_usage_report_from_old_and_new_logs(tmp_path) -> None:
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "api_usage_report", Path(__file__).resolve().parent.parent / "scripts" / "api_usage_report.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    old = tmp_path / "old.log"
    old.write_text("\n".join([
        "2026-12-11 09:06:19,871 INFO autotrade.engine.reporter: Logged in. Trading universe: 50",
        "2026-12-11 09:06:41,127 INFO autotrade.engine.reporter: Warm-up done: 22 symbols loaded "
        "(...; 1672 downloaded from Angel One in 22 request(s))",
        "2026-12-11 11:07:02,939 INFO autotrade.engine.warmup_retry: Warm-up retry 2 for ETERNAL failed "
        "(CandleFetchError: Angel One rate limit (Access denied))",
        "2026-12-11 09:29:16,169 INFO autotrade.options.startup_wait: Options futures gap fill attempt 1 "
        "failed (CandleFetchError: history requests paused for another 179s)",
        "2026-12-11 11:07:02,939 WARNING autotrade.broker.rate_limit_breaker: Angel One history rate limit hit",
    ]), encoding="utf-8")
    text = script.report(old)
    assert "start-up warm-up" in text and "22" in text
    assert "Total reaching Angel One: 24; refused locally (rate-limit pause): 1" in text
    new = tmp_path / "new.log"
    new.write_text("x INFO autotrade.broker.api_budget: Angel One API usage (since start): candles: 5 [main 5]\n",
                   encoding="utf-8")
    assert "candles: 5 [main 5]" in script.report(new)


# ---------------------------------------------------------------- item 6: price feed

class SdkLikeSocket:
    """Like SmartWebSocketV2: keeps the token lists it is given and EXTENDS them later."""

    instances: list["SdkLikeSocket"] = []

    def __init__(self, auth_token, api_key, client_code, feed_token, max_retry_attempt=1):
        self.args = (auth_token, api_key, client_code, feed_token)
        self.input_request_dict: dict = {}
        self.closed = threading.Event()
        self.opened = threading.Event()
        SdkLikeSocket.instances.append(self)

    def connect(self):
        self.on_open("wsapp")
        self.opened.set()
        self.closed.wait(5)

    def subscribe(self, correlation_id, mode, token_list):
        for item in token_list:
            known = self.input_request_dict.setdefault(mode, {})
            if item["exchangeType"] in known:
                known[item["exchangeType"]].extend(item["tokens"])  # the SDK's aliasing
            else:
                known[item["exchangeType"]] = item["tokens"]

    def unsubscribe(self, correlation_id, mode, token_list):
        pass

    def close_connection(self):
        self.closed.set()


def broker_session(jwt: str, feed_token: str, gateway=None) -> BrokerSession:
    return BrokerSession(gateway=gateway or MagicMock(), client_code="C1",
                         jwt_token=SecretStr(jwt), feed_token=SecretStr(feed_token))


def test_reconnect_makes_a_new_socket_with_a_fresh_feed_token() -> None:
    SdkLikeSocket.instances = []
    fresh = iter([broker_session("Bearer j2", "f2"), broker_session("Bearer j3", "f3")])
    feed = MarketFeed(broker_session("Bearer j1", "f1"), "api", ["3045"], ws_factory=SdkLikeSocket,
                      refresh_session=lambda: next(fresh))
    feed.start()
    SdkLikeSocket.instances[0].opened.wait(2)
    feed.reconnect()
    SdkLikeSocket.instances[1].opened.wait(2)
    assert SdkLikeSocket.instances[1] is not SdkLikeSocket.instances[0]
    assert SdkLikeSocket.instances[1].args[0] == "Bearer j2" and SdkLikeSocket.instances[1].args[3] == "f2"
    feed.stop()


def test_reconnect_still_happens_when_the_fresh_login_fails() -> None:
    SdkLikeSocket.instances = []

    def refuse():
        raise RuntimeError("login refused")

    feed = MarketFeed(broker_session("Bearer j1", "f1"), "api", ["3045"], ws_factory=SdkLikeSocket,
                      refresh_session=refuse)
    feed.start()
    feed.reconnect()
    assert len(SdkLikeSocket.instances) == 2 and SdkLikeSocket.instances[1].args[3] == "f1"
    feed.stop()


def test_groups_do_not_grow_on_every_reconnect() -> None:
    """11 Dec log: options_futures had 1, 3, 5, 7 tokens after successive reconnects."""
    SdkLikeSocket.instances = []
    feed = MarketFeed(broker_session("Bearer j", "f"), "api", ["3045"], ws_factory=SdkLikeSocket)
    feed.set_group("options_futures", 2, 2, ["FUT"])
    feed.set_group("options_c2_futures", 2, 2, ["FUT"])  # same mode and segment, like the old per-track groups
    feed.set_group("options_index", 2, 1, ["IDX"])
    for n in range(4):
        feed.start() if n == 0 else feed.reconnect()
        SdkLikeSocket.instances[-1].opened.wait(2)
    assert feed.groups["options_futures"][2] == ["FUT"]
    assert feed.groups["options_index"][2] == ["IDX"]
    assert feed.tokens == ["3045"]
    feed.stop()


def test_feed_session_refresher_logs_in_at_most_once_a_minute() -> None:
    t = FakeTime()
    logins: list[int] = []

    def login_again(old):
        logins.append(1)
        return broker_session(f"Bearer j{len(logins) + 1}", f"f{len(logins) + 1}")

    refresher = FeedSessionRefresher(login_again, broker_session("Bearer j1", "f1"), clock=t.clock)
    first = refresher()
    t.now += 20
    assert refresher() is first and len(logins) == 1
    t.now += 41
    assert refresher().feed_token.get_secret_value() == "f3" and len(logins) == 2


def test_relogin_uses_the_same_read_only_gateway() -> None:
    gateway = MagicMock()
    gateway.login.return_value = {"status": True, "data": {"jwtToken": "Bearer new", "feedToken": "feed-new"}}
    gateway.get_feed_token.return_value = "feed-new"
    settings = Settings(_env_file=None, **FAKE_SECRETS)
    new = relogin(settings, broker_session("Bearer old", "feed-old", gateway), totp_factory=lambda s: "123456")
    assert new.gateway is gateway and new.feed_token.get_secret_value() == "feed-new"
    assert new.jwt_token.get_secret_value() == "Bearer new"


def test_live_session_keeps_reconnecting_all_day_with_backoff(repos) -> None:
    session, feed, _ = make_session(repos, ist(11, 0))
    session.start_feed(ist(11, 0))
    feed.alive = False  # the socket closed at 11:05 and never comes back by itself
    now = ist(11, 5)
    waits = []
    for _ in range(400):  # check every 10 s for more than an hour
        before = session._next_feed_check
        session._watch_feed(now)
        if session._next_feed_check != before:
            waits.append(session._next_feed_check - now)
        now += timedelta(seconds=10)
    assert feed.connects > 30  # it never gives up
    assert max(waits) == timedelta(seconds=120)  # growing waits, capped at 2 minutes
    assert waits[0] < waits[2]


def test_feed_down_alert_after_two_minutes() -> None:
    sent: list[str] = []
    alerts = AlertManager(SimpleNamespace(enabled=True, send=sent.append), clock=lambda: ist(11, 7, 30))
    feed = SimpleNamespace(alive=False)
    live = SimpleNamespace(feed=feed, last_message_at=ist(11, 5, 21), engine=None, warmup_retrier=None)
    monitor = AlertMonitor(alerts, live)
    monitor._check_feed(ist(11, 7, 20))  # 1 min 59 s
    assert sent == []
    monitor._check_feed(ist(11, 7, 22))  # 2 min 01 s
    assert len(sent) == 1 and "Price feed DOWN" in sent[0]

