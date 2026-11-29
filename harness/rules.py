"""HARD-CODED TRADING RULES.

These constants are read only by guardrails.py (and by the exit manager, which
must obey the same numbers). They are deliberately NOT configurable via CLI,
env vars, or config files. Changing them requires editing this file AND
re-running `python -m harness lock-guardrails`, which is a human action: the
runner refuses to start if this file's hash doesn't match GUARDRAILS.lock.
"""
from datetime import time
from types import MappingProxyType

# ---- Universe -------------------------------------------------------------
MIN_PRICE = 10.00
MIN_MARKET_CAP = 2_000_000_000          # for ETFs: total/net assets is used
MIN_AVG_VOLUME_SHARES = 2_000_000
MIN_AVG_DOLLAR_VOLUME = 50_000_000
# Yahoo exchange codes for US national exchanges. Anything else (incl. all
# OTC codes: PNK, OQB, OQX, OEM, OBB, ...) is rejected.
ALLOWED_EXCHANGES = frozenset({
    "NMS", "NGM", "NCM", "NAS",   # Nasdaq tiers
    "NYQ", "NYS",                 # NYSE
    "ASE",                        # NYSE American
    "PCX",                        # NYSE Arca
    "BTS",                        # Cboe BZX
})
ALLOWED_QUOTE_TYPES = frozenset({"EQUITY", "ETF"})
ALLOWED_ASSET_CLASS = "us_equity"       # no options, futures, crypto
ALLOWED_CURRENCY = "USD"

# ---- Signal ---------------------------------------------------------------
MIN_DAY_CHANGE_PCT = 3.0                # vs previous close
MIN_RELATIVE_VOLUME = 2.0               # day volume vs time-of-day-adjusted normal
REQUIRE_ABOVE_VWAP = True
# Approximate cumulative share of a normal day's volume traded N minutes after
# the 9:30 open (US equities are U-shaped: heavy open and close). Used to turn
# "volume >= 2x normal" into a fair intraday comparison. Linearly interpolated.
CUM_VOLUME_PROFILE = (
    (0, 0.00), (15, 0.07), (30, 0.12), (60, 0.20), (120, 0.33), (180, 0.43),
    (240, 0.52), (300, 0.62), (360, 0.78), (375, 0.86), (390, 1.00),
)

# ---- Entry ----------------------------------------------------------------
ENTRY_EARLIEST = time(9, 45)            # ET
ENTRY_ORDER_TYPES = frozenset({"LIMIT"})
MAX_SPREAD_PCT = 0.30                   # (ask-bid)/mid * 100
MAX_LIMIT_ABOVE_ASK_PCT = 0.10          # fat-finger guard on buy limits

# ---- Size -----------------------------------------------------------------
MAX_NOTIONAL_PER_TRADE = 25.00
MAX_OPEN_POSITIONS = 3
MAX_ENTRIES_PER_DAY = 3
MIN_CASH_RESERVE = 25.00

# ---- Exits ----------------------------------------------------------------
STOP_LOSS_PCT = 4.0                     # placed at fill
TRAIL_ACTIVATE_PCT = 4.0                # trailing stop arms once up this much
TRAIL_PCT = 3.0                         # trail distance from high-water mark
FLATTEN_TIME = time(15, 45)             # ET; on early-close days: close - 15 min
FLATTEN_MINUTES_BEFORE_CLOSE = 15
EXIT_ORDER_TYPES = frozenset({"LIMIT", "STOP"})

# ---- Shutdown -------------------------------------------------------------
DAILY_LOSS_LIMIT = -5.00                # flatten + stop for the day
WEEKLY_LOSS_LIMIT = -15.00              # stop until manual resume
ACCOUNT_HALT_EQUITY = 70.00             # full halt at or below

# ---- Data health ----------------------------------------------------------
MAX_QUOTE_AGE_SEC = 90                  # older quote = stale = no new orders

RULES = MappingProxyType({k: v for k, v in dict(globals()).items() if k.isupper()})
