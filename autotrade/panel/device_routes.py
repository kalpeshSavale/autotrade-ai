"""The three tiny web addresses that set or clear the panel's cookies (used by app/panel_server.py).

Why not set the cookie with JavaScript? Safari on the iPhone deletes such cookies after
7 days. A cookie set by the server lasts the full time and can be HttpOnly (no script can read it).

    POST /device/remember   {"code": "<one-time code>"} -> sets the login cookie
    POST /device/forget                                 -> deletes the login cookie
    POST /device/language   {"language": "en"}          -> remembers the Market Explainer language

They change nothing else: no settings, no bot control, no trading. Requests from other web
sites are refused. Nothing here is logged.
"""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from autotrade.panel.device_login import COOKIE, HANDOVER

LANGUAGE_COOKIE = "autotrade_language"
LANGUAGES = ("en", "hi")
REMEMBER, FORGET, LANGUAGE = "/device/remember", "/device/forget", "/device/language"
MAX_BODY = 1_000
YEAR = 365 * 86_400


def _from_this_site(request: Request) -> bool:
    """Browsers send Sec-Fetch-Site (or at least Origin) with every POST."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    origin = request.headers.get("origin", "")
    return origin.split("://")[-1] == request.headers.get("host", "")


async def _body(request: Request) -> dict[str, Any]:
    raw = b""
    async for part in request.stream():
        raw += part
        if len(raw) > MAX_BODY:
            return {}
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _answer(status: int) -> Response:
    return Response(status_code=status, headers={"Cache-Control": "no-store"})


async def remember(request: Request) -> Response:
    if not _from_this_site(request):
        return _answer(403)
    handed = HANDOVER.take((await _body(request)).get("code"))
    if handed is None:
        return _answer(403)
    token, max_age = handed
    answer = _answer(204)
    answer.set_cookie(COOKIE, token, max_age=max_age, path="/", secure=True, httponly=True, samesite="strict")
    return answer


async def forget(request: Request) -> Response:
    if not _from_this_site(request):
        return _answer(403)
    answer = _answer(204)
    answer.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return answer


async def language(request: Request) -> Response:
    chosen = (await _body(request)).get("language")
    if not _from_this_site(request) or chosen not in LANGUAGES:
        return _answer(403)
    answer = _answer(204)
    answer.set_cookie(LANGUAGE_COOKIE, chosen, max_age=YEAR, path="/", httponly=True, samesite="strict")
    return answer


ROUTES = [Route(REMEMBER, remember, methods=["POST"]), Route(FORGET, forget, methods=["POST"]),
          Route(LANGUAGE, language, methods=["POST"])]


def post_script(path: str, data: dict[str, str] | None = None) -> str:
    """The HTML that makes the visitor's browser call one of the addresses above (st.html)."""
    body = json.dumps(json.dumps(data or {})).replace("<", "\\u003c")
    return (f"<script>fetch({json.dumps(path)}, {{method: 'POST', credentials: 'same-origin', "
            f"body: {body}}}).catch(() => {{}});</script>")
