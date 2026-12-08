"""Live PAPER trader for NIFTY 50. No real orders are ever sent.

Run from the project folder (PowerShell), ideally before 09:15 IST:
    .\\.venv\\Scripts\\python.exe scripts\\run_paper_trader.py

What it does:
  1. Read-only login to Angel One; load the NIFTY 50 symbols and tokens.
  2. Reload today's paper state from MongoDB (safe to restart mid-day).
  3. Warm up indicators with the last 3 trading days of 5-minute candles.
  4. If it's before 09:15, wait for the market to open.
  5. Stream live prices (websocket), build 5-minute candles, and run the
     strategy -> risk manager -> paper executor on every closed candle.
  6. Square off all paper positions at 15:15; stop at 15:30.
Press Ctrl+C at any time to stop cleanly (open paper positions are kept in
MongoDB and picked up again when you restart the same day).
A full log is written to logs\\paper_trader_<date>.log.
"""

import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logzero  # noqa: E402

from autotrade.broker.instruments import load_nse_equity_map  # noqa: E402
from autotrade.broker.market_feed import MarketFeed  # noqa: E402
from autotrade.broker.session import LoginError, login  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.data.candle_aggregator import CandleAggregator  # noqa: E402
from autotrade.data.candles import CandleFetcher  # noqa: E402
from autotrade.data.nifty50 import load_nifty50_symbols  # noqa: E402
from autotrade.db import mongo  # noqa: E402
from autotrade.db.repositories import Repositories  # noqa: E402
from autotrade.engine.catch_up import GapFiller, refresh_open_prices, warm_up  # noqa: E402
from autotrade.engine.live_session import LiveSession, wait_for_market_open  # noqa: E402
from autotrade.engine.market_hours import is_weekend, ist_datetime, market_close_at  # noqa: E402
from autotrade.engine.reporter import EventReporter  # noqa: E402
from autotrade.engine.trading_engine import TradingEngine  # noqa: E402
from autotrade.execution.factory import create_executor  # noqa: E402
from autotrade.reports.daily_report import build_daily_report, format_daily_report  # noqa: E402
from autotrade.setup_check import redact  # noqa: E402
from autotrade.strategy.ema_vwap_rsi import EmaVwapRsiStrategy  # noqa: E402
from autotrade.timeutils import ist_today, utc_now  # noqa: E402

LOG_DIR = Path("logs")


def setup_logging() -> Path:
    """Full detail to a log file; only warnings on screen (the trader prints its own lines)."""
    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / f"paper_trader_{ist_today().isoformat()}.log"
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    console = logging.StreamHandler()
    console.setLevel(logging.WARNING)
    console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(console)
    # The SmartAPI SDK logs every websocket message at INFO level; hide that noise.
    logzero.loglevel(logging.WARNING)
    return log_file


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
    now = utc_now()
    if is_weekend(now):
        print("Today is a weekend; the NSE market is closed. Nothing to do.")
        return 0
    if now >= market_close_at(now):
        print("The market has closed for today (after 15:30 IST).")
        print("To see today's results run:  .\\.venv\\Scripts\\python.exe scripts\\daily_report.py")
        return 0

    client = mongo.create_client(settings)
    session = feed = live = None
    repos = None
    stop_reason = "finished"
    try:
        mongo.ping(client)
        db = mongo.get_database(client, settings)
        mongo.ensure_indexes(db)
        repos = Repositories.from_db(db)
        reporter = EventReporter(repos.audit_log)
        reporter.info(f"Paper trader starting (MongoDB '{settings.mongodb_db}' connected)")

        print("Logging in to Angel One (read-only)...")
        session = login(settings)
        equity_map = load_nse_equity_map()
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
        engine.start(utc_now())  # restart safety
        refresh_open_prices(engine, session.gateway, by_symbol)

        square_off_at = ist_datetime(ist_today(now), settings.square_off_time)
        if utc_now() >= square_off_at:
            if executor.open_positions:
                reporter.info("It's after square-off time: closing reloaded paper positions now.")
                executor.square_off_all(utc_now(), "SQUARE_OFF")
            reporter.info("After 15:15 IST no new trades are taken. Stopping.")
            return 0

        fetcher = CandleFetcher(session.gateway)
        print(f"Warming up indicators with the last 3 trading days ({len(instruments)} symbols, "
              f"about {len(instruments) // 3 + 5} seconds)...")
        warm_up(engine, fetcher, instruments, utc_now(), reporter, progress=print)

        aggregator = CandleAggregator(started_at=utc_now(), close_grace_seconds=3)
        feed = MarketFeed(session, settings.angel_api_key.get_secret_value(),  # type: ignore[union-attr]
                          [i.token for i in instruments])
        live = LiveSession(engine, aggregator, feed, {i.token: i.symbol for i in instruments},
                           reporter, gap_filler=GapFiller(fetcher, by_symbol, reporter))
        wait_for_market_open(utc_now, time.sleep, reporter,
                             heartbeat=lambda at: live.write_heartbeat(at, "waiting_for_open"))
        aggregator.started_at = utc_now()
        reporter.info("Connecting to the live price feed. One line per 5-minute candle batch follows. "
                      "Press Ctrl+C to stop.")
        stop_reason = live.run(utc_now)
    except KeyboardInterrupt:
        stop_reason = "Ctrl+C pressed"
    except LoginError as exc:
        stop_reason = "login failed"
        print(f"LOGIN FAILED: {exc}")
        print("Check your .env values, or run scripts\\check_setup.py")
        return 1
    except Exception as exc:
        stop_reason = "error"
        logging.getLogger(__name__).exception("Paper trader crashed")
        print(f"ERROR: {redact(f'{type(exc).__name__}: {exc}', settings, limit=300)}")
        print(f"Details are in {log_file}. It is safe to start the trader again.")
        return 1
    finally:
        if feed is not None:
            feed.stop()
        if live is not None:
            live.write_heartbeat(utc_now(), "stopped")
        if session is not None:
            session.logout()
        if repos is not None:
            print()
            print(f"Stopped: {stop_reason}.")
            report = build_daily_report(repos, ist_today())
            print(format_daily_report(report))
            if report.still_open:
                print("Open paper positions are saved in MongoDB. If you restart today they are "
                      "picked up again; a leftover from an earlier day is closed automatically.")
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
