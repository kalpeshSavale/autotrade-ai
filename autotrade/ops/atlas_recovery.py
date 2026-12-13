"""While the trader runs: if MongoDB becomes unreachable because Atlas refuses
this computer's IP, add the IP to the Atlas access list automatically.

What happened on 11 Dec 2026: from about 14:56 IST every MongoDB connection
failed with "SSL handshake failed ... TLSV1_ALERT_INTERNAL_ERROR". That is how
Atlas answers a computer whose public IP is NOT on its access list (the
laptop's IP had changed). The automatic IP update only ran in
scripts/check_setup.py before the start, so nothing fixed it during the day.

Now DbGuard's "down" / "still down" events also come here:
* only for SSL / TLS handshake type errors (a plain timeout is usually the
  internet, not the access list);
* the first time: at once; after that at most once every 10 minutes;
* it runs in a background thread (the Atlas API can take up to 3 minutes), so
  trading is never slowed down;
* it uses the same safe code as check_setup (autotrade/ops/atlas_access.py):
  only this ONE public IP, as a TEMPORARY entry that Atlas deletes after 7 days;
* a Telegram message says what happened (added / already listed / refused).
DbGuard keeps retrying MongoDB by itself; once the entry is active the next
retry connects and the queued writes are saved.
"""

from __future__ import annotations

import logging
import socket
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from autotrade.alerts.daily_start import public_ip
from autotrade.ops.atlas_access import AtlasAccessResult, ensure_ip_access
from autotrade.timeutils import IST, ensure_utc, utc_now

logger = logging.getLogger(__name__)

RETRY_EVERY = timedelta(minutes=10)
HANDSHAKE_WORDS = ("ssl", "tls", "handshake")


def is_handshake_error(error: Any) -> bool:
    """True for errors that look like Atlas refusing our IP (SSL/TLS handshake failures)."""
    text = str(error or "").lower()
    return any(word in text for word in HANDSHAKE_WORDS)


class AtlasIpRecovery:
    def __init__(
        self,
        settings: Any,
        send: Callable[[str, list[str]], Any],
        ensure: Callable[..., AtlasAccessResult] = ensure_ip_access,
        ip_lookup: Callable[[], str | None] = public_ip,
        clock: Callable[[], datetime] = utc_now,
        every: timedelta = RETRY_EVERY,
        background: bool = True,
    ) -> None:
        self.settings = settings
        self.send = send  # AlertManager.send(title, lines)
        self.ensure = ensure
        self.ip_lookup = ip_lookup
        self.clock = clock
        self.every = every
        self.background = background
        self.last_started: datetime | None = None
        self.last_result: AtlasAccessResult | None = None
        self.runs = 0
        self._running = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def on_db_event(self, event: str, info: dict[str, Any]) -> bool:
        """DbGuard listener. Returns True if an Atlas update was started."""
        if event not in ("down", "still_down") or not is_handshake_error(info.get("error")):
            return False
        return self.maybe_run()

    def maybe_run(self) -> bool:
        now = ensure_utc(self.clock())
        with self._lock:
            if self._running:
                return False
            if self.last_started is not None and now - self.last_started < self.every:
                return False
            self.last_started, self._running = now, True
        if self.background:
            self._thread = threading.Thread(target=self._run, name="atlas-ip-recovery", daemon=True)
            self._thread.start()
        else:
            self._run()
        return True

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        try:
            ip = self.ip_lookup()
            logger.warning("MongoDB SSL/handshake errors: trying to add public IP %s to the Atlas access list",
                           ip or "unknown")
            result = self.ensure(self.settings, ip, host=socket.gethostname())
            self.runs += 1
            self.last_result = result
            logger.warning("Atlas IP update: %s (%s)", result.outcome, result.reason)
            self.send(*self.message(result))
        except Exception as exc:  # noqa: BLE001 - must never disturb trading
            logger.warning("Atlas IP update failed: %s", exc)
        finally:
            with self._lock:
                self._running = False

    def message(self, result: AtlasAccessResult) -> tuple[str, list[str]]:
        ip = result.ip or "unknown"
        retry = "It is tried again in 10 minutes if MongoDB is still unreachable."
        if result.outcome == "added":
            until = (f"{ensure_utc(result.delete_after).astimezone(IST):%d %b %Y %H:%M} IST"
                     if result.delete_after else "in 7 days")
            return ("MongoDB Atlas: this computer's IP was added automatically", [
                f"New public IP {ip} added to Network Access as a TEMPORARY entry (Atlas deletes it on {until}).",
                "MongoDB is retried by itself; queued records are saved once it connects."])
        if result.outcome == "already_present":
            return ("MongoDB Atlas: IP already on the access list", [
                f"Public IP {ip} is already listed, so the MongoDB problem has another cause "
                "(internet / Atlas itself).", retry])
        return ("MongoDB Atlas: automatic IP update did NOT work", [
            f"Public IP {ip}: {result.reason}", "Add it by hand in Atlas -> Network Access.", retry])
