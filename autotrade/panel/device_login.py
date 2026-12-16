"""Remember this device: signed, expiring login tokens for the control panel.

After a correct password the browser gets a cookie with a token:

    v1.<device id>.<expiry, unix seconds>.<signature>

The signature is an HMAC-SHA256 with a random 256-bit secret that only this computer
knows (config/panel_login.json, never in git, readable only by the panel's user) mixed
with the PANEL_PASSWORD setting. So:
* a token can't be made or changed without the secret,
* it stops working after PANEL_REMEMBER_DAYS days (default 30),
* changing PANEL_PASSWORD makes every old token useless,
* "Log out" blocks this one device id, "Log out all devices" makes a new secret.

Tokens, the secret and the one-time codes are never logged and never appear in an error text.
No Streamlit code here: see panel/login_page.py (the page) and panel/device_routes.py (the cookie).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from autotrade.config import PROJECT_ROOT

LOGIN_FILE = PROJECT_ROOT / "config" / "panel_login.json"
COOKIE = "__Host-autotrade_device"  # "__Host-": browsers accept it only with Secure, Path=/ and no Domain
DAY_SECONDS = 86_400
TOKEN_PATTERN = re.compile(r"v1\.([0-9a-f]{16})\.(\d{1,12})\.([0-9a-f]{64})")
_FILE_LOCK = threading.RLock()


@dataclass(frozen=True)
class Device:
    """A valid token, without the token itself."""

    device_id: str
    expires: int


class DeviceLogins:
    """The secret file and the tokens signed with it."""

    def __init__(self, path: Path = LOGIN_FILE, clock: Callable[[], float] = time.time) -> None:
        self.path, self.clock = path, clock

    # ------------------------------------------------------------ the file

    def _read(self) -> dict[str, Any] | None:
        """None = no usable file. OSError = the file is there but can't be read right now."""
        try:
            with _FILE_LOCK:
                text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(text)
            if len(bytes.fromhex(data["secret"])) >= 32 and data["generation"] and isinstance(data["revoked"], dict):
                return data
        except (ValueError, KeyError, TypeError):
            pass  # damaged: nobody is remembered (fail closed)
        return None

    def _write(self, data: dict[str, Any]) -> None:
        """Replace the file in one step; on Linux only its owner may read it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.unlink(missing_ok=True)
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(temp, self.path)

    def _new(self) -> dict[str, Any]:
        data = {"secret": secrets.token_hex(32), "generation": secrets.token_hex(8), "revoked": {}}
        self._write(data)
        return data

    def generation(self) -> str:
        """Changes with every "Log out all devices"; open pages compare it. OSError if the file can't be used."""
        with _FILE_LOCK:
            return str((self._read() or self._new())["generation"])

    # ------------------------------------------------------------ tokens

    @staticmethod
    def _sign(data: dict[str, Any], password_setting: str, device_id: str, expires: int) -> str:
        key = hmac.new(bytes.fromhex(data["secret"]), password_setting.encode("utf-8"), hashlib.sha256).digest()
        return hmac.new(key, f"v1.{device_id}.{expires}".encode("ascii"), hashlib.sha256).hexdigest()

    def issue(self, password_setting: str, days: int) -> tuple[str, Device]:
        if not password_setting or days < 1:
            raise ValueError("a password and at least 1 day are needed")
        with _FILE_LOCK:
            data = self._read() or self._new()
        device = Device(secrets.token_hex(8), int(self.clock()) + days * DAY_SECONDS)
        signature = self._sign(data, password_setting, device.device_id, device.expires)
        return f"v1.{device.device_id}.{device.expires}.{signature}", device

    def verify(self, token: Any, password_setting: str) -> Device | None:
        """The device if the token is genuine, not expired and not logged out; else None. Never raises."""
        match = TOKEN_PATTERN.fullmatch(token) if isinstance(token, str) else None
        try:
            data = self._read() if match and password_setting else None
        except OSError:
            return None
        if match is None or data is None:
            return None
        device = Device(match[1], int(match[2]))
        genuine = hmac.compare_digest(self._sign(data, password_setting, device.device_id, device.expires), match[3])
        return device if genuine and self._alive(data, device) else None

    def _alive(self, data: dict[str, Any], device: Device) -> bool:
        return self.clock() < device.expires and device.device_id not in data["revoked"]

    def still_valid(self, device: Device) -> bool:
        """For a page that is already open: not expired and not logged out meanwhile."""
        data = self._read()
        return data is not None and self._alive(data, device)

    # ------------------------------------------------------------ log out

    def revoke(self, device: Device) -> None:
        """Log out ONE device. The id is kept until its token would have expired anyway."""
        with _FILE_LOCK:
            data = self._read()
            if data is None:
                return
            now = self.clock()
            data["revoked"] = {k: v for k, v in data["revoked"].items() if v > now} | {device.device_id: device.expires}
            self._write(data)

    def revoke_all(self) -> None:
        """Log out ALL devices: a new secret, so no old token fits any more."""
        with _FILE_LOCK:
            self._new()


# ---------------------------------------------------------------- one-time codes for the cookie

@dataclass
class Handover:
    """Passes a fresh token from the page to the route that sets the cookie (same process).
    The page's JavaScript only ever sees a one-time code, valid for one minute."""

    seconds: float = 60.0
    clock: Callable[[], float] = time.monotonic
    _waiting: dict[str, tuple[str, int, float]] = field(default_factory=dict, repr=False)
    _lock: Any = field(default_factory=threading.Lock, repr=False)

    def put(self, token: str, max_age: int) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._waiting = {k: v for k, v in self._waiting.items() if v[2] > now}
            self._waiting[code] = (token, max_age, now + self.seconds)
        return code

    def waiting(self, code: str) -> bool:
        with self._lock:
            entry = self._waiting.get(code)
            return entry is not None and entry[2] > self.clock()

    def take(self, code: Any) -> tuple[str, int] | None:
        """(token, cookie lifetime in seconds), once."""
        with self._lock:
            entry = self._waiting.pop(code, None) if isinstance(code, str) else None
        return (entry[0], entry[1]) if entry and entry[2] > self.clock() else None


HANDOVER = Handover()


# ---------------------------------------------------------------- wrong passwords

@dataclass
class WrongPasswordLimit:
    """After `allowed` wrong passwords within `window` seconds no password is accepted until
    the oldest one is `window` seconds old. Counts all visitors together: behind "tailscale serve"
    they share one address. Devices that are already remembered are not affected."""

    allowed: int = 5
    window: float = 300.0
    clock: Callable[[], float] = time.monotonic
    _wrong: list[float] = field(default_factory=list)
    _lock: Any = field(default_factory=threading.Lock, repr=False)

    def wait_seconds(self) -> int:
        """0 = a password may be tried now."""
        with self._lock:
            now = self.clock()
            self._wrong = [t for t in self._wrong if now - t < self.window]
            if len(self._wrong) < self.allowed:
                return 0
            return max(1, int(self._wrong[-self.allowed] + self.window - now + 0.999))

    def attempt(self) -> bool:
        """Count one try BEFORE the password is checked (so parallel tries can't slip through)."""
        with self._lock:
            now = self.clock()
            self._wrong = [t for t in self._wrong if now - t < self.window]
            if len(self._wrong) >= self.allowed:
                return False
            self._wrong.append(now)
            return True

    def succeeded(self) -> None:
        with self._lock:
            self._wrong.clear()


_LIMITS: dict[str, WrongPasswordLimit] = {}


def password_limit(path: Path) -> WrongPasswordLimit:
    """One counter per panel installation (kept while the panel process runs)."""
    return _LIMITS.setdefault(str(path), WrongPasswordLimit())
