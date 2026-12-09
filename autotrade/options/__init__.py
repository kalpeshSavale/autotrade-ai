"""OPTIONS PAPER TRACK (Track C): NIFTY index options, PAPER ONLY.

Signals come from NIFTY futures 5-minute candles (same EMA/VWAP/RSI/volume
rules as the equity track, plus the mirror SHORT rule). A LONG signal buys an
ATM CALL, a SHORT signal buys an ATM PUT. The track only ever BUYS an option
and later SELLS THAT SAME option to close it: it never writes (sells) options.
Nothing here talks to the broker's order system; all fills are simulated.
"""
