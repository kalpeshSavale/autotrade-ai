"""Short categories for skip reasons, so they can be counted in reports.

The exact reason text is always stored too; the code only groups them, e.g.
"outside entry window 09:30-14:45 IST (now 09:25 IST)" -> TIME_WINDOW.
"""

from __future__ import annotations

# (code, words that identify it) - checked in this order, first match wins.
SKIP_CODES: list[tuple[str, tuple[str, ...]]] = [
    # Pre-entry worst-case check (must come before DAILY_LOSS: its text says "daily loss").
    ("daily_loss_precheck", ("daily loss pre-check",)),
    ("LOOP_STALLED", ("main loop is stalled",)),
    ("FEED_DOWN", ("price feed is down",)),
    ("KILL_SWITCH", ("kill switch",)),
    ("DAILY_LOSS", ("daily loss", "daily max loss", "options track stopped")),
    ("DB_DOWN", ("mongodb",)),
    # options_c4 only
    ("EXPIRY_DAY", ("options expiry day",)),
    ("COOLDOWN", ("cooldown: waiting",)),
    ("LEG_USED", ("trend leg already used",)),
    ("TIME_WINDOW", ("entry window",)),
    ("SQUARE_OFF", ("square-off",)),
    ("MAX_TRADES", ("trades per day",)),
    ("ALREADY_IN_POSITION", ("already have", "already waiting", "an entry is already")),
    ("MAX_POSITIONS", ("open positions reached", "max 1 open options position")),
    ("QTY_ZERO", ("quantity is 0",)),
    ("CAPITAL", ("more than options capital",)),
    ("NO_PRICE", ("no nifty spot price", "no price for")),
    ("EXIT_PENDING", ("exit is still pending",)),
    ("EXPIRED", ("expired overnight",)),
]
OTHER = "OTHER"


def skip_code(reason: str | None) -> str:
    text = (reason or "").lower()
    for code, words in SKIP_CODES:
        if any(word in text for word in words):
            return code
    return OTHER
