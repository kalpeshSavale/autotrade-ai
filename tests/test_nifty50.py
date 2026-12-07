import logging
from pathlib import Path

import pytest
import requests

from autotrade.broker.instruments import Instrument
from autotrade.data import nifty50

NSE_CSV = (
    "﻿Company Name,Industry,Symbol,Series,ISIN Code\n"
    "Reliance Industries Ltd.,Oil Gas & Consumable Fuels,RELIANCE,EQ,INE002A01018\n"
    "State Bank of India,Financial Services,SBIN,EQ,INE062A01020\n"
    "Brand New Listing Ltd.,Services,NEWCO,EQ,INE000000000\n"
)
EQUITY_MAP = {
    s: Instrument(symbol=s, trading_symbol=f"{s}-EQ", token=t)
    for s, t in {"RELIANCE": "2885", "SBIN": "3045"}.items()
}
PROJECT_CSV = Path(__file__).resolve().parent.parent / "config" / "nifty50.csv"


def test_parse_nse_csv() -> None:
    rows = nifty50.parse_nse_constituents_csv(NSE_CSV)
    assert [r.symbol for r in rows] == ["RELIANCE", "SBIN", "NEWCO"]
    assert rows[0].isin == "INE002A01018"


def test_parse_rejects_unexpected_header() -> None:
    with pytest.raises(ValueError, match="header"):
        nifty50.parse_nse_constituents_csv("a,b,c\n1,2,3\n")


def test_refresh_skips_and_logs_unknown_symbols(tmp_path, caplog) -> None:
    out = tmp_path / "nifty50.csv"
    with caplog.at_level(logging.WARNING):
        saved, skipped = nifty50.refresh_nifty50(EQUITY_MAP, out, downloader=lambda: NSE_CSV)
    assert [c.symbol for c in saved] == ["RELIANCE", "SBIN"]
    assert skipped == ["NEWCO"]
    assert "NEWCO" in caplog.text
    assert nifty50.load_nifty50_symbols(out) == ["RELIANCE", "SBIN"]


def test_refresh_refuses_to_save_when_nothing_matches(tmp_path) -> None:
    out = tmp_path / "nifty50.csv"
    with pytest.raises(RuntimeError):
        nifty50.refresh_nifty50({}, out, downloader=lambda: NSE_CSV)
    assert not out.exists()


def test_download_falls_back_to_second_url(monkeypatch) -> None:
    calls = []

    class Ok:
        text = NSE_CSV

        def raise_for_status(self) -> None:
            pass

    def fake_get(url, headers, timeout):
        calls.append(url)
        if url == "https://first.invalid":
            raise requests.ConnectionError("down")
        return Ok()

    monkeypatch.setattr(nifty50.requests, "get", fake_get)
    assert nifty50.download_nse_constituents(["https://first.invalid", "https://second.invalid"]) == NSE_CSV
    assert calls == ["https://first.invalid", "https://second.invalid"]


def test_download_raises_when_all_urls_fail(monkeypatch) -> None:
    def fake_get(url, headers, timeout):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(nifty50.requests, "get", fake_get)
    with pytest.raises(RuntimeError):
        nifty50.download_nse_constituents(["https://a.invalid"])


def test_load_rejects_empty_file(tmp_path) -> None:
    path = tmp_path / "empty.csv"
    path.write_text("symbol,company_name,industry,isin\n", encoding="utf-8")
    with pytest.raises(ValueError):
        nifty50.load_nifty50(path)


def test_project_nifty50_csv_is_valid() -> None:
    symbols = nifty50.load_nifty50_symbols(PROJECT_CSV)
    assert len(symbols) == 50
    assert len(set(symbols)) == 50
    assert "RELIANCE" in symbols
