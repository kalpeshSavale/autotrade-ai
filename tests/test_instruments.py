"""Scrip master parsing and daily cache. The download is always faked."""

import json
from datetime import date

import pytest

from autotrade.broker import instruments as inst

SAMPLE_ROWS = [
    {"token": "2885", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "lotsize": "1",
     "exch_seg": "NSE", "tick_size": "10.000000"},
    {"token": "3045", "symbol": "SBIN-EQ", "name": "SBIN", "lotsize": "1",
     "exch_seg": "NSE", "tick_size": "5.000000"},
    {"token": "500325", "symbol": "RELIANCE", "name": "RELIANCE", "exch_seg": "BSE"},
    {"token": "99926000", "symbol": "Nifty 50", "name": "NIFTY", "exch_seg": "NSE"},
    {"token": "12345", "symbol": "SBIN-BE", "name": "SBIN", "exch_seg": "NSE"},
    {"token": "", "symbol": "BROKEN-EQ", "exch_seg": "NSE"},
    {"token": "777", "symbol": "RELIANCE24DECFUT", "exch_seg": "NFO"},
]
RAW = json.dumps(SAMPLE_ROWS).encode()


class FakeDownloader:
    def __init__(self, payload: bytes = RAW) -> None:
        self.payload = payload
        self.calls = 0

    def __call__(self) -> bytes:
        self.calls += 1
        return self.payload


def test_build_map_keeps_only_nse_eq() -> None:
    mapping = inst.build_nse_equity_map(SAMPLE_ROWS)
    assert set(mapping) == {"RELIANCE", "SBIN"}
    rel = mapping["RELIANCE"]
    assert (rel.token, rel.trading_symbol, rel.exchange) == ("2885", "RELIANCE-EQ", "NSE")
    assert rel.tick_size == pytest.approx(0.10)
    assert mapping["SBIN"].tick_size == pytest.approx(0.05)


def test_download_happens_once_per_day(tmp_path) -> None:
    fake = FakeDownloader()
    day = date(2024, 1, 2)
    first = inst.load_scrip_master(tmp_path, day, fake)
    second = inst.load_scrip_master(tmp_path, day, fake)
    assert fake.calls == 1
    assert first == second == SAMPLE_ROWS
    assert inst.cache_path_for(day, tmp_path).exists()


def test_new_day_downloads_again_and_removes_old_cache(tmp_path) -> None:
    fake = FakeDownloader()
    inst.load_scrip_master(tmp_path, date(2024, 1, 2), fake)
    inst.load_scrip_master(tmp_path, date(2024, 1, 3), fake)
    assert fake.calls == 2
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["scrip_master_2024-01-03.json"]


def test_corrupt_cache_is_replaced(tmp_path) -> None:
    day = date(2024, 1, 2)
    inst.cache_path_for(day, tmp_path).write_text("{not json", encoding="utf-8")
    fake = FakeDownloader()
    assert inst.load_scrip_master(tmp_path, day, fake) == SAMPLE_ROWS
    assert fake.calls == 1


@pytest.mark.parametrize("payload", [b"[]", b'{"a": 1}', b"not json"])
def test_bad_download_is_rejected_and_not_cached(tmp_path, payload: bytes) -> None:
    with pytest.raises(ValueError):
        inst.load_scrip_master(tmp_path, date(2024, 1, 2), FakeDownloader(payload))
    assert not list(tmp_path.glob("*.json"))


def test_download_uses_requests_with_timeout(monkeypatch) -> None:
    captured = {}

    class FakeResponse:
        content = RAW

        def raise_for_status(self) -> None:
            pass

    def fake_get(url, timeout):
        captured.update(url=url, timeout=timeout)
        return FakeResponse()

    monkeypatch.setattr(inst.requests, "get", fake_get)
    assert inst.download_scrip_master() == RAW
    assert captured["url"] == inst.SCRIP_MASTER_URL
    assert captured["timeout"] > 0
