"""AutoTrade AI — CONTROL PANEL (PAPER TRADING ONLY).

Start it with scripts/run_control_panel.py (it reads the address and port from
the settings: default http://127.0.0.1:8501; on the server the Tailscale address).

Pages: Home (live status, refreshes every 15 s), Charts (read-only candles, signals and
trades; live every 15 s in market hours), Controls (start / stop / restart /
kill switch), Settings (config/settings.json), Reports (incl. excluded days), Setup, Logs.

Safety:
* Paper only. EXECUTION_MODE is shown as locked and can never be changed here.
* Secrets (.env) are never shown or edited; log text is always redacted.
* Every settings change and every control action goes to the audit log and Telegram.
* Optional PANEL_PASSWORD (in .env) protects the whole panel.
"""

from __future__ import annotations

import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import streamlit as st  # noqa: E402

from autotrade.alerts.manager import track_label  # noqa: E402
from autotrade.config import SECRET_SETTINGS, Settings  # noqa: E402
from autotrade.log_redaction import redact_text, short_error  # noqa: E402
from autotrade.ops.bot_control import BotControlError  # noqa: E402
from autotrade.options import reenable  # noqa: E402
from autotrade.panel import charts_page  # noqa: E402
from autotrade.panel import code_freshness  # noqa: E402
from autotrade.panel import context as panel_context  # noqa: E402
from autotrade.panel import auth as panel_auth  # noqa: E402
from autotrade.panel.auth import password_required, verify_password  # noqa: E402
from autotrade.panel.logs_view import redact, stall_dumps, tail, todays_logs  # noqa: E402
from autotrade.journal.exclusions import ExclusionError, add_exclusion, remove_exclusion  # noqa: E402
from autotrade.panel.report_tables import (TRACKS, comparison_tables, daily_rows,  # noqa: E402
                                           exclusion_list, exclusion_notes, journal_tables, trade_rows)
from autotrade.panel.settings_form import (DISPLAY_ONLY, GROUPS, STRATEGY_GROUP, field_spec,  # noqa: E402
                                           range_text)
from autotrade.panel.settings_service import apply_changes, move_env_settings  # noqa: E402
from autotrade.risk.settings_validator import track_risks  # noqa: E402
from autotrade.panel.status import collect_home, in_market_hours, ist_text  # noqa: E402
from autotrade.risk.risk_manager import RiskManager  # noqa: E402
from autotrade.settings_store import (SOURCE_FILE, SettingsChangeError, field_sources, settings_path,  # noqa: E402
                                      ignored_file_keys, should_move)
from autotrade.timeutils import ist_today  # noqa: E402

PAGES = ["Home", "Charts", "Controls", "Settings", "Reports", "Setup", "Logs"]
STATE_ICONS = {"running": "🟢", "starting": "🟡", "stopping": "🟠", "stopped": "⚪", "failed": "🔴",
               "unknown": "⚫"}
REFRESH_SECONDS = 15


def safe(text: Any) -> str:
    return redact_text(str(text))


def rupees(value: float) -> str:
    return f"Rs {value:+,.2f}"


# ---------------------------------------------------------------- shared helpers

def audit(ctx: Any, event: str, **details: Any) -> None:
    if ctx.repos is None:
        return
    try:
        ctx.repos.audit_log.log(event, actor="control_panel", **details)
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Audit log write failed: {short_error(exc)}")


def tell(ctx: Any, text: str) -> None:
    if ctx.notify is not None:
        try:
            ctx.notify(text)
        except Exception as exc:  # noqa: BLE001
            st.warning(f"Telegram message failed: {short_error(exc)}")


def bot_action(ctx: Any, action: str) -> None:
    """Start / stop / restart, with audit log + Telegram. Shows the result."""
    try:
        with st.spinner(f"{action.capitalize()}..."):
            message = getattr(ctx.bot, action)()
    except BotControlError as exc:
        audit(ctx, "bot_control", action=action, ok=False, result=safe(exc))
        st.error(safe(exc))
        return
    audit(ctx, "bot_control", action=action, ok=True, result=safe(message))
    tell(ctx, f"Bot {action} requested from the control panel. {message}")
    st.success(safe(message))


def confirmed(label: str, key: str) -> bool:
    return st.checkbox(label, key=key)


# ---------------------------------------------------------------- password

def password_gate(settings: Settings) -> bool:
    if not password_required(settings) or st.session_state.get("panel_authed"):
        return True
    st.title("AutoTrade AI — control panel")
    with st.form("login"):
        given = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Open")
    if submitted:
        if verify_password(given, settings.panel_password):
            st.session_state["panel_authed"] = True
            st.rerun()
        time.sleep(panel_auth.WRONG_PASSWORD_DELAY)  # slows down guessing
        st.error("Wrong password.")
    return False


# ---------------------------------------------------------------- Home

def page_home(ctx: Any) -> None:
    st.header("Home")
    st.caption(f"Refreshes every {REFRESH_SECONDS} s. PAPER TRADING ONLY.")

    @st.fragment(run_every=REFRESH_SECONDS)
    def live() -> None:
        s = collect_home(ctx.bot, ctx.repos, ctx.settings, ctx.log_dir, ctx.now(), ctx.ping, ctx.db_error)
        icon = STATE_ICONS.get(s.bot.state, "")
        pid = f" (PID {s.bot.pid})" if s.bot.pid and s.bot.pid > 0 else ""
        st.subheader(f"{icon} Bot: {s.bot.state.upper()}{pid}")
        st.caption(f"{s.market_text} · {ist_text(s.now, '%a %d %b %H:%M:%S')} IST · control: {s.bot.backend}")
        col1, col2 = st.columns(2)
        col1.markdown(f"**Heartbeat:** {safe(s.heartbeat_text)}")
        col2.markdown(f"**MongoDB:** {'✅ ' if s.mongo_ok else '❌ '}{safe(s.mongo_text)}")
        show_loop = st.error if s.loop_stalled else st.markdown
        show_loop(f"**Main loop:** {safe(s.loop_text)}")
        show_rate = st.warning if s.rate_limit_open else st.markdown
        show_rate(f"**Angel One history:** {safe(s.rate_limit_text)}")
        if s.bot.stop_requested:
            st.info("A stop has been requested; the bot stops within a few seconds.")

        st.subheader("Today per track")
        if s.tracks_error:
            st.warning(f"Track state unavailable: {safe(s.tracks_error)}")
        for state in s.tracks:
            with st.container(border=True):
                st.markdown(f"**{safe(track_label(state.track))}**")
                if state.error:
                    st.warning(f"State unknown: {safe(state.error)}")
                    continue
                c1, c2 = st.columns(2)
                c1.metric("Net P&L today (after charges)", rupees(state.net_pnl))
                c2.metric("Closed trades", state.trades)
                kill = f"🛑 ON — {state.kill_switch}" if state.kill_switch else "off"
                st.markdown(f"Kill switch: **{safe(kill)}**")
                st.markdown("Open positions: " + (", ".join(safe(p) for p in state.open_positions)
                                                   if state.open_positions else "none"))

        st.subheader("Last 20 signals")
        if s.signals_error:
            st.warning(f"Signals unavailable: {safe(s.signals_error)}")
        elif s.signals:
            st.dataframe(s.signals, hide_index=True)
        else:
            st.write("No signals yet.")

    live()


# ---------------------------------------------------------------- Controls

def manual_kill_switch(ctx: Any) -> RiskManager | None:
    if ctx.repos is None:
        return None
    return RiskManager(ctx.settings, ctx.repos.system_state, ctx.repos.audit_log)


def page_controls(ctx: Any) -> None:
    st.header("Controls")
    status = ctx.bot.status()
    pid = f" (PID {status.pid})" if status.pid and status.pid > 0 else ""
    st.subheader(f"{STATE_ICONS.get(status.state, '')} Bot: {status.state.upper()}{pid}")
    if status.detail:
        st.caption(safe(status.detail))
    market_open = in_market_hours(ctx.now())

    with st.container(border=True):
        st.markdown("**Start** — refused if the bot is already running.")
        if st.button("▶ Start", disabled=status.active, key="start"):
            bot_action(ctx, "start")

    with st.container(border=True):
        st.markdown("**Stop** — graceful: the bot finishes cleanly and writes the final report. "
                    "Open paper positions stay saved and are picked up at the next start today.")
        ok = confirmed("Yes, stop the bot", "confirm_stop")
        if st.button("■ Stop", disabled=not (ok and status.active), key="stop"):
            bot_action(ctx, "stop")

    with st.container(border=True):
        st.markdown("**Restart** — stop, wait, start (new settings take effect).")
        if market_open:
            st.warning("The market is OPEN. A restart pauses trading for a few minutes (warm-up). "
                       "Exits of open positions resume after the restart.")
        ok = confirmed("Yes, restart the bot", "confirm_restart")
        if st.button("⟳ Restart", disabled=not ok, key="restart"):
            bot_action(ctx, "restart")

    reenable_box(ctx)

    with st.container(border=True):
        st.markdown("**Manual kill switch** — closes ALL open paper positions at the latest price and "
                    "takes no new trades on any track until it is switched off. The running bot "
                    "picks it up within 30 s.")
        risk = manual_kill_switch(ctx)
        if risk is None:
            st.warning(f"MongoDB not connected ({safe(ctx.db_error)}); the kill switch can't be changed.")
            return
        try:
            active = risk.manual_kill_switch_active()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Kill switch state unreadable: {short_error(exc)}")
            return
        st.markdown(f"Now: **{'🛑 ON' if active else 'off'}**")
        reason = st.text_input("Reason (optional)", key="kill_reason")
        ok = confirmed(f"Yes, switch the kill switch {'OFF' if active else 'ON'}", "confirm_kill")
        if st.button("Switch kill switch " + ("OFF" if active else "ON"), disabled=not ok, key="kill"):
            try:
                risk.set_manual_kill_switch(not active, reason=reason, actor="control_panel")
            except Exception as exc:  # noqa: BLE001
                st.error(f"Could not change the kill switch: {short_error(exc)}")
                return
            tell(ctx, f"Manual kill switch {'OFF' if active else 'ON'} (control panel)"
                      + (f": {reason}" if reason else ""))
            st.success(f"Kill switch is now {'OFF' if active else 'ON'}.")


def reenable_box(ctx: Any) -> None:
    """Clear today's "switched off after an error" state of one options track."""
    with st.container(border=True):
        st.markdown("**Re-enable track for today** — clears ONLY the \"switched off after an error\" "
                    "state of one options track. Refused if the kill switch is ON, the track's daily "
                    "loss limit fired today, or it was a safety error. Restart the bot afterwards.")
        if ctx.repos is None:
            st.warning(f"MongoDB not connected ({safe(ctx.db_error)}); nothing can be re-enabled.")
            return
        track = st.selectbox("Track", reenable.TRACKS, key="reenable_track",
                             format_func=lambda t: f"{t} ({track_label(t)})")
        try:
            off = reenable.switched_off_today(ctx.repos, track, ctx.now())
            why_not = reenable.refusal(ctx.repos, ctx.settings, track, ctx.now())
        except Exception as exc:  # noqa: BLE001
            st.error(f"State unreadable: {short_error(exc)}")
            return
        st.markdown(f"Now: **{safe('switched OFF — ' + str(off.get('reason', 'error'))) if off else 'not switched off'}**")
        if why_not:
            st.caption(f"Re-enable not possible: {safe(why_not)}")
        ok = confirmed(f"Yes, re-enable {track} for today", "confirm_reenable")
        if st.button("Re-enable track for today", disabled=not ok or why_not is not None, key="reenable"):
            try:
                message = reenable.reenable_track(ctx.repos, ctx.settings, track, actor="control_panel",
                                                  now=ctx.now())
            except Exception as exc:  # noqa: BLE001 - ReenableError or MongoDB
                st.error(f"Not done: {safe(short_error(exc))}")
                return
            tell(ctx, f"{track} re-enabled for today (control panel). Restart the bot to start it.")
            st.success(safe(message))


# ---------------------------------------------------------------- Settings

def _step(value: float) -> float:
    value = abs(float(value))
    if value >= 100:
        return 1.0
    if value >= 1:
        return 0.05
    if value >= 0.01:
        return 0.001
    return 0.00001


def setting_widget(name: str, value: Any, source: str, disabled: bool) -> Any:
    spec = field_spec(name)
    notes = [spec.help, range_text(spec)]
    if source != SOURCE_FILE:
        notes.append(f"now from: {source}" + (" — move it to settings.json" if source in (".env", "environment")
                                              else ""))
    help_text = " · ".join(n for n in notes if n)
    key = f"setting_{name}"
    if spec.kind == "bool":
        return st.checkbox(spec.label, value=bool(value), help=help_text, disabled=disabled, key=key)
    if spec.kind == "int":
        return st.number_input(spec.label, value=int(value), step=1, help=help_text, disabled=disabled, key=key,
                               min_value=int(spec.min) if spec.min is not None else None,
                               max_value=int(spec.max) if spec.max is not None else None)
    if spec.kind == "float":
        fmt = "%.5f" if abs(float(value)) < 1 else "%.2f"
        return st.number_input(spec.label, value=float(value), step=_step(value), format=fmt, help=help_text,
                               disabled=disabled, key=key,
                               min_value=spec.min, max_value=spec.max)
    if spec.kind == "time":
        return st.time_input(spec.label + " (IST)" if "IST" not in spec.label else spec.label, value=value,
                             step=timedelta(minutes=1), help=help_text, disabled=disabled, key=key)
    if spec.kind == "choice":
        return st.selectbox(spec.label, spec.choices, index=spec.choices.index(str(value)), help=help_text,
                            disabled=disabled, key=key)
    return st.text_input(spec.label, value=str(value), help=help_text, disabled=disabled, key=key)


def page_settings(ctx: Any) -> None:
    st.header("Settings")
    settings = ctx.settings
    st.info("Changes are saved to config/settings.json and **apply at the next start** of the bot. "
            "Secrets stay in .env and are never shown here.")
    st.markdown("Execution mode: **PAPER** (locked — live trading needs a separate reviewed phase).")
    show_worst_case(settings)
    try:
        sources = field_sources()
        ignored = ignored_file_keys()
    except Exception as exc:  # noqa: BLE001
        st.error(f"config/settings.json can't be read: {safe(exc)}")
        return
    if ignored:
        st.warning("These keys in config/settings.json are IGNORED (secrets, EXECUTION_MODE or unknown "
                   "names; keep secrets in .env): " + ", ".join(safe(k) for k in ignored))
    to_move = should_move(sources)
    if to_move:
        with st.container(border=True):
            st.warning("Move to settings: these non-secret settings are still set in .env (or the "
                       "environment): " + ", ".join(to_move))
            if st.button("Move them to settings.json (values unchanged)", key="move_env"):
                try:
                    result = move_env_settings(to_move, settings, ctx.repos.audit_log if ctx.repos else None,
                                               ctx.notify, ctx.log_dir)
                except SettingsChangeError as exc:
                    st.error(safe(exc))
                else:
                    st.success("Moved: " + ", ".join(c.name for c in result.changes)
                               + ". You can now delete these lines from .env.")
                    for w in result.warnings:
                        st.warning(safe(w))

    tabs = st.tabs([g.title for g in GROUPS])
    for tab, grp in zip(tabs, GROUPS):
        with tab:
            if grp.intro:
                st.caption(grp.intro)
            editable = True
            if grp.key == STRATEGY_GROUP:
                editable = st.checkbox("Edit strategy (I understand this creates a NEW strategy version)",
                                       key="edit_strategy")
            with st.form(f"form_{grp.key}"):
                values = {name: setting_widget(name, getattr(settings, name), sources.get(name, "default"),
                                               disabled=not editable)
                          for name in grp.fields}
                submitted = st.form_submit_button(f"Save {grp.title}", disabled=not editable)
            if submitted:
                save_group(ctx, values, strategy_confirmed=grp.key == STRATEGY_GROUP and editable)

    with st.expander("Server settings (change by editing config/settings.json on the server)"):
        for name in DISPLAY_ONLY:
            spec = field_spec(name)
            st.markdown(f"- {spec.label} (`{name}`): **{safe(getattr(settings, name))}** — {spec.help}")
        st.markdown(f"- Settings file: `{settings_path()}`")
        st.markdown("- Password protection: " + ("on" if password_required(settings) else "off (PANEL_PASSWORD not set)"))

    if st.session_state.get("settings_saved"):
        with st.container(border=True):
            st.info("Saved settings apply at the next start.")
            ok = confirmed("Yes, restart the bot now", "confirm_restart_settings")
            if in_market_hours(ctx.now()):
                st.warning("The market is OPEN: a restart pauses trading for a few minutes.")
            if st.button("⟳ Restart now", disabled=not ok, key="restart_settings"):
                bot_action(ctx, "restart")


def show_worst_case(settings: Settings) -> None:
    """Current settings (also a hand-edited settings.json): does one losing trade fit in each
    track's daily loss limit? A conflict is shown in red with the minimum limit needed."""
    try:
        risks = track_risks(settings)
    except Exception as exc:  # noqa: BLE001 - only a display
        st.warning(f"Worst-case check could not run: {safe(short_error(exc))}")
        return
    for risk in risks:
        if not risk.ok:
            st.error("Settings conflict — " + safe(risk.message()))
    with st.expander("Worst case of one trade vs daily loss limit (options_c3: exempt, no limits by design)"):
        for risk in risks:
            mark = "OK" if risk.ok else "CONFLICT"
            st.markdown(f"- **{risk.track}**: worst case Rs {risk.worst_case:,.2f} (stop Rs {risk.stop_loss:,.2f} + "
                        f"slippage Rs {risk.slippage:,.2f} + charges Rs {risk.charges:,.2f}) vs daily limit "
                        f"Rs {risk.daily_limit:,.2f} — **{mark}**")


def save_group(ctx: Any, values: dict[str, Any], strategy_confirmed: bool) -> None:
    try:
        result = apply_changes(values, ctx.settings, ctx.repos.audit_log if ctx.repos else None, ctx.notify,
                               ctx.log_dir, strategy_confirmed=strategy_confirmed)
    except SettingsChangeError as exc:
        st.error("Not saved — please fix:")
        for name, problem in exc.problems.items():
            label = field_spec(name).label if name in Settings.model_fields and name not in SECRET_SETTINGS \
                else "Settings"
            st.markdown(f"- **{safe(label)}**: {safe(problem)}")
        return
    if not result.changes:
        st.info("Nothing changed.")
        return
    st.session_state["settings_saved"] = True
    st.success("Saved: " + "; ".join(f"{c.name}: {c.old} → {c.new}" for c in result.changes))
    if result.strategy_changed:
        st.warning("Strategy parameters changed: a NEW strategy version starts at the next start.")
    for w in result.warnings:
        st.warning(safe(w))
    st.info("Applies at the next start. Use 'Restart now' below.")


# ---------------------------------------------------------------- Reports

def table(rows: list[dict[str, Any]], empty: str = "-") -> None:
    if rows:
        st.dataframe(rows, hide_index=True)
    else:
        st.write(empty)


def show_notes(notes: list[str]) -> None:
    for note in notes:
        st.info(safe(note))


def page_reports(ctx: Any) -> None:
    st.header("Reports")
    if ctx.repos is None:
        st.error(f"MongoDB not connected: {safe(ctx.db_error)}")
        return
    today = ist_today(ctx.now())
    picked = st.date_input("Dates (IST)", value=(today - timedelta(days=7), today), max_value=today,
                           key="report_dates")
    first, last = (picked if isinstance(picked, (tuple, list)) and len(picked) == 2 else (today, today))
    include = st.toggle("Include excluded days", key="include_excluded",
                        help="Days marked as excluded (see the 'Excluded days' tab) are normally left out "
                             "of every statistic. Switch on to count them anyway.")
    daily, trades, journal, compare, excluded = st.tabs(
        ["Daily", "Trades", "Journal", "Options c vs c2 vs c3 vs c4", "Excluded days"])
    try:
        with daily:
            show_notes(exclusion_notes(ctx.repos, first, last, include_excluded=include))
            rows = daily_rows(ctx.repos, first, last, include_excluded=include)
            table(rows, "No activity in this period.")
            if rows:
                totals: dict[str, float] = {}
                for r in rows:
                    totals[r["track"]] = totals.get(r["track"], 0.0) + r["NET P&L"]
                st.markdown("**Net P&L in this period:** " + " · ".join(
                    f"{t}: {rupees(v)}" for t, v in totals.items()))
        with trades:
            show_notes(exclusion_notes(ctx.repos, first, last, include_excluded=include))
            table(trade_rows(ctx.repos, first, last, include_excluded=include), "No closed trades in this period.")
        with journal:
            track = st.selectbox("Track", TRACKS, key="journal_track")
            show_notes(exclusion_notes(ctx.repos, first, last, [track], include))
            for title, rows in journal_tables(ctx.repos, first, last, track, include).items():
                st.markdown(f"**{title.capitalize()}**")
                table(rows)
        with compare:
            st.caption("options_c2 = automatic ATR stop + trailing target. options_c3 = EXPERIMENT (no "
                       "stop-loss, target or daily limit; paper only). options_c4 = trend continuation entries "
                       "with the options_c2 exits. Each number shows its sample size (n). "
                       "Never use these results for live trading rules without a separate review.")
            show_notes(exclusion_notes(ctx.repos, first, last, ["options_c", "options_c2", "options_c3",
                                                                "options_c4"], include))
            for title, rows in comparison_tables(ctx.repos, first, last, include).items():
                st.markdown(f"**{title.capitalize()}**")
                table(rows)
        with excluded:
            manage_exclusions(ctx, today)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Report failed: {short_error(exc)}")


def manage_exclusions(ctx: Any, today: date) -> None:
    """List, add and remove excluded days. Nothing is deleted from the trade data."""
    st.caption("An excluded day stays in the database but is left out of all statistics (journal, options, "
               "comparison, this panel). Use it for days whose results are known to be wrong, e.g. a bug. "
               "Every change is written to the audit log. The bot itself never reads this list.")
    message = st.session_state.pop("exclusion_message", None)
    if message:
        st.success(safe(message))
    table(exclusion_list(ctx.repos), "No excluded days.")

    with st.container(border=True):
        st.markdown("**Exclude a day**")
        track = st.selectbox("Track", TRACKS, key="excl_track")
        day = st.date_input("Trading day (IST)", value=today, max_value=today, key="excl_date")
        reason = st.text_input("Reason (required, shown on every report)", key="excl_reason")
        ok = confirmed(f"Yes, leave {track} {day:%d %b %Y} out of the statistics", "excl_confirm_add")
        if st.button("Exclude this day", disabled=not (ok and reason.strip()), key="excl_add"):
            try:
                add_exclusion(ctx.repos, track, day, reason, actor="control_panel", today=today)
            except ExclusionError as exc:
                st.error(safe(exc))
                return
            text = f"Statistics: {track} {day:%d %b %Y} is now EXCLUDED ({' '.join(reason.split())})."
            tell(ctx, text + " Data kept; reports skip this day.")
            st.session_state["exclusion_message"] = text
            st.rerun()

    current = ctx.repos.stats_exclusions.find()
    if not current:
        return
    with st.container(border=True):
        st.markdown("**Count a day again**")
        labels = [f"{x.track} {x.date} ({x.reason})" for x in current]
        index = st.selectbox("Excluded day", range(len(labels)), format_func=lambda i: labels[i],
                             key="excl_pick")
        chosen = current[index]
        ok = confirmed(f"Yes, count {chosen.track} {chosen.date} in the statistics again", "excl_confirm_remove")
        if st.button("Remove the exclusion", disabled=not ok, key="excl_remove"):
            try:
                remove_exclusion(ctx.repos, chosen.track, date.fromisoformat(chosen.date), actor="control_panel")
            except ExclusionError as exc:
                st.error(safe(exc))
                return
            text = f"Statistics: {chosen.track} {chosen.date} is counted again (exclusion removed)."
            tell(ctx, text)
            st.session_state["exclusion_message"] = text
            st.rerun()


# ---------------------------------------------------------------- Setup

def page_setup(ctx: Any) -> None:
    st.header("Setup")
    with st.container(border=True):
        st.markdown("**Setup checks** (.env keys, MongoDB, Angel One login, RELIANCE candles). "
                    "This logs in to Angel One and downloads a few candles.")
        if st.button("Run setup checks", key="run_checks"):
            with st.spinner("Checking..."):
                try:
                    results = ctx.run_checks() if ctx.run_checks else []
                except Exception as exc:  # noqa: BLE001
                    st.error(f"Checks failed to run: {short_error(exc)}")
                    results = []
            if results:
                st.dataframe([{"check": safe(r.name), "result": r.status, "detail": redact(r.detail, ctx.settings)}
                              for r in results], hide_index=True)
                failed = [r.name for r in results if r.status == "FAIL"]
                if failed:
                    st.error(f"FAILED: {', '.join(safe(n) for n in failed)}")
                else:
                    st.success("All checks passed (warnings are OK).")
    with st.container(border=True):
        st.markdown("**Server health** (disk, memory, time sync, MongoDB, Angel One reachable, services). "
                    "No Angel One login and no data download. Same as scripts/healthcheck.py.")
        if st.button("Run health check", key="run_health"):
            with st.spinner("Checking..."):
                try:
                    health = ctx.health_check() if ctx.health_check else []
                except Exception as exc:  # noqa: BLE001
                    st.error(f"Health check failed to run: {short_error(exc)}")
                    health = []
            if health:
                st.dataframe([{"check": safe(r.name), "result": r.status, "detail": redact(r.detail, ctx.settings)}
                              for r in health], hide_index=True)
                bad = [r.name for r in health if r.status == "FAIL"]
                if bad:
                    st.error(f"PROBLEM: {', '.join(safe(n) for n in bad)}")
                else:
                    st.success("Server OK (warnings are worth a look).")
    with st.container(border=True):
        st.markdown("**MongoDB Atlas access**: Atlas only accepts connections from listed IP addresses.")
        if st.button("Show this machine's public IP", key="public_ip"):
            ip = ctx.public_ip()
            if ip:
                st.code(ip)
                st.info("Add this in Atlas → Network Access (Add IP Address).")
            else:
                st.error("Public IP could not be found (no internet?).")
    with st.container(border=True):
        st.markdown("**This installation**")
        st.markdown(f"- Mode: **PAPER** (locked)\n- Bot control: **{ctx.bot.name}**\n"
                    f"- Panel: {safe(ctx.settings.panel_host)}:{ctx.settings.panel_port}\n"
                    f"- Settings file: `{settings_path()}`")


# ---------------------------------------------------------------- Logs

def page_logs(ctx: Any) -> None:
    st.header("Logs")
    st.caption("Secrets are removed from everything shown here.")
    files = todays_logs(ctx.log_dir, ist_today(ctx.now()))
    if files:
        names = [str(p.relative_to(ctx.log_dir)) for p in files]
        chosen = st.selectbox("Today's log file", names, key="log_file")
        lines = st.slider("Lines", 50, 1000, 200, step=50, key="log_lines")
        st.code(tail(ctx.log_dir / chosen, lines, ctx.settings), language=None)
    else:
        st.write("No log files for today yet.")
    st.subheader("Stall dumps")
    dumps = stall_dumps(ctx.log_dir)
    if not dumps:
        st.write("None (good: the main loop never stalled).")
        return
    chosen_dump = st.selectbox("Stall dump", [p.name for p in dumps], key="stall_dump")
    st.code(tail(ctx.log_dir / chosen_dump, 400, ctx.settings), language=None)


def page_charts(ctx: Any) -> None:
    charts_page.render(ctx, safe=safe)


RENDER = {"Home": page_home, "Charts": page_charts, "Controls": page_controls, "Settings": page_settings,
          "Reports": page_reports, "Setup": page_setup, "Logs": page_logs}


def main() -> None:
    st.set_page_config(page_title="AutoTrade AI — control panel", page_icon="📈", layout="centered")
    try:
        ctx = panel_context.get_context()
    except Exception as exc:  # noqa: BLE001 - e.g. a broken settings.json
        st.title("AutoTrade AI — control panel")
        st.error(f"Settings could not be loaded: {safe(exc)[:1500]}")
        st.info("Fix config/settings.json (or .env), then reload this page.")
        return
    if not password_gate(ctx.settings):
        return
    st.sidebar.title("AutoTrade AI")
    st.sidebar.caption("PAPER TRADING ONLY")
    page = st.sidebar.radio("Page", PAGES, key="page")
    stale = code_freshness.stale_modules()
    if stale:  # old code still in memory after an update: say so instead of failing oddly
        st.warning(code_freshness.restart_hint(stale))
    RENDER[page](ctx)
    st.sidebar.caption(f"{ist_text(ctx.now(), '%d %b %H:%M')} IST")


main()
