"""Live PAPER trader for NIFTY 50. No real orders are ever sent.

Run from the project folder (PowerShell), ideally before 09:15 IST:
    .\\.venv\\Scripts\\python.exe scripts\\run_paper_trader.py

What it does:
  0. Print the effective settings (capital, risk, limits; never secrets).
  1. Read-only login to Angel One; load the NIFTY 50 symbols and tokens.
  2. Reload today's paper state from MongoDB (safe to restart mid-day).
  3. Warm up indicators with the last 3 trading days of 5-minute candles
     (from MongoDB first; only missing candles are downloaded; failed symbols
     are retried in the background).
  4. If it's before 09:15, wait for the market to open.
  5. Stream live prices (websocket), build 5-minute candles, and run the
     strategy -> risk manager -> paper executor on every closed candle.
  6. Square off all paper positions at 15:15; stop at 15:30.
  7. Trade journal: the strategy version, this run (start/stop/restarts,
     settings, symbols, warm-up failures), every signal's outcome and
     per-batch stats are saved to MongoDB (see scripts\\journal_report.py).
  8. Optional Telegram alerts (start/stop, problems, trades, 15:31 summary).
     They run in the background and can never slow down or stop trading.
  9. Optional options paper tracks on the same login and websocket:
     Track C (OPTIONS_TRACK_ENABLED), options_c2 with an automatic ATR stop and a
     trailing target (OPTIONS_C2_ENABLED), the options_c3 EXPERIMENT without
     stop-loss / daily limit (OPTIONS_C3_ENABLED) and options_c4 with trend
     continuation entries and the options_c2 exits (OPTIONS_C4_ENABLED). Each is isolated: if one
     fails, the others and the equity track keep running.
If MongoDB goes down during the day, the trader keeps running: new entries
are blocked, open paper positions are still managed (stop-loss, target,
15:15 square-off), and the connection is retried with growing waits.
Press Ctrl+C at any time to stop cleanly (open paper positions are kept in
MongoDB and picked up again when you restart the same day).
A full log is written to logs\\paper_trader_<date>.log.

Robustness (10 Dec 2026 fixes):
  * only one trader at a time (logs\\paper_trader.lock); a second start exits with
    "already running, PID x" (exit code 3). `--is-running` only checks;
  * only one MACHINE at a time per MongoDB database (the "active_host" record with a
    2-minute heartbeat, autotrade/ops/host_lock.py): a second machine refuses to
    start, sends a Telegram alert and exits with code 3;
  * no console needed (systemd on Linux); QuickEdit handling only runs on Windows;
  * the console never blocks: QuickEdit is switched off and screen output goes
    through a queue (a click in the window can no longer freeze the trader);
  * every Angel One call has a time limit; MongoDB has short timeouts;
  * live prices and ALL exits (stop-loss, target, time stop, 15:15) run on their own
    tick thread; if the main loop makes no progress for 60 s a thread dump is written
    to logs\\stall_<time>.log, a Telegram alert names where it is stuck, and new
    entries are blocked; after 10 minutes the trader exits (code 4) to be restarted;
  * a rate-limit answer from Angel One pauses ALL history requests for 3 minutes;
  * small mid-day gaps are filled one symbol at a time in the background;
  * "Bot STARTED" lists each track's P&L, trades, kill switch and open positions.

Price feed loss (14 Dec 2026 fixes, autotrade/engine/feed_health.py):
  * no live price for 60 s: NEW ENTRIES BLOCKED on all tracks (skip reason FEED_DOWN)
    until prices have been healthy for 2 minutes;
  * meanwhile open paper positions are checked with REST prices (one shared poller,
    at most one request every 5 s, inside the shared request budget); such exits are
    marked "price source: REST fallback";
  * the Telegram alert includes a DNS + TCP (port 443) test of the feed host
    ("network OK / feed host unreachable"), at the start and every 10 minutes;
    "Price feed BACK" says how long it was down;
  * after 10 minutes: fresh login + new feed token + new socket; after 30 minutes the
    trader exits with code 5 so start_trading_day.ps1 / systemd restart it (never
    while an options exit is still pending);
  * today's feed downtime and FEED_DOWN skips are in the 15:31 summary and the report.

Graceful stop (control panel): the trader looks for logs/stop_requested.flag every
few seconds (and treats SIGTERM from `systemctl stop` the same way). It then stops
cleanly, writes the final report and exits with code 0, so it is not restarted.
"""

import argparse
import logging
import os
import sys
import threading
import time
from datetime import time as clock_time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logzero  # noqa: E402

from autotrade.alerts.manager import ATLAS_HINT, AlertManager  # noqa: E402
from autotrade.alerts.feed_alerts import FeedAlerts  # noqa: E402
from autotrade.alerts.monitor import AlertMonitor, LoopWatchdog  # noqa: E402
from autotrade.alerts.startup_state import collect_startup_state  # noqa: E402
from autotrade.broker.api_budget import ApiBudget, install_budget  # noqa: E402
from autotrade.broker.rate_limit_breaker import RateLimitBreaker  # noqa: E402
from autotrade.broker.rest_ltp import RestLtpPoller, market_data_ltp  # noqa: E402
from autotrade.console import install_nonblocking_console, restore_console  # noqa: E402
from autotrade.ops.host_lock import ActiveHostError, HostLock  # noqa: E402
from autotrade.ops.atlas_recovery import AtlasIpRecovery  # noqa: E402
from autotrade.ops.stop_flag import (STOP_FLAG_NAME, StopFlag, StopRequested, StopWatcher,  # noqa: E402
                                     install_stop_signals)
from autotrade.single_instance import (ALREADY_RUNNING_EXIT_CODE, AlreadyRunningError,  # noqa: E402
                                       SingleInstanceLock, is_running)
from autotrade.alerts.telegram import create_notifier  # noqa: E402
from autotrade.broker.instruments import build_nse_equity_map, load_scrip_master  # noqa: E402
from autotrade.broker.market_feed import FeedSessionRefresher, MarketFeed  # noqa: E402
from autotrade.broker.session import LoginError, login, relogin  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.data.candle_aggregator import CandleAggregator  # noqa: E402
from autotrade.data.candles import CandleFetcher, history_rate_limiter  # noqa: E402
from autotrade.data.nifty50 import load_nifty50_symbols  # noqa: E402
from autotrade.data.warmup import warmup_frame  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.guard import DbGuard, wait_for_database  # noqa: E402
from autotrade.db.replay import replay_pending  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.engine.catch_up import GapFiller, gap_load, refresh_open_prices, warm_up  # noqa: E402
from autotrade.engine.feed_health import FeedHealth  # noqa: E402
from autotrade.engine.live_session import FEED_LOST_STOP, LiveSession, wait_for_market_open  # noqa: E402
from autotrade.engine.rest_exits import RestExitChecker  # noqa: E402
from autotrade.engine.market_hours import is_weekend, ist_datetime, market_close_at  # noqa: E402
from autotrade.engine.reporter import EventReporter  # noqa: E402
from autotrade.engine.trading_engine import TradingEngine  # noqa: E402
from autotrade.engine.warmup_retry import WarmupRetrier  # noqa: E402
from autotrade.execution.factory import create_executor  # noqa: E402
from autotrade.log_redaction import ConsoleFormatter, install_log_redaction, short_error  # noqa: E402
from autotrade.journal.runs import RunRecorder  # noqa: E402
from autotrade.journal.versions import build_version, git_commit  # noqa: E402
from autotrade.options.option_candles import build_recorder as build_option_candles  # noqa: E402
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C2, OPTIONS_C3, OPTIONS_C4, OptionsProfile  # noqa: E402
from autotrade.options.setup import build_options_track  # noqa: E402
from autotrade.options.shared_feed import OptionsShared  # noqa: E402
from autotrade.options.startup_wait import RateLimitWait  # noqa: E402
from autotrade.risk.settings_validator import worst_case_conflicts  # noqa: E402
from autotrade.reports.daily_report import (SKIPPED_EVENT, build_daily_report, feed_lines,  # noqa: E402
                                            format_daily_report, format_memory_summary)
from autotrade.db.models import EQUITY_TRACK  # noqa: E402
from autotrade.settings_summary import format_settings_summary, unknown_env_keys  # noqa: E402
from autotrade.settings_store import field_sources, should_move  # noqa: E402
from autotrade.setup_check import redact  # noqa: E402
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy  # noqa: E402
from autotrade.timeutils import ist_today, utc_now  # noqa: E402

LOG_DIR = Path("logs")
STALL_EXIT_CODE = 4  # main loop stalled too long: exit so start_trading_day.ps1 restarts us
FEED_LOST_EXIT_CODE = 5  # price feed down 30 minutes: exit cleanly so the supervisor restarts us
GAP_FILL_SPACING_SECONDS = 2.0  # gentle catch-up: pause between two background requests
LOOP_STATUS_FILE = "loop_status.json"  # main-loop / stall state for the control panel


def setup_logging() -> Path:
    """Full detail to a log file; only warnings on screen (the trader prints its own lines).
    Tracebacks go to the file only; the screen gets one line per problem."""
    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / f"paper_trader_{ist_today().isoformat()}.log"
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    console = logging.StreamHandler()
    console.setLevel(logging.WARNING)
    console.setFormatter(ConsoleFormatter("%(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(console)
    # The SmartAPI SDK logs every websocket message at INFO level; hide that noise.
    logzero.loglevel(logging.WARNING)
    install_log_redaction()  # every handler now masks tokens/passwords
    return log_file


def env_settings_to_move() -> list[str]:
    """Non-secret settings still in .env (shown as a "move to settings.json" note). Never raises."""
    try:
        return should_move(field_sources())
    except Exception:  # noqa: BLE001 - only a hint
        return []


def final_report(repos: Repositories | None, guard: DbGuard | None, executor: object,
                 stop_reason: str, options_tracks: list[str] | None = None) -> None:
    """Print the end-of-day report. Never raises: if MongoDB can't be read, a
    summary from memory is printed instead (no traceback)."""
    print()
    print(f"Stopped: {stop_reason}.")
    if guard is not None and not guard.available:
        print("Trying MongoDB one last time to save queued records...")
        guard.maybe_reconnect(force=True)
    today = ist_today()
    try:
        if repos is None:
            raise RuntimeError("MongoDB was never connected")
        report = build_daily_report(repos, today)
        print(format_daily_report(report))
        for track in options_tracks or []:
            print()
            print(format_daily_report(build_daily_report(repos, today, track)))
        if report.still_open:
            print("Open paper positions are saved in MongoDB. If you restart today they are "
                  "picked up again; a leftover from an earlier day is closed automatically.")
    except Exception as exc:
        logging.getLogger(__name__).warning("Daily report from MongoDB failed: %s", short_error(exc))
        print(format_memory_summary(executor, today, short_error(exc)))
    if guard is not None and guard.pending:
        path = LOG_DIR / f"unsaved_db_writes_{today.isoformat()}.jsonl"
        count = guard.save_unsent(path)
        print(f"WARNING: {count} record(s) could not be saved to MongoDB; they were written "
              f"to {path} so nothing is lost.")


DAILY_SUMMARY_AT = clock_time(15, 31)


MEMORY_NOTE = ("Built from the trader's memory: MongoDB could not be read. "
               "Run scripts\\daily_report.py later for the full report.")


def send_daily_summaries(alerts: AlertManager, repos: Repositories | None, pnl: dict[str, float],
                         tracks: list[str], executors: dict[str, object] | None = None,
                         feed_health: FeedHealth | None = None) -> None:
    """One Telegram end-of-day summary per track: from MongoDB, or (11 Dec 2026 fix) built
    from the executors' in-memory trades when MongoDB is down. Each one also gives today's
    price feed downtime and the track's FEED_DOWN skips. Never raises."""
    today = ist_today()
    guard = getattr(repos, "guard", None)
    for track in tracks:
        try:
            if repos is None:
                raise RuntimeError("MongoDB was never connected")
            if guard is not None and not guard.available:
                raise RuntimeError("MongoDB unavailable")
            r = build_daily_report(repos, today, track)
            alerts.daily_summary(track, len(r.trades), r.wins, r.gross_pnl, r.charges, r.net_pnl,
                                 extra=feed_lines(r.feed_downtime_seconds, r.feed_outages, r.feed_down_skips))
            continue
        except Exception as exc:
            logging.getLogger(__name__).warning("Daily summary for %s from MongoDB failed (%s); "
                                                "using the trader's memory", track, short_error(exc))
        memory_summary(alerts, track, (executors or {}).get(track), pnl.get(track, 0.0),
                       memory_feed_lines(feed_health, track))


def memory_feed_lines(feed_health: FeedHealth | None, track: str) -> list[str]:
    """Feed downtime / FEED_DOWN skips from the trader's memory (MongoDB down)."""
    if feed_health is None:
        return []
    prefix = SKIPPED_EVENT.get(track, "engine.skipped").split(".")[0]
    return feed_lines(feed_health.downtime_today(utc_now()), feed_health.outages, feed_health.skips[prefix])


def memory_summary(alerts: AlertManager, track: str, executor: object, pnl: float,
                   extra: list[str] | None = None) -> None:
    """End-of-day summary from the executor's in-memory list of today's closed trades."""
    closed = getattr(executor, "closed_today", None)
    if executor is None or closed is None:
        alerts.send("End-of-day summary (from memory; MongoDB could not be read)",
                    [f"NET P&L today: Rs {pnl:+,.2f}", *(extra or [])], track)
        return
    trades = list(closed)
    wins = sum(1 for t in trades if t.net_pnl > 0)
    gross = round(sum(t.gross_pnl for t in trades), 2)
    charges = round(sum(t.charges for t in trades), 2)
    net = round(sum(t.net_pnl for t in trades), 2)
    alerts.daily_summary(track, len(trades), wins, gross, charges, net, note=MEMORY_NOTE, extra=extra or [])


def apply_settings_check(settings: object, profiles: list, alerts: AlertManager) -> tuple[list, str | None]:
    """Start-up worst-case settings check (risk/settings_validator.py). Returns the options
    profiles that may start, and a refusal message if the EQUITY track conflicts."""
    conflicts = {r.track: r for r in worst_case_conflicts(settings)}  # type: ignore[arg-type]
    if EQUITY_TRACK in conflicts:
        message = conflicts[EQUITY_TRACK].message()
        print(f"REFUSED (settings): {message}")
        logging.getLogger(__name__).error("Trader not started: %s", message)
        alerts.send("Trader NOT started: settings conflict", [message, "Fix it on the panel's Settings page."])
        return profiles, message
    allowed = []
    for profile in profiles:
        risk = conflicts.get(profile.track)
        if risk is None:
            allowed.append(profile)
            continue
        print(f"WARNING (settings): {risk.message()} The {profile.tag} track is NOT started.")
        logging.getLogger(__name__).error("%s not started: %s", profile.tag, risk.message())
        alerts.options_disabled(f"settings conflict: {risk.message()}", profile.track)
    return allowed, None


def wait_until(target_utc: object, max_seconds: float = 120) -> None:
    """Wait (1-second steps, Ctrl+C stops the wait) until target_utc, at most max_seconds."""
    deadline = time.monotonic() + max_seconds
    try:
        while utc_now() < target_utc and time.monotonic() < deadline:  # type: ignore[operator]
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AutoTrade AI live PAPER trader")
    parser.add_argument("--is-running", action="store_true",
                        help="only check whether a trader is running (exit code 3 if yes)")
    args = parser.parse_args([] if argv is None else argv)
    if args.is_running:
        pid = is_running(LOG_DIR / "paper_trader.lock")
        print(f"The paper trader is already running (PID {pid})." if pid else "No paper trader is running.")
        return ALREADY_RUNNING_EXIT_CODE if pid else 0

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass
    # Before logging is set up, so the screen log handler is non-blocking too.
    quickedit_off, console_out, console_err = install_nonblocking_console()
    instance = SingleInstanceLock(LOG_DIR / "paper_trader.lock")
    try:
        try:
            instance.acquire(retries=5)  # a panel status look must not block us
        except AlreadyRunningError as exc:
            print(f"{exc} Not starting a second copy.")
            return ALREADY_RUNNING_EXIT_CODE
        # An OLD stop flag (earlier run) must not stop this start; a fresh one (Stop
        # pressed in the control panel while we were starting) is respected.
        flag = StopFlag(LOG_DIR / STOP_FLAG_NAME)
        flag.clear_if_stale()
        watcher = StopWatcher(flag)
        try:
            with install_stop_signals(watcher):  # SIGTERM (systemctl stop) = graceful stop
                return run(quickedit_off, watcher)
        finally:
            if watcher.event.is_set():
                flag.clear()  # the stop request has been carried out
            instance.release()
    finally:
        restore_console(console_out, console_err)


def run(quickedit_off: bool, watcher: StopWatcher | None = None) -> int:
    watcher = watcher or StopWatcher(StopFlag(LOG_DIR / STOP_FLAG_NAME))
    log_file = setup_logging()
    logging.getLogger(__name__).info("Console: QuickEdit %s; screen output is non-blocking",
                                     "switched OFF" if quickedit_off else "unchanged (not a console?)")
    print("=" * 72)
    print(" AutoTrade AI — LIVE PAPER TRADER (simulation only, no real orders)")
    print(f" Log file: {log_file}")
    print("=" * 72)

    settings = get_settings()  # stops here if EXECUTION_MODE is not "paper"
    install_log_redaction(settings)
    # ONE request budget for every Angel One call (all tracks, threads and retries).
    budget = ApiBudget.from_settings(settings)
    install_budget(budget)
    print(format_settings_summary(settings, unknown_env_keys(), env_settings_to_move()))
    print("=" * 72)
    now = utc_now()
    if is_weekend(now):
        print("Today is a weekend; the NSE market is closed. Nothing to do.")
        return 0
    if now >= market_close_at(now):
        print("The market has closed for today (after 15:30 IST).")
        python = ".\\.venv\\Scripts\\python.exe" if sys.platform == "win32" else ".venv/bin/python"
        print(f"To see today's results run:  {python} scripts/daily_report.py")
        return 0

    # Telegram alerts (optional). Sending happens in a background thread.
    notifier = create_notifier(settings)
    alerts = AlertManager.from_settings(settings, notifier)
    options_profiles = [p for p in (OPTIONS_C, OPTIONS_C2, OPTIONS_C3, OPTIONS_C4) if p.enabled(settings)]
    # Worst-case check: ONE losing trade must fit in each track's daily loss limit
    # (options_c3 exempt). Equity conflict -> no start; options conflict -> that track is off.
    options_profiles, refusal = apply_settings_check(settings, options_profiles, alerts)
    if refusal is not None:
        notifier.close(timeout=10)  # type: ignore[attr-defined]
        return 1
    tracks = [EQUITY_TRACK] + [p.track for p in options_profiles]
    # "Bot STARTED" is sent once today's state has been read from MongoDB (below).

    # 11 Dec 2026: MongoDB SSL handshake errors (Atlas refusing our IP) during the day.
    # Adds this computer's IP to Atlas at once, then at most every 10 minutes (background).
    atlas_recovery = AtlasIpRecovery(settings, send=lambda title, lines: alerts.send(title, lines))

    def database_event(event: str, info: dict) -> None:
        reporter.database_event(event, info)
        alerts.database_event(event, info)
        atlas_recovery.on_db_event(event, info)

    def say_db(line: str) -> None:  # start-up MongoDB wait: console + alert
        print(line)
        if line.startswith("WARNING"):
            alerts.problem("mongodb", "MongoDB unavailable at start-up", [line, ATLAS_HINT])
        else:
            alerts.resolved("mongodb")

    client = mongo.create_client(settings)
    session = feed = live = retrier = executor = options = options_c2 = options_c3 = options_c4 = monitor = None
    option_candles = None
    feed_health: FeedHealth | None = None
    rest_poller: RestLtpPoller | None = None
    exit_code = 0
    host_lock: HostLock | None = None
    recorder: RunRecorder | None = None
    watchdog: LoopWatchdog | None = None
    repos: Repositories | None = None
    reporter = EventReporter(None)
    reporter.listeners.append(alerts.on_report)
    guard = DbGuard(ping=lambda: mongo.ping(client), listener=database_event)
    stop_reason = "finished"
    failed = False
    try:
        if not wait_for_database(lambda: mongo.ping(client), utc_now, time.sleep, say_db,
                                 until=market_close_at(now)):
            stop_reason, failed = "MongoDB unavailable at start-up", True
            return 1
        db = mongo.get_database(client, settings)
        # Cross-machine guard: never two computers trading the same database.
        host_lock = HostLock(db)
        try:
            host_lock.acquire()
        except ActiveHostError as exc:
            host_lock = None
            stop_reason = f"refused: another machine ({exc.host}) is running the trader"
            print(f"REFUSED: {exc}")
            alerts.send("Trader NOT started: another machine is active", [str(exc)])
            return ALREADY_RUNNING_EXIT_CODE
        host_lock.start_heartbeat(on_lost=watcher.request)
        mongo.ensure_indexes(db)
        # Records saved to logs\\unsaved_db_writes_*.jsonl during an earlier MongoDB outage go
        # into MongoDB FIRST, so restart recovery sees the real exits (not "STALE" positions).
        replay_pending(db, LOG_DIR, say=print)
        repos = guard.wrap(Repositories.from_db(db))
        reporter.audit_log = repos.audit_log
        reporter.info(f"Paper trader starting (MongoDB '{settings.mongodb_db}' connected)")

        watcher.raise_if_stopped()
        print("Logging in to Angel One (read-only)...")
        session = login(settings)
        scrip_rows = load_scrip_master()  # cached once per day; shared by both tracks
        equity_map = build_nse_equity_map(scrip_rows)
        symbols = load_nifty50_symbols()
        instruments = [equity_map[s] for s in symbols if s in equity_map]
        missing = [s for s in symbols if s not in equity_map]
        if missing:
            reporter.warning(f"not in Angel One's instrument list, skipped: {', '.join(missing)}")
        by_symbol = {i.symbol: i for i in instruments}
        reporter.info(f"Logged in. Trading universe: {len(instruments)} NIFTY 50 stocks")

        executor = create_executor(repos, settings=settings)
        strategy = EmaVwapRsiStrategy.from_settings(settings)
        engine = TradingEngine(settings, repos, strategy, executor, reporter)
        # Trade journal: strategy version + today's run record (a restart adds to it).
        recorder = RunRecorder(repos, settings, code_version=git_commit())
        journal = recorder.begin(utc_now(), {EQUITY_TRACK: build_version(
            strategy, EQUITY_TRACK, recorder.code_version)})
        engine.journal, executor.run_id = journal, journal.run_id
        engine.start(utc_now())  # restart safety
        refresh_open_prices(engine, session.gateway, by_symbol)
        # Telegram "Bot STARTED" with every track's P&L, trades, kill switch and open
        # positions; a kill switch that is already ON is reported at once.
        states = collect_startup_state(repos, settings, tracks, utc_now())
        alerts.started(settings, tracks, states)
        alerts.startup_kill_switches(states)

        square_off_at = ist_datetime(ist_today(now), settings.square_off_time)
        if utc_now() >= square_off_at:
            if executor.open_positions:
                reporter.info("It's after square-off time: closing reloaded paper positions now.")
                executor.square_off_all(utc_now(), "SQUARE_OFF")
            reporter.info("After 15:15 IST no new trades are taken. Stopping.")
            return 0

        # ONE rate limiter and ONE rate-limit breaker for all history requests:
        # warm-up, catch-up, background retries and the options futures.
        breaker = RateLimitBreaker(settings.history_rate_limit_pause_seconds,
                                   settings.history_resume_interval_seconds,
                                   settings.history_resume_window_seconds,
                                   state_file=LOG_DIR / "history_rate_limit.json")
        if breaker.is_open():
            reporter.warning(f"Angel One history requests are still paused for "
                             f"{int(breaker.seconds_left())}s (rate limit hit before this start)")
        fetcher = CandleFetcher(session.gateway, rate_limiter=history_rate_limiter(
            settings.history_requests_per_second, settings.history_requests_per_minute), breaker=breaker)
        gentle = (timedelta(minutes=settings.catch_up_background_under_minutes)
                  if settings.catch_up_background_under_minutes > 0 else None)
        print(f"Warming up indicators ({len(instruments)} symbols): MongoDB first, then only "
              f"missing candles from Angel One...")
        def progress(line: str) -> None:  # the warm-up prints often: a good moment to look
            print(line)
            watcher.raise_if_stopped()

        watcher.raise_if_stopped()
        result = warm_up(engine, fetcher, instruments, utc_now(), reporter, progress=progress,
                         defer_under=gentle)
        recorder.loaded([i.symbol for i in instruments], list(result.failed))
        # Background loader: failed warm-ups AND small gaps, one symbol at a time,
        # never while the rate-limit pause is on.
        retrier = WarmupRetrier([by_symbol[s] for s in result.failed],
                                load=lambda inst, at: warmup_frame(fetcher, inst, at),
                                stop_at=market_close_at(now), paused=breaker.is_open,
                                spacing_seconds=GAP_FILL_SPACING_SECONDS)
        for symbol, gap_from in result.deferred.items():
            retrier.add(by_symbol[symbol], gap_load(fetcher, gap_from), wait_seconds=0)
        retrier.start()

        aggregator = CandleAggregator(started_at=utc_now(), close_grace_seconds=3)
        # Every reconnect opens a NEW websocket with a fresh feed token (re-login at most once a
        # minute; if that fails, the old token is used and the next reconnect tries again).
        feed = MarketFeed(session, settings.angel_api_key.get_secret_value(),  # type: ignore[union-attr]
                          [i.token for i in instruments],
                          refresh_session=FeedSessionRefresher(lambda s: relogin(settings, s), session))
        # OPTIONS PAPER TRACKS: same login and websocket. Each one is started in its own
        # try/except: if one fails, only a warning is printed and everything else runs.
        history = None
        # A rate-limit pause during the options warm-up is waited out (max 10 min, ONE
        # Telegram message for all tracks); it never switches a track off.
        options_wait = RateLimitWait(say=reporter.warning, alert=alerts.send,
                                     check=watcher.raise_if_stopped)
        options_shared = OptionsShared()  # ONE strike set + ONE index-LTP poller for all tracks
        for profile in options_profiles:
            started = start_options_track(profile, settings, repos, scrip_rows, fetcher, session,
                                          feed, alerts, reporter, recorder, journal, history,
                                          waiter=options_wait, shared=options_shared)
            if started is None:
                continue
            history = started.track.history  # the next options track reuses these futures candles
            if profile is OPTIONS_C3:
                options_c3 = started
            elif profile is OPTIONS_C2:
                options_c2 = started
            elif profile is OPTIONS_C4:
                options_c4 = started
            else:
                options = started
        # Charts page: 1-min and 5-min candles of the subscribed option strikes, from the
        # same live ticks (no extra Angel One requests), written in the background.
        side_tracks = [t for t in (options, options_c2, options_c3, options_c4) if t is not None]
        universes = [t.track.universe for t in side_tracks]
        if universes:
            option_candles = build_option_candles(universes, db, guard)
            option_candles.start()
        # Price feed loss (14 Dec 2026): FEED_DOWN entry block on every track, REST prices for
        # open positions (ONE poller, max one request / 5 s, shared budget), Telegram alerts
        # with a DNS/TCP diagnosis, relogin after 10 min, exit (code 5) after 30 min.
        feed_health = FeedHealth(repos.system_state)
        reporter.listeners.append(feed_health.on_report)  # FEED_DOWN skips, for the summary
        for side in side_tracks:
            side.reporter.listeners.append(feed_health.on_report)
        rest_poller = RestLtpPoller(market_data_ltp(session.gateway))
        rest_poller.start()  # idle (no requests) until a position needs a REST price
        live = LiveSession(engine, aggregator, feed, {i.token: i.symbol for i in instruments},
                           reporter, gap_filler=GapFiller(fetcher, by_symbol, reporter,
                                                          background=retrier, background_under=gentle),
                           warmup_retrier=retrier,
                           side_tracks=side_tracks,
                           tick_listeners=[option_candles] if option_candles is not None else [],
                           exit_thread=True,  # prices + exits on their own thread
                           feed_health=feed_health, feed_alerts=FeedAlerts(alerts),
                           rest_exits=RestExitChecker(rest_poller, engine, by_symbol, side_tracks))
        if not wait_for_market_open(utc_now, time.sleep, reporter,
                                    heartbeat=lambda at: live.write_heartbeat(at, "waiting_for_open"),
                                    should_stop=watcher.should_stop):
            raise StopRequested(watcher.reason or "stop requested")
        aggregator.started_at = utc_now()
        # Stall monitor: no main-loop progress for STALL_ALERT_SECONDS -> thread dump,
        # alert with the main thread's top frame, NEW ENTRIES BLOCKED (exits keep running).
        watchdog = LoopWatchdog(
            alerts, stuck_after=timedelta(seconds=settings.stall_alert_seconds), dump_dir=LOG_DIR,
            main_thread_id=threading.main_thread().ident,
            exit_after=timedelta(minutes=settings.stall_exit_minutes) if settings.stall_exit_minutes else None,
            on_exit=lambda why: exit_after_stall(why, alerts, notifier, guard),
            status_file=LOG_DIR / LOOP_STATUS_FILE)
        engine.executor.risk.loop_status = watchdog
        engine.executor.risk.feed_status = feed_health  # FEED_DOWN: no entries while the feed is down
        for side in side_tracks:
            side.track.risk.loop_status = watchdog
            side.track.risk.feed_status = feed_health
        monitor = AlertMonitor(alerts, live, options, watchdog, options_c3=options_c3, options_c2=options_c2,
                               options_c4=options_c4)
        live.watchers.append(monitor)
        watchdog.start()
        reporter.info("Connecting to the live price feed. One line per 5-minute candle batch follows. "
                      "Press Ctrl+C to stop.")
        stop_reason = live.run(utc_now, should_stop=watcher.should_stop)
        if stop_reason == "stop requested":
            stop_reason = watcher.reason or stop_reason
        if stop_reason == FEED_LOST_STOP:  # clean exit; the supervisor restarts us
            exit_code, failed = FEED_LOST_EXIT_CODE, True
    except KeyboardInterrupt:
        stop_reason = "Ctrl+C pressed"
    except StopRequested as exc:
        stop_reason = str(exc) or "stop requested"
        print(f"Stopping: {stop_reason}.")
    except LoginError as exc:
        stop_reason, failed = "login failed", True
        alerts.login_failed(short_error(exc))
        print(f"LOGIN FAILED: {exc}")
        print("Check your .env values, or run scripts\\check_setup.py")
        return 1
    except Exception as exc:
        stop_reason, failed = f"error ({short_error(exc)})", True
        logging.getLogger(__name__).exception("Paper trader crashed")
        print(f"ERROR: {redact(f'{type(exc).__name__}: {exc}', settings, limit=300)}")
        print(f"Details are in {log_file}. It is safe to start the trader again.")
        return 1
    finally:
        if watchdog is not None:
            watchdog.stop()
        if retrier is not None:
            retrier.stop()
        if rest_poller is not None:
            rest_poller.stop()
        if feed is not None:
            feed.stop()
        if feed_health is not None:
            feed_health.save(utc_now())  # today's downtime (an open outage is continued after a restart)
        if option_candles is not None:
            option_candles.stop()  # writes the last chart candles (dropped if MongoDB is down)
        if live is not None:
            live.write_heartbeat(utc_now(), "stopped")
        if recorder is not None:  # how this run ended (saved before the final report)
            recorder.end(utc_now(), stop_reason, failed, retrier.pending if retrier is not None else [])
        if session is not None:
            session.logout()
        budget.log_summary()  # who used the Angel One request budget today
        if host_lock is not None:
            host_lock.release()
        if repos is not None:
            final_report(repos, guard, executor, stop_reason,
                         options_tracks=[p.track for p in options_profiles])
        finish_alerts(alerts, notifier, repos, executor, monitor, stop_reason, failed, tracks, feed_health)
        try:
            client.close()
        except Exception as exc:
            logging.getLogger(__name__).warning("Closing MongoDB failed: %s", short_error(exc))
    return exit_code


def exit_after_stall(reason: str, alerts: AlertManager, notifier: object, guard: DbGuard) -> None:
    """The main loop has been stuck for STALL_EXIT_MINUTES: save what we can and exit
    with STALL_EXIT_CODE, so start_trading_day.ps1 restarts the trader (open paper
    positions are reloaded from MongoDB). Called from the watchdog thread."""
    log = logging.getLogger(__name__)
    log.error("Exiting because %s", reason)
    try:
        alerts.send("Trader EXITING to restart (main loop stalled)", [
            f"Reason: {reason}", "The daily start script restarts it in about a minute; open "
            "paper positions are reloaded from MongoDB."])
        if guard.pending:
            path = LOG_DIR / f"unsaved_db_writes_{ist_today().isoformat()}.jsonl"
            log.error("%d queued MongoDB write(s) saved to %s", guard.save_unsent(path), path)
        notifier.close(timeout=10)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - we exit anyway
        log.error("Problem while exiting after a stall: %s", short_error(exc))
    finally:
        logging.shutdown()
        os._exit(STALL_EXIT_CODE)


def start_options_track(profile: OptionsProfile, settings: object, repos: Repositories,
                        scrip_rows: list, fetcher: CandleFetcher, session: object, feed: object,
                        alerts: AlertManager, reporter: EventReporter, recorder: RunRecorder,
                        journal: object, history: object = None, waiter: object = None,
                        shared: object = None) -> object:
    """Build one options paper track (options_c, options_c2, options_c4 or the options_c3
    experiment). Returns its IsolatedTrack, or None if it could not start (a warning is shown)."""
    try:
        isolated = build_options_track(settings, repos, scrip_rows, fetcher,  # type: ignore[arg-type]
                                       session.gateway, feed, utc_now(),  # type: ignore[attr-defined]
                                       profile=profile, history=history,  # type: ignore[arg-type]
                                       waiter=waiter, shared=shared)  # type: ignore[arg-type]
        isolated.reporter.listeners.append(alerts.on_report)
        track = isolated.track
        track.journal, track.executor.run_id = journal, journal.run_id  # type: ignore[attr-defined]
        exits = exit_params(profile, settings)
        recorder.add_track(profile.track, build_version(
            track.strategy, profile.track, recorder.code_version, name=profile.strategy_name,
            exit_params=exits), {
            "future": track.future_symbol, "options_expiry": track.universe.expiry.isoformat(),
            "expiry_day": track.universe.expiry_day,
            "lot_size": track.universe.lot_size, "stop_loss": profile.use_stops or exits is not None,
            "daily_limit": profile.use_daily_limit, "capital": track.capital, **({"exits": exits} if exits else {})})
        return isolated
    except StopRequested:
        raise  # a stop while waiting for the rate limit is not a track error
    except Exception as exc:
        logging.getLogger(__name__).exception("%s track could not start", profile.tag)
        reporter.warning(f"{profile.tag} track could not start ({short_error(exc)}); "
                         f"the other tracks continue without it.")
        alerts.options_disabled(f"could not start ({short_error(exc)})", profile.track)
        return None


def exit_params(profile: OptionsProfile, settings: object) -> dict | None:
    """Saved with the strategy version: the stop and trailing settings of options_c2 / options_c4,
    and the entry limits of options_c4. None for the other tracks."""
    if profile not in (OPTIONS_C2, OPTIONS_C4):
        return None
    names = ["atr_mult", "min_stop_pts", "max_stop_pts", "max_loss_rupees", "breakeven_at_r",
             "trail_lock_pct", "time_stop_min", "time_stop_min_r"]
    params = {name: getattr(settings, f"{profile.track}_{name}") for name in names}
    if profile is OPTIONS_C4:
        params |= {"entry_window": f"{settings.options_c4_entry_start_time:%H:%M}-"  # type: ignore[attr-defined]
                                   f"{settings.options_c4_entry_end_time:%H:%M}",  # type: ignore[attr-defined]
                   "max_trades_per_day": settings.options_c4_max_trades_per_day,  # type: ignore[attr-defined]
                   "cooldown_candles": settings.options_c4_cooldown_candles,  # type: ignore[attr-defined]
                   "expiry_day_mode": settings.c4_expiry_day_mode}  # type: ignore[attr-defined]
    return params


def finish_alerts(alerts: AlertManager, notifier: object, repos: Repositories | None,
                  executor: object, monitor: AlertMonitor | None, stop_reason: str, failed: bool,
                  tracks: list[str], feed_health: FeedHealth | None = None) -> None:
    """End-of-day summary (at 15:31, after a normal close), then "bot stopped". Never raises."""
    try:
        if monitor is not None:
            pnl = monitor.pnl_today()
        else:
            pnl = {EQUITY_TRACK: float(getattr(executor, "realised_pnl_today", 0.0) or 0.0)}
        now = utc_now()
        market_closed = stop_reason.startswith("market closed")
        if market_closed or (executor is not None and now >= ist_datetime(ist_today(now),
                                                                          get_settings().square_off_time)):
            if market_closed:
                wait_until(ist_datetime(ist_today(now), DAILY_SUMMARY_AT))
            send_daily_summaries(alerts, repos, pnl, tracks,
                                 executors=monitor.executors() if monitor is not None
                                 else {EQUITY_TRACK: executor}, feed_health=feed_health)
        alerts.stopped(stop_reason, failed, pnl if executor is not None else None)
    except Exception as exc:
        logging.getLogger(__name__).warning("Final alerts failed: %s", short_error(exc))
    try:
        notifier.close(timeout=15)  # type: ignore[attr-defined]
    except Exception as exc:
        logging.getLogger(__name__).warning("Closing Telegram alerts failed: %s", short_error(exc))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
