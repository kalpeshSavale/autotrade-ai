"""Strategy versions: one record per unique strategy configuration.

The id is a hash of the strategy name and ALL its parameters, so:
  * the same settings always give the same id (on any day, after any restart);
  * changing any parameter (e.g. RSI 55 -> 56) gives a new id.
Every signal and trade stores this id, so results can later be compared
between configurations. The git commit of the code is recorded too (as extra
information: a code change alone does not create a new version).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from autotrade.db.models import StrategyVersion
from autotrade.timeutils import utc_now

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
HASH_LENGTH = 16


def _canonical(value: Any) -> Any:
    """Make values hash the same way every time (55 and 55.0 are the same number)."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        return int(number) if number.is_integer() else round(number, 10)
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return str(value)


def params_hash(strategy: str, params: dict[str, Any]) -> str:
    text = json.dumps({"strategy": strategy, "params": _canonical(params)}, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:HASH_LENGTH]


def version_id(strategy: str, params: dict[str, Any]) -> str:
    return f"SV-{params_hash(strategy, params)}"


def strategy_params(strategy: Any) -> dict[str, Any]:
    """All parameters of a strategy object (its pydantic config)."""
    config = getattr(strategy, "config", None)
    if config is None:
        return {}
    return config.model_dump(mode="json")


def git_commit(root: Path = PROJECT_ROOT) -> str | None:
    """Short git commit of the running code ('+dirty' if files were changed), or None."""
    try:
        commit = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=root, capture_output=True,
                                text=True, timeout=5, check=True).stdout.strip()
        changed = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root,
                                 capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return None
    if not commit:
        return None
    return f"{commit}+dirty" if changed else commit


def build_version(strategy: Any, track: str, code_version: str | None = None,
                  now: datetime | None = None, name: str | None = None,
                  exit_params: dict[str, Any] | None = None) -> StrategyVersion:
    """`exit_params` (options_c2): its stop/trailing settings are part of the version too."""
    name = name or getattr(strategy, "name", type(strategy).__name__)
    params = strategy_params(strategy)
    if exit_params:
        params = {**params, "exits": exit_params}
    at = now or utc_now()
    return StrategyVersion(
        strategy_version_id=version_id(name, params), params_hash=params_hash(name, params),
        strategy=name, track=track, params=params, code_version=code_version,
        code_versions=[code_version] if code_version else [], first_seen_at=at, last_seen_at=at)
