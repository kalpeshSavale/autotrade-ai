"""Time helpers. Rule: store UTC, display Asia/Kolkata (IST)."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")


def ensure_utc(value: datetime) -> datetime:
    """Return `value` in UTC. Naive datetimes (no timezone) are rejected,
    because we can't tell whether they mean IST or UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"Datetime {value!r} has no timezone; use an aware datetime.")
    return value.astimezone(UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def ist_today(now: datetime | None = None) -> date:
    """Today's date in India."""
    return ensure_utc(now or utc_now()).astimezone(IST).date()
