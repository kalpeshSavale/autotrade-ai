from datetime import datetime, timedelta, timezone

import pytest

from autotrade.broker.rate_limiter import RateLimiter
from autotrade.timeutils import IST, UTC, ensure_utc, ist_today


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_ensure_utc_converts_ist() -> None:
    ist = datetime(2024, 1, 1, 9, 15, tzinfo=IST)
    assert ensure_utc(ist) == datetime(2024, 1, 1, 3, 45, tzinfo=UTC)
    assert ensure_utc(ist).utcoffset() == timedelta(0)


def test_ensure_utc_rejects_naive() -> None:
    with pytest.raises(ValueError, match="no timezone"):
        ensure_utc(datetime(2024, 1, 1, 9, 15))


def test_ist_today_crosses_midnight() -> None:
    # 20:00 UTC on 1 Jan is already 01:30 on 2 Jan in India.
    assert ist_today(datetime(2024, 1, 1, 20, 0, tzinfo=timezone.utc)).isoformat() == "2024-01-02"


def test_rate_limiter_allows_three_then_waits() -> None:
    clock = FakeClock()
    limiter = RateLimiter(3, 1.0, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        limiter.acquire()
    assert clock.sleeps == []
    limiter.acquire()  # 4th call must wait until 1s after the 1st
    assert clock.sleeps == [pytest.approx(1.0)]


def test_rate_limiter_never_exceeds_limit_in_any_window() -> None:
    clock = FakeClock()
    limiter = RateLimiter(3, 1.0, clock=clock, sleep=clock.sleep)
    times = []
    for i in range(20):
        clock.now += 0.1 if i % 4 else 0.0
        limiter.acquire()
        times.append(clock.now)
    for t in times:
        assert sum(1 for x in times if t <= x < t + 1.0) <= 3


@pytest.mark.parametrize("args", [(0, 1.0), (3, 0)])
def test_rate_limiter_rejects_bad_config(args) -> None:
    with pytest.raises(ValueError):
        RateLimiter(*args)
