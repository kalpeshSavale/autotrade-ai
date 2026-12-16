"""What scripts/run_control_panel.py starts: the control panel page (control_panel.py) plus
the small routes that set the "remember this device" cookie (autotrade/panel/device_routes.py).
PAPER TRADING ONLY; the routes only set or clear cookies."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import streamlit as st  # noqa: E402

from autotrade.panel.device_routes import ROUTES  # noqa: E402

app = st.App(Path(__file__).resolve().parent / "control_panel.py", routes=ROUTES)
