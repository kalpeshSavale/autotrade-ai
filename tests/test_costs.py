"""Angel One intraday charges on known trades, worked out by hand."""

import pytest

from autotrade.config import Settings
from autotrade.execution.costs import ChargeRates, order_charges, round_trip_charges


@pytest.fixture
def rates() -> ChargeRates:
    # Explicit rates so this test does not change if the defaults are updated.
    return ChargeRates(brokerage_pct=0.1, brokerage_max_per_order=20,
                       brokerage_min_per_order=5, stt_sell_pct=0.025,
                       exchange_txn_pct=0.00297, sebi_fee_per_crore=10,
                       stamp_duty_buy_pct=0.003, gst_pct=18)


def test_known_round_trip(rates) -> None:
    """Buy 100 @ 500 (Rs 50,000), sell 100 @ 510 (Rs 51,000). Turnover Rs 1,01,000.

    brokerage : min(0.1% x 50,000 = 50, 20) + min(51, 20)  = 20 + 20 = 40.00
    STT       : 0.025% x 51,000 (sell only)                 = 12.75
    exchange  : 0.00297% x 1,01,000                         = 2.9997
    SEBI      : 10 / 1,00,00,000 x 1,01,000                 = 0.101
    stamp     : 0.003% x 50,000 (buy only)                  = 1.50
    GST       : 18% x (40 + 2.9997 + 0.101)                 = 7.758126
    total                                                   = 65.108826 -> 65.11
    """
    charges = round_trip_charges(100, buy_price=500, sell_price=510, rates=rates)
    assert charges.brokerage == pytest.approx(40.0)
    assert charges.stt == pytest.approx(12.75)
    assert charges.exchange_txn == pytest.approx(2.9997)
    assert charges.sebi_fee == pytest.approx(0.101)
    assert charges.stamp_duty == pytest.approx(1.5)
    assert charges.gst == pytest.approx(7.758126)
    assert charges.total == pytest.approx(65.108826)
    assert charges.rounded() == {"brokerage": 40.0, "stt": 12.75, "exchange_txn": 3.0,
                                 "sebi_fee": 0.1, "stamp_duty": 1.5, "gst": 7.76, "total": 65.11}
    # Net P&L: gross 1,000 - charges 65.11 = 934.89
    assert round(100 * (510 - 500) - charges.total, 2) == 934.89


def test_stt_only_on_sell_and_stamp_only_on_buy(rates) -> None:
    buy = order_charges("BUY", 10, 1000, rates)
    sell = order_charges("SELL", 10, 1000, rates)
    assert buy.stt == 0 and buy.stamp_duty == pytest.approx(0.3)
    assert sell.stamp_duty == 0 and sell.stt == pytest.approx(2.5)


def test_brokerage_minimum_rs5_on_small_order(rates) -> None:
    # Rs 1,000 order: 0.1% = Rs 1, below the Rs 5 minimum, so Rs 5.
    assert order_charges("BUY", 100, 10, rates).brokerage == pytest.approx(5.0)


def test_brokerage_is_percent_between_min_and_cap(rates) -> None:
    # Rs 12,000 order: 0.1% = Rs 12, between Rs 5 and Rs 20, so Rs 12.
    assert order_charges("BUY", 100, 120, rates).brokerage == pytest.approx(12.0)


def test_brokerage_capped_at_rs20_on_large_order(rates) -> None:
    # Rs 10 lakh order: 0.1% = Rs 1,000, capped at Rs 20.
    assert order_charges("BUY", 1000, 1000, rates).brokerage == pytest.approx(20.0)


def test_new_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.brokerage_min_per_order == 5.0
    assert settings.exchange_txn_pct == 0.00325


def test_min_above_max_brokerage_is_rejected() -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, brokerage_min_per_order=25, brokerage_max_per_order=20)


def test_short_trade_costs_the_same_as_long(rates) -> None:
    # Sell first then buy back: same two orders, so the same charges.
    long_trade = round_trip_charges(50, buy_price=200, sell_price=210, rates=rates)
    short_trade = order_charges("SELL", 50, 210, rates) + order_charges("BUY", 50, 200, rates)
    assert short_trade.total == pytest.approx(long_trade.total)


@pytest.mark.parametrize("qty, price", [(0, 100), (-1, 100), (10, 0)])
def test_invalid_inputs_raise(rates, qty, price) -> None:
    with pytest.raises(ValueError):
        order_charges("BUY", qty, price, rates)


def test_rates_come_from_settings() -> None:
    settings = Settings(_env_file=None, brokerage_max_per_order=15,
                        brokerage_min_per_order=3, gst_pct=20)
    rates = ChargeRates.from_settings(settings)
    assert rates.brokerage_max_per_order == 15 and rates.gst_pct == 20
    assert rates.brokerage_min_per_order == 3
    assert rates.stt_sell_pct == settings.stt_sell_pct
