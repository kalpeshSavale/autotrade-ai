"""ChartData (panel/chart_data.py) -> one Plotly figure, broker-app style.

Equity:   price (candles, EMA 9, EMA 21, VWAP, markers, SL/target) | volume | RSI
Options:  NIFTY futures (signal source) | option premium | futures volume | futures RSI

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
from autotrade.timeutils import IST, ensure_utc

UP, DOWN = "#16a34a", "#dc2626"
MARKER_STYLE: dict[str, dict[str, Any]] = {
    "SIGNAL": {"color": "#2563eb", "size": 13, "name": "Signal"},
    "SKIPPED": {"color": "#9ca3af", "size": 11, "name": "Skipped signal"},
    "ENTRY": {"color": "#16a34a", "size": 15, "name": "Entry", "symbol": "triangle-right"},
    "EXIT": {"color": "#111827", "size": 14, "name": "Exit", "symbol": "x"},
}
LINE_STYLE: dict[str, dict[str, Any]] = {
    "STOP": {"color": DOWN, "dash": "dash", "name": "Stop-loss"},
    "TARGET": {"color": UP, "dash": "dash", "name": "Target"},
    "STOP_STEPS": {"color": DOWN, "dash": "solid", "name": "Stop (stepped)"},
    "FUTURES_STOP": {"color": "#ea580c", "dash": "dot", "name": "Futures ATR stop"},
    "CANDLE_STOP": {"color": "#92400e", "dash": "dot", "name": "Signal-candle stop"},
}
CONFIG = {"displaylogo": False, "scrollZoom": True, "responsive": True,
          "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"]}


def ist(values: Any) -> Any:
    """UTC -> IST wall time without the zone (Plotly shows it as written)."""
    if isinstance(values, pd.Series):
        return pd.to_datetime(values, utc=True).dt.tz_convert(IST).dt.tz_localize(None)
    return ensure_utc(values).astimezone(IST).replace(tzinfo=None)


def build_figure(data: ChartData, height: int | None = None) -> go.Figure:
    options = data.is_options
    if options:
        rows, heights = 4, [0.36, 0.30, 0.14, 0.20]
        titles = (f"{data.symbol} (signal source)", f"{data.option_symbol or 'option'} premium", "Volume", "RSI")
    else:
        rows, heights = 3, [0.60, 0.17, 0.23]
        titles = (data.symbol, "Volume", "RSI")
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
        _add_line(fig, line, panel_row[line.panel], shown)
    for kind in MARKER_STYLE:
        for panel, row in panel_row.items():
            _add_markers(fig, [m for m in data.markers if m.kind == kind and m.panel == panel], kind, row, shown)

    fig.update_layout(
        height=height or (900 if options else 720), margin={"l": 8, "r": 8, "t": 36, "b": 8},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0, "font": {"size": 10}},
        hovermode="closest", dragmode="pan", template="plotly_white",
        uirevision=f"{data.track}|{data.symbol}|{data.option_symbol}|{data.day}|{data.interval}",
    )
    fig.update_xaxes(rangeslider_visible=False)
    fig.update_annotations(font_size=11)
    return fig


def _add_markers(fig: go.Figure, markers: list[Marker], kind: str, row: int, shown: set[str]) -> None:
    if not markers:
        return
    style = MARKER_STYLE[kind]
    symbols = [style.get("symbol") or ("triangle-up" if m.side != "SHORT" else "triangle-down") for m in markers]
    fig.add_trace(go.Scatter(
        x=[ist(m.at) for m in markers], y=[m.price for m in markers], mode="markers", name=style["name"],
        text=[m.text for m in markers], hovertemplate="%{text}<extra></extra>",
        marker={"color": style["color"], "size": style["size"], "symbol": symbols,
                "line": {"width": 1, "color": "white"}},
        legendgroup=kind, showlegend=kind not in shown), row=row, col=1)
    shown.add(kind)


def _add_line(fig: go.Figure, line: Line, row: int, shown: set[str]) -> None:
    style = LINE_STYLE.get(line.kind, {"color": "#6b7280", "dash": "dot", "name": line.kind})
    xs: list[datetime] = [ist(at) for at, _ in line.points]
    fig.add_trace(go.Scatter(
        x=xs, y=[v for _, v in line.points], mode="lines", name=style["name"] + (" (open)" if line.live else ""),
        line={"color": style["color"], "dash": style["dash"], "width": 1.6,
              "shape": "hv" if line.stepped else "linear"},
        hovertemplate=f"{line.label}<extra></extra>", legendgroup=line.kind,
        showlegend=line.kind not in shown), row=row, col=1)
    shown.add(line.kind)
