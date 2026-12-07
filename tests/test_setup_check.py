"""Setup checker: everything faked, and secrets must never appear in the output."""

from datetime import datetime
from unittest.mock import MagicMock

import mongomock

from autotrade import setup_check as sc
from autotrade.broker.instruments import Instrument
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.config import Settings
from autotrade.data.candles import CandleFetcher
from autotrade.timeutils import UTC
from tests.conftest import FAKE_SECRETS

NOW = datetime(2024, 1, 3, 12, 0, tzinfo=UTC)
CANDLE_ROWS = [
    ["2024-01-01T09:15:00+05:30", 1, 1, 1, 1, 1],
    ["2024-01-02T09:15:00+05:30", 1, 1, 1, 1, 1],
    ["2024-01-02T09:20:00+05:30", 1, 1, 1, 1, 1],
]
EQUITY_MAP = {"RELIANCE": Instrument(symbol="RELIANCE", trading_symbol="RELIANCE-EQ", token="2885")}


class FakeFetcher(CandleFetcher):
    def __init__(self, gateway) -> None:
        super().__init__(gateway, sleep=lambda s: None)


def fake_client(login_ok: bool = True) -> MagicMock:
    client = MagicMock()
    client.generateSession.return_value = (
        {"status": True, "data": {"jwtToken": "SECRET-JWT"}} if login_ok
        else {"status": False, "message": "Invalid totp", "errorcode": "AB1050"})
    client.getCandleData.return_value = {"status": True, "data": CANDLE_ROWS}
    return client


def run(tmp_path, settings_factory, client: MagicMock | None = None, mongo_factory=mongomock.MongoClient):
    env = tmp_path / ".env"
    env.write_text("# test\n", encoding="utf-8")
    client = client or fake_client()
    return sc.run_checks(
        env_path=env,
        settings_factory=settings_factory,
        mongo_client_factory=mongo_factory,
        gateway_factory=lambda key: ReadOnlyGateway(client=client),
        instrument_loader=lambda: EQUITY_MAP,
        fetcher_factory=FakeFetcher,
        now_factory=lambda: NOW,
    )


def statuses(results):
    return {r.name: r.status for r in results}


def assert_no_secrets(results) -> None:
    text = sc.format_table(results)
    for secret in [*FAKE_SECRETS.values(), "SECRET-JWT", "fake-db-password"]:
        if secret != FAKE_SECRETS["angel_client_code"]:
            assert secret not in text


def test_all_pass(tmp_path, settings) -> None:
    client = fake_client()
    results = run(tmp_path, lambda: settings, client)
    assert set(statuses(results).values()) == {"PASS"}, sc.format_table(results)
    candle_row = results[-1]
    assert "2 candles on 2024-01-02" in candle_row.detail
    client.terminateSession.assert_called_once()  # logged out afterwards
    # the TOTP sent is a 6-digit code, not the secret itself
    totp = client.generateSession.call_args.args[2]
    assert len(totp) == 6 and totp.isdigit()
    assert_no_secrets(results)


def test_missing_keys_fail_and_skip(tmp_path) -> None:
    results = run(tmp_path, lambda: Settings(_env_file=None))
    s = statuses(results)
    assert s[".env keys"] == "FAIL"
    assert s["MongoDB ping + indexes"] == "SKIP"
    assert s["SmartAPI login"] == "SKIP"
    assert "ANGEL_PIN" in results[2].detail


def test_live_mode_settings_fail(tmp_path) -> None:
    results = run(tmp_path, lambda: Settings(_env_file=None, execution_mode="live"))
    assert statuses(results)["Settings load"] == "FAIL"
    assert "EXECUTION_MODE" in results[1].detail


def test_missing_env_file(tmp_path, settings) -> None:
    assert sc.check_env_file(tmp_path / "nope.env").status == "FAIL"


def test_login_failure_shows_broker_message(tmp_path, settings) -> None:
    results = run(tmp_path, lambda: settings, fake_client(login_ok=False))
    s = statuses(results)
    assert s["SmartAPI login"] == "FAIL" and "AB1050 Invalid totp" in results[-2].detail
    assert s["RELIANCE 5-min candles"] == "SKIP"


def test_mongo_error_is_redacted(tmp_path, settings) -> None:
    def broken_factory(uri, **options):
        raise ConnectionError(f"could not connect to {uri}")

    results = run(tmp_path, lambda: settings, mongo_factory=broken_factory)
    row = next(r for r in results if r.name.startswith("MongoDB"))
    assert row.status == "FAIL" and "***" in row.detail
    assert_no_secrets(results)


def test_candle_failure_reported(tmp_path, settings) -> None:
    client = fake_client()
    client.getCandleData.return_value = {"status": True, "data": []}
    results = run(tmp_path, lambda: settings, client)
    assert results[-1].status == "FAIL" and "no candles" in results[-1].detail


def test_redact_and_truncate(settings) -> None:
    text = sc.redact("pin fake-pin-9876 key fake-api-key-123", settings)
    assert "fake-pin" not in text and text.count("***") == 2
    assert len(sc.redact("x" * 500, settings)) == 160


def test_format_table() -> None:
    table = sc.format_table([sc.CheckResult(name="a", status="PASS", detail="ok")])
    assert "PASS" in table and "CHECK" in table


def test_check_candles_counts_latest_ist_day() -> None:
    client = fake_client()
    result = sc.check_candles(ReadOnlyGateway(client=client), lambda: EQUITY_MAP, FakeFetcher, lambda: NOW)
    assert result.status == "PASS" and "token 2885" in result.detail
    assert "2 candles on 2024-01-02" in result.detail  # Jan 1 candle is ignored
