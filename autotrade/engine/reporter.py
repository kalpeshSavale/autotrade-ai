"""Console lines for the paper trader, each one also saved to MongoDB.

Every line is printed AND written to the audit_log collection with an event
name starting with "engine." (for example "engine.signal"), together with the
exact text that was printed. So MongoDB holds the same story you saw on screen.

During a candle batch, lines are held back and printed right after the batch
header ("10:35 — 50 candles, 1 signal"), so the console reads top to bottom.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable

from autotrade.db.models import PaperTrade, Signal
from autotrade.db.repo_system import AuditLogRepository
from autotrade.engine.market_hours import ist_clock
from autotrade.log_redaction import redact_text
from autotrade.execution.paper_executor import OpenPaperPosition

logger = logging.getLogger(__name__)

INDENT = " " * 8


def rupees(value: float, signed: bool = False) -> str:
    """1234.5 -> 'Rs 1,234.50'; signed=True -> 'Rs +1,234.50' / 'Rs -12.00'."""
    sign = ("+" if value >= 0 else "-") if signed else ("-" if value < 0 else "")
    return f"Rs {sign}{abs(value):,.2f}"


def plural(count: int, word: str, many: str | None = None) -> str:
    """plural(1, "signal") -> "1 signal"; plural(2, "entry", "entries") -> "2 entries"."""
    return f"{count} {word if count == 1 else (many or word + 's')}"


class EventReporter:
    def __init__(
        self,
        audit_log: AuditLogRepository | None,
        print_fn: Callable[[str], None] = print,
        event_prefix: str = "engine",
    ) -> None:
        self.audit_log = audit_log
        self.print_fn = print_fn
        self.event_prefix = event_prefix  # audit_log events: "<prefix>.signal", ...
        self._buffer: list[str] | None = None
        # Extra receivers of every event, e.g. Telegram alerts:
        # listener(prefix, kind, line, details). Their errors are logged and ignored.
        self.listeners: list[Callable[[str, str, str, dict[str, Any]], Any]] = []

    # ------------------------------------------------------------ core

    def emit(self, kind: str, line: str, **details: Any) -> str:
        """Show `line` (now, or after the batch header) and save it to MongoDB."""
        line = redact_text(line)
        if self._buffer is not None:
            self._buffer.append(line)
        else:
            self.print_fn(line)
        logger.info(line)
        if self.audit_log is not None:
            try:
                self.audit_log.log(f"{self.event_prefix}.{kind}", message=line, **details)
            except Exception as exc:  # never let a logging problem stop trading
                logger.warning("Could not save console line to MongoDB: %s", exc)
        for listener in list(self.listeners):
            try:
                listener(self.event_prefix, kind, line, details)
            except Exception as exc:  # an alert problem must never stop trading
                logger.warning("Event listener failed: %s", exc)
        return line

    def begin_batch(self) -> None:
        self._buffer = []

    def end_batch(self, end: datetime, candles: int, signals: int, extra: str = "",
                  **details: Any) -> None:
        held, self._buffer = self._buffer or [], None
        header = f"{ist_clock(end)} — {plural(candles, 'candle')}, {plural(signals, 'signal')}{extra}"
        self.emit("candle_batch", header, candle_end=end, candles=candles, signals=signals, **details)
        for line in held:
            self.print_fn(line)

    # ------------------------------------------------------------ events

    def near_misses(self, end: datetime, texts: list[str], prefix: str = "") -> str | None:
        """One line per batch: candles where all entry conditions but ONE were true.
        For later analysis only (audit_log "<prefix>.near_miss"); no trading effect."""
        if not texts:
            return None
        return self.emit("near_miss", f"{prefix}{ist_clock(end)}   NEAR MISS {'; '.join(texts)}",
                         candle_end=end, near_misses=texts)

    def info(self, text: str, **details: Any) -> str:
        return self.emit("info", text, **details)

    def warning(self, text: str, **details: Any) -> str:
        return self.emit("warning", f"WARNING: {text}", **details)

    def signal(self, signal: Signal) -> str:
        line = (f"{ist_clock(signal.timestamp)}   SIGNAL   {signal.side} {signal.symbol} "
                f"@ {signal.price:.2f} — {signal.reason}")
        return self.emit("signal", line, symbol=signal.symbol, side=signal.side,
                         signal_id=signal.signal_id, price=signal.price)

    def skipped(self, signal: Signal, reason: str, at: datetime) -> str:
        line = f"{ist_clock(at)}   SKIPPED  {signal.side} {signal.symbol} — {reason}"
        return self.emit("skipped", line, symbol=signal.symbol, side=signal.side,
                         signal_id=signal.signal_id, reason=reason)

    def entry(self, position: OpenPaperPosition) -> str:
        line = (f"{ist_clock(position.entry_time)}   ENTRY    PAPER {position.direction} "
                f"{position.symbol} x{position.quantity} @ {position.entry_price:.2f} "
                f"(stop-loss {position.stop_loss:.2f}, target {position.target:.2f})")
        return self.emit("entry", line, symbol=position.symbol, direction=position.direction,
                         quantity=position.quantity, price=position.entry_price,
                         stop_loss=position.stop_loss, target=position.target,
                         entry_order_id=position.entry_order_id, at=position.entry_time)

    def exit(self, trade: PaperTrade) -> str:
        line = (f"{ist_clock(trade.exit_time)}   EXIT     PAPER {trade.symbol} {trade.exit_reason} "
                f"@ {trade.exit_price:.2f} — gross {rupees(trade.gross_pnl, True)}, "
                f"charges {rupees(trade.charges)}, net {rupees(trade.net_pnl, True)}")
        source = trade.details.get("price_source")
        if source:
            line += f" (price source: {source})"
        return self.emit("exit", line, symbol=trade.symbol, trade_id=trade.trade_id,
                         reason=trade.exit_reason, price=trade.exit_price,
                         gross_pnl=trade.gross_pnl, charges=trade.charges, net_pnl=trade.net_pnl,
                         quantity=trade.quantity, at=trade.exit_time,
                         **({"price_source": source} if source else {}))

    def pnl(self, net_today: float, closed_today: int | None, entries_today: int) -> str:
        closed = ("closed trades: not known while MongoDB is down" if closed_today is None
                  else plural(closed_today, 'closed trade'))
        line = (f"{INDENT}P&L today: {rupees(net_today, True)} after charges "
                f"({closed}, {plural(entries_today, 'entry', 'entries')})")
        return self.emit("pnl", line, net_pnl=round(net_today, 2), closed_trades=closed_today,
                         entries=entries_today)

    def database_event(self, event: str, info: dict[str, Any]) -> str | None:
        """Console line for a MongoDB status change (DbGuard listener)."""
        if event == "down":
            return self.warning(
                f"MongoDB unavailable ({info.get('error', '')}). NEW ENTRIES BLOCKED. Open paper "
                f"positions are still managed in memory (stop-loss, target, square-off). "
                f"Retrying in {int(info.get('retry_in', 0))}s.", db_status="down")
        if event == "still_down":
            return self.warning(
                f"MongoDB still unavailable (retry {info.get('attempt')}); "
                f"{info.get('pending', 0)} write(s) waiting in memory; next retry in "
                f"{int(info.get('retry_in', 0))}s.", db_status="down")
        if event == "restored":
            seconds = int(info["down_for"].total_seconds()) if info.get("down_for") else 0
            dropped = info.get("dropped", 0)
            extra = f" ({dropped} low-priority log line(s) were dropped)" if dropped else ""
            return self.info(
                f"MongoDB reconnected after {seconds // 60}m {seconds % 60}s; saved "
                f"{info.get('saved', 0)} queued write(s){extra}. New entries allowed again.",
                db_status="connected")
        return None
