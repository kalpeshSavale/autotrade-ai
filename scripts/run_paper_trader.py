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
     Track C (OPTIONS_TRACK_ENABLED) and the options_c3 EXPERIMENT without
     stop-loss / daily limit (OPTIONS_C3_ENABLED). Each is isolated: if one
     fails, the other one and the equity track keep running.
If MongoDB goes down during the day, the trader keeps running: new entries
are blocked, open paper positions are still managed (stop-loss, target,
15:15 square-off), and the connection is retried with growing waits.
Press Ctrl+C at any time to stop cleanly (open paper positions are kept in
MongoDB and picked up again when you restart the same day).
A full log is written to logs\\paper_trader_<date>.log.
"""

import logging
import sys
import time
from datetime import time as clock_time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logzero  # noqa: E402

from autotrade.alerts.manager import ATLAS_HINT, AlertManager  # noqa: E402
from autotrade.alerts.monitor import AlertMonitor, LoopWatchdog  # noqa: E402
from autotrade.alerts.telegram import create_notifier  # noqa: E402
from autotrade.broker.instruments import build_nse_equity_map, load_scrip_master  # noqa: E402
from autotrade.broker.market_feed import MarketFeed  # noqa: E402
from autotrade.broker.session import LoginError, login  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.data.candle_aggregator import CandleAggregator  # noqa: E402
from autotrade.data.candles import CandleFetcher, history_rate_limiter  # noqa: E402
from autotrade.data.nifty50 import load_nifty50_symbols  # noqa: E402
from autotrade.data.warmup import warmup_frame  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.guard import DbGuard, wait_for_database  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.engine.catch_up import GapFiller, refresh_open_prices, warm_up  # noqa: E402
from autotrade.engine.live_session import LiveSession, wait_for_market_open  # noqa: E402
from autotrade.engine.market_hours import is_weekend, ist_datetime, market_close_at  # noqa: E402
from autotrade.engine.reporter import EventReporter  # noqa: E402
from autotrade.engine.trading_engine import TradingEngine  # noqa: E402
from autotrade.engine.warmup_retry import WarmupRetrier  # noqa: E402
from autotrade.execution.factory import create_executor  # noqa: E402
from autotrade.log_redaction import ConsoleFormatter, install_log_redaction, short_error  # noqa: E402
from autotrade.journal.runs import RunRecorder  # noqa: E402
from autotrade.journal.versions import build_version, git_commit  # noqa: E402
from autotrade.options.profiles import OPTIONS_C, OPTIONS_C3, OptionsProfile  # noqa: E402
from autotrade.options.setup import build_options_track  # noqa: E402
from autotrade.reports.daily_report import (build_daily_report, format_daily_report,  # noqa: E402
                                            format_memory_summary)
from autotrade.db.models import EQUITY_TRACK  # noqa: E402
from autotrade.settings_summary import format_settings_summary, unknown_env_keys  # noqa: E402
from autotrade.setup_check import redact  # noqa: E402
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy  # noqa: E402
from autotrade.timeutils import ist_today, utc_now  # noqa: E402

LOG_DIR = Path("logs")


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


def send_daily_summaries(alerts: AlertManager, repos: Repositories | None, pnl: dict[str, float],
                         tracks: list[str]) -> None:
    """One Telegram end-of-day summary per track (from MongoDB; from memory if it can't be read)."""
    today = ist_today()
    for track in tracks:
        try:
            if repos is None:
                raise RuntimeError("MongoDB was never connected")
            r = build_daily_report(repos, today, track)
            alerts.daily_summary(track, len(r.trades), r.wins, r.gross_pnl, r.charges, r.net_pnl)
        except Exception as exc:
            logging.getLogger(__name__).warning("Daily summary alert from MongoDB failed: %s",
                                                short_error(exc))
            alerts.send("End-of-day summary (from memory; MongoDB could not be read)",
                        [f"NET P&L today: Rs {pnl.get(track, 0.0):+,.2f}"], track)


def wait_until(target_utc: object, max_seconds: float = 120) -> None:
    """Wait (1-second steps, Ctrl+C stops the wait) until target_utc, at most max_seconds."""
    deadline = time.monotonic() + max_seconds
    try:
        while utc_now() < target_utc and time.monotonic() < deadline:  # type: ignore[operator]
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except AttributeError:
        pass
    log_file = setup_logging()
    print("=" * 72)
    print(" AutoTrade AI — LIVE PAPER TRADER (simulation only, no real orders)")
    print(f" Log file: {log_file}")
    print("=" * 72)

    settings = get_settings()  # stops here if EXECUTION_MODE is not "paper"
    install_log_redaction(settings)
    print(format_settings_summary(settings, unknown_env_keys()))
    print("=" * 72)
    now = utc_now()
    if is_weekend(now):
        print("Today is a weekend; the NSE market is closed. Nothing to do.")
        return 0
    if now >= market_close_at(now):
        print("The market has closed for today (after 15:30 IST).")
        print("To see today's results run:  .\\.venv\\Scripts\\python.exe scripts\\daily_report.py")
        return 0

    # Telegram alerts (optional). Sending happens in a background thread.
    notifier = create_notifier(settings)
    alerts = AlertManager.from_settings(settings, notifier)
    options_profiles = [p for p in (OPTIONS_C, OPTIONS_C3) if p.enabled(settings)]
    tracks = [EQUITY_TRACK] + [p.track for p in options_profiles]
    alerts.started(settings, tracks)

    def database_event(event: str, info: dict) -> None:
        reporter.database_event(event, info)
        alerts.database_event(event, info)

    def say_db(line: str) -> None:  # start-up MongoDB wait: console + alert
        print(line)
        if line.startswith("WARNING"):
            alerts.problem("mongodb", "MongoDB unavailable at start-up", [line, ATLAS_HINT])
        else:
            alerts.resolved("mongodb")

    client = mongo.create_client(settings)
    session = feed = live = retrier = executor = options = options_c3 = monitor = None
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
        mongo.ensure_indexes(db)
        repos = guard.wrap(Repositories.from_db(db))
        reporter.audit_log = repos.audit_log
        reporter.info(f"Paper trader starting (MongoDB '{settings.mongodb_db}' connected)")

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

        square_off_at = ist_datetime(ist_today(now), settings.square_off_time)
        if utc_now() >= square_off_at:
            if executor.open_positions:
                reporter.info("It's after square-off time: closing reloaded paper positions now.")
                executor.square_off_all(utc_now(), "SQUARE_OFF")
            reporter.info("After 15:15 IST no new trades are taken. Stopping.")
            return 0

        # ONE rate limiter for all history requests: warm-up, catch-up and retries.
        fetcher = CandleFetcher(session.gateway, rate_limiter=history_rate_limiter(
            settings.history_requests_per_second, settings.history_requests_per_minute))
        print(f"Warming up indicators ({len(instruments)} symbols): MongoDB first, then only "
              f"missing candles from Angel One...")
        result = warm_up(engine, fetcher, instruments, utc_now(), reporter, progress=print)
        recorder.loaded([i.symbol for i in instruments], list(result.failed))
        if result.failed:
            retrier = WarmupRetrier([by_symbol[s] for s in result.failed],
                                    load=lambda inst, at: warmup_frame(fetcher, inst, at),
                                    stop_at=market_close_at(now))
            retrier.start()

        aggregator = CandleAggregator(started_at=utc_now(), close_grace_seconds=3)
        feed = MarketFeed(session, settings.angel_api_key.get_secret_value(),  # type: ignore[union-attr]
                          [i.token for i in instruments])
        # OPTIONS PAPER TRACKS: same login and websocket. Each one is started in its own
        # try/except: if one fails, only a warning is printed and everything else runs.
        history = None
        for profile in options_profiles:
            started = start_options_track(profile, settings, repos, scrip_rows, fetcher, session,
                                          feed, alerts, reporter, recorder, journal, history)
            if started is None:
                continue
            history = started.track.history  # options_c3 reuses options_c's futures candles
            if profile is OPTIONS_C3:
                options_c3 = started
            else:
                options = started
        live = LiveSession(engine, aggregator, feed, {i.token: i.symbol for i in instruments},
                           reporter, gap_filler=GapFiller(fetcher, by_symbol, reporter),
                           warmup_retrier=retrier,
                           side_tracks=[t for t in (options, options_c3) if t is not None])
        wait_for_market_open(utc_now, time.sleep, reporter,
                             heartbeat=lambda at: live.write_heartbeat(at, "waiting_for_open"))
        aggregator.started_at = utc_now()
        watchdog = LoopWatchdog(alerts)  # "main loop stuck > 2 minutes" alert
        monitor = AlertMonitor(alerts, live, options, watchdog, options_c3=options_c3)
        live.watchers.append(monitor)
        watchdog.start()
        reporter.info("Connecting to the live price feed. One line per 5-minute candle batch follows. "
                      "Press Ctrl+C to stop.")
        stop_reason = live.run(utc_now)
    except KeyboardInterrupt:
        stop_reason = "Ctrl+C pressed"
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
        if feed is not None:
            feed.stop()
        if live is not None:
            live.write_heartbeat(utc_now(), "stopped")
        if recorder is not None:  # how this run ended (saved before the final report)
            recorder.end(utc_now(), stop_reason, failed, retrier.pending if retrier is not None else [])
        if session is not None:
            session.logout()
        if repos is not None:
            final_report(repos, guard, executor, stop_reason,
                         options_tracks=[p.track for p in options_profiles])
        finish_alerts(alerts, notifier, repos, executor, monitor, stop_reason, failed, tracks)
        try:
            client.close()
        except Exception as exc:
            logging.getLogger(__name__).warning("Closing MongoDB failed: %s", short_error(exc))
    return 0


def start_options_track(profile: OptionsProfile, settings: object, repos: Repositories,
                        scrip_rows: list, fetcher: CandleFetcher, session: object, feed: object,
                        alerts: AlertManager, reporter: EventReporter, recorder: RunRecorder,
                        journal: object, history: object = None) -> object:
    """Build one options paper track (options_c or the options_c3 experiment).
    Returns its IsolatedTrack, or None if it could not start (a warning is shown)."""
    try:
        isolated = build_options_track(settings, repos, scrip_rows, fetcher,  # type: ignore[arg-type]
                                       session.gateway, feed, utc_now(),  # type: ignore[attr-defined]
                                       profile=profile, history=history)  # type: ignore[arg-type]
        isolated.reporter.listeners.append(alerts.on_report)
        track = isolated.track
        track.journal, track.executor.run_id = journal, journal.run_id  # type: ignore[attr-defined]
        recorder.add_track(profile.track, build_version(
            track.strategy, profile.track, recorder.code_version, name=profile.strategy_name), {
            "future": track.future_symbol, "options_expiry": track.universe.expiry.isoformat(),
            "lot_size": track.universe.lot_size, "stop_loss": profile.use_stops,
            "daily_limit": profile.use_daily_limit, "capital": track.capital})
        return isolated
    except Exception as exc:
        logging.getLogger(__name__).exception("%s track could not start", profile.tag)
        reporter.warning(f"{profile.tag} track could not start ({short_error(exc)}); "
                         f"the other tracks continue without it.")
        alerts.options_disabled(f"could not start ({short_error(exc)})", profile.track)
        return None


def finish_alerts(alerts: AlertManager, notifier: object, repos: Repositories | None,
                  executor: object, monitor: AlertMonitor | None, stop_reason: str, failed: bool,
                  tracks: list[str]) -> None:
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
            send_daily_summaries(alerts, repos, pnl, tracks)
        alerts.stopped(stop_reason, failed, pnl if executor is not None else None)
    except Exception as exc:
        logging.getLogger(__name__).warning("Final alerts failed: %s", short_error(exc))
    try:
        notifier.close(timeout=15)  # type: ignore[attr-defined]
    except Exception as exc:
        logging.getLogger(__name__).warning("Closing Telegram alerts failed: %s", short_error(exc))


if __name__ == "__main__":
    raise SystemExit(main())
