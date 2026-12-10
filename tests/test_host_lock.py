"""Cross-machine guard: only one HOST may run the trader on a MongoDB database.

mongomock stands in for MongoDB; the clock is simulated (no waiting)."""

from __future__ import annotations

import threading
from datetime import timedelta

import mongomock
import pytest

from autotrade.ops.host_lock import (COLLECTION, LOCK_ID, ActiveHostError, HostLock,
                                     read_active_host)
from autotrade.single_instance import ALREADY_RUNNING_EXIT_CODE
from tests.live_fakes import ist
from tests.test_scripts import load_script, restore_logging  # noqa: F401 - fixture

START = ist(8, 45)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self):
        return self.now


@pytest.fixture
def lock_db():
    return mongomock.MongoClient(tz_aware=True)["autotrade_test"]


def make(db, host: str, pid: int, clock: Clock) -> HostLock:
    return HostLock(db, host=host, pid=pid, clock=clock)


def test_first_host_gets_the_lock_with_heartbeat_and_two_minute_expiry(lock_db) -> None:
    clock = Clock()
    lock = make(lock_db, "server", 100, clock)
    lock.acquire()
    record = read_active_host(lock_db)
    assert record["host"] == "server" and record["pid"] == 100
    assert record["expires_at"] - record["heartbeat_at"] == timedelta(minutes=2)
    assert lock.held


def test_second_host_is_refused_with_a_clear_message(lock_db) -> None:
    clock = Clock()
    make(lock_db, "server", 100, clock).acquire()
    clock.now += timedelta(seconds=90)  # not expired yet
    with pytest.raises(ActiveHostError) as refused:
        make(lock_db, "laptop", 200, clock).acquire()
    message = str(refused.value)
    assert "Another machine is already running the paper trader" in message
    assert "'server'" in message and "PID 100" in message
    assert read_active_host(lock_db)["host"] == "server"  # untouched


def test_an_expired_lock_can_be_taken_over(lock_db) -> None:
    clock = Clock()
    old = make(lock_db, "server", 100, clock)
    old.acquire()
    clock.now += timedelta(minutes=2, seconds=1)  # server crashed: no heartbeat
    new = make(lock_db, "laptop", 200, clock)
    new.acquire()
    assert read_active_host(lock_db)["host"] == "laptop"
    assert old.heartbeat() is False and old.lost  # the old one learns it lost the lock


def test_heartbeat_keeps_the_lock_alive(lock_db) -> None:
    clock = Clock()
    lock = make(lock_db, "server", 100, clock)
    lock.acquire()
    for _ in range(10):  # 10 x 30 s = 5 minutes of running
        clock.now += timedelta(seconds=30)
        assert lock.heartbeat()
    with pytest.raises(ActiveHostError):
        make(lock_db, "laptop", 200, clock).acquire()


def test_restart_on_the_same_host_is_allowed(lock_db) -> None:
    clock = Clock()
    make(lock_db, "server", 100, clock).acquire()  # crashed, lock not released
    restarted = make(lock_db, "server", 101, clock)
    restarted.acquire()  # the local single-instance lock guards same-host doubles
    assert read_active_host(lock_db)["pid"] == 101


def test_release_frees_the_lock_but_only_our_own(lock_db) -> None:
    clock = Clock()
    lock = make(lock_db, "server", 100, clock)
    lock.acquire()
    lock.release()
    assert read_active_host(lock_db) is None
    other = make(lock_db, "laptop", 200, clock)
    other.acquire()
    lock.release()  # not held any more: must not delete the laptop's lock
    assert read_active_host(lock_db)["host"] == "laptop"


def test_heartbeat_thread_reports_a_lost_lock(lock_db) -> None:
    clock = Clock()
    lock = make(lock_db, "server", 100, clock)
    lock.acquire()
    lock_db[COLLECTION].update_one({"_id": LOCK_ID}, {"$set": {"host": "laptop", "pid": 7}})
    lost = threading.Event()
    reasons: list[str] = []
    lock.start_heartbeat(on_lost=lambda why: (reasons.append(why), lost.set()), every=0.01)
    assert lost.wait(5)
    lock.stop_heartbeat()
    assert "another machine" in reasons[0]


def test_heartbeat_thread_survives_mongodb_errors(lock_db) -> None:
    clock = Clock()
    lock = make(lock_db, "server", 100, clock)
    lock.acquire()
    calls = threading.Event()

    def broken(*_a, **_k):
        calls.set()
        raise ConnectionError("MongoDB down")

    lock.collection = type("Broken", (), {"update_one": staticmethod(broken)})()
    lock.start_heartbeat(on_lost=lambda why: pytest.fail("not lost, only unreachable"), every=0.01)
    assert calls.wait(5)
    lock.stop_heartbeat()
    assert not lock.lost


# ---------------------------------------------------------------- the runner refuses

class FakeNotifier:
    enabled = True

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return True

    def close(self, timeout: float = 10.0) -> None:
        pass


def test_runner_refuses_when_another_host_is_active(monkeypatch, capsys, settings, tmp_path) -> None:
    script = load_script("run_paper_trader")
    client = mongomock.MongoClient(tz_aware=True)
    now = ist(9, 0)
    db = client[settings.mongodb_db]
    HostLock(db, host="laptop", pid=4321, clock=lambda: now).acquire()  # laptop is trading
    notifier = FakeNotifier()
    monkeypatch.setattr(script, "LOG_DIR", tmp_path)
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script, "unknown_env_keys", lambda: [])
    monkeypatch.setattr(script, "utc_now", lambda: now)
    monkeypatch.setattr("autotrade.ops.host_lock.utc_now", lambda: now)
    monkeypatch.setattr("autotrade.ops.host_lock.this_host", lambda: "server")
    monkeypatch.setattr(script.mongo, "create_client", lambda s: client)
    monkeypatch.setattr(script, "create_notifier", lambda s: notifier)
    monkeypatch.setattr(script, "login", lambda s: pytest.fail("must not log in on a second host"))

    assert script.main() == ALREADY_RUNNING_EXIT_CODE
    out = capsys.readouterr().out
    assert "REFUSED" in out and "'laptop'" in out
    assert any("NOT started: another machine is active" in text for text in notifier.sent)
    assert read_active_host(db)["host"] == "laptop"  # the laptop keeps its lock
