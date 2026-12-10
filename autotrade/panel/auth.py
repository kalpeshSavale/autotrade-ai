"""Optional password for the control panel (PANEL_PASSWORD in .env).

Network access to the panel is limited by Tailscale; the password is an extra
lock. PANEL_PASSWORD may be:
* a hash made by scripts\\hash_panel_password.py: "pbkdf2_sha256$<rounds>$<salt>$<hash>"
  (recommended: the real password is then not stored anywhere), or
* the plain password.
Either way the typed password is HASHED and compared in constant time
(hmac.compare_digest), so the comparison does not leak how many characters matched.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

PREFIX = "pbkdf2_sha256"
ROUNDS = 240_000
WRONG_PASSWORD_DELAY = 1.0  # seconds; slows down guessing


def hash_password(password: str, salt: str | None = None, rounds: int = ROUNDS) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), rounds)
    return f"{PREFIX}${rounds}${salt}${digest.hex()}"


def _configured_text(configured: Any) -> str:
    if configured is None:
        return ""
    raw = configured.get_secret_value() if hasattr(configured, "get_secret_value") else configured
    return str(raw or "").strip()


def password_required(settings: Any) -> bool:
    return bool(_configured_text(getattr(settings, "panel_password", None)))


def verify_password(given: str, configured: Any) -> bool:
    """True if `given` matches PANEL_PASSWORD (hash or plain). Never raises."""
    expected = _configured_text(configured)
    if not expected or not isinstance(given, str):
        return False
    parts = expected.split("$")
    if len(parts) == 4 and parts[0] == PREFIX:
        try:
            rounds = int(parts[1])
            digest = hashlib.pbkdf2_hmac("sha256", given.encode("utf-8"), parts[2].encode("ascii"), rounds)
        except (ValueError, UnicodeEncodeError):
            return False
        return hmac.compare_digest(digest.hex(), parts[3])
    # Plain password in .env: compare the hashes of both (constant time, any length).
    return hmac.compare_digest(hashlib.sha256(given.encode("utf-8")).digest(),
                               hashlib.sha256(expected.encode("utf-8")).digest())
