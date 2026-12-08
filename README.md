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
│   │   └── rate_limiter.py    Max N requests per second
│   ├── data/                  Fetching and caching candles / quotes
│   │   ├── candles.py         5-minute candle download (rate limit, retries) → UTC DataFrame
│   │   └── nifty50.py         Load/refresh the NIFTY 50 list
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
│   └── refresh_nifty50.py     Update config/nifty50.csv from NSE's official list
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

## Safety design

1. **Config lock** – `EXECUTION_MODE` accepts only `paper`. Anything else stops the program at startup.
2. **Executor factory** – only a paper executor exists; asking for `live` raises `LiveTradingDisabledError`.
3. **Read-only gateway** – only login, feed token, candles, LTP, market quotes, scrip search and logout are allowed.
4. **Route guard** – the SmartAPI SDK's internal `_request` is wrapped so any order/GTT/EDIS route is
   refused before it reaches the network, even if someone calls the raw SDK directly.
5. **Source scan test** – a test reads every project `.py` file and fails if order-placement code appears.

## Manual kill switch

To stop all paper trading immediately, set `kill_switch` to `true` in the MongoDB
`system_state` collection (document `{"key": "kill_switch", "value": true}`). Open paper
positions are closed at their latest price and no new trades are taken until you set it
back to `false`. The daily loss switch (2% of capital by default) turns itself on for the
rest of the day and resets the next trading day.

Note: the SmartAPI SDK writes its own error logs to a `logs/` folder, and those logs can contain
session tokens. `logs/` is in `.gitignore`; don't share its contents.
