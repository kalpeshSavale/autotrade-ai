"""config/settings.json: read, check, save, and "where does each value come from?".

Used by the control panel. The rules:
* Only NON-secret settings can be saved here. Secrets (API keys, PIN, TOTP,
  MongoDB URI, Telegram token/chat id, panel password) stay in .env, and
  EXECUTION_MODE can never be changed (paper only). Trying raises an error.
* Every change is checked with the normal Settings rules (same ranges, entry
  times in order, ...) AND the worst-case check (one losing trade must fit in
  the track's daily loss limit, risk/settings_validator.py) BEFORE anything is
  written. Nothing is saved if one value is wrong.
* The file is written atomically (temporary file, then rename), so a crash in
  the middle can never leave half a file behind.
* Priority when the bot starts: settings.json > .env > defaults. A value still
  in .env is reported as such, so the panel can say "move it to settings.json".
"""

from __future__ import annotations

import json
import os
from datetime import time
from pathlib import Path
from typing import Any, Mapping

from dotenv import dotenv_values
from pydantic import BaseModel, SecretStr, ValidationError

import autotrade.config as config
from autotrade.risk.settings_validator import conflict_problems
from autotrade.config import (ENV_ALIASES, LOCKED_SETTINGS, SECRET_SETTINGS, Settings, file_settable,
                              read_settings_file)

SOURCE_FILE = "settings.json"
SOURCE_ENV_FILE = ".env"
SOURCE_ENVIRONMENT = "environment"
SOURCE_DEFAULT = "default"


class SettingsChangeError(ValueError):
    """A change was refused. `problems` maps a setting name ("" = general) to the reason."""

    def __init__(self, problems: dict[str, str]) -> None:
        self.problems = problems
        super().__init__("; ".join(f"{k}: {v}" if k else v for k, v in problems.items()))


class SettingChange(BaseModel):
    name: str
    old: Any
    new: Any


def settings_path() -> Path | None:
    return config.SETTINGS_FILE


def env_file_path() -> Path | None:
    env_file = Settings.model_config.get("env_file")
    return Path(env_file) if isinstance(env_file, (str, Path)) else None


def json_value(value: Any) -> Any:
    """A setting value as it is written to JSON (times as "HH:MM")."""
    if isinstance(value, SecretStr):
        raise TypeError("secrets are never written to settings.json")
    if isinstance(value, time):
        return value.strftime("%H:%M") if not value.second else value.strftime("%H:%M:%S")
    return value


def env_names(field: str) -> set[str]:
    """Every environment / .env name that sets this field (e.g. CAPITAL and PAPER_CAPITAL)."""
    return {field.upper(), *(a.upper() for a in ENV_ALIASES.get(field, ()))}


def env_file_keys(path: Path | None = None) -> set[str]:
    """Upper-case NAMES of the keys in .env with a non-blank value (values are not kept)."""
    path = env_file_path() if path is None else path
    if path is None or not Path(path).exists():
        return set()
    return {k.strip().upper() for k, v in dotenv_values(path).items() if k and v is not None and v.strip()}


def file_data(path: Path | None = None) -> dict[str, Any]:
    return read_settings_file(settings_path() if path is None else path)


def ignored_file_keys(path: Path | None = None) -> list[str]:
    """Keys in settings.json that are IGNORED: secrets, EXECUTION_MODE, unknown names."""
    return sorted(k for k in file_data(path) if not file_settable(k))


def field_sources(path: Path | None = None, env_path: Path | None = None,
                  environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Where each setting's value comes from: settings.json, environment, .env or default."""
    data = file_data(path)
    env_keys = env_file_keys(env_path)
    environ = os.environ if environ is None else environ
    present = {k.upper() for k, v in environ.items() if str(v).strip()}
    sources: dict[str, str] = {}
    for name in Settings.model_fields:
        names = env_names(name)
        if file_settable(name) and name in data:
            sources[name] = SOURCE_FILE
        elif names & present:
            sources[name] = SOURCE_ENVIRONMENT
        elif names & env_keys:
            sources[name] = SOURCE_ENV_FILE
        else:
            sources[name] = SOURCE_DEFAULT
    return sources


def should_move(sources: Mapping[str, str]) -> list[str]:
    """Non-secret settings still set in .env (or the environment): move them to settings.json."""
    return sorted(n for n, s in sources.items()
                  if file_settable(n) and s in (SOURCE_ENV_FILE, SOURCE_ENVIRONMENT))


def _check_names(changes: Mapping[str, Any]) -> None:
    problems = {}
    for name in changes:
        if name in LOCKED_SETTINGS:
            problems[name] = "can never be changed (paper trading only)"
        elif name in SECRET_SETTINGS:
            problems[name] = "is a secret: it stays in .env and is never saved by the panel"
        elif name not in Settings.model_fields:
            problems[name] = "unknown setting"
    if problems:
        raise SettingsChangeError(problems)


def validate(changes: Mapping[str, Any]) -> Settings:
    """The settings the bot WOULD use after these changes. Raises SettingsChangeError."""
    _check_names(changes)
    try:
        candidate = Settings(**dict(changes))  # same sources as the bot; changes win
    except ValidationError as exc:
        problems: dict[str, str] = {}
        for error in exc.errors():
            loc = error.get("loc") or ("",)
            name = str(loc[0]) if loc and loc[0] in Settings.model_fields else ""
            message = str(error.get("msg", "invalid value")).removeprefix("Value error, ")
            problems[name] = f"{problems[name]}; {message}" if name in problems else message
        raise SettingsChangeError(problems) from None
    # One losing trade must not be able to break a track's daily loss limit (options_c3 exempt).
    conflicts = conflict_problems(candidate)
    if conflicts:
        raise SettingsChangeError(conflicts)
    return candidate


def diff(current: Settings, changes: Mapping[str, Any], candidate: Settings) -> list[SettingChange]:
    """The settings whose value really changes (compared after validation)."""
    result = []
    for name in changes:
        old, new = json_value(getattr(current, name)), json_value(getattr(candidate, name))
        if old != new:
            result.append(SettingChange(name=name, old=old, new=new))
    return result


def write_file(data: Mapping[str, Any], path: Path | None = None) -> Path:
    """Atomically replace settings.json with `data` (only non-secret keys allowed)."""
    target = settings_path() if path is None else path
    if target is None:
        raise SettingsChangeError({"": "no settings file is configured"})
    _check_names({k: v for k, v in data.items() if k in Settings.model_fields or k in SECRET_SETTINGS})
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(dict(sorted(data.items())), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def save(changes: Mapping[str, Any], current: Settings | None = None, path: Path | None = None,
         keep_unchanged: bool = False) -> tuple[Settings, list[SettingChange]]:
    """Check `changes` and write the ones that change something into settings.json.

    keep_unchanged=True writes every given key even if its value stays the same
    (used by "move to settings.json"). Returns (new settings, list of changes)."""
    current = current if current is not None else Settings()
    candidate = validate(changes)
    changed = diff(current, changes, candidate)
    names = set(changes) if keep_unchanged else {c.name for c in changed}
    if names:
        data = {k: v for k, v in file_data(path).items() if file_settable(k)}  # drops ignored keys
        data.update({name: json_value(getattr(candidate, name)) for name in names})
        write_file(data, path)
    return candidate, changed


def move_to_file(names: list[str], current: Settings | None = None,
                 path: Path | None = None) -> list[str]:
    """Copy the CURRENT values of these non-secret settings into settings.json.
    Afterwards the lines can be deleted from .env (the file now wins anyway)."""
    current = current if current is not None else Settings()
    names = [n for n in names if file_settable(n)]
    save({n: json_value(getattr(current, n)) for n in names}, current, path, keep_unchanged=True)
    return names


def example_file_data() -> dict[str, Any]:
    """Every setting that belongs in settings.json, with its default value."""
    defaults = Settings.model_construct()
    return {name: json_value(getattr(defaults, name)) for name in Settings.model_fields
            if file_settable(name)}
