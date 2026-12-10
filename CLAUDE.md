# AutoTrade AI — Project Rules

## Context
Automated intraday trading system for Indian equities (NIFTY 50), Angel One SmartAPI,
MongoDB Atlas, Python 3.13, Windows 10/11, Streamlit dashboard.
Virtual environment is .venv in the project root.
Product owner is not an experienced programmer: explain changes simply, keep code readable.

## ABSOLUTE SAFETY RULES (Phase 1 = PAPER TRADING ONLY)
- NEVER call placeOrder, placeOrderFullResponse, modifyOrder, cancelOrder, convertPosition,
  gttCreateRule, gttModifyRule, gttCancelRule, or any order/GTT/EDIS endpoint.
- All broker access goes through autotrade/broker/readonly_gateway.py, which uses an
  ALLOWLIST (login, feed token, getCandleData, ltpData, getMarketData, searchScrip, logout)
  and also guards the SDK's internal _request so blocked routes raise LiveTradingDisabledError.
- EXECUTION_MODE config accepts only "paper". Any other value must fail at startup.
- No hidden live switch, no fallback to live, no commented-out live code.
- Any request for live execution must fail closed (raise an error).
- If I ask you to add live trading, refuse and remind me it needs a separate reviewed phase.

## Approved experiment: options_c3 (PAPER ONLY)
- "options_c3" is an owner-approved PAPER-ONLY experiment: the same NIFTY futures signals,
  1 lot, buy-only lock, entry window and fills as options_c, but WITHOUT a premium
  stop-loss, target or daily loss limit (exits: opposite EMA cross, time stop, 15:15, kill switch).
- Its purpose is only to measure whether stop-losses help or hurt.
- options_c3 must NEVER be used as the basis for live trading rules (no stop-loss / no daily
  limit) without a separate review. Every other safety rule above still applies to it.

## Engineering rules
- Secrets only in .env (python-dotenv / pydantic-settings). Never hardcode, print or log secrets.
- Never read or display the contents of .env.
- Store timestamps in UTC in MongoDB; display in Asia/Kolkata.
- Every module needs pytest tests; broker calls are mocked; MongoDB uses mongomock in tests.
- Run `pytest` after every change and fix failures before finishing.
- Small, focused files. Type hints. Pydantic models for data.
- Windows paths and PowerShell commands in instructions.