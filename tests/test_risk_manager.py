"""Position sizing, every risk limit, time windows and both kill switches."""

from datetime import datetime, time

import pytest
from pydantic import ValidationError

from autotrade.config import Settings
from autotrade.db.repositories import Repositories
from autotrade.risk.risk_manager import (DAILY_LOSS_KILL_SWITCH_KEY, MANUAL_KILL_SWITCH_KEY,
                                         AccountSnapshot, RiskManager)
from autotrade.timeutils import IST

DAY = (2024, 1, 2)


def ist(hour: int, minute: int, day: tuple[int, int, int] = DAY) -> datetime:
    return datetime(*day, hour, minute, tzinfo=IST)


NOON = ist(12, 0)


@pytest.fixture
def repos(db) -> Repositories:
    return Repositories.from_db(db)


def make_rm(repos: Repositories, **overrides) -> RiskManager:
    return RiskManager(Settings(_env_file=None, **overrides), repos.system_state, repos.audit_log)


@pytest.fixture
def rm(repos) -> RiskManager:
    return make_rm(repos)  # defaults: capital 1,00,000; 1% risk; SL 0.6%; target 1.2%


# ---------- sizing ----------

def test_sizing_capped_by_no_leverage_rule(rm) -> None:
    size = rm.size_position("LONG", 500)
    assert size.qty_by_risk == 333  # 1,000 / (0.6% of 500 = 3)
    assert size.qty_by_capital == 66  # (1,00,000 / 3) / 500
    assert size.quantity == 66
    assert size.quantity * 500 <= 100_000 / 3  # never more than capital / max positions
    assert (size.stop_loss, size.target) == (497.0, 506.0)


def test_sizing_capped_by_risk_rule(repos) -> None:
    rm = make_rm(repos, stop_loss_pct=5)  # risk per share = 25
    size = rm.size_position("LONG", 500)
    assert size.qty_by_risk == 40 and size.qty_by_capital == 66
    assert size.quantity == 40
    assert size.quantity * (500 - size.stop_loss) <= 1_000  # loss at SL <= 1% of capital


def test_short_stop_above_target_below(rm) -> None:
    assert rm.stop_and_target("SHORT", 500) == (503.0, 494.0)


def test_quantity_zero_is_skipped_and_logged(rm, repos, caplog) -> None:
    # Rs 40,000 share: capital per position is only Rs 33,333 -> 0 shares.
    with caplog.at_level("INFO"):
        decision = rm.check_entry("MRF", "LONG", 40_000, NOON, AccountSnapshot())
    assert not decision.approved and decision.quantity == 0
    assert "quantity is 0" in decision.reason
    assert "quantity is 0" in caplog.text
    events = repos.audit_log.recent(event="risk_rejected")
    assert events and events[0].details["symbol"] == "MRF"


def test_approved_entry_has_size(rm) -> None:
    decision = rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot())
    assert decision.approved and decision.quantity == 66


# ---------- limits ----------

def test_max_open_positions(rm) -> None:
    account = AccountSnapshot(open_symbols={"A", "B", "C"})
    decision = rm.check_entry("SBIN", "LONG", 500, NOON, account)
    assert not decision.approved and "max 3 open positions" in decision.reason
    assert rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot(open_symbols={"A", "B"})).approved


def test_one_position_per_symbol(rm) -> None:
    decision = rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot(open_symbols={"SBIN"}))
    assert not decision.approved and "already have a position" in decision.reason


def test_max_trades_per_day(rm) -> None:
    assert rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot(trades_today=7)).approved
    decision = rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot(trades_today=8))
    assert not decision.approved and "max 8 trades" in decision.reason


# ---------- time windows (IST) ----------

@pytest.mark.parametrize("hour, minute, allowed", [
    (9, 15, False), (9, 29, False), (9, 30, True), (12, 0, True),
    (14, 45, True), (14, 46, False), (15, 20, False),
])
def test_entry_window(rm, hour, minute, allowed) -> None:
    assert rm.in_entry_window(ist(hour, minute)) is allowed
    decision = rm.check_entry("SBIN", "LONG", 500, ist(hour, minute), AccountSnapshot())
    assert decision.approved is allowed
    if not allowed:
        assert "outside entry window" in decision.reason


def test_entry_window_uses_ist_even_for_utc_input(rm) -> None:
    # 04:00 UTC is 09:30 IST.
    from autotrade.timeutils import UTC
    assert rm.in_entry_window(datetime(*DAY, 4, 0, tzinfo=UTC))
    assert not rm.in_entry_window(datetime(*DAY, 3, 59, tzinfo=UTC))


def test_square_off_time(rm) -> None:
    assert not rm.is_square_off_time(ist(15, 14))
    assert rm.is_square_off_time(ist(15, 15))
    assert rm.is_square_off_time(ist(15, 29))


def test_time_settings_must_be_in_order() -> None:
    with pytest.raises(ValidationError, match="in order"):
        Settings(_env_file=None, entry_end_time=time(15, 30))


def test_risk_settings_from_env(monkeypatch) -> None:
    monkeypatch.setenv("MAX_OPEN_POSITIONS", "5")
    monkeypatch.setenv("ENTRY_START_TIME", "09:45")
    monkeypatch.setenv("PAPER_CAPITAL", "")  # blank = default
    s = Settings(_env_file=None)
    assert s.max_open_positions == 5
    assert s.entry_start_time == time(9, 45)
    assert s.paper_capital == 100_000


# ---------- daily loss kill switch (automatic) ----------

def test_daily_loss_counts_realised_plus_unrealised(rm) -> None:
    # Limit is 2% of 1,00,000 = 2,000.
    almost = AccountSnapshot(realised_pnl_today=-1_500, unrealised_pnl=-499)
    assert rm.check_entry("SBIN", "LONG", 500, NOON, almost).approved

    hit = AccountSnapshot(realised_pnl_today=-1_500, unrealised_pnl=-500)
    decision = rm.check_entry("SBIN", "LONG", 500, NOON, hit)
    assert not decision.approved and "daily loss limit" in decision.reason


def test_daily_loss_switch_stays_on_all_day_then_resets(rm, repos) -> None:
    rm.update_daily_loss(AccountSnapshot(realised_pnl_today=-2_100), NOON)
    stored = repos.system_state.get(DAILY_LOSS_KILL_SWITCH_KEY)
    assert stored["trade_date"] == "2024-01-02" and stored["pnl"] == -2100
    assert repos.audit_log.recent(event="daily_loss_kill_switch")

    # Even if prices recover, no new trades today ...
    assert not rm.check_entry("SBIN", "LONG", 500, ist(13, 0), AccountSnapshot()).approved
    # ... but the next trading day starts fresh.
    assert rm.check_entry("SBIN", "LONG", 500, ist(10, 0, (2024, 1, 3)), AccountSnapshot()).approved


# ---------- manual kill switch ----------

def test_manual_kill_switch(rm, repos) -> None:
    rm.set_manual_kill_switch(True, reason="testing")
    decision = rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot())
    assert not decision.approved and "manual kill switch" in decision.reason
    assert repos.audit_log.recent(event="manual_kill_switch")[0].details["active"] is True

    rm.set_manual_kill_switch(False)
    assert rm.check_entry("SBIN", "LONG", 500, NOON, AccountSnapshot()).approved


@pytest.mark.parametrize("value, active", [
    (True, True), ({"active": True}, True), (False, False), ({"active": False}, False),
    ("yes", True), ("true", True), (1, True), ("false", False), ("off", False), (None, False),
])
def test_manual_kill_switch_values(rm, repos, value, active) -> None:
    # Someone may set the flag by hand in MongoDB; anything that looks "on" counts.
    repos.system_state.set(MANUAL_KILL_SWITCH_KEY, value)
    assert rm.manual_kill_switch_active() is active
