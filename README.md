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
│   ├── broker/                Angel One access
│   │   └── readonly_gateway.py  The ONLY way to talk to SmartAPI (read-only allowlist + route guard)
│   ├── data/                  Fetching and caching candles / quotes
│   ├── indicators/            Technical indicators (EMA, RSI, VWAP, ...)
│   ├── strategy/              Trading rules that produce buy/sell signals
│   ├── risk/                  Position sizing, stop-loss, daily loss limits
│   ├── execution/             Order execution
│   │   ├── factory.py         Always returns the paper executor; anything else raises
│   │   └── paper.py           Simulated (paper) executor
│   ├── engine/                Main loop that ties data → strategy → risk → execution
│   ├── db/                    MongoDB access (timestamps stored in UTC)
│   └── backtest/              Running strategies on historical data
├── dashboard/                 Streamlit app (times shown in Asia/Kolkata)
├── scripts/                   Helper scripts you run by hand
├── config/                    Non-secret configuration files (e.g. symbol lists)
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
```

## Safety design

1. **Config lock** – `EXECUTION_MODE` accepts only `paper`. Anything else stops the program at startup.
2. **Executor factory** – only a paper executor exists; asking for `live` raises `LiveTradingDisabledError`.
3. **Read-only gateway** – only login, feed token, candles, LTP, market quotes, scrip search and logout are allowed.
4. **Route guard** – the SmartAPI SDK's internal `_request` is wrapped so any order/GTT/EDIS route is
   refused before it reaches the network, even if someone calls the raw SDK directly.
5. **Source scan test** – a test reads every project `.py` file and fails if order-placement code appears.

Note: the SmartAPI SDK writes its own error logs to a `logs/` folder, and those logs can contain
session tokens. `logs/` is in `.gitignore`; don't share its contents.
