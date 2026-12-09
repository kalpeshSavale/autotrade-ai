"""DbGuard: queue writes / fail reads while MongoDB is down, reconnect with backoff."""

import json
from datetime import timedelta

import pytest
from pymongo.errors import DuplicateKeyError

from autotrade.db.guard import DatabaseUnavailable, DbGuard, wait_for_database
from autotrade.db.models import Signal
from tests.db_fakes import ManualClock, Outage, flaky_ping, make_flaky_repos
from tests.live_fakes import ist


@pytest.fixture
def outage() -> Outage:
    return Outage()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(ist(11, 16))


@pytest.fixture
def events() -> list[tuple[str, dict]]:
    return []


@pytest.fixture
def guard(outage, clock, events) -> DbGuard:
    return DbGuard(ping=flaky_ping(outage), clock=clock, listener=lambda e, i: events.append((e, i)))


@pytest.fixture
def repos(db, outage, guard):
    return guard.wrap(make_flaky_repos(db, outage))


def _signal(symbol: str = "SBIN") -> Signal:
    return Signal(symbol=symbol, timestamp=ist(10, 0), strategy="t", side="LONG", price=1, reason="t")


def test_calls_pass_through_while_connected(repos, guard) -> None:
    repos.signals.insert(_signal())
    assert repos.signals.count() == 1
    assert guard.available and repos.guard is guard


def test_outage_marks_down_queues_writes_and_fails_reads_fast(repos, guard, outage, events) -> None:
    outage.down = True
    signal = _signal()
    assert repos.signals.insert(signal) is signal  # queued, returns the item like a real insert
    assert not guard.available
    assert [e for e, _ in events] == ["down"]
    assert "AutoReconnect" in events[0][1]["error"]

    calls = outage.calls_while_down
    repos.system_state.set("x", 1)  # queued WITHOUT touching the database again
    with pytest.raises(DatabaseUnavailable):
        repos.system_state.get("x")
    assert outage.calls_while_down == calls
    assert len(guard.pending) == 2


def test_reconnect_waits_grow_then_saves_everything_in_order(repos, guard, outage, clock, events) -> None:
    outage.down = True
    for n in range(3):
        repos.audit_log.log("event", n=n)
    assert guard.maybe_reconnect() is False  # not due yet (first retry after 5 s)
    waits = []
    for _ in range(6):
        clock.now = guard.next_retry_at
        assert guard.maybe_reconnect() is False
        waits.append((guard.next_retry_at - clock.now).total_seconds())
    assert waits == [10, 20, 40, 60, 60, 60]
    assert events[-1][0] == "still_down"

    outage.down = False
    clock.now = guard.next_retry_at
    assert guard.maybe_reconnect() is True
    assert guard.available and guard.pending == []
    saved = repos.audit_log.raw.collection.find({"event": "event"})  # insertion order
    assert [doc["details"]["n"] for doc in saved] == [0, 1, 2]
    assert events[-1][0] == "restored" and events[-1][1]["saved"] == 3


def test_force_reconnect_ignores_the_wait(repos, guard, outage) -> None:
    outage.down = True
    repos.audit_log.log("event")
    outage.down = False
    assert guard.maybe_reconnect(force=True) is True


def test_heartbeat_style_writes_keep_only_the_newest(repos, guard, outage) -> None:
    outage.down = True
    for n in range(5):
        repos.system_state.set("paper_trader_heartbeat", {"n": n})
    repos.system_state.set("other", 1)
    assert len(guard.pending) == 2
    outage.down = False
    guard.maybe_reconnect(force=True)
    assert repos.system_state.get("paper_trader_heartbeat") == {"n": 4}


def test_duplicate_on_replay_is_ignored(guard) -> None:
    calls = []

    def insert(_item):
        calls.append(1)
        raise DuplicateKeyError("already saved before the connection dropped")

    guard.mark_down("test")
    guard._queue("paper_orders", "insert", insert, ("order",), {})
    assert guard.flush() == 1 and guard.pending == [] and calls == [1]


def test_low_priority_writes_are_dropped_when_the_queue_is_full(repos, guard, outage) -> None:
    guard.max_pending = 2
    outage.down = True
    repos.audit_log.log("a")
    repos.audit_log.log("b")
    repos.audit_log.log("c")  # dropped: audit lines are low priority
    repos.signals.insert(_signal())  # dropped too
    repos.paper_orders.collection  # attribute access is fine
    assert len(guard.pending) == 2 and guard.dropped == 2


def test_trading_records_are_never_dropped(repos, guard, outage) -> None:
    from autotrade.db.models import PaperOrder

    guard.max_pending = 1
    outage.down = True
    for _ in range(3):
        repos.paper_orders.insert(PaperOrder(symbol="SBIN", side="BUY", quantity=1, status="FILLED"))
    assert len(guard.pending) == 3 and guard.dropped == 0


def test_status_text_and_heartbeat_fields(guard, clock, outage, repos) -> None:
    assert guard.describe() == "DB: ok"
    outage.down = True
    repos.audit_log.log("x")
    clock.advance(minutes=3)
    assert guard.describe() == "DB: DOWN 3m (new entries blocked, 1 write(s) waiting)"
    info = guard.status_info()
    assert info["db_status"] == "down" and info["db_pending_writes"] == 1


def test_unsaved_writes_go_to_a_file_at_shutdown(repos, guard, outage, tmp_path) -> None:
    outage.down = True
    repos.signals.insert(_signal("INFY"))
    path = tmp_path / "unsaved.jsonl"
    assert guard.save_unsent(path) == 1
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["repo"] == "signals" and record["args"][0]["symbol"] == "INFY"


def test_wait_for_database_retries_then_connects(outage, clock) -> None:
    outage.down = True
    said: list[str] = []
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.advance(seconds=seconds)
        if sum(slept) >= 14:  # the database comes back after ~15 seconds
            outage.down = False

    ok = wait_for_database(flaky_ping(outage), clock, sleep, said.append, until=clock.now + timedelta(hours=1))
    assert ok is True
    assert said[0].startswith("WARNING: MongoDB unavailable") and "Retrying in 5s" in said[0]
    assert "Retrying in 10s" in said[1]
    assert said[-1] == "MongoDB connected (attempt 3)."


def test_wait_for_database_gives_up_at_the_deadline(outage, clock) -> None:
    outage.down = True
    said: list[str] = []
    ok = wait_for_database(flaky_ping(outage), clock, lambda s: clock.advance(seconds=s), said.append,
                           until=clock.now + timedelta(seconds=30))
    assert ok is False and "Giving up" in said[-1]
