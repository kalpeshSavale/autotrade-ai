"""What the control panel works with: settings, MongoDB, bot control, Telegram.

`get_context()` builds it for each page view. Tests replace `get_context` with
fakes (mongomock, mocked bot control), so no page needs a real server.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from autotrade.alerts.daily_start import header, public_ip, send_now
from autotrade.config import PROJECT_ROOT, Settings
from autotrade.db import mongo
from autotrade.db.repositories import Repositories
from autotrade.log_redaction import install_log_redaction, short_error
from autotrade.ops.bot_control import BotControl, create_bot_control
from autotrade.panel.device_login import LOGIN_FILE
from autotrade.timeutils import utc_now

LOG_DIR = PROJECT_ROOT / "logs"


@dataclass
class PanelContext:
    settings: Settings
    bot: BotControl
    repos: Repositories | None = None
    db_error: str | None = None
    ping: Callable[[], bool] | None = None
    notify: Callable[[str], Any] | None = None
    log_dir: Path = LOG_DIR
    now: Callable[[], datetime] = utc_now
    public_ip: Callable[[], str | None] = public_ip
    run_checks: Callable[[], list[Any]] | None = None
    health_check: Callable[[], list[Any]] | None = None
    login_file: Path = LOGIN_FILE  # secret of the remembered devices (not in git)
    extra: dict[str, Any] = field(default_factory=dict)


_CLIENTS: dict[tuple[str, str], Any] = {}
_CLIENT_LOCK = threading.Lock()


def _client(settings: Settings) -> Any:
    """One MongoDB client per (URI, database), reused across page views."""
    uri = settings.mongodb_uri.get_secret_value() if settings.mongodb_uri else ""
    key = (str(hash(uri)), settings.mongodb_db)
    with _CLIENT_LOCK:
        if key not in _CLIENTS:
            _CLIENTS[key] = mongo.create_client(settings)
        return _CLIENTS[key]


def telegram_notifier(settings: Settings) -> Callable[[str], None]:
    """Send in a background thread, so a slow Telegram never blocks the panel."""
    def notify(text: str) -> None:
        message = f"{header()} | control panel\n{text}"
        threading.Thread(target=send_now, args=(settings, message), name="panel-telegram",
                         daemon=True).start()
    return notify


def default_run_checks() -> list[Any]:
    from autotrade.setup_check import run_checks

    return run_checks(env_path=PROJECT_ROOT / ".env")


def default_health_check(settings: Settings) -> Callable[[], list[Any]]:
    def check() -> list[Any]:
        from autotrade.ops.healthcheck import run_healthcheck

        return run_healthcheck(settings)
    return check


def build_context() -> PanelContext:
    settings = Settings()  # read fresh on every page view: shows what the NEXT start uses
    install_log_redaction(settings)
    repos = ping = None
    db_error = None
    if settings.mongodb_uri is None:
        db_error = "MONGODB_URI is not set in .env"
    else:
        try:
            client = _client(settings)
            repos = Repositories.from_db(mongo.get_database(client, settings))
            ping = lambda: mongo.ping(client)  # noqa: E731
        except Exception as exc:  # noqa: BLE001
            db_error = short_error(exc)
    return PanelContext(settings=settings, bot=create_bot_control(settings), repos=repos, db_error=db_error,
                        ping=ping, notify=telegram_notifier(settings), run_checks=default_run_checks,
                        health_check=default_health_check(settings))


def get_context() -> PanelContext:
    """The panel calls this; tests replace it."""
    return build_context()
