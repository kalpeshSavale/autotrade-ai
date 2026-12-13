"""Is the running control panel using OLD program code?

What happened on 14 Dec 2026: the panel had been running since the evening before.
The Charts page was added afterwards. Streamlit re-runs the page script when files
change and imports modules it has not seen yet (the new chart code), but it keeps
modules it already had in memory (e.g. the repositories) in their OLD version. The
new chart code then called a repository method with a parameter the old copy did not
have: "find_between() got an unexpected keyword argument 'limit'".

stale_modules() finds such modules: a project module whose source file changed after
that module was loaded. The panel then says "restart the control panel" instead of
showing a confusing error. Only file times are read (a few hundred os.stat calls).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from autotrade.config import PROJECT_ROOT

PACKAGES = ("autotrade.",)
# module name -> (id of the module object, file time when we first saw that object)
_SEEN: dict[str, tuple[int, float]] = {}


def _mtime(path: str | None) -> float | None:
    try:
        return os.stat(path).st_mtime if path else None
    except OSError:
        return None


def stale_modules(modules: dict | None = None) -> list[str]:
    """Project modules whose file changed after they were loaded (relative paths)."""
    modules = sys.modules if modules is None else modules
    stale = []
    for name, module in list(modules.items()):
        if module is None or not name.startswith(PACKAGES):
            continue
        path = getattr(module, "__file__", None)
        mtime = _mtime(path)
        if mtime is None:
            continue
        seen = _SEEN.get(name)
        if seen is None or seen[0] != id(module):  # first sight of this module object
            _SEEN[name] = (id(module), mtime)
            continue
        if mtime > seen[1] + 1e-6:
            try:
                stale.append(str(Path(path).resolve().relative_to(PROJECT_ROOT)))  # type: ignore[arg-type]
            except ValueError:
                stale.append(name)
    return sorted(stale)


def restart_hint(stale: list[str]) -> str:
    shown = ", ".join(stale[:3]) + (f" and {len(stale) - 3} more" if len(stale) > 3 else "")
    return (f"The program files changed after the control panel started ({shown}). Restart the control "
            "panel to load the new version (the trader is not affected).")


# Remember the modules that are already loaded when the panel starts.
stale_modules()
