"""Settings check: ONE losing trade must never be able to break a track's daily loss limit.

For every track that has both a stop-loss and a daily loss limit, the worst case
of a single trade is worked out from the SETTINGS alone (before any trade):

    worst case = stop-loss loss + slippage buffer at the stop + round-trip charges

* equity_a: the largest position the risk rules allow (the smaller of the
  risk rule and the capital-per-slot rule, see RiskManager.size_position).
  Stop loss = position x STOP_LOSS_PCT; slippage = PAPER_SLIPPAGE_PCT of the
  stop value; daily limit = PAPER_CAPITAL x DAILY_LOSS_LIMIT_PCT.
* options_c: 1 lot; stop loss = OPTIONS_SL_RUPEES; buffer =
  OPTIONS_SL_SLIPPAGE_BUFFER_PCT of it; daily limit = OPTIONS_DAILY_MAX_LOSS.
* options_c2: 1 lot; its stop can never cost more than OPTIONS_C2_MAX_LOSS_RUPEES
  (the premium cap); buffer = OPTIONS_C2_SL_SLIPPAGE_BUFFER_PCT; daily limit =
  OPTIONS_C2_DAILY_MAX_LOSS.
* options_c4: the same as options_c2, with its own OPTIONS_C4_... numbers.
* options_c3 is EXEMPT: the owner-approved experiment has no stop-loss and no
  daily limit by design.

Options charges depend on the premium and the lot size, which are only known
during the day. The check uses deliberately HIGH reference values
(REFERENCE_PREMIUM, REFERENCE_LOT_SIZE) so the estimate errs on the safe side.

If worst case > daily limit, the settings are REFUSED:
* when saving (control panel or settings_store.save),
* at trader start-up (equity: the trader does not start; an options track: that
  track is not started),
* by scripts\\check_setup.py (catches a hand-edited config/settings.json).
Tracks that are switched off are not checked (they cannot trade).
Pure functions: no database, no broker.
"""

from __future__ import annotations

import math

from pydantic import BaseModel

from autotrade.config import Settings
from autotrade.execution.costs import ChargeRates
from autotrade.risk.loss_precheck import worst_case_check

EQUITY_TRACK, OPTIONS_TRACK, OPTIONS_C2_TRACK, OPTIONS_C3_TRACK = "equity_a", "options_c", "options_c2", "options_c3"
OPTIONS_C4_TRACK = "options_c4"
REFERENCE_PREMIUM = 300.0  # rupees per unit: higher premium = higher charges (safe side)
REFERENCE_LOT_SIZE = 75  # NIFTY units per lot (65 in Dec 2026; 75 is the larger, safer value)
REFERENCE_SHARE_PRICE = 100.0  # equity charges depend on order value, not on the share price


class TrackRisk(BaseModel):
    track: str
    stop_loss: float  # rupees lost at the stop
    slippage: float  # extra loss when the stop fills worse
    charges: float  # buy + sell
    daily_limit: float  # rupees
    limit_field: str  # setting that holds the daily limit
    inputs: dict[str, float]  # the settings used (for the message)
    minimum_limit_text: str  # "at least Rs 912.00" or "at least 4.56%"

    @property
    def worst_case(self) -> float:
        return round(self.stop_loss + self.slippage + self.charges, 2)

    @property
    def ok(self) -> bool:
        return self.worst_case <= self.daily_limit

    def message(self) -> str:
        values = ", ".join(f"{name.upper()} = {value:g}" for name, value in self.inputs.items())
        return (f"{self.track}: the worst case of ONE trade is Rs {self.worst_case:,.2f} (stop-loss "
                f"Rs {self.stop_loss:,.2f} + slippage buffer Rs {self.slippage:,.2f} + charges "
                f"Rs {self.charges:,.2f}), more than its daily loss limit Rs {self.daily_limit:,.2f}. "
                f"Conflicting values: {values}. Raise {self.limit_field.upper()} to "
                f"{self.minimum_limit_text}, or lower the stop-loss / risk.")


def _options_risk(track: str, settings: Settings, stop_rupees: float, buffer_pct: float, daily_limit: float,
                  limit_field: str, inputs: dict[str, float], rates: ChargeRates) -> TrackRisk:
    quantity = REFERENCE_LOT_SIZE
    entry = REFERENCE_PREMIUM
    stop = max(round(entry - stop_rupees / quantity, 2), 0.05)
    check = worst_case_check("LONG", entry, stop, quantity, 0.0, daily_limit, rates,
                             settings.options_slippage_pct, stop_buffer_pct=buffer_pct)
    # Use the configured stop amount itself (the price rounding above is only for charges).
    slippage = round(stop_rupees * buffer_pct / 100, 2)
    worst = stop_rupees + slippage + check.charges
    return TrackRisk(track=track, stop_loss=round(stop_rupees, 2), slippage=slippage, charges=check.charges,
                     daily_limit=daily_limit, limit_field=limit_field, inputs=inputs,
                     minimum_limit_text=f"at least Rs {math.ceil(worst * 100) / 100:,.2f}")


def equity_risk(settings: Settings) -> TrackRisk:
    s = settings
    risk_budget = s.paper_capital * s.risk_per_trade_pct / 100
    by_risk = risk_budget / (s.stop_loss_pct / 100)  # position value that loses risk_budget at the stop
    position = min(by_risk, s.paper_capital / s.max_open_positions)
    quantity = max(1, math.floor(position / REFERENCE_SHARE_PRICE))
    entry = position / quantity
    stop = entry * (1 - s.stop_loss_pct / 100)
    daily_limit = round(s.paper_capital * s.daily_loss_limit_pct / 100, 2)
    check = worst_case_check("LONG", entry, stop, quantity, 0.0, daily_limit, ChargeRates.from_settings(s),
                             s.paper_slippage_pct)
    worst = check.worst_case
    minimum_pct = math.ceil(worst / s.paper_capital * 100 * 100) / 100
    return TrackRisk(track=EQUITY_TRACK, stop_loss=check.stop_loss_rupees, slippage=check.slippage,
                     charges=check.charges, daily_limit=daily_limit, limit_field="daily_loss_limit_pct",
                     inputs={"paper_capital": s.paper_capital, "risk_per_trade_pct": s.risk_per_trade_pct,
                             "stop_loss_pct": s.stop_loss_pct, "max_open_positions": s.max_open_positions,
                             "paper_slippage_pct": s.paper_slippage_pct,
                             "daily_loss_limit_pct": s.daily_loss_limit_pct},
                     minimum_limit_text=f"at least {minimum_pct:g}% (Rs {worst:,.2f} of "
                                        f"Rs {s.paper_capital:,.0f})")


def options_c_risk(settings: Settings) -> TrackRisk:
    from autotrade.options.executor import options_charge_rates
    s = settings
    return _options_risk(OPTIONS_TRACK, s, s.options_sl_rupees, s.options_sl_slippage_buffer_pct,
                         s.options_daily_max_loss, "options_daily_max_loss",
                         {"options_sl_rupees": s.options_sl_rupees,
                          "options_sl_slippage_buffer_pct": s.options_sl_slippage_buffer_pct,
                          "options_daily_max_loss": s.options_daily_max_loss},
                         options_charge_rates(s))


def _auto_stop_risk(track: str, settings: Settings) -> TrackRisk:
    """options_c2 / options_c4: one lot can never lose more than the premium cap (+ buffer + charges)."""
    from autotrade.options.executor import options_charge_rates
    names = [f"{track}_max_loss_rupees", f"{track}_sl_slippage_buffer_pct", f"{track}_daily_max_loss"]
    cap, buffer_pct, daily_limit = (getattr(settings, name) for name in names)
    return _options_risk(track, settings, cap, buffer_pct, daily_limit, names[2],
                         dict(zip(names, (cap, buffer_pct, daily_limit))), options_charge_rates(settings))


def options_c2_risk(settings: Settings) -> TrackRisk:
    return _auto_stop_risk(OPTIONS_C2_TRACK, settings)


def options_c4_risk(settings: Settings) -> TrackRisk:
    return _auto_stop_risk(OPTIONS_C4_TRACK, settings)


def track_risks(settings: Settings, include_disabled: bool = False) -> list[TrackRisk]:
    """The worst case of every CHECKED track (equity always; options tracks if switched on).
    options_c3 is never included: no stop-loss and no daily limit by design."""
    risks = [equity_risk(settings)]
    if include_disabled or settings.options_track_enabled:
        risks.append(options_c_risk(settings))
    if include_disabled or settings.options_c2_enabled:
        risks.append(options_c2_risk(settings))
    if include_disabled or settings.options_c4_enabled:
        risks.append(options_c4_risk(settings))
    return risks


def worst_case_conflicts(settings: Settings) -> list[TrackRisk]:
    """Tracks whose single-trade worst case is MORE than their daily loss limit."""
    return [r for r in track_risks(settings) if not r.ok]


def conflict_problems(settings: Settings) -> dict[str, str]:
    """For SettingsChangeError: daily-limit setting name -> message."""
    return {r.limit_field: r.message() for r in worst_case_conflicts(settings)}


class SettingsConflictError(RuntimeError):
    """Raised at trader start-up when the equity track's settings conflict."""
