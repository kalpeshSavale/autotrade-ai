"""MongoDB Atlas IP auto-update (autotrade/ops/atlas_access.py) with a FAKE Atlas API.

No network: FakeAtlas answers the HTTP calls the real Atlas Administration API would."""

from __future__ import annotations

from datetime import timedelta

import mongomock
import pytest
from pymongo.errors import ServerSelectionTimeoutError
from requests.auth import HTTPDigestAuth

from autotrade.alerts import daily_start as ds
from autotrade.config import Settings
from autotrade.timeutils import IST
from autotrade.log_redaction import redact_text, register_settings_secrets
from autotrade.ops import atlas_access as aa
from autotrade.setup_check import ATLAS_CHECK_NAME, MONGO_CHECK_NAME, CheckResult, check_mongo_with_atlas, redact
from tests.conftest import FAKE_SECRETS
from tests.live_fakes import ist
from tests.test_scripts import load_script

PUBLIC_KEY = "abcdwxyz"
PRIVATE_KEY = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
PROJECT_ID = "64f1a2b3c4d5e6f7a8b9c0d1"
IP = "49.36.10.20"  # any public-looking address (documentation ranges are refused)
NOW = ist(8, 55)
BASE = f"{aa.ATLAS_API}/groups/{PROJECT_ID}/accessList"


@pytest.fixture
def atlas_settings() -> Settings:
    return Settings(_env_file=None, **FAKE_SECRETS, atlas_public_key=PUBLIC_KEY,
                    atlas_private_key=PRIVATE_KEY, atlas_project_id=PROJECT_ID)


class Response:
    def __init__(self, status_code: int, body: dict) -> None:
        self.status_code, self.body = status_code, body

    def json(self) -> dict:
        return self.body


class FakeAtlas:
    """Records every request; answers like the Atlas API (v2 project access list)."""

    def __init__(self, entries: list[dict] | None = None, statuses: list[str] | None = None,
                 refuse: tuple[int, dict] | None = None) -> None:
        self.entries = list(entries or [])
        self.statuses = list(statuses or ["PENDING", "ACTIVE"])
        self.refuse = refuse
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs) -> Response:
        assert isinstance(kwargs["auth"], HTTPDigestAuth)  # Atlas requires digest auth
        assert kwargs["headers"]["Accept"] == aa.ACCEPT and kwargs["timeout"] > 0
        self.calls.append((method, url, kwargs))
        if self.refuse:
            return Response(*self.refuse)
        if method == "GET" and url == BASE:
            return Response(200, {"results": self.entries, "totalCount": len(self.entries)})
        if method == "POST" and url == BASE:
            self.entries += [{"ipAddress": e["ipAddress"], "cidrBlock": e["ipAddress"] + "/32", **e}
                             for e in kwargs["json"]]
            return Response(201, {"results": self.entries})
        if method == "GET" and url == f"{BASE}/{IP}/status":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return Response(200, {"STATUS": status})
        return Response(404, {"errorCode": "NOT_FOUND"})

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.calls]


def ensure(settings, fake: FakeAtlas, ip: str | None = IP, **kwargs):
    sleeps: list[float] = []
    result = aa.ensure_ip_access(settings, ip, host="laptop",
                                 api_factory=lambda s: aa.AtlasApi.from_settings(s, http=fake),
                                 clock=lambda: NOW, sleep=sleeps.append, **kwargs)
    return result, sleeps


# ---------------------------------------------------------------- the four main cases

def test_success_adds_one_temporary_entry_and_waits_until_active(atlas_settings) -> None:
    fake = FakeAtlas(statuses=["PENDING", "PENDING", "ACTIVE"])
    result, sleeps = ensure(atlas_settings, fake)
    assert result.outcome == "added" and result.ok and result.ip == IP
    posts = [kw["json"] for m, _, kw in fake.calls if m == "POST"]
    assert posts == [[{"ipAddress": IP, "comment": "autotrade auto laptop",
                       "deleteAfterDate": (NOW + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")}]]
    assert result.delete_after == NOW + timedelta(days=7)
    assert len(sleeps) == 2  # polled until ACTIVE


def test_already_present_adds_nothing(atlas_settings) -> None:
    fake = FakeAtlas(entries=[{"ipAddress": IP, "cidrBlock": f"{IP}/32", "comment": "added by hand"}])
    result, _ = ensure(atlas_settings, fake)
    assert result.outcome == "already_present" and result.ok
    assert fake.methods() == ["GET"]


def test_refused_because_the_org_requires_an_api_access_list(atlas_settings) -> None:
    fake = FakeAtlas(refuse=(403, {"errorCode": "ORG_REQUIRES_ACCESS_LIST",
                                   "detail": f"Org requires access list for key {PUBLIC_KEY}."}))
    result, _ = ensure(atlas_settings, fake)
    assert result.outcome == "refused" and not result.ok
    assert "HTTP 403 ORG_REQUIRES_ACCESS_LIST" in result.reason and "API access list" in result.reason
    assert PUBLIC_KEY not in result.reason  # redacted


@pytest.mark.parametrize("status, hint", [(401, "ATLAS_PUBLIC_KEY"), (403, "Project Network Access Manager"),
                                          (404, "ATLAS_PROJECT_ID")])
def test_refused_reasons_say_what_to_fix(atlas_settings, status, hint) -> None:
    result, _ = ensure(atlas_settings, FakeAtlas(refuse=(status, {"detail": "nope"})))
    assert result.outcome == "refused" and hint in result.reason


def test_missing_keys_change_nothing(settings) -> None:
    result, _ = ensure(settings, FakeAtlas(refuse=(500, {})))  # would fail if called
    assert result.outcome == "not_configured"
    assert "ATLAS_PUBLIC_KEY, ATLAS_PRIVATE_KEY, ATLAS_PROJECT_ID" in result.reason


def test_timeout_after_three_minutes(atlas_settings) -> None:
    result, sleeps = ensure(atlas_settings, FakeAtlas(statuses=["PENDING"]))
    assert result.outcome == "timeout" and sum(sleeps) == pytest.approx(aa.ACTIVE_WAIT_SECONDS)


def test_atlas_unreachable_is_an_error_not_a_crash(atlas_settings) -> None:
    import requests

    class Down:
        def request(self, *a, **k):
            raise requests.ConnectionError(f"cannot reach {BASE}")
    result = aa.ensure_ip_access(atlas_settings, IP, host="laptop",
                                 api_factory=lambda s: aa.AtlasApi.from_settings(s, http=Down()))
    assert result.outcome == "error" and PROJECT_ID not in result.reason


# ---------------------------------------------------------------- never 0.0.0.0/0, never delete

@pytest.mark.parametrize("bad", ["0.0.0.0", "0.0.0.0/0", "::", "::/0", "10.1.2.3", "192.168.1.9", "127.0.0.1",
                                 "100.64.1.1", f"{IP}/24", "", None, "not-an-ip"])
def test_never_adds_anything_but_one_public_ip(atlas_settings, bad) -> None:
    with pytest.raises(ValueError):
        aa.safe_ip_entry(bad)
    fake = FakeAtlas()
    result, _ = ensure(atlas_settings, fake, ip=bad)
    assert result.outcome == "bad_ip" and fake.calls == []


def test_api_object_refuses_0000_even_when_called_directly(atlas_settings) -> None:
    api = aa.AtlasApi.from_settings(atlas_settings, http=FakeAtlas())
    for bad in ("0.0.0.0/0", "0.0.0.0"):
        with pytest.raises(ValueError):
            api.add_temporary(bad, "x", NOW)


def test_never_deletes_anything(atlas_settings) -> None:
    others = [{"ipAddress": "198.51.100.7", "cidrBlock": "198.51.100.7/32", "comment": "office"},
              {"ipAddress": "198.51.100.8", "cidrBlock": "198.51.100.8/32", "comment": "autotrade auto laptop"}]
    fake = FakeAtlas(entries=others)
    ensure(atlas_settings, fake)
    assert "DELETE" not in fake.methods() and not hasattr(aa.AtlasApi, "delete")
    assert all(e in fake.entries for e in others)


# ---------------------------------------------------------------- secrets stay secret

def test_atlas_keys_are_redacted_everywhere(atlas_settings) -> None:
    text = f"key {PUBLIC_KEY} private {PRIVATE_KEY} project {PROJECT_ID}"
    assert PRIVATE_KEY not in redact(text, atlas_settings) and PUBLIC_KEY not in redact(text, atlas_settings)
    assert PROJECT_ID not in redact(text, atlas_settings)
    register_settings_secrets(atlas_settings)
    cleaned = redact_text(text)
    assert PUBLIC_KEY not in cleaned and PRIVATE_KEY not in cleaned and PROJECT_ID not in cleaned
    shown = repr(atlas_settings) + str(atlas_settings.model_dump())
    assert PRIVATE_KEY not in shown and PUBLIC_KEY not in shown and PROJECT_ID not in shown


def test_atlas_keys_are_never_read_from_settings_json(tmp_path, monkeypatch) -> None:
    import json

    import autotrade.config
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"atlas_private_key": "from-json-file"}), encoding="utf-8")
    monkeypatch.setattr(autotrade.config, "SETTINGS_FILE", path)
    assert Settings(_env_file=None).atlas_private_key is None


# ---------------------------------------------------------------- check_setup flow

class FlakyMongo:
    """MongoDB that is unreachable until `opens_after` connection attempts."""

    def __init__(self, opens_after: int) -> None:
        self.attempts, self.opens_after = 0, opens_after

    def __call__(self, uri, **options):
        self.attempts += 1
        if self.attempts <= self.opens_after:
            raise ServerSelectionTimeoutError("IP not on the access list")
        client = mongomock.MongoClient(tz_aware=True)
        client.admin.command = lambda name: {"ok": 1}
        return client


def mongo_rows(results):
    return {r.name: r for r in results if r.name in (MONGO_CHECK_NAME, ATLAS_CHECK_NAME)}


def _only_mongo(settings, mongo, fix, ip_lookup):
    return check_mongo_with_atlas(settings, mongo, fix, ip_lookup, sleep=lambda s: None)


def test_check_setup_adds_ip_then_mongodb_passes(atlas_settings) -> None:
    mongo = FlakyMongo(opens_after=1)
    seen_ip = []
    fix = lambda s, ip: (seen_ip.append(ip), ensure(s, FakeAtlas())[0])[1]  # noqa: E731
    rows = mongo_rows(_only_mongo(atlas_settings, mongo, fix, lambda: IP))
    assert seen_ip == [IP]
    assert rows[ATLAS_CHECK_NAME].status == "PASS" and "added automatically" in rows[ATLAS_CHECK_NAME].detail
    assert rows[MONGO_CHECK_NAME].status == "PASS"


def test_check_setup_does_not_touch_atlas_when_mongodb_works(atlas_settings) -> None:
    rows = _only_mongo(atlas_settings, FlakyMongo(0), lambda s, ip: pytest.fail("no Atlas call"), lambda: IP)
    assert [r.name for r in rows] == [MONGO_CHECK_NAME] and rows[0].status == "PASS"


def test_check_setup_fallback_keeps_the_old_alert_with_the_reason(settings) -> None:
    rows = _only_mongo(settings, FlakyMongo(99), lambda s, ip: aa.ensure_ip_access(s, ip), lambda: IP)
    assert mongo_rows(rows)[MONGO_CHECK_NAME].status == "FAIL"
    text = ds.failed_checks_message(rows, ip_lookup=lambda: IP)
    assert ds.ATLAS_ACTION in text and f"Current public IP: {IP}" in text
    assert "Automatic Atlas update" in text and "ATLAS_PUBLIC_KEY" in text


def test_check_setup_script_sends_ip_added_message(monkeypatch, capsys, atlas_settings) -> None:
    script = load_script("check_setup")
    sent: list[str] = []
    monkeypatch.setattr(script, "send_now", lambda s, text: sent.append(text) or True)
    added = aa.AtlasAccessResult(outcome="added", ip=IP, delete_after=NOW + timedelta(days=7), reason="added")

    def fake_checks(atlas_fix, ip_lookup):
        ip_lookup_value = ip_lookup()
        atlas_fix(atlas_settings, ip_lookup_value)
        return [CheckResult(name=MONGO_CHECK_NAME, status="PASS")]

    monkeypatch.setattr(script, "run_checks", fake_checks)
    step = script.AtlasStep(ensure=lambda s, ip, host: added, ip_lookup=lambda: IP)
    assert script.main([], atlas=step) == 0
    assert len(sent) == 1 and IP in sent[0] and "added to Network Access automatically" in sent[0]
    assert (NOW + timedelta(days=7)).astimezone(IST).strftime("%d %b %Y") in sent[0] and PRIVATE_KEY not in sent[0]
    assert "IP-added message sent" in capsys.readouterr().out
