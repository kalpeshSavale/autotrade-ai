"""The control panel's login: password, "remember this device" and log out.

The phone closes the connection when the app is minimised, and the next visit is a new
Streamlit session. A remembered device then shows its cookie (panel/device_login.py) and
is let in without the password. An open page checks every few seconds that it was not
logged out somewhere else.
"""

from __future__ import annotations

import time
from typing import Any, Callable

import streamlit as st

from autotrade.panel import auth
from autotrade.panel.device_login import COOKIE, HANDOVER, DeviceLogins, Device, password_limit
from autotrade.panel.device_routes import FORGET, REMEMBER, post_script

CHECK_SECONDS = 15
AUTHED, GENERATION, DEVICE = "panel_authed", "panel_generation", "panel_device"
CODE, LOGGED_OUT, MESSAGE = "panel_cookie_code", "panel_logged_out", "panel_login_message"
Audit = Callable[..., None]


def cookie(name: str) -> str | None:
    try:
        return st.context.cookies.get(name)
    except Exception:  # noqa: BLE001 - no browser (tests)
        return None


def can_remember() -> bool:
    """A Secure cookie only works over HTTPS (tailscale serve) or on this computer itself."""
    try:
        url = st.context.url
    except Exception:  # noqa: BLE001
        url = None
    if not url:
        return True
    host = url.split("://")[-1].split("/")[0].rsplit(":", 1)[0]
    return url.startswith("https://") or host in ("localhost", "127.0.0.1")


def _enter(logins: DeviceLogins, device: Device | None) -> None:
    try:
        generation = logins.generation()
    except OSError:  # config folder not writable: the password login still works
        generation = None
    st.session_state.update({AUTHED: True, GENERATION: generation, DEVICE: device})
    st.session_state.pop(LOGGED_OUT, None)


def _leave(message: str) -> None:
    for key in list(st.session_state):  # also forget what the pages had remembered
        del st.session_state[key]
    st.session_state.update({LOGGED_OUT: True, MESSAGE: message})


def _still_in(logins: DeviceLogins) -> bool:
    if not st.session_state.get(AUTHED):
        return False
    generation, device = st.session_state.get(GENERATION), st.session_state.get(DEVICE)
    try:
        if generation is not None and generation != logins.generation():
            return False
    except OSError:
        return False
    return device is None or logins.still_valid(device)


def gate(ctx: Any, audit: Audit) -> bool:
    """True = show the pages. False = the login form was shown instead."""
    settings = ctx.settings
    if not auth.password_required(settings):
        return True
    logins = DeviceLogins(ctx.login_file)
    if st.session_state.get(AUTHED):
        if _still_in(logins):
            _send_cookie()
            return True
        _leave("This device was logged out.")
    elif not st.session_state.get(LOGGED_OUT):  # after "Log out" the old cookie is still in this session
        device = logins.verify(cookie(COOKIE), auth.configured_text(settings.panel_password))
        if device is not None:
            _enter(logins, device)
            return True
    _login_form(ctx, logins, audit)
    return False


def _send_cookie() -> None:
    """Right after the login: let the browser fetch its cookie with the one-time code."""
    code = st.session_state.get(CODE)
    if code and HANDOVER.waiting(code):
        st.html(post_script(REMEMBER, {"code": code}), unsafe_allow_javascript=True)
    else:
        st.session_state.pop(CODE, None)


def _login_form(ctx: Any, logins: DeviceLogins, audit: Audit) -> None:
    settings, limit = ctx.settings, password_limit(ctx.login_file)
    st.title("AutoTrade AI — control panel")
    if st.session_state.get(LOGGED_OUT):
        st.info(st.session_state.get(MESSAGE) or "Logged out.")
        st.html(post_script(FORGET), unsafe_allow_javascript=True)
    days = settings.panel_remember_days
    with st.form("login"):
        given = st.text_input("Password", type="password")
        if can_remember():
            remember = st.checkbox(f"Remember this device for {days} days", value=True)
        else:
            remember = False
            st.caption("\"Remember this device\" needs the https:// address (tailscale serve).")
        submitted = st.form_submit_button("Open")
    if not submitted:
        return
    if not limit.attempt():
        st.error(f"Too many wrong passwords. Try again in {limit.wait_seconds()} seconds.")
        return
    if not auth.verify_password(given, settings.panel_password):
        time.sleep(auth.WRONG_PASSWORD_DELAY)  # slows down guessing
        st.error("Wrong password.")
        if limit.wait_seconds():
            audit(ctx, "panel_login_locked", wrong_passwords=limit.allowed, seconds=int(limit.window))
        return
    limit.succeeded()
    device = None
    if remember:
        try:
            token, device = logins.issue(auth.configured_text(settings.panel_password), days)
            st.session_state[CODE] = HANDOVER.put(token, days * 86_400)
        except OSError:
            device = None  # can't save the secret: this visit works, the device is not remembered
    _enter(logins, device)
    audit(ctx, "panel_login", remembered=device is not None, days=days if device else 0)
    st.rerun()


def logout_box(ctx: Any, audit: Audit) -> None:
    """Sidebar: "Log out" and "Log out all devices"."""
    if not auth.password_required(ctx.settings):
        return
    logins = DeviceLogins(ctx.login_file)

    @st.fragment(run_every=CHECK_SECONDS)
    def watch() -> None:
        if not _still_in(logins):
            st.rerun()  # the whole page: gate() shows the login form

    with st.sidebar:
        watch()
        with st.expander("Log out"):
            if st.button("Log out this device", key="logout"):
                _do_logout(ctx, audit, logins, everywhere=False)
            sure = st.checkbox("Yes, log out every device", key="logout_all_confirm")
            if st.button("Log out all devices", disabled=not sure, key="logout_all"):
                _do_logout(ctx, audit, logins, everywhere=True)


def _do_logout(ctx: Any, audit: Audit, logins: DeviceLogins, everywhere: bool) -> None:
    device = st.session_state.get(DEVICE)
    try:
        if everywhere:
            logins.revoke_all()
        elif device is not None:
            logins.revoke(device)
    except OSError:
        st.error("Could not save the log-out (is the config folder writable?). Please try again.")
        return
    audit(ctx, "panel_logout", all_devices=everywhere)
    _leave("All devices are logged out." if everywhere else "Logged out.")
    st.rerun()
