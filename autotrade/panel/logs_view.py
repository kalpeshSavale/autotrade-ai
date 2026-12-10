"""Today's log files and stall dumps for the control panel, ALWAYS redacted.

Every line goes through the same secret filter as the log files themselves
(known secret values from Settings + anything that looks like a token,
password or JWT), so a log page can never show a secret.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from autotrade.log_redaction import MASK, redact_text, register_settings_secrets, uri_password

MAX_TAIL_BYTES = 512 * 1024


def secret_values(settings: Any) -> list[str]:
    """Raw values of every secret setting (only used to mask them)."""
    from autotrade.config import SECRET_SETTINGS

    values = []
    for name in SECRET_SETTINGS:
        value = getattr(settings, name, None)
        raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
        if raw and str(raw).strip():
            values.append(str(raw).strip())
    return values + uri_password(getattr(settings, "mongodb_uri", None))


def redact(text: str, settings: Any = None) -> str:
    """Remove secrets: the registered ones, the settings' own values and token-like text."""
    if settings is not None:
        register_settings_secrets(settings)
        for raw in sorted(secret_values(settings), key=len, reverse=True):
            if len(raw) >= 3:
                text = text.replace(raw, MASK)
    return redact_text(text)


def todays_logs(log_dir: Path, day: date) -> list[Path]:
    """Log files of this day: the trader, the daily start script, the SDK folder, the bot console."""
    stamp = day.isoformat()
    files = sorted(p for p in log_dir.glob(f"*{stamp}*.log") if p.is_file())
    sdk = log_dir / stamp
    if sdk.is_dir():
        files += sorted(p for p in sdk.glob("*.log") if p.is_file())
    console = log_dir / "bot_console.log"
    if console.is_file():
        files.append(console)
    return files


def stall_dumps(log_dir: Path) -> list[Path]:
    return sorted((p for p in log_dir.glob("stall_*.log") if p.is_file()), reverse=True)


def tail(path: Path, lines: int = 200, settings: Any = None, max_bytes: int = MAX_TAIL_BYTES) -> str:
    """The last `lines` lines of a text file, redacted. Never raises."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(size - max_bytes, 0))
            data = handle.read()
    except OSError as exc:
        return f"(could not read {path.name}: {exc.strerror or exc})"
    text = data.decode("utf-8", errors="replace")
    chunk = "\n".join(text.splitlines()[-lines:])
    return redact(chunk, settings)
