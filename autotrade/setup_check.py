"""Checks that the environment is ready: .env keys, MongoDB, SmartAPI login, candles.

Used by scripts/check_setup.py. Secret values are never printed: results
only say whether a key is present, and error messages are scrubbed of any
secret value before display.
"""

from __future__ import annotations

from datetime import timedelta
import time
from pathlib import Path
from typing import Any, Callable, Literal

import pyotp
from pydantic import BaseModel, ValidationError
from pymongo import MongoClient

from autotrade.broker.instruments import Instrument, load_nse_equity_map
from autotrade.broker.rate_limit_breaker import RateLimitBreaker
from autotrade.broker.readonly_gateway import ReadOnlyGateway
from autotrade.config import SECRET_SETTINGS, Settings
from autotrade.data.candles import CandleFetcher, is_rate_limit_error
from autotrade.db import mongo
from autotrade.log_redaction import redact_text
from autotrade.timeutils import IST, utc_now

Status = Literal["PASS", "WARN", "FAIL", "SKIP"]

REQUIRED_KEYS = {
    "ANGEL_API_KEY": "angel_api_key",
    "ANGEL_CLIENT_CODE": "angel_client_code",
    "ANGEL_PIN": "angel_pin",
    "ANGEL_TOTP_SECRET": "angel_totp_secret",
    "MONGODB_URI": "mongodb_uri",
}
TEST_SYMBOL = "RELIANCE"
# Shared with the trader: a rate-limit pause seen here is respected by the trader and back.
RATE_LIMIT_STATE_FILE = Path("logs") / "history_rate_limit.json"
MONGO_CHECK_NAME = "MongoDB ping + indexes"
ATLAS_CHECK_NAME = "Atlas access list"
MONGO_RETRIES_AFTER_ATLAS = 3  # Atlas says ACTIVE a little before connections really work
MONGO_RETRY_SECONDS = 15.0


def default_fetcher(gateway: ReadOnlyGateway) -> CandleFetcher:
    return CandleFetcher(gateway, breaker=RateLimitBreaker(state_file=RATE_LIMIT_STATE_FILE))


class CheckResult(BaseModel):
    name: str
    status: Status
    detail: str = ""
    rate_limited: bool = False  # the candle check failed only because of Angel One's rate limit


def _secret_values(settings: Settings | None) -> list[str]:
    if settings is None:
        return []
    values = []
    for field in SECRET_SETTINGS:  # Angel, MongoDB, Telegram, panel and Atlas API secrets
        value = getattr(settings, field, None)
        raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
        if raw and len(str(raw)) >= 3:
            values.append(str(raw))
    return values


def redact(text: str, settings: Settings | None, limit: int = 160) -> str:
    """Remove any secret value (and anything that looks like a token) from `text`, and shorten it."""
    for secret in _secret_values(settings):
        text = text.replace(secret, "***")
    text = redact_text(text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _error(exc: BaseException, settings: Settings | None) -> str:
    return redact(f"{type(exc).__name__}: {exc}", settings)


def check_env_file(env_path: Path) -> CheckResult:
    if env_path.exists():
        return CheckResult(name=".env file", status="PASS", detail=str(env_path))
    return CheckResult(name=".env file", status="FAIL", detail=f"{env_path} not found")


def load_settings(settings_factory: Callable[[], Settings]) -> tuple[CheckResult, Settings | None]:
    try:
        settings = settings_factory()
    except ValidationError as exc:
        fields = ", ".join(str(e["loc"][0]).upper() for e in exc.errors() if e.get("loc"))
        return CheckResult(name="Settings load", status="FAIL", detail=f"invalid: {fields}"), None
    return CheckResult(name="Settings load", status="PASS",
                       detail=f"EXECUTION_MODE={settings.execution_mode}"), settings


def missing_keys(settings: Settings) -> list[str]:
    """Names of required .env keys that are empty or absent."""
    missing = []
    for env_name, field in REQUIRED_KEYS.items():
        value = getattr(settings, field)
        raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
        if not raw or not str(raw).strip():
            missing.append(env_name)
    return missing


def check_env_keys(settings: Settings) -> CheckResult:
    missing = missing_keys(settings)
    if missing:
        return CheckResult(name=".env keys", status="FAIL", detail="missing: " + ", ".join(missing))
    return CheckResult(name=".env keys", status="PASS", detail=f"all {len(REQUIRED_KEYS)} present")


def check_mongo(settings: Settings, client_factory: Callable[..., Any] = MongoClient) -> CheckResult:
    try:
        client = mongo.create_client(settings, client_factory=client_factory)
        try:
            mongo.ping(client)
            mongo.ensure_indexes(mongo.get_database(client, settings))
        finally:
            client.close()
    except Exception as exc:
        return CheckResult(name="MongoDB ping + indexes", status="FAIL", detail=_error(exc, settings))
    return CheckResult(name="MongoDB ping + indexes", status="PASS", detail=f"db '{settings.mongodb_db}'")


def check_login(
    settings: Settings,
    gateway_factory: Callable[[str], ReadOnlyGateway],
    totp_factory: Callable[[str], str] = lambda secret: pyotp.TOTP(secret).now(),
) -> tuple[CheckResult, ReadOnlyGateway | None]:
    name = "SmartAPI login"
    try:
        gateway = gateway_factory(settings.angel_api_key.get_secret_value())
        response = gateway.login(
            settings.angel_client_code,
            settings.angel_pin.get_secret_value(),
            totp_factory(settings.angel_totp_secret.get_secret_value()),
        )
    except Exception as exc:
        return CheckResult(name=name, status="FAIL", detail=_error(exc, settings)), None
    if not isinstance(response, dict) or response.get("status") is not True:
        msg = response.get("message", "") if isinstance(response, dict) else "unexpected response"
        code = response.get("errorcode", "") if isinstance(response, dict) else ""
        return CheckResult(name=name, status="FAIL", detail=redact(f"{code} {msg}".strip(), settings)), None
    return CheckResult(name=name, status="PASS", detail="session created"), gateway


def check_candles(
    gateway: ReadOnlyGateway,
    instrument_loader: Callable[[], dict[str, Instrument]] = load_nse_equity_map,
    fetcher_factory: Callable[[ReadOnlyGateway], CandleFetcher] = default_fetcher,
    now_factory: Callable[[], Any] = utc_now,
    settings: Settings | None = None,
) -> CheckResult:
    """Fetch the last 7 days and report the most recent trading day."""
    name = f"{TEST_SYMBOL} 5-min candles"
    try:
        instrument = instrument_loader().get(TEST_SYMBOL)
        if instrument is None:
            return CheckResult(name=name, status="FAIL", detail=f"{TEST_SYMBOL} not in scrip master")
        end = now_factory()
        frame = fetcher_factory(gateway).fetch(instrument, end - timedelta(days=7), end, "FIVE_MINUTE")
    except Exception as exc:
        return CheckResult(name=name, status="FAIL", detail=_error(exc, settings),
                           rate_limited=is_rate_limit_error(exc))
    if frame.empty:
        return CheckResult(name=name, status="FAIL", detail="no candles returned for the last 7 days")
    ist_dates = frame["timestamp"].dt.tz_convert(IST).dt.date
    last_day = ist_dates.max()
    count = int((ist_dates == last_day).sum())
    return CheckResult(name=name, status="PASS", detail=f"{count} candles on {last_day} (token {instrument.token})")


def atlas_row(access: Any) -> CheckResult:
    """The table line for the Atlas access-list step (access: AtlasAccessResult)."""
    ip = access.ip or "unknown"
    if access.outcome == "added":
        until = access.delete_after.astimezone(IST).strftime("%d %b %H:%M IST") if access.delete_after else "?"
        return CheckResult(name=ATLAS_CHECK_NAME, status="PASS",
                           detail=f"IP {ip} added automatically (temporary, until {until})")
    return CheckResult(name=ATLAS_CHECK_NAME, status="WARN", detail=f"IP {ip}: {access.reason}")


def check_mongo_with_atlas(settings: Settings, client_factory: Callable[..., Any],
                           atlas_fix: Callable[[Settings, str | None], Any] | None,
                           ip_lookup: Callable[[], str | None] | None,
                           sleep: Callable[[float], None] = time.sleep) -> list[CheckResult]:
    """MongoDB test; if it fails and atlas_fix is given, add this computer's public IP to
    the Atlas access list (autotrade/ops/atlas_access.py) and test again."""
    ip = ip_lookup() if atlas_fix is not None and ip_lookup is not None else None  # before the test
    result = check_mongo(settings, client_factory)
    if result.status != "FAIL" or atlas_fix is None:
        return [result]
    access = atlas_fix(settings, ip)
    rows = [atlas_row(access)]
    if access.outcome in ("added", "timeout"):
        for _ in range(MONGO_RETRIES_AFTER_ATLAS):
            result = check_mongo(settings, client_factory)
            if result.status == "PASS":
                break
            sleep(MONGO_RETRY_SECONDS)
    return rows + [result]


WORST_CASE_CHECK = "Worst case vs daily limits"


def check_worst_case(settings: Settings) -> CheckResult:
    """One losing trade must fit in each track's daily loss limit (options_c3 exempt).
    Equity conflict = FAIL (the trader would refuse to start); options = WARN (that track is off)."""
    from autotrade.risk.settings_validator import worst_case_conflicts
    conflicts = worst_case_conflicts(settings)
    if not conflicts:
        return CheckResult(name=WORST_CASE_CHECK, status="PASS", detail="every checked track fits its daily limit")
    status: Status = "FAIL" if any(r.track == "equity_a" for r in conflicts) else "WARN"
    return CheckResult(name=WORST_CASE_CHECK, status=status, detail=" | ".join(r.message() for r in conflicts))


def run_checks(
    env_path: Path = Path(".env"),
    settings_factory: Callable[[], Settings] = Settings,
    mongo_client_factory: Callable[..., Any] = MongoClient,
    gateway_factory: Callable[[str], ReadOnlyGateway] | None = None,
    atlas_fix: Callable[[Settings, str | None], Any] | None = None,
    ip_lookup: Callable[[], str | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **candle_kwargs: Any,
) -> list[CheckResult]:
    results = [check_env_file(env_path)]
    settings_result, settings = load_settings(settings_factory)
    results.append(settings_result)
    if settings is None:
        return results + [CheckResult(name=n, status="SKIP", detail="settings failed")
                          for n in (".env keys", "MongoDB ping + indexes", "SmartAPI login",
                                    f"{TEST_SYMBOL} 5-min candles")]

    results.append(check_env_keys(settings))
    results.append(check_worst_case(settings))
    missing = missing_keys(settings)

    if "MONGODB_URI" in missing:
        results.append(CheckResult(name="MongoDB ping + indexes", status="SKIP", detail="MONGODB_URI missing"))
    else:
        results.extend(check_mongo_with_atlas(settings, mongo_client_factory, atlas_fix, ip_lookup, sleep))

    if any(k.startswith("ANGEL_") for k in missing):
        results.append(CheckResult(name="SmartAPI login", status="SKIP", detail="Angel keys missing"))
        results.append(CheckResult(name=f"{TEST_SYMBOL} 5-min candles", status="SKIP", detail="no login"))
        return results

    if gateway_factory is None:
        timeout = settings.broker_timeout_seconds
        gateway_factory = lambda key: ReadOnlyGateway(api_key=key, timeout_seconds=timeout)  # noqa: E731
    login_result, gateway = check_login(settings, gateway_factory)
    results.append(login_result)
    if gateway is None:
        results.append(CheckResult(name=f"{TEST_SYMBOL} 5-min candles", status="SKIP", detail="login failed"))
        return results
    try:
        candles = check_candles(gateway, settings=settings, **candle_kwargs)
        mongo_ok = any(r.name == "MongoDB ping + indexes" and r.status == "PASS" for r in results)
        if candles.status == "FAIL" and candles.rate_limited and mongo_ok:
            # Login and MongoDB work; Angel One only said "too many requests" (usually
            # because of an earlier run). The trader handles that itself (pause, then slow
            # resume), so this must not stop the trader from starting.
            candles = candles.model_copy(update={
                "status": "WARN",
                "detail": "Angel One rate limit (history requests paused for a few minutes); "
                          "login and MongoDB are OK, the trader can start"})
        results.append(candles)
    finally:
        try:
            gateway.logout(settings.angel_client_code)
        except Exception:
            pass  # logout failure doesn't matter for the check
    return results


def format_table(results: list[CheckResult]) -> str:
    width = max(len(r.name) for r in results)
    lines = [f"{'CHECK'.ljust(width)}  RESULT  DETAIL", f"{'-' * width}  ------  ------"]
    lines += [f"{r.name.ljust(width)}  {r.status.ljust(6)}  {r.detail}" for r in results]
    return "\n".join(lines)
