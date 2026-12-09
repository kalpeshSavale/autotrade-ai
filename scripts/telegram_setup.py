"""Find your Telegram chat id and send a test alert.

Before running this:
  1. In Telegram, talk to @BotFather, send /newbot and follow the steps.
     It gives you a bot token. Put it in .env:  TELEGRAM_BOT_TOKEN=<token>
  2. Open your new bot in Telegram and send it any message (e.g. "hi").
Then run (PowerShell, from the project folder):
    .\\.venv\\Scripts\\python.exe scripts\\telegram_setup.py

It prints the chat id of everyone who messaged the bot recently. Paste yours
into .env as TELEGRAM_CHAT_ID=<number>, then run this script again: it sends
a test message so you can see alerts arrive on your phone.
The bot token is never printed.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autotrade.alerts.telegram import TelegramApi, TelegramError  # noqa: E402
from autotrade.config import get_settings  # noqa: E402
from autotrade.engine.market_hours import ist_clock  # noqa: E402
from autotrade.log_redaction import install_log_redaction, redact_text  # noqa: E402
from autotrade.timeutils import utc_now  # noqa: E402

TEST_MESSAGE = ("{clock} IST | System | PAPER\nTest message from AutoTrade AI.\n"
                "Telegram alerts are working. (Paper trading only, no real orders.)")


def chats_from_updates(updates: list[dict[str, Any]]) -> dict[str, str]:
    """chat id -> description, for every chat that sent the bot something."""
    chats: dict[str, str] = {}
    for update in updates or []:
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat")
            if not chat or "id" not in chat:
                continue
            name = chat.get("title") or " ".join(
                p for p in (chat.get("first_name"), chat.get("last_name")) if p)
            if chat.get("username"):
                name = f"{name} (@{chat['username']})".strip()
            chats[str(chat["id"])] = f"{chat.get('type', 'chat')}: {name or 'no name'}"
    return chats


def main(argv: list[str] | None = None, api_factory: Callable[[str], Any] = TelegramApi,
         say: Callable[[str], Any] = print) -> int:
    settings = get_settings()
    install_log_redaction(settings)
    token = settings.telegram_bot_token.get_secret_value().strip() if settings.telegram_bot_token else ""
    if not token:
        say("TELEGRAM_BOT_TOKEN is not set in .env.")
        say("In Telegram, message @BotFather, send /newbot, and put the token it gives you in .env as")
        say("    TELEGRAM_BOT_TOKEN=<token>")
        return 1
    api = api_factory(token)
    try:
        me = api.call("getMe") or {}
        say(f"Bot found: @{me.get('username', '?')} ({me.get('first_name', '')})")
        updates = api.call("getUpdates", timeout=0) or []
    except TelegramError as exc:
        say(f"Could not talk to Telegram: {exc}")
        say("Check TELEGRAM_BOT_TOKEN in .env (copy it again from @BotFather) and your internet.")
        return 1

    chats = chats_from_updates(updates)
    if chats:
        say("Chats that recently messaged the bot:")
        for chat_id, description in chats.items():
            say(f"    TELEGRAM_CHAT_ID={chat_id}    ({description})")
    else:
        say(f"Nobody has messaged @{me.get('username', 'your bot')} recently.")
        say("Open the bot in Telegram, press Start / send 'hi', then run this script again.")

    chat_id = str(settings.telegram_chat_id or "").strip()
    if not chat_id:
        if chats:
            say("Copy your line above into .env, then run this script again to send a test message.")
        return 0 if chats else 1
    try:
        api.call("sendMessage", chat_id=chat_id, text=TEST_MESSAGE.format(clock=ist_clock(utc_now())))
    except TelegramError as exc:
        say(f"Test message FAILED: {exc}")
        say("Check TELEGRAM_CHAT_ID in .env, and that you pressed Start in the bot's chat.")
        return 1
    say("Test message sent. Check Telegram on your phone. Alerts are ready.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # never show a raw traceback (it could contain the token)
        print(redact_text(f"ERROR: {type(error).__name__}: {error}"))
        raise SystemExit(1)
