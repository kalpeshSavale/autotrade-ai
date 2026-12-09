"""Per-batch diagnostic counts: how many symbols met each entry condition.

The candle batch header then reads, for example:
    10:35 — 50 candles, 0 signals | cross: 3, above VWAP: 27, RSI ok: 9, volume ok: 6, all four: 0

So on a quiet day you can see WHICH condition is holding signals back.
"""

from __future__ import annotations

from dataclasses import dataclass, field

LONG_KEYS = ("cross", "above_vwap", "rsi_ok", "volume_ok", "all_four")
SHORT_KEYS = ("short_cross", "below_vwap", "short_rsi_ok", "short_all_four")


@dataclass
class BatchDiagnostics:
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(LONG_KEYS + SHORT_KEYS, 0))
    evaluated: int = 0  # symbols with enough candles to check the rules
    not_ready: int = 0  # symbols still warming up (too few candles)
    has_short: bool = False

    def add(self, flags: dict[str, bool] | None) -> None:
        if flags is None:
            return
        if not flags.get("ready", False):
            self.not_ready += 1
            return
        self.evaluated += 1
        self.has_short = self.has_short or "short_cross" in flags
        for key in LONG_KEYS + SHORT_KEYS:
            self.counts[key] += int(bool(flags.get(key, False)))

    def text(self) -> str:
        """' | cross: a, above VWAP: b, ...' or '' if the strategy reports nothing."""
        if self.evaluated == 0 and self.not_ready == 0:
            return ""
        c = self.counts
        line = (f" | cross: {c['cross']}, above VWAP: {c['above_vwap']}, RSI ok: {c['rsi_ok']}, "
                f"volume ok: {c['volume_ok']}, all four: {c['all_four']}")
        if self.has_short:
            line += (f" | short — cross down: {c['short_cross']}, below VWAP: {c['below_vwap']}, "
                     f"RSI ok: {c['short_rsi_ok']}, all four: {c['short_all_four']}")
        if self.not_ready:
            line += f" | warming up: {self.not_ready}"
        return line

    def as_dict(self) -> dict[str, int]:
        keys = LONG_KEYS + (SHORT_KEYS if self.has_short else ())
        return {**{k: self.counts[k] for k in keys}, "evaluated": self.evaluated,
                "not_ready": self.not_ready}
