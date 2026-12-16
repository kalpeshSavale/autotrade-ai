"""The control panel's "Market Explainer" page: the market and the strategies in plain words.

READ ONLY and PAPER ONLY: no order buttons, no links, no settings. Data: panel/explainer_data.py,
rules: panel/explainer_rules.py, sentences in English and Hinglish: panel/explainer_text.py.
Refreshes every 15 seconds during market hours.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import streamlit as st

from autotrade.alerts.manager import track_label
from autotrade.panel.charts_page import _universe
from autotrade.panel.code_freshness import restart_hint, stale_modules
from autotrade.panel.device_routes import LANGUAGE, LANGUAGE_COOKIE, post_script
from autotrade.panel.explainer_data import CHECKLIST_TRACKS, Explanation, TrackView, explain
from autotrade.panel.explainer_rules import clock, met
from autotrade.panel.explainer_text import GLOSSARY, LANGUAGE_NAMES, Msg, say, word
from autotrade.panel.instrument_names import full_name
from autotrade.panel.login_page import cookie
from autotrade.panel.status import in_market_hours
from autotrade.timeutils import ist_today

REFRESH_SECONDS = 15
NIFTY = "NIFTY futures + options"
BIAS_BOX = {"up": st.success, "down": st.error, "none": st.info}


def choose_language() -> str:
    """The toggle; the choice is remembered on this device with a cookie."""
    names = list(LANGUAGE_NAMES)
    if "explainer_language" not in st.session_state:
        saved = cookie(LANGUAGE_COOKIE)
        st.session_state["explainer_language"] = saved if saved in names else "en"
        st.session_state["explainer_saved"] = st.session_state["explainer_language"]
    chosen = st.radio("Language", names, horizontal=True, key="explainer_language", format_func=LANGUAGE_NAMES.get,
                      label_visibility="collapsed")
    if chosen != st.session_state.get("explainer_saved"):
        st.session_state["explainer_saved"] = chosen
        st.html(post_script(LANGUAGE, {"language": chosen}), unsafe_allow_javascript=True)
    return chosen


def render(ctx: Any, safe: Any = str) -> None:
    st.header("Market Explainer")
    st.caption("PAPER TRADING ONLY · read only: this page can't place orders · rule-based text, no AI · times in IST")
    if ctx.repos is None:
        st.error(f"MongoDB not connected: {safe(ctx.db_error)}")
        return
    language = choose_language()
    now = ctx.now()
    today = ist_today(now)
    left, right = st.columns(2)
    chosen = left.selectbox("Market", [NIFTY, *_universe()], key="explainer_symbol")
    day = right.date_input("Date (IST)", value=today, max_value=today, key="explainer_day")
    if not isinstance(day, date):
        day = today

    @st.fragment(run_every=REFRESH_SECONDS if day == today and in_market_hours(now) else None)
    def body() -> None:
        try:
            show(explain(ctx.repos, ctx.settings, ctx.now(), day, None if chosen == NIFTY else chosen), language, safe)
        except Exception as exc:  # noqa: BLE001 - never break the panel
            stale = stale_modules()
            if stale:
                st.warning(restart_hint(stale))
            else:
                st.error(f"The explanation could not be built: {safe(exc)}")

    body()
    with st.expander(word("h_glossary", language)):
        for name, texts in GLOSSARY.items():
            st.markdown(f"**{name}** — {texts[1 if language == 'hi' else 0]}")


def show(data: Explanation, language: str, safe: Any = str) -> None:
    def text(message: Msg) -> str:
        return safe(say(message, language)).replace("$", "\\$")

    if data.symbol:
        st.markdown(f"**{word('signal_chart', language)}: {safe(full_name(data.symbol))}**")
    for name in dict.fromkeys(v.option for v in data.tracks if v.option):
        owners = ", ".join(v.track for v in data.tracks if v.option == name)
        st.markdown(f"**{word('option_label', language)}: {safe(name)}** ({owners})")
    show_honesty(data, language, text)
    for note in data.notes:
        st.warning(text(note))
    if data.candle is None:
        return
    st.subheader(word("h_now", language))
    st.caption(text(data.candle))
    st.markdown("\n".join(f"- {text(m)}" for m in data.snapshot))
    show_checklists(data, language, text)
    show_view(data, language, text)
    st.subheader(word("h_timeline", language))
    with st.container(height=420):
        for row in data.timeline:
            mark = "🔔 " if row.setup else ""
            st.markdown(f"{mark}**{clock(row.end)}** · {row.close:,.2f} · " + " · ".join(
                text(m) for m in row.messages))


def show_honesty(data: Explanation, language: str, text: Any) -> None:
    """Always visible, above everything else."""
    with st.container(border=True):
        st.markdown(f"**{word('h_honesty', language)}**")
        for track, messages in data.records.items():
            st.markdown(f"- **{track}**: " + " ".join(text(m) for m in messages))


def _side_text(view: TrackView, options: bool, language: str) -> str:
    if not options:
        return word("buy_side", language)
    return word("call_side" if view.side == "LONG" else "put_side", language)


def show_checklists(data: Explanation, language: str, text: Any) -> None:
    st.subheader(word("h_checklist", language))
    views = [v for v in data.tracks if v.track in CHECKLIST_TRACKS or not data.options]
    for column, view in zip(st.columns(len(views)), views):
        with column:
            also = " (+ c2, c3)" if view.track == CHECKLIST_TRACKS[0] else ""
            st.markdown(f"**{view.track}{also}** — {_side_text(view, data.options, language)}")
            if not view.checks:
                st.caption(word("warming_up", language))
                continue
            st.markdown("  \n".join(f"{'✓' if c.ok else '✗'} {text(c.text) if c.ok else '**' + text(c.text) + '**'}"
                                    for c in view.checks))
            st.caption(word("met", language, done=met(view.checks), total=len(view.checks)))


def show_view(data: Explanation, language: str, text: Any) -> None:
    st.subheader(word("h_view", language))
    reason = text(data.bias_reason) if data.bias_reason else ""
    BIAS_BOX[data.bias](f"**{word('bias_' + data.bias, language)}** — {reason}")
    if not data.options and data.bias == "down":
        st.caption(word("equity_long_only", language))
    for view in data.tracks:
        with st.container(border=True):
            st.markdown(f"**{track_label(view.track)}** ({view.track})")
            if view.setup:
                end = data.timeline[0].end
                st.markdown(f"🔔 {word('setup', language, time=clock(end), total=len(view.checks))} — "
                            f"{_side_text(view, data.options, language)}")
            else:
                st.markdown(word("no_setup", language, done=met(view.checks), total=len(view.checks)))
            for block in view.blocks:
                st.markdown(f":orange[{text(block)}]")
            if view.plan:
                st.markdown("\n".join(f"- {text(m)}" for m in view.plan))
