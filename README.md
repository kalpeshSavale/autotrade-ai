# AutoTrade AI

Automated intraday trading system for Indian equities (NIFTY 50), using Angel One
SmartAPI for market data, MongoDB Atlas for storage and a Streamlit dashboard.

> **Phase 1 is PAPER TRADING ONLY.** The system can read market data but cannot place,
> modify or cancel real orders. This is enforced in code and checked by tests.

## Folder structure

```
autotrade_ai/
├── autotrade/                 Main Python package
│   ├── config.py              Loads settings from .env; EXECUTION_MODE must be "paper"
│   ├── errors.py              LiveTradingDisabledError
│   ├── timeutils.py           UTC/IST helpers (store UTC, display IST)
│   ├── setup_check.py         Logic behind scripts/check_setup.py
│   ├── broker/                Angel One access
│   │   ├── readonly_gateway.py  The ONLY way to talk to SmartAPI (read-only allowlist + route guard)
│   │   ├── instruments.py     Scrip master download (cached daily) → NSE symbol-to-token map
│   │   ├── rate_limiter.py    Max N requests per second
│   │   ├── session.py         Read-only login → tokens for the live price feed
│   │   ├── market_feed.py     SmartWebSocketV2 live prices (QUOTE mode), queue + reconnect
│   │   ├── rest_ltp.py        ONE REST price poller (max 1 request / 5 s) used while the feed is down
│   │   └── feed_diagnostics.py DNS + TCP test of the feed host when the feed is down
│   ├── data/                  Fetching and caching candles / quotes
│   │   ├── candles.py         5-minute candle download (rate limit, retries) → UTC DataFrame
│   │   ├── nifty50.py         Load/refresh the NIFTY 50 list
│   │   ├── warmup.py          Last 3 trading days of candles for indicator warm-up
│   │   └── candle_aggregator.py  Live ticks (paise, cumulative volume) → 5-minute candles
│   ├── indicators/            Technical indicators (EMA, RSI, VWAP, ...)
│   │   └── technicals.py      EMA, RSI (Wilder), VWAP (daily IST reset), volume average
│   ├── strategy/              Trading rules that produce buy/sell signals
│   │   ├── base.py            Strategy interface (returns Signal objects)
│   │   └── ema_vwap_rsi.py    EMA 9/21 cross + VWAP + RSI + volume (short off by default)
│   ├── risk/                  Position sizing, stop-loss, daily loss limits
│   │   └── risk_manager.py    1% risk sizing, no leverage, limits, time windows, kill switches
│   ├── execution/             Order execution (paper only)
│   │   ├── factory.py         Always returns the paper executor; anything else raises
│   │   ├── paper_executor.py  Simulated fills at the NEXT candle/tick, exits, P&L, MongoDB records
│   │   ├── fills.py           Slippage and stop-loss/target hit rules (stop-loss wins ties)
│   │   └── costs.py           Angel One intraday charges (brokerage, STT, exchange, SEBI, stamp, GST)
│   ├── engine/                Main loop that ties data → strategy → risk → execution
│   │   ├── trading_engine.py  On each closed candle: exits → signals → paper entries; 15:15 square-off
│   │   ├── state_recovery.py  Restart safety: reload today's positions/P&L, close old-day leftovers
│   │   ├── live_session.py    Live loop: ticks, candle close, feed reconnect, 30 s heartbeat, 15:30 stop
│   │   ├── feed_health.py     Feed down > 60 s: block entries (FEED_DOWN), relogin 10 min, exit 30 min
│   │   ├── rest_exits.py      REST prices for stop-loss/target/time stop while the feed is down
│   │   ├── catch_up.py        Warm-up, partial/missing candle repair, LTP refresh after restart
│   │   ├── reporter.py        Console lines, each also saved to MongoDB (audit_log "engine.*")
│   │   └── market_hours.py    09:15-15:30 IST helpers
│   ├── reports/
│   │   └── daily_report.py    A day's paper trades and P&L after charges
│   ├── db/                    MongoDB access (timestamps stored in UTC)
│   │   ├── mongo.py           Client (pool + timeouts), collection names, indexes
│   │   ├── models.py          Pydantic models for every collection
│   │   ├── repositories.py    Repositories.from_db(db) → all repositories
│   │   └── repo_*.py          candles, signals, paper_orders, paper_trades, positions,
│   │                          daily_summary, audit_log, system_state
│   └── backtest/              Running strategies on historical data
├── dashboard/                 Streamlit app (times shown in Asia/Kolkata)
├── scripts/                   Helper scripts you run by hand
│   ├── check_setup.py         PASS/FAIL table: .env keys, MongoDB, login, RELIANCE candles
│   ├── refresh_nifty50.py     Update config/nifty50.csv from NSE's official list
│   ├── run_paper_trader.py    LIVE PAPER trader for the market day (no real orders)
│   ├── daily_report.py        Print a day's paper trades and total P&L after charges
│   ├── replay_unsaved_writes.py  Save records left in logs\unsaved_db_writes_*.jsonl
│   ├── signal_diagnostics.py  Why (no) signals: failed conditions and near misses, from stored candles
│   ├── slippage_report.py     Past equity trades re-priced with a realistic slippage (report only)
│   └── api_usage_report.py    Angel One API calls per endpoint and caller, from a log
├── config/                    Non-secret configuration files
│   └── nifty50.csv            Current NIFTY 50 symbols
├── data_cache/                Downloaded files (scrip master), not committed
├── tests/                     pytest tests (broker mocked, MongoDB via mongomock)
├── requirements.txt           Python packages
├── pyproject.toml             pytest settings
├── .env.example               List of settings keys (copy to .env and fill in)
└── .env                       Your secrets — never committed, never shared
```

## Setup (Windows PowerShell)

```powershell
cd D:\Projects\autotrade_ai
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # only if you don't have a .env yet, then fill in values
pytest
python scripts\check_setup.py       # verify .env, MongoDB and Angel One login
python scripts\refresh_nifty50.py   # when NSE changes the index (twice a year)
```

## Running the live paper trader (market day)

Start it any time before 09:15 IST (it waits for the open), or mid-day (it carries on
from MongoDB). Nothing is ever sent to the exchange: orders are simulated.

```powershell
cd D:\Projects\autotrade_ai
.\.venv\Scripts\Activate.ps1
python scripts\check_setup.py        # all PASS?
python scripts\run_paper_trader.py   # leave this window open; Ctrl+C stops it cleanly
```

What you see: one line per 5-minute batch (`10:35 — 50 candles, 1 signal`) plus a line for
every SIGNAL, SKIPPED trade (with the reason), paper ENTRY, paper EXIT and the running
P&L. All paper positions are squared off at 15:15 and the program stops at 15:30.
Every console line is also stored in MongoDB (`audit_log`, events starting with `engine.`),
and a heartbeat is written every 30 seconds to `system_state` key `paper_trader_heartbeat`.
A full log is in `logs\paper_trader_<date>.log`.

After the session (or any time):

```powershell
python scripts\daily_report.py                    # today
python scripts\daily_report.py --date 2026-12-10  # another day
```

**Restarting:** if the program stops mid-day (crash, Ctrl+C, PC restart), just start it
again. Today's open paper positions, trade count and booked P&L are reloaded from MongoDB.
A position left open from a previous day is never carried over: it is closed at its last
known price (reason `STALE_PREVIOUS_DAY`) and counted on that earlier day.

Keep the Windows clock synced (Settings → Time & language → Sync now): candles close by
the PC clock.

## Settings

* `.env` holds **only secrets** (Angel One keys, MongoDB URI, Telegram token/chat id,
  optional `PANEL_PASSWORD`). See `.env.example`.
* Every other setting lives in `config/settings.json` (start from
  `config/settings.example.json`, or use the control panel). Priority:
  `config/settings.json` > `.env` > defaults. Old non-secret lines in `.env` still work;
  the panel shows them with a "move to settings" button.
* Changes apply at the **next start** of the bot. `EXECUTION_MODE` can never be changed.

## Control panel (web page)

```powershell
cd D:\Projects\autotrade_ai
.\.venv\Scripts\python.exe scripts\run_control_panel.py
```

Then open http://127.0.0.1:8501 in a browser on the same PC. Its pages are:

* **Home** — bot status, heartbeat, main-loop status, MongoDB, Angel One rate-limit
  pause, today's P&L and kill switch per track, and the last 20 signals.
* **Charts** (read only) — candlesticks with EMA 9, EMA 21 and VWAP (the strategy's own
  5-minute values, no look-ahead), volume with the 1.5× average line, and RSI with the
  allowed band. Markers show signals (skipped ones in grey, with the reason), entries and
  exits (with exit reason and net P&L). Stop-loss and target lines run from entry to exit;
  for options_c2 and options_c4 the stop is drawn as a stepped line through every recorded move.
  Options tracks show the NIFTY futures (signal source) above the option premium, and
  the two panels zoom together. Every panel title names the instrument, exchange, timeframe
  and date. Entry, SL, target and exit have price tags at the right axis. Tap a row of
  "Trades today" to open its chart, zoomed to one hour around that trade (buttons 30m / 1h /
  Day; the legend can be switched on). "Fill vs market" compares each fill with the high and
  low of its candle and shows the slippage; a fill outside that range is marked red. In market
  hours the page refreshes every 15 s, and open positions show their current stop-loss,
  target and unrealised P&L. Option premium candles (1-min and 5-min) are stored from
  the live ticks of the subscribed strikes from 15 Dec 2026 onwards, with no extra
  Angel One requests. Earlier days show only the entry and exit points.
* **Market Explainer** (read only, English or Hinglish) — what NIFTY futures or one stock is
  doing in plain words, which entry conditions of options_c and options_c4 are met or missing,
  what each track would do with a complete setup (option, stop, target, maximum loss), the real
  paper record of each track, a glossary and a timeline with one line per 5-minute candle. It is
  rule-based (no AI), uses only closed candles and can't place orders. It is not advice.
* **Controls** — Start, Stop, Restart and the kill switch. On Windows, Start runs
  `scripts\start_trading_day.ps1` in a new window. Stop is graceful.
* **Settings** — forms per track. Every change is written to the audit log and sent
  as a Telegram message.
* **Reports** (daily, trades, journal, options c vs c2 vs c3 vs c4, excluded days), **Setup** (setup
  checks, public IP for Atlas) and **Logs** (redacted logs and stall dumps).

The panel never shows secrets. Optional password: put
`PANEL_PASSWORD=<hash from scripts\hash_panel_password.py>` in `.env`.
With "Remember this device" the password is not asked again for 30 days
(`panel_remember_days`). This needs the `https://` address of `tailscale serve` or
http://127.0.0.1 on the same PC, because the login cookie is only sent over a safe connection.
"Log out" in the side menu ends it for this device or for all devices. After 5 wrong
passwords in 5 minutes the login form is locked until those 5 minutes have passed. The signing
secret is in `config/panel_login.json` (made automatically, not in git): don't share that file.
For the Linux server (systemd + Tailscale), see `deploy/README.md`.

## Options track c4 (trend continuation, PAPER ONLY, on by default)

Track c needs a FRESH EMA cross. Track c4 looks for a trend that is already running, pulls back and
then continues. It buys 1 lot of the ATM CALL (up) or PUT (down) when ALL of this is true on a
closed 5-minute NIFTY futures candle:

* trend: EMA 9 and EMA 21 in the same order for at least 2 closed candles; close on the trend side of VWAP
* pullback: the price touched EMA 9 (or came within 0.05%) in the last 3 candles, the signal candle included
* continuation: close above the previous candle's high (CALL) / below its low (PUT)
* RSI 55–72 (CALL) / 28–45 (PUT); volume at least 1.2x the 20-candle average
* entries 09:30–14:00, max 3 trades a day, 3 full candles of waiting after an exit, and only
  1 entry per trend leg (until the EMAs cross again)

The stop, trailing, hard cap, time stop and daily max loss work like c2, with c4's own numbers
(Settings page → "Options track c4"). Capital Rs 50,000. Any error switches only c4 off for the day.
Switch it off with `options_c4_enabled`.

**Expiry day:** `c4_expiry_day_mode` = `next_expiry` (default: buy the NEXT weekly expiry), `same` (buy
the contract that expires today) or `skip` (no new c4 trades that day). Tracks c, c2 and c3 always use
the next expiry on an expiry day. The journal, options_report and Charts show "expiry day", and
whether a contract was bought on the very day it expires.

What c4 would have done in the past (HINDSIGHT on stored candles, estimated option prices):

```powershell
.\.venv\Scripts\python.exe scripts\signal_diagnostics.py --from 2026-12-09 --to 2026-12-15 --track options_c4
```

`signal_diagnostics.py` also prints "live seen: yes / no" on every line: did the live trader record
the same result for that candle? If it says "no (live failed: ...)", the stored candle differs from
the one the trader used.

## Options track c2 (automatic stop + trailing target)

A third NIFTY options PAPER track, switched on with `options_c2_enabled` (Settings page →
"Options track c2"). It uses the same signals, entry window (09:30–14:00), 1 lot, buy-only
lock, fills and charges as track C, and the same 15:15 exit, opposite-cross exit and kill
switch. Only the exits differ:

* **Automatic stop:** at entry, ATR(14) of the 5-minute NIFTY futures candles × 1.0, kept
  between 25 and 60 futures points. Exit when the futures move that far against the
  position, or when a 5-minute futures candle closes beyond the signal candle's low
  (CALL) / high (PUT).
* **Hard cap:** exit when the premium loss reaches Rs 1,500 per lot.
* **R** = the estimated premium loss at the futures stop (recorded on every trade).
* **Trailing, no target:** at 1R gain the stop moves to breakeven + charges, then keeps
  50% of the best gain so far.
* **Time stop:** after 45 minutes, exit only if the gain is below 0.5R.
* **Daily limits:** max loss Rs 2,000 (with the worst-case check before each entry) and
  at most 3 trades a day. Any error switches only c2 off for the day.

Every number above is a setting. Compare it with track C and the c3 experiment:

```powershell
.\.venv\Scripts\python.exe scripts\options_report.py --compare --from 2026-12-01
.\.venv\Scripts\python.exe scripts\options_report.py --track options_c2 --from 2026-12-01
```

## Excluding a day from the statistics

If a day's results are known to be wrong (e.g. a bug), exclude that day for that track
instead of deleting trades. The data stays in MongoDB (`stats_exclusions` only lists the
days); the journal, options, comparison and panel reports skip it and print
`Excluded: <dates> (<reason>)`. Add `--include-excluded` to a report script, or switch on
"Include excluded days" in the panel, to count it anyway. The bot itself never reads this
list (the daily loss limit is unchanged). Add or remove days on the panel's Reports page
→ "Excluded days" (with confirmation), or:

```powershell
.\.venv\Scripts\python.exe scripts\stats_exclusions.py list
.\.venv\Scripts\python.exe scripts\stats_exclusions.py add equity_a 2026-12-09 "reason"
.\.venv\Scripts\python.exe scripts\stats_exclusions.py remove equity_a 2026-12-09
```

Every change is written to the audit log (`stats_exclusion.added` / `.removed`).

## Records not saved during a MongoDB outage

If MongoDB is still down when the trader stops, the waiting records (paper orders, trades,
position closes, signals, journal lines) are written to `logs\unsaved_db_writes_<date>.jsonl`.
The trader saves them by itself at the next start, BEFORE restart recovery, and moves the file
to `logs\replayed\`. To do it by hand (running it twice never creates a duplicate):

```powershell
.\.venv\Scripts\python.exe scripts\replay_unsaved_writes.py logs\unsaved_db_writes_2026-12-11.jsonl --dry-run
.\.venv\Scripts\python.exe scripts\replay_unsaved_writes.py logs\unsaved_db_writes_2026-12-11.jsonl --apply
```

## Safety design

1. **Config lock** – `EXECUTION_MODE` accepts only `paper`. Anything else stops the program at startup.
2. **Executor factory** – only a paper executor exists; asking for `live` raises `LiveTradingDisabledError`.
3. **Read-only gateway** – only login, feed token, candles, LTP, market quotes, scrip search and logout are allowed.
4. **Route guard** – the SmartAPI SDK's internal `_request` is wrapped so any order/GTT/EDIS route is
   refused before it reaches the network, even if someone calls the raw SDK directly.
5. **Source scan test** – a test reads every project `.py` file and fails if order-placement code appears.

## Manual kill switch

To stop all paper trading immediately, use **Controls → Manual kill switch** in the
control panel, or set `kill_switch` to `true` in the MongoDB `system_state` collection (document `{"key": "kill_switch", "value": true}`). Open paper
positions are closed at their latest price and no new trades are taken until you set it
back to `false`. The daily loss switch (2% of capital by default) turns itself on for the
rest of the day and resets the next trading day.

Note: the SmartAPI SDK writes its own error logs to a `logs/` folder, and those logs can contain
session tokens. `logs/` is in `.gitignore`; don't share its contents.
