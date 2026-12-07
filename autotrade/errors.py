"""Project-wide exception types."""


class LiveTradingDisabledError(PermissionError):
    """Raised whenever anything tries to place, change or cancel a real order.

    Phase 1 is paper trading only, so this is always an error, never a warning.
    """
