"""ChartData (panel/chart_data.py) -> one Plotly figure, broker-app style.

Equity:   price (candles, EMA 9, EMA 21, VWAP, markers, SL/target) | volume | RSI
Options:  NIFTY futures (signal source) | option premium | futures volume | futures RSI

Every panel title names the instrument, exchange, timeframe and date. The price axis is on the
right; the selected trade's entry, stop, target and exit have a price tag there. The chart opens
zoomed to the selected trade (zoom "30m", "1h" or "Day"). A fill outside its candle's high-low
range gets a red ring and a red note (panel/chart_trades.py).

All panels share ONE time axis, so zooming or panning one moves the others (the
"linked charts"). Times are shown in IST. Plotly's JavaScript comes from the
local Python package (Streamlit bundles it): no external CDN.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from autotrade.panel.chart_data import ChartData, Line, Marker
from autotrade.panel.chart_tags import Tag, price_range, spread
from autotrade.panel.chart_trades import OUTSIDE, stretched, visible_window
from autotrade.panel.instrument_names import full_name
from autotrade.timeutils import IST, ensure_utc

UP, DOWN = "#16a34a", "#dc2626"
MARKER_STYLE: dict[str, dict[str, Any]] = {
    "SIGNAL": {"color": "#2563eb", "size": 13, "name": "Signal"},
    "SKIPPED": {"color": "#9ca3af", "size": 11, "name": "Skipped signal"},
    "ENTRY": {"color": "#16a34a", "size": 15, "name": "Entry", "symbol": "triangle-right"},
    "EXIT": {"color": "#111827", "size": 14, "name": "Exit", "symbol": "x"},
}
LINE_STYLE: dict[str, dict[str, Any]] = {
    "ENTRY": {"color": "#2563eb", "dash": "solid", "name": "Entry price"},
    "EXIT": {"color": "#7c3aed", "dash": "dot", "name": "Exit price"},
    "STOP": {"color": DOWN, "dash": "dash", "name": "Stop-loss"},
    "TARGET": {"color": UP, "dash": "dash", "name": "Target"},
    "STOP_STEPS": {"color": DOWN, "dash": "solid", "name": "Stop (stepped)"},
    "FUTURES_STOP": {"color": "#ea580c", "dash": "dot", "name": "Futures ATR stop"},
    "CANDLE_STOP": {"color": "#92400e", "dash": "dot", "name": "Signal-candle stop"},
}
CONFIG = {"displaylogo": False, "scrollZoom": True, "responsive": True,
          "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"]}
AXIS_WIDTH = 66  # pixels for the prices at the right
TIMEFRAME_NAMES = {"FIVE_MINUTE": "5 min", "ONE_MINUTE": "1 min"}


def ist(values: Any) -> Any:
    """UTC -> IST wall time without the zone (Plotly shows it as written)."""
    if isinstance(values, pd.Series):
        return pd.to_datetime(values, utc=True).dt.tz_convert(IST).dt.tz_localize(None)
    return ensure_utc(values).astimezone(IST).replace(tzinfo=None)


def panel_titles(data: ChartData) -> tuple[str, str]:
    """("NIFTY 29 DEC FUT · NFO · 5 min · 15 Dec (signal source)", "NIFTY 22 DEC 25950 PE · NFO · ...")."""
    day = f"{data.day.day} {data.day:%b}"
    first = f"{full_name(data.symbol)} · 5 min · {day}"
    if not data.is_options:
        return first, ""
    second = full_name(data.option_symbol) if data.option_symbol else "Option premium"
    return f"{first} (signal source)", f"{second} · {TIMEFRAME_NAMES.get(data.interval, '5 min')} · {day}"


def build_figure(data: ChartData, height: int | None = None, zoom: str = "Day", focus: str | None = None,
                 legend: bool = True) -> go.Figure:
    """`focus`: key of the selected trade (default: the latest one on this chart)."""
    options = data.is_options
    focus = data.focus(focus)
    price_title, premium_title = panel_titles(data)
    if options:
        rows, heights = 4, [0.36, 0.30, 0.14, 0.20]
        titles = (price_title, premium_title, "Volume", "RSI")
    else:
        rows, heights = 3, [0.60, 0.17, 0.23]
        titles = (price_title, "Volume", "RSI")
    fig = make_subplots(rows=rows, cols=1, shared_xaxes=True, vertical_spacing=0.03, row_heights=heights,
                        subplot_titles=titles)
    panel_row = {"price": 1, "premium": 2}
    volume_row, rsi_row = (3, 4) if options else (2, 3)
    c = data.candles
    if not c.empty:
        x = ist(c["timestamp"])
        fig.add_trace(go.Candlestick(x=x, open=c["open"], high=c["high"], low=c["low"], close=c["close"],
                                     name="Price", increasing_line_color=UP, decreasing_line_color=DOWN,
                                     showlegend=False), row=1, col=1)
        for column, name, color, dash in (("ema_fast", "EMA 9", "#f59e0b", "solid"),
                                          ("ema_slow", "EMA 21", "#3b82f6", "solid"),
                                          ("vwap", "VWAP", "#7c3aed", "dash")):
            fig.add_trace(go.Scatter(x=x, y=c[column], name=name, mode="lines",
                                     line={"color": color, "width": 1.4, "dash": dash}), row=1, col=1)
        colors = [UP if cl >= op else DOWN for op, cl in zip(c["open"], c["close"])]
        fig.add_trace(go.Bar(x=x, y=c["volume"], name="Volume", marker_color=colors, opacity=0.6,
                             showlegend=False), row=volume_row, col=1)
        fig.add_trace(go.Scatter(x=x, y=c["volume_threshold"], name=f"{data.volume_multiplier:g}x avg volume",
                                 mode="lines", line={"color": "#6b7280", "width": 1.2, "dash": "dot"}),
                      row=volume_row, col=1)
        fig.add_trace(go.Scatter(x=x, y=c["rsi"], name="RSI", mode="lines", line={"color": "#0f766e", "width": 1.4},
                                 showlegend=False), row=rsi_row, col=1)
    low, high = data.rsi_band
    fig.add_hrect(y0=low, y1=high, fillcolor=UP, opacity=0.12, line_width=0, row=rsi_row, col=1)
    if data.rsi_band_short is not None:
        fig.add_hrect(y0=data.rsi_band_short[0], y1=data.rsi_band_short[1], fillcolor=DOWN, opacity=0.08,
                      line_width=0, row=rsi_row, col=1)
    fig.update_yaxes(range=[0, 100], row=rsi_row, col=1)

    if options and data.premium is not None and not data.premium.empty:
        p = data.premium
        fig.add_trace(go.Candlestick(x=ist(p["timestamp"]), open=p["open"], high=p["high"], low=p["low"],
                                     close=p["close"], name="Premium", increasing_line_color=UP,
                                     decreasing_line_color=DOWN, showlegend=False), row=2, col=1)

    shown: set[str] = set()
    for line in data.lines:
        _add_line(fig, line, panel_row[line.panel], shown, faded=line.key != focus)
    for kind in MARKER_STYLE:
        for panel, row in panel_row.items():
            _add_markers(fig, [m for m in data.markers if m.kind == kind and m.panel == panel], kind, row, shown)

    height = height or (900 if options else 720)
    fig.update_layout(
        height=height, margin={"l": 8, "r": AXIS_WIDTH, "t": 36, "b": 24}, showlegend=legend,
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0, "font": {"size": 10}},
        hovermode="closest", dragmode="pan", template="plotly_white",
        uirevision=f"{data.track}|{data.symbol}|{data.option_symbol}|{data.day}|{data.interval}|{zoom}|{focus}",
    )
    fig.update_annotations(font_size=12, x=0, xanchor="left")  # the panel titles
    fig.update_yaxes(side="right")
    for row in (1, 2) if options else (1,):
        fig.update_yaxes(tickformat=".2~f", row=row, col=1)  # 25980, not 25.98k
    start, end = data.trade_times.get(focus or "", (None, None))
    signals = [m.at for m in data.markers if m.kind in ("SIGNAL", "SKIPPED")]
    window = visible_window(zoom, start, end, data.candles, signals[-1] if signals else None, data.day)
    fig.update_xaxes(rangeslider_visible=False, range=[ist(window[0]), ist(window[1])], tickformat="%H:%M")
    for panel, row in panel_row.items():
        if row == 1 or options:
            _add_tags(fig, data, panel, row, window, focus, height)
    _volume_range(fig, data, window, volume_row)
    return fig


def _volume_range(fig: go.Figure, data: ChartData, window: tuple[datetime, datetime], row: int) -> None:
    c = data.candles
    if c.empty:
        return
    seen = c[(c["timestamp"] >= window[0]) & (c["timestamp"] <= window[1])]
    top = float(seen[["volume", "volume_threshold"]].max().max()) if not seen.empty else 0.0
    if top > 0:
        fig.update_yaxes(range=[0, top * 1.1], row=row, col=1)


def _add_tags(fig: go.Figure, data: ChartData, panel: str, row: int, window: tuple[datetime, datetime],
              focus: str | None, height: int) -> None:
    """Set the visible price range and write the selected trade's prices on the right axis."""
    limits = price_range(data, panel, window, focus)
    if limits is None:
        return
    axis = next(fig.select_yaxes(row=row, col=1))
    axis.range = list(limits)
    pixels = (axis.domain[1] - axis.domain[0]) * (height - 60)
    tags = [Tag(line.points[-1][1], line.tag, LINE_STYLE[line.kind]["color"])
            for line in data.lines if line.panel == panel and line.key == focus and line.points]
    name = "y" if row == 1 else f"y{row}"
    for tag in spread(tags, *limits, pixels):
        fig.add_annotation(x=1, xref="paper", xanchor="right", xshift=AXIS_WIDTH - 2, y=tag.price, yref=name,
                           yshift=tag.shift, text=tag.text, showarrow=False, bgcolor=tag.color, borderpad=2,
                           font={"size": 11, "color": "white"})
    for marker in data.markers:
        if marker.alert and marker.panel == panel:
            fig.add_annotation(x=ist(marker.at), y=marker.price, xref="x", yref=name, text=f"<b>{OUTSIDE}</b>",
                               font={"size": 11, "color": DOWN}, arrowcolor=DOWN, ax=0, ay=-32,
                               bgcolor="rgba(255,255,255,0.85)")


def _add_markers(fig: go.Figure, markers: list[Marker], kind: str, row: int, shown: set[str]) -> None:
    if not markers:
        return
    style = MARKER_STYLE[kind]
    symbols = [style.get("symbol") or ("triangle-up" if m.side != "SHORT" else "triangle-down") for m in markers]
    fig.add_trace(go.Scatter(
        x=[ist(m.at) for m in markers], y=[m.price for m in markers], mode="markers", name=style["name"],
        text=[m.text for m in markers], hovertemplate="%{text}<extra></extra>",
        marker={"color": style["color"], "size": style["size"], "symbol": symbols,
                "line": {"width": [3 if m.alert else 1 for m in markers],
                         "color": [DOWN if m.alert else "white" for m in markers]}},
        legendgroup=kind, showlegend=kind not in shown), row=row, col=1)
    shown.add(kind)


def _add_line(fig: go.Figure, line: Line, row: int, shown: set[str], faded: bool = False) -> None:
    style = LINE_STYLE.get(line.kind, {"color": "#6b7280", "dash": "dot", "name": line.kind})
    points = stretched(line.points)  # at least 6 candles long
    xs: list[datetime] = [ist(at) for at, _ in points]
    fig.add_trace(go.Scatter(
        x=xs, y=[v for _, v in points], mode="lines", name=style["name"] + (" (open)" if line.live else ""),
        line={"color": style["color"], "dash": style["dash"], "width": 1.6,
              "shape": "hv" if line.stepped else "linear"},
        opacity=0.35 if faded else 1.0,
        hovertemplate=f"{line.tag}<br>{line.label}<extra></extra>", legendgroup=line.kind,
        showlegend=line.kind not in shown), row=row, col=1)
    shown.add(line.kind)
