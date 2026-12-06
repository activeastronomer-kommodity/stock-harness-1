from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Optional


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    SELL_SHORT = "SELL_SHORT"   # exists only so guardrails can reject it explicitly


class Intent(str, Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: float
    bid: float
    ask: float
    prev_close: float
    day_volume: float
    avg_volume: float            # average daily shares (e.g. 3-month)
    market_cap: Optional[float]  # ETFs: total/net assets
    exchange: str
    quote_type: str              # EQUITY / ETF
    vwap: Optional[float]
    timestamp: datetime          # tz-aware
    currency: str = "USD"
    market_state: str = "REGULAR"
    # True when bid/ask are estimated from the last price (no real book).
    # Good enough to simulate exits; guardrails refuse entries on it.
    synthetic_book: bool = False
    name: str = ""                # company/fund short name (for news relevance)

    @property
    def change_pct(self) -> float:
        if not self.prev_close:
            return float("nan")
        return (self.price / self.prev_close - 1.0) * 100.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_pct(self) -> float:
        if self.bid <= 0 or self.ask <= 0 or self.ask < self.bid:
            return float("inf")
        return (self.ask - self.bid) / self.mid * 100.0

    @property
    def avg_dollar_volume(self) -> float:
        return self.avg_volume * self.price

    def to_dict(self) -> dict:
        d = asdict(self)
        d["timestamp"] = self.timestamp.isoformat()
        return d


@dataclass(frozen=True)
class OrderRequest:
    """What the agent/strategy is allowed to ask for. Nothing more."""
    symbol: str
    side: Side
    qty: float
    order_type: str                       # LIMIT / STOP / MARKET / ...
    intent: Intent
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None    # for STOP exit orders
    stop_loss_pct: Optional[float] = None # required protective stop on entries
    asset_class: str = "us_equity"
    client_id: str = ""
    reason: str = ""

    @property
    def notional(self) -> float:
        px = self.limit_price if self.limit_price is not None else (self.stop_price or 0.0)
        return self.qty * px


@dataclass(frozen=True)
class NewsVerdict:
    symbol: str
    status: str                           # "ok" | "block"
    reasons: tuple = ()
    checked_at: Optional[datetime] = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> dict:
        return {"status": self.status, "reasons": list(self.reasons),
                "checked_at": self.checked_at.isoformat() if self.checked_at else None}


@dataclass(frozen=True)
class SignalResult:
    change_pct: float
    relative_volume: float
    vwap: Optional[float]
    above_vwap: bool
    passes: bool
    reasons: tuple = ()

    def to_dict(self) -> dict:
        def r(x):
            return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else round(x, 4)
        return {"change_pct": r(self.change_pct), "relative_volume": r(self.relative_volume),
                "vwap": r(self.vwap), "above_vwap": self.above_vwap, "passes": self.passes,
                "reasons": list(self.reasons)}


@dataclass
class Position:
    symbol: str
    qty: float
    entry_price: float
    entry_time: str
    stop_price: float
    high_water: float
    trade_id: str
    entry_fees: float = 0.0
    trail_active: bool = False


@dataclass(frozen=True)
class Fill:
    symbol: str
    side: Side
    qty: float
    price: float
    fees: float
    timestamp: datetime
    client_id: str
    intent: Intent
