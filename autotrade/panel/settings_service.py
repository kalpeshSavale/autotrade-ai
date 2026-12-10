"""Saving settings from the control panel: check, write, record, announce.

Every saved change:
  1. is checked with the normal Settings rules (nothing is written if one value is wrong),
  2. is written to config/settings.json,
  3. goes to MongoDB audit_log as "settings_changed" (setting, old value, new value,
     time in UTC) and to logs/settings_changes.jsonl (a local copy, also kept when
     MongoDB is down),
  4. is announced on Telegram: "Settings changed: ...".
Strategy settings (EMA / RSI / volume) are refused unless "Edit strategy" was
confirmed, because they create a new strategy version.
Changes apply at the NEXT start of the bot.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Mapping

from pydantic import BaseModel

from autotrade.config import Settings
from autotrade.log_redaction import short_error
from autotrade.panel.settings_form import LABELS, STRATEGY_FIELDS
from autotrade.settings_store import SettingChange, SettingsChangeError, json_value, move_to_file, save
from autotrade.timeutils import utc_now

logger = logging.getLogger(__name__)

ACTOR = "control_panel"
EVENT = "settings_changed"
STRATEGY_EVENT = "strategy_settings_changed"
MOVED_EVENT = "settings_moved_to_file"
LOCAL_RECORD = "settings_changes.jsonl"


class SaveResult(BaseModel):
    changes: list[SettingChange]
    warnings: list[str] = []
    strategy_changed: bool = False


def describe(change: SettingChange) -> str:
    label = LABELS.get(change.name, (change.name, ""))[0]
    return f"{label} [{change.name}]: {change.old} -> {change.new}"


def telegram_text(changes: list[SettingChange], strategy_changed: bool = False) -> str:
    lines = ["Settings changed: " + "; ".join(describe(c) for c in changes),
             "Applies at the next start of the bot."]
    if strategy_changed:
        lines.append("Strategy parameters changed: a NEW strategy version starts at the next start.")
    return "\n".join(lines)


def _local_record(log_dir: Path | None, entries: list[dict[str, Any]]) -> None:
    if log_dir is None:
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / LOCAL_RECORD).open("a", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, default=str) + "\n")


def record(changes: list[SettingChange], audit: Any, notify: Callable[[str], Any] | None,
           log_dir: Path | None, event: str = EVENT, strategy_changed: bool = False,
           actor: str = ACTOR) -> list[str]:
    """Audit log + local file + Telegram. Returns warnings (never raises)."""
    warnings: list[str] = []
    now = utc_now()
    entries = [{"at": now.isoformat(), "event": event, "actor": actor, "setting": c.name,
                "old": c.old, "new": c.new} for c in changes]
    try:
        _local_record(log_dir, entries)
    except OSError as exc:
        warnings.append(f"local change record failed: {short_error(exc)}")
    if audit is None:
        warnings.append("MongoDB not connected: the change is in logs/settings_changes.jsonl only")
    else:
        try:
            for c in changes:
                audit.log(event, actor=actor, setting=c.name, old=c.old, new=c.new, applies="next start")
            if strategy_changed:
                audit.log(STRATEGY_EVENT, actor=actor, settings=[c.name for c in changes
                                                                 if c.name in STRATEGY_FIELDS],
                          note="a new strategy version is created at the next start")
        except Exception as exc:  # noqa: BLE001 - the file is saved; say what is missing
            warnings.append(f"audit_log write failed ({short_error(exc)}); "
                            "the change is in logs/settings_changes.jsonl")
    if notify is not None:
        try:
            notify(telegram_text(changes, strategy_changed))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Telegram message failed: {short_error(exc)}")
    return warnings


def apply_changes(changes: Mapping[str, Any], current: Settings, audit: Any = None,
                  notify: Callable[[str], Any] | None = None, log_dir: Path | None = None,
                  strategy_confirmed: bool = False) -> SaveResult:
    """Check and save the form's values. Only values that really change are written."""
    strategy = [n for n in changes if n in STRATEGY_FIELDS
                and json_value(changes[n]) != json_value(getattr(current, n))]
    if strategy and not strategy_confirmed:
        raise SettingsChangeError({n: "strategy settings are read-only: tick 'Edit strategy' first"
                                   for n in strategy})
    _, changed = save(changes, current)
    if not changed:
        return SaveResult(changes=[])
    strategy_changed = any(c.name in STRATEGY_FIELDS for c in changed)
    warnings = record(changed, audit, notify, log_dir, strategy_changed=strategy_changed)
    return SaveResult(changes=changed, warnings=warnings, strategy_changed=strategy_changed)


def move_env_settings(names: list[str], current: Settings, audit: Any = None,
                      notify: Callable[[str], Any] | None = None, log_dir: Path | None = None) -> SaveResult:
    """Copy non-secret values from .env into settings.json (the values stay the same)."""
    moved = move_to_file(names, current)
    changes = [SettingChange(name=n, old=f"{json_value(getattr(current, n))} (from .env)",
                             new=json_value(getattr(current, n))) for n in moved]
    warnings = record(changes, audit, None, log_dir, event=MOVED_EVENT) if changes else []
    if changes and notify is not None:
        try:
            notify("Settings moved from .env to config/settings.json (values unchanged): "
                   + ", ".join(moved))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Telegram message failed: {short_error(exc)}")
    return SaveResult(changes=changes, warnings=warnings)
