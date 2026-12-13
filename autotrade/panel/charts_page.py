"""The control panel's Charts page (READ ONLY: no trading actions, no writes).

Pick a track, a date and a symbol (equity) or option contract (options); or click
a row of "Trades today" to open its chart. During market hours the page refreshes
every 15 s (live mode): open positions show their current stop-loss / target and
unrealised P&L. All data comes from panel/chart_data.py; the figure from
panel/chart_figure.py.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import streamlit as st

from autotrade.panel.chart_data import (FUTURES_PLACEHOLDER, NO_DATA, TIMEFRAMES, TRACKS, TradeRow, build_chart,
                                        day_activity, equity_symbols, futures_symbol, has_interval, is_options,
                                        option_symbols, trade_rows)
from autotrade.panel.code_freshness import restart_hint, stale_modules
from autotrade.panel.chart_figure import CONFIG, build_figure
from autotrade.panel.status import in_market_hours
from autotrade.timeutils import ist_today

REFRESH_SECONDS = 15
NO_CONTRACT = "(no option contract)"


def _universe() -> list[str]:
    try:
        from autotrade.data.nifty50 import load_nifty50_symbols
        return load_nifty50_symbols()
    except Exception:  # noqa: BLE001 - the list is only a convenience for the selector
        return []


def _apply_clicked_row(rows: list[TradeRow], selected: list[int], key: str) -> None:
    """A clicked row selects its symbol ONCE (the selector can still be changed by hand)."""
    if not selected:
        return
    row = rows[selected[0]]
    if st.session_state.get("chart_clicked") != (key, row.key):
        st.session_state["chart_clicked"] = (key, row.key)
        st.session_state["chart_symbol"] = row.symbol


def _choose(label: str, choices: list[str], key: str) -> str | None:
    if not choices:
        return None
    if st.session_state.get(key) not in choices:
        st.session_state[key] = choices[0]
    return st.selectbox(label, choices, key=key)


def render(ctx: Any, safe: Any = str) -> None:
    st.header("Charts")
    st.caption("Read only · PAPER TRADING ONLY · times in IST · signals use the strategy's 5-min candles")
    if ctx.repos is None:
        st.error(f"MongoDB not connected: {safe(ctx.db_error)}")
        return
    now = ctx.now()
    today = ist_today(now)
    col1, col2 = st.columns(2)
    track = col1.selectbox("Track", TRACKS, key="chart_track")
    day = col2.date_input("Date (IST)", value=today, max_value=today, key="chart_day")
    if not isinstance(day, date):
        day = today
    market_open = day == today and in_market_hours(now)
    live = st.toggle(f"Live (refresh every {REFRESH_SECONDS} s)", value=market_open, disabled=not market_open,
                     key="chart_live", help="Only during market hours, for today.")

    @st.fragment(run_every=REFRESH_SECONDS if live and market_open else None)
    def chart() -> None:
        try:
            _chart_body(ctx, track, day, today, safe)
        except Exception as exc:  # noqa: BLE001 - a chart problem must never break the panel
            stale = stale_modules()
            if stale:  # old code still in memory (see panel/code_freshness.py)
                st.warning(restart_hint(stale))
            else:
                st.error(f"Chart could not be built: {safe(exc)}")

    chart()


def _chart_body(ctx: Any, track: str, day: date, today: date, safe: Any) -> None:
    repos = ctx.repos
    activity = day_activity(repos, track, day)
    rows = trade_rows(activity)
    st.subheader("Trades today" if day == today else f"Trades on {day:%d %b %Y}")
    table_key = f"{track}|{day}"
    if rows:
        event = st.dataframe(pd.DataFrame([r.as_dict() for r in rows]), hide_index=True, on_select="rerun",
                             selection_mode="single-row", key=f"chart_rows|{table_key}")
        _apply_clicked_row(rows, list(getattr(getattr(event, "selection", None), "rows", []) or []), table_key)
        st.caption("Tap a row to open its chart.")
    else:
        st.caption("No trades for this track on this day.")

    options = is_options(track)
    if options:
        symbol = futures_symbol(repos, activity)
        if symbol is None:
            st.caption("The NIFTY futures contract of this day is not known (no options signal and no "
                       "trader heartbeat): the futures panel stays empty.")
            symbol = FUTURES_PLACEHOLDER
        contracts = option_symbols(activity) or [NO_CONTRACT]
        chosen = _choose("Option contract", contracts, "chart_symbol")
        option_symbol = None if chosen in (None, NO_CONTRACT) else chosen
        frames = ["5-min"]
        if option_symbol and has_interval(repos, option_symbol, day, TIMEFRAMES["1-min"]):
            frames.append("1-min")
        frame = st.radio("Premium timeframe", frames, horizontal=True, key="chart_frame") if len(frames) > 1 \
            else frames[0]
    else:
        symbol = _choose("Symbol", equity_symbols(activity, _universe()), "chart_symbol")
        option_symbol, frame = None, "5-min"
        if symbol is None:
            st.info("No symbols to show.")
            return
    data = build_chart(repos, ctx.settings, track, symbol, day, interval=TIMEFRAMES[frame],
                       option_symbol=option_symbol, activity=activity, now=ctx.now())
    for name, pnl in data.open_pnl.items():
        text = "unknown (no price yet)" if pnl is None else f"Rs {pnl:,.2f}"
        st.info(f"OPEN {safe(name)}: unrealised P&L {text} (before exit charges). Current stop / target "
                "are drawn on the chart.")
    if data.no_data:
        st.info(NO_DATA + " Candles, signals and trades appear here once the trader has recorded them.")
        return
    for note in data.notes:
        st.caption(safe(note))
    st.plotly_chart(build_figure(data), config=CONFIG, key=f"chart|{table_key}|{symbol}|{option_symbol}")
