"""Remember this device: tokens, cookie routes, log out, wrong-password limit, the login page."""

from __future__ import annotations

import asyncio
import json
import logging
import stat
import sys
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.datastructures import Headers
from streamlit.testing.v1 import AppTest

from autotrade.config import Settings
from autotrade.db.repositories import Repositories
from autotrade.panel import auth, device_login, login_page
from autotrade.panel import context as panel_context
from autotrade.panel.device_login import COOKIE, DeviceLogins, Handover, WrongPasswordLimit, password_limit
from autotrade.panel.device_routes import FORGET, LANGUAGE, LANGUAGE_COOKIE, REMEMBER, ROUTES, post_script
from tests.conftest import FAKE_SECRETS
from tests.panel_fakes import make_context

ROOT = Path(__file__).resolve().parent.parent
APP = str(ROOT / "app" / "control_panel.py")
PASSWORD = "correct horse battery"


class Answer:
    def __init__(self, status: int, headers: Headers, content: bytes) -> None:
        self.status_code, self.headers, self.content = status, headers, content


class Web:
    """Calls the routes directly (no network, no extra package)."""

    def __init__(self, **headers: str) -> None:
        self.app, self.headers = Starlette(routes=ROUTES), headers

    def call(self, method: str, path: str, content: bytes, headers: dict[str, str]) -> Answer:
        sent: list[dict] = []
        names = {"host": "panel.test", **self.headers, **headers}
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
                 "raw_path": path.encode(), "query_string": b"", "scheme": "https", "root_path": "",
                 "server": ("panel.test", 443), "client": ("127.0.0.1", 1),
                 "headers": [(k.encode(), v.encode()) for k, v in names.items()]}

        async def receive() -> dict:
            return {"type": "http.request", "body": content, "more_body": False}

        async def send(message: dict) -> None:
            sent.append(message)

        asyncio.run(self.app(scope, receive, send))
        return Answer(sent[0]["status"], Headers(raw=sent[0]["headers"]),
                      b"".join(m.get("body", b"") for m in sent[1:]))

    def get(self, path: str) -> Answer:
        return self.call("GET", path, b"", {})

    def post(self, path: str, json_body: dict | None = None, content: bytes = b"",
             headers: dict[str, str] | None = None) -> Answer:
        return self.call("POST", path, json.dumps(json_body).encode() if json_body is not None else content,
                         headers or {})


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def logins(tmp_path, clock) -> DeviceLogins:
    return DeviceLogins(tmp_path / "config" / "panel_login.json", clock)


# ---------------------------------------------------------------- tokens

def test_token_is_valid_until_it_expires(logins, clock) -> None:
    token, device = logins.issue(PASSWORD, 30)
    assert logins.verify(token, PASSWORD) == device
    clock.now += 30 * 86_400 - 1
    assert logins.verify(token, PASSWORD) == device and logins.still_valid(device)
    clock.now += 1
    assert logins.verify(token, PASSWORD) is None and not logins.still_valid(device)


def test_changed_token_is_refused(logins) -> None:
    token, device = logins.issue(PASSWORD, 30)
    version, name, expires, signature = token.split(".")
    flipped = ("0" if signature[0] != "0" else "1") + signature[1:]
    for bad in (f"{version}.{name}.{int(expires) + 86_400}.{signature}", f"{version}.{'0' * 16}.{expires}.{signature}",
                f"{version}.{name}.{expires}.{flipped}", token + "0", token[:-1], "", None, 5, "v1...", "é" * 90,
                token.replace("v1", "v2")):
        assert logins.verify(bad, PASSWORD) is None


def test_token_of_another_installation_or_password_is_refused(logins, tmp_path, clock) -> None:
    token, _ = logins.issue(PASSWORD, 30)
    other = DeviceLogins(tmp_path / "other.json", clock)
    assert other.verify(token, PASSWORD) is None  # no secret at all
    other.issue(PASSWORD, 30)
    assert other.verify(token, PASSWORD) is None  # another secret
    assert logins.verify(token, "a new password") is None and logins.verify(token, "") is None


def test_logout_blocks_one_device_and_logout_all_blocks_every_device(logins, clock) -> None:
    phone, phone_id = logins.issue(PASSWORD, 30)
    laptop, laptop_id = logins.issue(PASSWORD, 30)
    generation = logins.generation()
    logins.revoke(phone_id)
    assert logins.verify(phone, PASSWORD) is None and not logins.still_valid(phone_id)
    assert logins.verify(laptop, PASSWORD) == laptop_id and logins.generation() == generation
    secret = json.loads(logins.path.read_text())["secret"]
    logins.revoke_all()
    assert logins.verify(laptop, PASSWORD) is None and logins.generation() != generation
    assert json.loads(logins.path.read_text())["secret"] != secret


def test_expired_logged_out_devices_are_forgotten(logins, clock) -> None:
    _, old = logins.issue(PASSWORD, 1)
    logins.revoke(old)
    clock.now += 2 * 86_400
    _, new = logins.issue(PASSWORD, 1)
    logins.revoke(new)
    assert list(json.loads(logins.path.read_text())["revoked"]) == [new.device_id]


@pytest.mark.parametrize("content", ["", "{", "[]", "{}", '{"secret": "00", "generation": "x", "revoked": {}}',
                                     '{"secret": "zz", "generation": "x", "revoked": {}}'])
def test_damaged_secret_file_means_nobody_is_remembered(logins, content) -> None:
    token, device = logins.issue(PASSWORD, 30)
    logins.path.write_text(content)
    assert logins.verify(token, PASSWORD) is None and not logins.still_valid(device)
    fresh, _ = logins.issue(PASSWORD, 30)  # and a new login repairs the file
    assert logins.verify(fresh, PASSWORD) is not None


def test_secret_file_is_private_random_and_outside_git(logins, tmp_path) -> None:
    logins.issue(PASSWORD, 30)
    first = json.loads(logins.path.read_text())["secret"]
    assert len(bytes.fromhex(first)) == 32 and not list(logins.path.parent.glob("*.tmp"))
    if sys.platform != "win32":
        assert stat.S_IMODE(logins.path.stat().st_mode) == 0o600
    assert device_login.LOGIN_FILE == ROOT / "config" / "panel_login.json"
    assert "config/panel_login.json*" in (ROOT / ".gitignore").read_text(encoding="utf-8").split()


def test_remember_days_setting() -> None:
    assert Settings(_env_file=None).panel_remember_days == 30
    for bad in (0, 91):
        with pytest.raises(ValueError):
            Settings(_env_file=None, panel_remember_days=bad)


# ---------------------------------------------------------------- one-time codes + cookie routes

def test_one_time_code_works_once_and_for_a_minute(clock) -> None:
    box = Handover(clock=clock)
    code = box.put("the-token", 60)
    assert box.waiting(code) and "the-token" not in repr(box)
    assert box.take(code) == ("the-token", 60)
    assert not box.waiting(code) and box.take(code) is None and box.take(None) is None
    late = box.put("t", 60)
    clock.now += 61
    assert not box.waiting(late) and box.take(late) is None


@pytest.fixture
def web() -> Web:
    return Web(**{"sec-fetch-site": "same-origin"})


def test_remember_route_sets_a_strict_http_only_cookie(web) -> None:
    code = device_login.HANDOVER.put("token-value", 2_592_000)
    answer = web.post(REMEMBER, json_body={"code": code})
    cookie = answer.headers["set-cookie"]
    assert answer.status_code == 204 and cookie.startswith(f"{COOKIE}=token-value;")
    for part in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=2592000"):
        assert part in cookie
    assert "Domain" not in cookie and answer.headers["cache-control"] == "no-store" and not answer.content
    assert web.post(REMEMBER, json_body={"code": code}).status_code == 403  # only once


def test_routes_refuse_other_sites_wrong_codes_and_junk(web) -> None:
    code = device_login.HANDOVER.put("token-value", 60)
    for headers in ({"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"}):
        for path, body in ((REMEMBER, {"code": code}), (FORGET, {}), (LANGUAGE, {"language": "hi"})):
            answer = web.post(path, json_body=body, headers=headers)
            assert answer.status_code == 403 and "set-cookie" not in answer.headers
    plain = Web()
    assert plain.post(FORGET).status_code == 403  # neither Sec-Fetch-Site nor Origin
    assert plain.post(FORGET, headers={"origin": "https://evil.test"}).status_code == 403
    assert plain.post(FORGET, headers={"origin": "https://panel.test"}).status_code == 204
    for junk in (b"", b"{", b"[1]", b'{"code": 5}', b'{"code": "guess"}', b"x" * 5000):
        assert web.post(REMEMBER, content=junk).status_code == 403
    assert web.get(REMEMBER).status_code == 405
    assert web.post(REMEMBER, json_body={"code": code}).status_code == 204  # the refused tries did not use it up


def test_forget_and_language_routes(web) -> None:
    gone = web.post(FORGET).headers["set-cookie"]
    assert gone.startswith(f'{COOKIE}="";') and "Max-Age=0" in gone and "Secure" in gone
    assert f"{LANGUAGE_COOKIE}=hi" in web.post(LANGUAGE, json_body={"language": "hi"}).headers["set-cookie"]
    assert web.post(LANGUAGE, json_body={"language": "xx"}).status_code == 403


def test_post_script_can_not_be_broken_out_of() -> None:
    assert post_script("/x", {"a": "</script><b>'\""}).count("</script>") == 1


def test_panel_server_has_only_the_cookie_routes() -> None:
    from scripts import run_control_panel as launcher  # noqa: PLC0415

    assert launcher.APP == ROOT / "app" / "panel_server.py"
    source = launcher.APP.read_text(encoding="utf-8")
    assert "control_panel.py" in source and "routes=ROUTES" in source
    assert [r.path for r in ROUTES] == ["/device/remember", "/device/forget", "/device/language"]


# ---------------------------------------------------------------- wrong passwords

def test_wrong_password_limit(clock) -> None:
    limit = WrongPasswordLimit(allowed=3, window=60, clock=clock)
    assert [limit.attempt() for _ in range(4)] == [True, True, True, False]
    assert limit.wait_seconds() == 60
    clock.now += 59.5
    assert limit.wait_seconds() == 1 and not limit.attempt()
    clock.now += 0.5
    assert limit.wait_seconds() == 0 and limit.attempt()
    limit.succeeded()
    assert [limit.attempt() for _ in range(3)] == [True, True, True]


# ---------------------------------------------------------------- the page

@pytest.fixture
def ctx(monkeypatch, tmp_path, db):
    monkeypatch.setattr(auth, "WRONG_PASSWORD_DELAY", 0.0)
    settings = Settings(_env_file=None, **FAKE_SECRETS, panel_password=PASSWORD)
    made = make_context(settings, Repositories.from_db(db), tmp_path / "logs")
    monkeypatch.setattr(panel_context, "get_context", lambda: made)
    return made


def use_cookie(monkeypatch, value: str | None) -> None:
    monkeypatch.setattr(login_page, "cookie", lambda name: value if name == COOKIE else None)


def opened(at: AppTest) -> bool:
    assert not at.exception, at.exception
    return len(at.sidebar.radio) == 1


def log_in(remember: bool = True, password: str = PASSWORD) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.text_input[0].input(password)
    at.checkbox[0].set_value(remember)
    return at.button[0].click().run()


def issued_token(at: AppTest) -> str | None:
    """What the browser would receive in its cookie."""
    code = at.session_state[login_page.CODE] if login_page.CODE in at.session_state else None
    handed = device_login.HANDOVER.take(code)
    return handed[0] if handed else None


def new_visit() -> AppTest:
    return AppTest.from_file(APP, default_timeout=60).run()


def test_remembered_device_skips_the_password(monkeypatch, ctx, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    at = log_in()
    assert opened(at)
    page = "".join(str(h.proto) for h in at.get("html"))
    token = issued_token(at)
    assert token and "/device/remember" in page and token not in page  # the page only has the one-time code
    assert not opened(new_visit())  # another browser
    use_cookie(monkeypatch, token)
    assert opened(new_visit())
    use_cookie(monkeypatch, token[:-1] + ("0" if token[-1] != "0" else "1"))
    assert not opened(new_visit())
    secret = json.loads(ctx.login_file.read_text())["secret"]
    events = str(list(ctx.repos.audit_log.collection.find()))
    for text in (caplog.text, events):
        assert token not in text and secret not in text and token.rsplit(".", 1)[1] not in text
    assert "panel_login" in events


def test_without_the_tick_the_device_is_not_remembered(ctx) -> None:
    at = log_in(remember=False)
    assert opened(at) and issued_token(at) is None


def test_log_out_this_device(monkeypatch, ctx) -> None:
    at = log_in()
    token = issued_token(at)
    use_cookie(monkeypatch, token)
    other = DeviceLogins(ctx.login_file).issue(PASSWORD, 30)[0]
    at.button(key="logout").click().run()
    assert not opened(at) and "/device/forget" in "".join(str(h.proto) for h in at.get("html"))
    assert not opened(at.run()) and not opened(new_visit())  # the old cookie is useless
    use_cookie(monkeypatch, other)
    assert opened(new_visit())


def test_log_out_all_devices_also_closes_open_pages(monkeypatch, ctx) -> None:
    phone, laptop, no_tick = log_in(), log_in(), log_in(remember=False)
    token = issued_token(phone)
    laptop.checkbox(key="logout_all_confirm").set_value(True).run()
    laptop.button(key="logout_all").click().run()
    assert not opened(laptop) and not opened(phone.run()) and not opened(no_tick.run())
    use_cookie(monkeypatch, token)
    assert not opened(new_visit())
    use_cookie(monkeypatch, None)
    assert opened(log_in())


def test_log_out_all_needs_the_confirmation(ctx) -> None:
    assert log_in().button(key="logout_all").disabled


def test_too_many_wrong_passwords_lock_the_form_but_not_remembered_devices(monkeypatch, ctx) -> None:
    token = DeviceLogins(ctx.login_file).issue(PASSWORD, 30)[0]
    for _ in range(5):
        assert not opened(log_in(password="wrong"))
    at = log_in()  # even the right password has to wait
    assert not opened(at) and "Too many wrong passwords" in at.error[0].value
    use_cookie(monkeypatch, token)
    assert opened(new_visit())
    use_cookie(monkeypatch, None)
    password_limit(ctx.login_file)._wrong.clear()  # noqa: SLF001 - 5 minutes later
    assert opened(log_in())
    events = [e["event"] for e in ctx.repos.audit_log.collection.find()]
    assert events.count("panel_login_locked") == 1


def test_login_works_when_the_secret_can_not_be_saved(monkeypatch, ctx) -> None:
    def refuse(*_args):
        raise PermissionError("read-only")

    monkeypatch.setattr(DeviceLogins, "_write", refuse)
    at = log_in()
    assert opened(at) and issued_token(at) is None and opened(at.run())


def test_remember_is_not_offered_over_plain_http(monkeypatch) -> None:
    class Context:
        url = ""

    monkeypatch.setattr(login_page.st, "context", Context)
    for url, ok in (("https://server.tailnet.ts.net/", True), ("http://127.0.0.1:8501/", True),
                    ("http://localhost:8501", True), ("http://100.64.1.2:8501/", False), (None, True)):
        Context.url = url
        assert login_page.can_remember() is ok
