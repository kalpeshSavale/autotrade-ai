"""All texts of the Market Explainer, in English and Hinglish (Roman script).

Fixed sentences with numbers filled in: no AI, no internet. The rules (explainer_rules.py)
only choose WHICH sentence; this file only says it. Every key has both languages with the
same {placeholders} (tests check that).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Language = Literal["en", "hi"]
LANGUAGE_NAMES: dict[str, str] = {"en": "English", "hi": "Hinglish"}


@dataclass(frozen=True)
class Msg:
    """A sentence (its key) and the numbers in it, in no language yet."""

    key: str
    values: dict[str, Any] = field(default_factory=dict)


def msg(key: str, **values: Any) -> Msg:
    return Msg(key, values)


TEXTS: dict[str, tuple[str, str]] = {  # key: (English, Hinglish)
    # --- trend
    "trend_up": ("EMA {fast} is above EMA {slow} (by {gap} points): the short-term trend is UP.",
                 "EMA {fast}, EMA {slow} se upar hai ({gap} points): short-term trend UPAR hai."),
    "trend_down": ("EMA {fast} is below EMA {slow} (by {gap} points): the short-term trend is DOWN.",
                   "EMA {fast}, EMA {slow} se neeche hai ({gap} points): short-term trend NEECHE hai."),
    "trend_flat": ("EMA {fast} and EMA {slow} are equal: no clear trend.",
                   "EMA {fast} aur EMA {slow} barabar hain: koi clear trend nahi."),
    "cross_up": ("Fresh cross: EMA {fast} moved above EMA {slow} on this candle.",
                 "Fresh cross: isi candle par EMA {fast}, EMA {slow} ke upar gaya."),
    "cross_down": ("Fresh cross: EMA {fast} moved below EMA {slow} on this candle.",
                   "Fresh cross: isi candle par EMA {fast}, EMA {slow} ke neeche gaya."),
    "vwap_above": ("Price is {pct}% ({points} points) above VWAP: buyers pay more than today's average price.",
                   "Price VWAP se {pct}% ({points} points) upar hai: buyers aaj ke average price se zyada de rahe "
                   "hain."),
    "vwap_below": ("Price is {pct}% ({points} points) below VWAP: sellers accept less than today's average price.",
                   "Price VWAP se {pct}% ({points} points) neeche hai: sellers aaj ke average price se kam mein bech "
                   "rahe hain."),
    "vwap_at": ("Price is exactly at VWAP, today's average price.",
                "Price bilkul VWAP par hai, yaani aaj ka average price."),
    # --- momentum
    "rsi_very_high": ("RSI is {rsi}: very strong, but the move may already be stretched.",
                      "RSI {rsi} hai: bahut strong, par move shayad pehle hi kaafi ho chuka hai."),
    "rsi_high": ("RSI is {rsi}: momentum is up.", "RSI {rsi} hai: momentum upar ki taraf hai."),
    "rsi_middle": ("RSI is {rsi}: momentum is neutral, neither side is in control.",
                   "RSI {rsi} hai: momentum neutral hai, na buyers na sellers control mein hain."),
    "rsi_low": ("RSI is {rsi}: momentum is down.", "RSI {rsi} hai: momentum neeche ki taraf hai."),
    "rsi_very_low": ("RSI is {rsi}: very weak, but the fall may already be stretched.",
                     "RSI {rsi} hai: bahut weak, par giravat shayad pehle hi kaafi ho chuki hai."),
    # --- volume
    "volume_high_buyers": (
        "Volume is {ratio}x the average: many traders are active and buyers are stronger right now.",
        "Volume average se {ratio} guna hai: abhi bahut traders active hain aur buyers zyada strong hain."),
    "volume_high_sellers": (
        "Volume is {ratio}x the average: many traders are active and sellers are stronger right now.",
        "Volume average se {ratio} guna hai: abhi bahut traders active hain aur sellers zyada strong hain."),
    "volume_high_even": (
        "Volume is {ratio}x the average: many traders are active, but buyers and sellers are equal.",
        "Volume average se {ratio} guna hai: bahut traders active hain, par buyers aur sellers barabar hain."),
    "volume_normal": ("Volume is {ratio}x the average: normal activity.",
                      "Volume average ka {ratio} guna hai: normal activity."),
    "volume_low": ("Volume is only {ratio}x the average: few traders are active, so moves are less reliable.",
                   "Volume average ka sirf {ratio} guna hai: kam traders active hain, isliye move par bharosa kam "
                   "hai."),
    "volume_none": ("The volume average is not known yet.", "Volume ka average abhi pata nahi hai."),
    "volume_units_futures": (
        "This candle: {volume} quantity ({lots} lots of {lot}). Average of {n} candles: {average}.",
        "Is candle mein: {volume} quantity ({lots} lots, 1 lot = {lot}). {n} candles ka average: {average}."),
    "volume_units_shares": ("This candle: {volume} shares. Average of {n} candles: {average}.",
                            "Is candle mein: {volume} shares. {n} candles ka average: {average}."),
    # --- day range, time, expiry
    "day_range": (
        "Price is {below_high} points below the day high ({high}) and {above_low} points above the day low ({low}).",
        "Price din ke high ({high}) se {below_high} points neeche aur din ke low ({low}) se {above_low} points upar "
        "hai."),
    "time_before": ("{time}: new entries start at {start}. The first minutes are often jumpy.",
                    "{time}: nayi entries {start} se shuru hoti hain. Shuru ke minute aksar bahut uchhalte hain."),
    "time_open": ("{time}: entries are allowed until {end}.", "{time}: entries {end} tak allowed hain."),
    "time_after": ("{time}: no new entries after {end}. Open trades are closed at {close} at the latest.",
                   "{time}: {end} ke baad nayi entry nahi. Open trades zyada se zyada {close} tak band ho jaate "
                   "hain."),
    "expiry_today": ("Today is an options EXPIRY DAY: premiums can move very fast and lose value quickly.",
                     "Aaj options ka EXPIRY DAY hai: premium bahut tez hil sakta hai aur value jaldi gir sakti hai."),
    "expiry_not_today": ("Not an expiry day. The options in use expire on {expiry} ({days} days left).",
                         "Aaj expiry day nahi hai. Jo options use ho rahe hain unki expiry {expiry} ko hai ({days} "
                         "din baaki)."),
    "warming_up": ("Not enough candles yet to calculate the indicators.",
                   "Indicators nikalne ke liye abhi candles kam hain."),
    # --- checklist
    "cross_ok": ("Fresh EMA cross in this direction", "Is direction mein fresh EMA cross"),
    "cross_missing": ("Needs a fresh EMA {fast}/{slow} cross {direction}; this candle has none",
                      "Signal ke liye EMA {fast}/{slow} ka fresh cross {direction} chahiye, is candle par nahi hai"),
    "trend_ok": ("EMA trend holds for {n} closed candles", "EMA trend {n} closed candles se bana hua hai"),
    "trend_missing": ("Needs EMA {fast} {direction} EMA {slow} for {n} closed candles",
                      "Signal ke liye EMA {fast} ko {n} closed candles tak EMA {slow} {direction} hona chahiye"),
    "pullback_ok": ("Price came back to EMA {fast} in the last {n} candles",
                    "Pichhli {n} candles mein price EMA {fast} tak wapas aaya"),
    "pullback_missing": ("Needs a pullback to EMA {fast} ({ema}) within {n} candles; price stayed away",
                         "Signal ke liye {n} candles mein EMA {fast} ({ema}) tak pullback chahiye; price door raha"),
    "resume_ok": ("Candle closed beyond the previous candle ({level}): the trend goes on",
                  "Candle pichhli candle ke paar ({level}) band hui: trend aage badh raha hai"),
    "resume_missing": ("Needs a close {direction} {level} (previous candle), now {close}",
                       "Signal ke liye {level} (pichhli candle) {direction} close chahiye, abhi {close} hai"),
    "vwap_ok": ("Price is on the right side of VWAP ({vwap})", "Price VWAP ({vwap}) ki sahi side par hai"),
    "vwap_missing": ("Needs a close {direction} VWAP {vwap}, now {close}",
                     "Signal ke liye VWAP {vwap} {direction} close chahiye, abhi {close} hai"),
    "rsi_ok": ("RSI {rsi} is inside {low}-{high}", "RSI {rsi}, {low}-{high} ke andar hai"),
    "rsi_missing": ("Needs RSI {low}-{high}, now {rsi}", "Signal ke liye RSI {low}-{high} chahiye, abhi {rsi} hai"),
    "volume_ok": ("Volume {ratio}x is enough (needs {need}x)", "Volume {ratio}x kaafi hai ({need}x chahiye)"),
    "volume_missing": ("The signal needs volume {need}x, now it is {ratio}x",
                       "Signal ke liye volume {need}x chahiye, abhi {ratio}x hai"),
    "window_ok": ("Inside the entry time {start}-{end}", "Entry time {start}-{end} ke andar"),
    "window_missing": ("Entries only {start}-{end}; this candle closed at {time}",
                       "Entry sirf {start}-{end} mein; yeh candle {time} par band hui"),
    "cooldown_ok": ("No waiting time after an exit", "Exit ke baad ka waiting time nahi bacha"),
    "cooldown_missing": ("Waiting {n} full candles after the last exit, until {until}",
                         "Pichhle exit ke baad {n} poori candles ka wait, {until} tak"),
    "leg_ok": ("No trade yet in this trend leg", "Is trend leg mein abhi tak trade nahi hua"),
    "leg_missing": ("This trend leg already had its 1 trade; needs a new EMA cross first",
                    "Is trend leg ka 1 trade ho chuka hai; pehle naya EMA cross chahiye"),
    # --- other reasons why a track would not enter
    "block_position": ("This track already holds {symbol}: no second trade.",
                       "Is track ke paas pehle se {symbol} hai: doosra trade nahi."),
    "block_stopped": ("The track is stopped for today: {reason}", "Track aaj ke liye band hai: {reason}"),
    "block_kill": ("The manual kill switch is ON: no new trades.", "Manual kill switch ON hai: naye trades nahi."),
    "block_max_trades": ("{count} of {limit} trades used today: no new trade.",
                         "Aaj {limit} mein se {count} trades ho chuke: naya trade nahi."),
    "block_expiry": ("Expiry day: this track takes no new trades today (setting).",
                     "Expiry day: yeh track aaj naye trades nahi leta (setting)."),
    "block_disabled": ("This track is switched off in the settings.", "Yeh track settings mein band hai."),
    "block_daily_loss": (
        "The daily loss check would SKIP this trade: possible loss today Rs {loss}, limit Rs {limit}.",
        "Daily loss check is trade ko SKIP karega: aaj possible loss Rs {loss}, limit Rs {limit}."),
    # --- strategy view
    "bias_up": ("BULLISH", "BULLISH (upar)"),
    "bias_down": ("BEARISH", "BEARISH (neeche)"),
    "bias_none": ("NO TRADE", "NO TRADE (mixed)"),
    "bias_up_why": ("EMA trend up, price above VWAP, RSI {rsi}: all three point up.",
                    "EMA trend upar, price VWAP ke upar, RSI {rsi}: teeno upar dikha rahe hain."),
    "bias_down_why": ("EMA trend down, price below VWAP, RSI {rsi}: all three point down.",
                      "EMA trend neeche, price VWAP ke neeche, RSI {rsi}: teeno neeche dikha rahe hain."),
    "bias_none_why": ("The signs do not agree: EMA trend {trend}, price {side} VWAP, RSI {rsi}.",
                      "Signs match nahi karte: EMA trend {trend}, price VWAP ke {side}, RSI {rsi}."),
    "equity_long_only": ("The equity track only buys: a bearish view means no new trade.",
                         "Equity track sirf kharidta hai: bearish view ka matlab naya trade nahi."),
    "no_setup": ("No complete setup on the last closed candle: {done} of {total} conditions are met.",
                 "Pichhli closed candle par setup poora nahi: {total} mein se {done} conditions pass."),
    "setup": ("SETUP COMPLETE on the {time} candle: all {total} conditions are met.",
              "{time} candle par SETUP POORA: sabhi {total} conditions pass."),
    "would_look_at": ("If a setup completed now, the track would look at {option}.",
                      "Agar setup abhi poora hota, to track {option} dekhta."),
    "option_pick": ("The track would pick {option}, expiry {expiry}, premium about Rs {premium} (price of {time}).",
                    "Track {option} chunta, expiry {expiry}, premium lagbhag Rs {premium} ({time} ka price)."),
    "option_no_premium": (
        "The track would pick {option}, expiry {expiry}. No fresh premium is stored, so no numbers.",
        "Track {option} chunta, expiry {expiry}. Fresh premium stored nahi hai, isliye numbers nahi."),
    "option_unknown": ("The strike is not known: the trader has not reported its ATM strike today.",
                       "Strike pata nahi: trader ne aaj ATM strike report nahi kiya."),
    "strike_note": ("The final strike is the one nearest to NIFTY spot at the moment of the fill.",
                    "Final strike wahi hota hai jo fill ke samay NIFTY spot ke sabse paas ho."),
    "c_stop": ("Stop: premium Rs {stop} (loss Rs {rupees} per lot).",
               "Stop: premium Rs {stop} (loss Rs {rupees} per lot)."),
    "c_target": ("Target: premium Rs {target} ({multiple}x the stop).",
                 "Target: premium Rs {target} (stop ka {multiple}x)."),
    "c3_no_stop": ("No stop-loss and no target (experiment): the whole premium, Rs {rupees} per lot, is at risk.",
                   "Stop-loss aur target nahi (experiment): poora premium, Rs {rupees} per lot, risk mein hai."),
    "time_exit": ("Time stop: {minutes} minutes.", "Time stop: {minutes} minute."),
    "time_exit_r": ("Time stop: {minutes} minutes, only if the gain is below {r}R.",
                    "Time stop: {minutes} minute, sirf agar gain {r}R se kam ho."),
    "atr_stop": (
        "Futures stop {level}: {points} points from {futures} (ATR {atr} x {mult}, kept between {low} and {high}).",
        "Futures stop {level}: {futures} se {points} points (ATR {atr} x {mult}, {low} aur {high} ke beech)."),
    "candle_stop": ("Or a 5-min close {direction} the signal candle's {edge} {level}.",
                    "Ya 5-min close signal candle ke {edge} {level} {direction}."),
    "hard_cap": ("Hard cap: premium Rs {level} (loss Rs {rupees} per lot).",
                 "Hard cap: premium Rs {level} (loss Rs {rupees} per lot)."),
    "no_target": ("No fixed target: the trade runs while the trailing stop follows.",
                  "Fixed target nahi: trailing stop peeche chalta hai aur trade chalta rehta hai."),
    "breakeven": ("At a gain of Rs {gain} ({r}R) the stop moves to breakeven + charges (premium Rs {level}); "
                  "then it keeps {lock}% of the best gain.",
                  "Rs {gain} ({r}R) gain par stop breakeven + charges (premium Rs {level}) par jaata hai; "
                  "uske baad best gain ka {lock}% bacha kar rakhta hai."),
    "risk_r": ("Estimated loss at the futures stop (1R): about Rs {risk} per lot.",
               "Futures stop par estimated loss (1R): lagbhag Rs {risk} per lot."),
    "max_loss": ("Planned maximum loss per lot: Rs {total} (stop Rs {stop} + charges Rs {charges} + slippage "
                 "Rs {slippage}). A sudden jump can make it bigger.",
                 "Per lot planned maximum loss: Rs {total} (stop Rs {stop} + charges Rs {charges} + slippage "
                 "Rs {slippage}). Achanak jump hua to loss zyada ho sakta hai."),
    "equity_plan": (
        "It would buy {symbol} near Rs {price}: stop Rs {stop} (-{stop_pct}%), target Rs {target} (+{target_pct}%).",
        "{symbol} ko Rs {price} ke paas kharidta: stop Rs {stop} (-{stop_pct}%), target Rs {target} "
        "(+{target_pct}%)."),
    "equity_risk": ("Planned risk: at most Rs {risk} ({pct}% of the paper capital), plus charges and slippage.",
                    "Planned risk: zyada se zyada Rs {risk} (paper capital ka {pct}%), plus charges aur slippage."),
    # --- honesty
    "record": ("{trades} paper trades, {win_rate}% won, net P&L Rs {net}, average per trade (expectancy) "
               "Rs {expectancy}.",
               "{trades} paper trades, {win_rate}% jeete, net P&L Rs {net}, average per trade (expectancy) "
               "Rs {expectancy}."),
    "record_none": ("No closed paper trades yet.", "Abhi tak koi closed paper trade nahi."),
    "record_excluded": ("{days} excluded day(s) are not counted.", "{days} excluded din count nahi hue."),
    "not_proven": ("Fewer than {minimum} trades = not proven. Not advice.",
                   "{minimum} se kam trades = proven nahi. Yeh advice nahi hai."),
    "enough_trades": ("{minimum} trades or more, but a paper result is no promise. Not advice.",
                      "{minimum} ya zyada trades, par paper result koi guarantee nahi. Yeh advice nahi hai."),
    "experiment": ("Experiment without stop-loss: never a basis for live trading.",
                   "Bina stop-loss ka experiment: live trading ke liye kabhi base nahi."),
    # --- status of the data
    "data_old": ("The newest candle closed at {time}: this is not live. Is the trader running?",
                 "Sabse nayi candle {time} par band hui: yeh live nahi hai. Kya trader chal raha hai?"),
    "no_candles": ("No candles stored for {symbol} on this day yet.",
                   "Is din ke liye {symbol} ki candles abhi stored nahi hain."),
    "no_future": ("The NIFTY futures contract of this day is not known yet.",
                  "Is din ka NIFTY futures contract abhi pata nahi hai."),
    # --- timeline
    "line": ("{bias}: EMA trend {trend}, price {side} VWAP, RSI {rsi}, volume {ratio}x.",
             "{bias}: EMA trend {trend}, price VWAP ke {side}, RSI {rsi}, volume {ratio}x."),
    "line_warming": ("Indicators not ready.", "Indicators ready nahi."),
    "line_setup": ("{track}: {side} SETUP", "{track}: {side} SETUP"),
    "line_progress": ("{track}: {done}/{total}", "{track}: {done}/{total}"),
    # --- small words used inside sentences
    "w_up": ("up", "upar"), "w_down": ("down", "neeche"), "w_flat": ("flat", "flat"),
    "w_above": ("above", "ke upar"), "w_below": ("below", "ke neeche"),
    "w_side_above": ("above", "upar"), "w_side_below": ("below", "neeche"), "w_side_at": ("at", "barabar"),
    "w_low": ("low", "low"), "w_high": ("high", "high"),
    # --- headings and labels of the page
    "h_now": ("What is happening", "Abhi kya ho raha hai"),
    "h_checklist": ("Strategy checklist", "Strategy checklist"),
    "h_view": ("Strategy view (not a prediction)", "Strategy view (prediction nahi)"),
    "h_honesty": ("Honesty box: the real paper record", "Honesty box: asli paper record"),
    "h_timeline": ("Timeline of the day", "Din ki timeline"),
    "h_glossary": ("Glossary", "Glossary (matlab)"),
    "signal_chart": ("Signal chart", "Signal chart"), "option_label": ("Option", "Option"),
    "candle_time": ("Last closed candle: {start}-{end}, close {close}.",
                    "Pichhli closed candle: {start}-{end}, close {close}."),
    "call_side": ("buy a CALL (price goes up)", "CALL kharidna (price upar)"),
    "put_side": ("buy a PUT (price goes down)", "PUT kharidna (price neeche)"),
    "buy_side": ("buy the share (price goes up)", "share kharidna (price upar)"),
    "met": ("{done} of {total} met", "{total} mein se {done} pass"),
}

GLOSSARY: dict[str, tuple[str, str]] = {
    "EMA": ("Exponential Moving Average: an average price that counts the newest candles more. EMA 9 is fast, EMA 21 "
            "is slow. Fast above slow = short-term trend up.",
            "Exponential Moving Average: average price jisme nayi candles ka weight zyada hota hai. EMA 9 fast hai, "
            "EMA 21 slow. Fast upar, slow neeche = short-term trend upar."),
    "VWAP": ("Volume Weighted Average Price: today's average price, where big trades count more. It starts again "
             "every morning.",
             "Volume Weighted Average Price: aaj ka average price, jisme bade trades ka weight zyada hai. Har subah "
             "naya shuru hota hai."),
    "RSI": ("Relative Strength Index, 0 to 100: how strong the recent rises are compared with the falls. Around 50 = "
            "balanced.",
            "Relative Strength Index, 0 se 100: haal ki tezi giravat ke mukable kitni strong hai. 50 ke aas-paas = "
            "balanced."),
    "Volume": ("How much was traded in the candle (futures: quantity, not lots). \"Buyers are stronger\" only means "
               "that the candle closed higher than it opened; every trade has a buyer and a seller.",
               "Candle mein kitna trade hua (futures: quantity, lots nahi). \"Buyers strong\" ka matlab sirf itna hai "
               "ki candle open se upar band hui; har trade mein ek buyer aur ek seller hota hai."),
    "ATR": ("Average True Range: how many points a candle normally moves. The automatic stop uses it, so the stop is "
            "wider on wild days.",
            "Average True Range: ek candle normally kitne points hilti hai. Automatic stop isi se banta hai, isliye "
            "tez din par stop door hota hai."),
    "CE / PE": ("CE = CALL: gains when NIFTY rises. PE = PUT: gains when NIFTY falls. These tracks only BUY options, "
                "so the most a trade can lose is the premium paid plus charges.",
                "CE = CALL: NIFTY upar jaaye to fayda. PE = PUT: NIFTY neeche jaaye to fayda. Yeh tracks options sirf "
                "KHARIDTE hain, isliye ek trade mein zyada se zyada poora premium aur charges ka loss hota hai."),
    "Futures vs spot": ("Spot = the NIFTY index itself. Futures = a contract on NIFTY with its own price, usually a "
                        "little different. Signals come from the futures (they have volume), the strike from the "
                        "spot.",
                        "Spot = NIFTY index khud. Futures = NIFTY ka contract, jiska apna price hota hai, aksar thoda "
                        "alag. Signal futures se aata hai (usme volume hota hai), strike spot se."),
    "Expiry": ("The last day of an option or futures contract. Near expiry an option loses its time value quickly.",
               "Option ya futures contract ka aakhri din. Expiry ke paas option ki time value jaldi girti hai."),
}


def say(message: Msg, language: str = "en") -> str:
    """The sentence in one language. A value that is itself a Msg (a small word) is translated too."""
    values = {k: say(v, language) if isinstance(v, Msg) else v for k, v in message.values.items()}
    return TEXTS[message.key][1 if language == "hi" else 0].format(**values)


def word(key: str, language: str = "en", **values: Any) -> str:
    return say(Msg(key, values), language)
