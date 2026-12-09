"""Test helper: simulate a MongoDB outage on top of mongomock.

    outage = Outage()
    repos = make_flaky_repos(db, outage)     # every collection call checks `outage`
    outage.down = True                       # now every call raises AutoReconnect
"""

from __future__ import annotations

from dataclasses import fields
from typing import Any

from pymongo.errors import AutoReconnect

from autotrade.db.repositories import Repositories


class Outage:
    def __init__(self) -> None:
        self.down = False
        self.calls_while_down = 0


class FlakyCollection:
    """Wraps a mongomock collection; raises AutoReconnect while the outage is on."""

    def __init__(self, real: Any, outage: Outage) -> None:
        self._real = real
        self._outage = outage

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._real, name)
        if not callable(value):
            return value

        def call(*args: Any, **kwargs: Any) -> Any:
            if self._outage.down:
                self._outage.calls_while_down += 1
                raise AutoReconnect("connection reset by peer (simulated outage)")
            return value(*args, **kwargs)

        return call


def make_flaky_repos(db: Any, outage: Outage) -> Repositories:
    repos = Repositories.from_db(db)
    for f in fields(repos):
        repo = getattr(repos, f.name)
        if repo is not None and hasattr(repo, "collection"):
            repo.collection = FlakyCollection(repo.collection, outage)
    return repos


def flaky_ping(outage: Outage):
    def ping() -> bool:
        if outage.down:
            raise AutoReconnect("ping failed (simulated outage)")
        return True

    return ping


class ManualClock:
    def __init__(self, start: Any) -> None:
        self.now = start

    def __call__(self) -> Any:
        return self.now

    def advance(self, **delta: float) -> Any:
        from datetime import timedelta

        self.now = self.now + timedelta(**delta)
        return self.now
