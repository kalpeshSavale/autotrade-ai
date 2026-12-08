"""Chooses the order executor. In Phase 1 the only possible answer is paper.

There is deliberately no "live" branch here. Asking for anything other than
"paper" raises LiveTradingDisabledError (fail closed).
"""

from autotrade.config import ALLOWED_EXECUTION_MODE, Settings, get_settings
from autotrade.db.repositories import Repositories
from autotrade.errors import LiveTradingDisabledError
from autotrade.execution.paper_executor import PaperExecutor


def create_executor(
    repos: Repositories, mode: str | None = None, settings: Settings | None = None
) -> PaperExecutor:
    """Return a PaperExecutor.

    If `mode` is not given, it is read from settings (which itself only
    accepts "paper"). Any other value raises LiveTradingDisabledError.
    """
    if settings is None:
        settings = get_settings()
    if mode is None:
        mode = settings.execution_mode

    if not isinstance(mode, str) or mode.strip().lower() != ALLOWED_EXECUTION_MODE:
        raise LiveTradingDisabledError(
            f"Execution mode {mode!r} is not allowed. Only 'paper' exists in Phase 1."
        )
    return PaperExecutor(settings, repos)
