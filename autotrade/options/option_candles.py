"""1-minute and 5-minute candles of every SUBSCRIBED option strike, for the Charts page.

Built from the live ticks the options tracks already receive (the shared strike
set): NO extra Angel One requests. Chart data only: no trading rule reads it.

It must never slow the price feed or the exit monitor:
* on_messages() (tick thread) only does cheap in-memory work: pick the option
  ticks, add them to two candle builders.
* step() (main loop) moves closed candles into a bounded queue (never waits).
* A background thread writes the queue to MongoDB in batches (upsert, so a
  repeated write changes nothing).
* MongoDB down (or a write fails): the batch is DROPPED and counted. Chart candles
  never go into the unsaved-writes file and never wait for the database.
"""

from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from autotrade.data.candle_aggregator import CandleAggregator, QuoteTick
from autotrade.db.models import Candle
from autotrade.log_redaction import short_error
from autotrade.options.quotes import parse_message
from autotrade.timeutils import UTC, utc_now

logger = logging.getLogger(__name__)

NSE_FO = 2
ONE_MINUTE, FIVE_MINUTE = "ONE_MINUTE", "FIVE_MINUTE"
INTERVALS = {ONE_MINUTE: 1, FIVE_MINUTE: 5}
MAX_QUEUE = 20_000  # candles waiting to be written (about two days of a full strike set)
BATCH_SIZE = 500
FLUSH_EVERY_SECONDS = 2.0
WARN_EVERY = timedelta(minutes=10)
# A strike can be subscribed at any time of the day. Its first candle then starts from
# the day volume at its FIRST tick (never the whole day's volume in one bar).
_COUNT_VOLUME_FROM_FIRST_TICK = datetime(9999, 1, 1, tzinfo=UTC)


class OptionCandleRecorder:
    """Live option ticks -> 1-min and 5-min candles -> MongoDB in the background."""

    def __init__(
        self,
        token_to_symbol: dict[str, str],
        write: Callable[[list[Candle]], Any],
        db_available: Callable[[], bool] = lambda: True,
        max_queue: int = MAX_QUEUE,
        batch_size: int = BATCH_SIZE,
        flush_every: float = FLUSH_EVERY_SECONDS,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.token_to_symbol = dict(token_to_symbol)
        self.write = write
        self.db_available = db_available
        self.batch_size = batch_size
        self.flush_every = flush_every
        self.clock = clock
        self.builders = {name: CandleAggregator(started_at=_COUNT_VOLUME_FROM_FIRST_TICK, interval_minutes=minutes)
                         for name, minutes in INTERVALS.items()}
        self.queue: queue.Queue[Candle] = queue.Queue(maxsize=max_queue)
        self.ticks = 0
        self.written = 0
        self.dropped = 0
        self._warned_at: datetime | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ tick thread / main loop

    def on_messages(self, messages: Iterable[dict[str, Any]], now: datetime | None = None) -> None:
        """Cheap: never touches MongoDB and never raises."""
        try:
            for message in messages:
                if not isinstance(message, dict) or message.get("exchange_type") != NSE_FO:
                    continue
                symbol = self.token_to_symbol.get(str(message.get("token", "")).strip())
                if symbol is None:
                    continue
                q = parse_message(message)
                if q is None:
                    continue
                tick = QuoteTick(symbol=symbol, price=q.ltp, cumulative_volume=q.cumulative_volume,
                                 timestamp=q.timestamp)
                for builder in self.builders.values():
                    builder.add_tick(tick)
                self.ticks += 1
        except Exception as exc:  # chart data must never disturb trading
            logger.warning("Option candles: tick skipped (%s)", short_error(exc))

    def step(self, now: datetime) -> None:
        """Closed candles go into the queue (never waits; a full queue drops them)."""
        try:
            for name, builder in self.builders.items():
                for agg in builder.close_due(now):
                    self._enqueue(agg.candle.model_copy(update={"interval": name}))
        except Exception as exc:
            logger.warning("Option candles: step failed (%s)", short_error(exc))

    def _enqueue(self, candle: Candle) -> None:
        try:
            self.queue.put_nowait(candle)
        except queue.Full:
            self.dropped += 1

    # ------------------------------------------------------------ background writer

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="option-candles", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.flush_every)
            self.flush()
        self.flush()

    def flush(self) -> int:
        """Write everything waiting, in batches. Returns how many candles were written."""
        written = 0
        while True:
            batch: list[Candle] = []
            while len(batch) < self.batch_size:
                try:
                    batch.append(self.queue.get_nowait())
                except queue.Empty:
                    break
            if not batch:
                return written
            written += self._write(batch)

    def _write(self, batch: list[Candle]) -> int:
        if not self.db_available():
            self._drop(batch, "MongoDB is down")
            return 0
        try:
            self.write(batch)
        except Exception as exc:  # noqa: BLE001 - dropped, never retried or saved to a file
            self._drop(batch, short_error(exc))
            return 0
        self.written += len(batch)
        return len(batch)

    def _drop(self, batch: list[Candle], why: str) -> None:
        self.dropped += len(batch)
        now = self.clock()
        if self._warned_at is None or now - self._warned_at >= WARN_EVERY:
            self._warned_at = now
            logger.warning("Option chart candles dropped (%d so far): %s", self.dropped, why)



def build_recorder(universes: Iterable[Any], db: Any, guard: Any = None) -> OptionCandleRecorder:
    """For the trader: every option contract of the tracks' universes (normally all the same; only SUBSCRIBED strikes
    ever tick). Writes with a PLAIN candle repository, not the guarded one: a failed chart
    write is dropped, never queued and never saved to the unsaved-writes file."""
    from autotrade.db.repo_market import CandleRepository

    repo = CandleRepository(db)
    tokens = {token: contract.trading_symbol for universe in universes
              for token, contract in universe.by_token().items()}
    available = (lambda: bool(guard.available)) if guard is not None else (lambda: True)
    return OptionCandleRecorder(tokens, repo.upsert_many, db_available=available)
