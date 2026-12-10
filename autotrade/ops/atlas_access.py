"""Add this computer's public IP to the MongoDB Atlas access list (when it changed).

Atlas only accepts connections from IP addresses on the project's access list
("Network Access"). A laptop's home IP changes now and then; then MongoDB is
unreachable and the trader cannot start. scripts/check_setup.py uses this module:

1. Before the MongoDB test it looks up this computer's public IP.
2. If MongoDB is unreachable, it asks the Atlas Administration API (project access
   list) to add exactly that ONE IP as a TEMPORARY entry (Atlas deletes it by itself
   after 7 days) with the comment "autotrade auto <computer name>".
3. It waits until Atlas says the entry is ACTIVE (at most 3 minutes), then the
   MongoDB test is run again. A Telegram message says that an IP was added.

If the API key is not in .env, or Atlas refuses (wrong key, missing role, or the
organisation requires an API access list for the key), nothing is changed and the
caller falls back to the old behaviour: a Telegram alert with the IP, "add it in
Atlas -> Network Access", and the exact reason.

Safety:
* Only ONE single public IP address is ever added: never 0.0.0.0/0, never a range,
  never a private / local address (safe_ip_entry() refuses them).
* Entries are only ADDED. This module never deletes anything; temporary entries
  expire by themselves. (So entries made by people are never touched.)
* The API key (ATLAS_PUBLIC_KEY / ATLAS_PRIVATE_KEY / ATLAS_PROJECT_ID) is a secret:
  it only lives in .env, is sent with HTTP digest auth (the private key itself never
  travels), and is masked in every message.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Literal
from urllib.parse import quote

import requests
from pydantic import BaseModel
from requests.auth import HTTPDigestAuth

from autotrade.log_redaction import redact_text, register_settings_secrets
from autotrade.timeutils import utc_now

logger = logging.getLogger(__name__)

ATLAS_API = "https://cloud.mongodb.com/api/atlas/v2"
ACCEPT = "application/vnd.atlas.2023-01-01+json"
TEMPORARY_DAYS = 7
ACTIVE_WAIT_SECONDS = 180.0
POLL_SECONDS = 10.0
REQUEST_TIMEOUT = 20.0
COMMENT_PREFIX = "autotrade auto"
COMMENT_MAX = 80  # Atlas limit for comments

Outcome = Literal["added", "already_present", "not_configured", "refused", "timeout", "bad_ip", "error"]


class AtlasApiError(RuntimeError):
    """Atlas answered with an error (message is redacted and safe to show)."""

    def __init__(self, status_code: int | None, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)


class AtlasAccessResult(BaseModel):
    outcome: Outcome
    ip: str | None = None
    reason: str = ""
    delete_after: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.outcome in ("added", "already_present")


def safe_ip_entry(ip: str | None) -> str:
    """The ONE address we may add, or ValueError. Never 0.0.0.0/0, a range or a private IP."""
    text = str(ip or "").strip()
    if not text or "/" in text:
        raise ValueError(f"not a single IP address: {text!r}")
    address = ipaddress.ip_address(text)  # raises ValueError for anything else
    if address.is_unspecified or not address.is_global:
        raise ValueError(f"{address} is not a public internet address")
    return str(address)


def entry_comment(host: str) -> str:
    return f"{COMMENT_PREFIX} {host}"[:COMMENT_MAX]


def missing_atlas_keys(settings: Any) -> list[str]:
    missing = []
    for name in ("atlas_public_key", "atlas_private_key", "atlas_project_id"):
        value = getattr(settings, name, None)
        raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
        if not str(raw or "").strip():
            missing.append(name.upper())
    return missing


class AtlasApi:
    """The three Atlas Administration API calls we need (project IP access list)."""

    def __init__(self, public_key: str, private_key: str, project_id: str,
                 http: Any = None, base_url: str = ATLAS_API, timeout: float = REQUEST_TIMEOUT) -> None:
        self.project_id = project_id
        self.auth = HTTPDigestAuth(public_key, private_key)  # Atlas requires digest auth
        self.http = http or requests.Session()
        self.base = f"{base_url}/groups/{quote(project_id, safe='')}/accessList"
        self.timeout = timeout

    @classmethod
    def from_settings(cls, settings: Any, **kwargs: Any) -> "AtlasApi":
        return cls(settings.atlas_public_key.get_secret_value().strip(),
                   settings.atlas_private_key.get_secret_value().strip(),
                   settings.atlas_project_id.get_secret_value().strip(), **kwargs)

    def _call(self, method: str, url: str, **kwargs: Any) -> Any:
        headers = {"Accept": ACCEPT}
        if "json" in kwargs:
            headers["Content-Type"] = ACCEPT
        try:
            response = self.http.request(method, url, auth=self.auth, headers=headers,
                                         timeout=self.timeout, **kwargs)
        except requests.RequestException as exc:
            raise AtlasApiError(None, f"Atlas API not reachable ({type(exc).__name__})") from None
        if response.status_code >= 400:
            raise AtlasApiError(response.status_code, describe_error(response))
        try:
            return response.json()
        except ValueError:
            return {}

    def list_entries(self) -> list[dict[str, Any]]:
        data = self._call("GET", self.base, params={"itemsPerPage": 500})
        return list(data.get("results") or [])

    def add_temporary(self, ip: str, comment: str, delete_after: datetime) -> None:
        entry = {"ipAddress": safe_ip_entry(ip), "comment": comment,
                 "deleteAfterDate": delete_after.strftime("%Y-%m-%dT%H:%M:%SZ")}
        self._call("POST", self.base, json=[entry])

    def entry_status(self, ip: str) -> str:
        data = self._call("GET", f"{self.base}/{quote(safe_ip_entry(ip), safe='')}/status")
        return str(data.get("STATUS") or "UNKNOWN").upper()


def describe_error(response: Any) -> str:
    """Short, redacted reason from an Atlas error answer (errorCode + detail)."""
    code = detail = ""
    try:
        body = response.json()
        code, detail = str(body.get("errorCode") or ""), str(body.get("detail") or body.get("reason") or "")
    except Exception:  # noqa: BLE001
        pass
    hint = ""
    if response.status_code == 401:
        hint = " - check ATLAS_PUBLIC_KEY / ATLAS_PRIVATE_KEY"
    elif response.status_code == 403 and "ACCESS_LIST" in code.upper():
        hint = (" - the organisation requires an API access list for this key; add this IP to the "
                "key's API access list, or switch that organisation setting off")
    elif response.status_code == 403:
        hint = " - the key needs the 'Project Network Access Manager' role on this project"
    elif response.status_code == 404:
        hint = " - check ATLAS_PROJECT_ID"
    text = f"Atlas refused (HTTP {response.status_code}{' ' + code if code else ''})" \
           f"{': ' + detail[:200] if detail else ''}{hint}"
    return redact_text(text)


def _listed(entries: list[dict[str, Any]], ip: str) -> dict[str, Any] | None:
    for entry in entries:
        if entry.get("ipAddress") == ip or entry.get("cidrBlock") in (ip, f"{ip}/32", f"{ip}/128"):
            return entry
    return None


def ensure_ip_access(settings: Any, ip: str | None, host: str | None = None,
                     api_factory: Callable[[Any], AtlasApi] = AtlasApi.from_settings,
                     clock: Callable[[], datetime] = utc_now, sleep: Callable[[float], None] = time.sleep,
                     wait_seconds: float = ACTIVE_WAIT_SECONDS, poll_seconds: float = POLL_SECONDS
                     ) -> AtlasAccessResult:
    """Make sure `ip` is on the Atlas project access list. Never raises."""
    register_settings_secrets(settings)  # Atlas keys / project id are masked in every message
    missing = missing_atlas_keys(settings)
    if missing:
        return AtlasAccessResult(outcome="not_configured", ip=ip,
                                 reason=f"automatic update is off: {', '.join(missing)} not set in .env")
    try:
        ip = safe_ip_entry(ip)
    except ValueError as exc:
        return AtlasAccessResult(outcome="bad_ip", ip=ip, reason=f"public IP unknown or unusable ({exc})")
    try:
        api = api_factory(settings)
        if _listed(api.list_entries(), ip) is not None:
            return AtlasAccessResult(outcome="already_present", ip=ip,
                                     reason="this IP is already on the Atlas access list")
        delete_after = clock() + timedelta(days=TEMPORARY_DAYS)
        api.add_temporary(ip, entry_comment(host or socket.gethostname() or "unknown"), delete_after)
        waited = 0.0
        while True:
            status = api.entry_status(ip)
            if status == "ACTIVE":
                return AtlasAccessResult(outcome="added", ip=ip, delete_after=delete_after,
                                         reason=f"added as a temporary entry (deleted by Atlas after "
                                                f"{TEMPORARY_DAYS} days)")
            if status == "FAILED":
                return AtlasAccessResult(outcome="error", ip=ip, reason="Atlas could not apply the new entry")
            if waited >= wait_seconds:
                return AtlasAccessResult(outcome="timeout", ip=ip, delete_after=delete_after,
                                         reason=f"entry added but still {status} after {int(wait_seconds)} s")
            sleep(poll_seconds)
            waited += poll_seconds
    except AtlasApiError as exc:
        outcome: Outcome = "refused" if exc.status_code is not None else "error"
        return AtlasAccessResult(outcome=outcome, ip=ip, reason=redact_text(str(exc)))
    except Exception as exc:  # noqa: BLE001 - never break check_setup
        return AtlasAccessResult(outcome="error", ip=ip, reason=redact_text(f"{type(exc).__name__}: {exc}")[:200])
