"""Deterministic synthetic market + news for offline simulation and tests.
No network. Each symbol follows a scripted intraday shape plus seeded noise."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

import numpy as np

from ..clock import market_session
from ..models import Quote
from .base import CalendarEvent, DataError, Filing, Headline


@dataclass
class SimSymbol:
    symbol: str
    base: float                     # previous close
    shape: list                     # [(minute, pct_change_vs_prev_close), ...]
    exchange: str = "NMS"
    quote_type: str = "EQUITY"
    market_cap: float = 20e9
    avg_volume: float = 6e6
    rvol: float = 3.0               # today's volume vs normal
    spread_pct: float = 0.05


def default_universe() -> list[SimSymbol]:
    return [
        SimSymbol("SPY", 600.0, [(0, 0.1), (120, 0.3), (390, 0.4)], "PCX", "ETF", 6e11, 7e7, 1.0, 0.01),
        SimSymbol("TRND", 40.0, [(0, 3.5), (60, 6), (180, 11), (270, 15), (330, 10.5), (390, 11)]),
        SimSymbol("MOMO", 55.0, [(0, 2.5), (20, 4.5), (60, 6.5), (200, 6.0), (390, 5.0)]),
        SimSymbol("RUNR", 30.0, [(0, 4.0), (16, 5.5), (40, 3.0), (120, -2.0), (390, -1.0)]),
        SimSymbol("WIDE", 25.0, [(0, 5.0), (390, 7.0)], spread_pct=0.60),
        SimSymbol("HYPE", 20.0, [(0, 8.0), (390, 12.0)], rvol=6.0),
        SimSymbol("ERNS", 80.0, [(0, 4.0), (390, 5.0)]),
        SimSymbol("PENY", 4.0, [(0, 20.0), (390, 25.0)], market_cap=3e8, rvol=8.0),
        SimSymbol("OTCX", 15.0, [(0, 10.0), (390, 12.0)], exchange="PNK"),
        SimSymbol("SMAL", 18.0, [(0, 7.0), (390, 9.0)], market_cap=9e8),
        SimSymbol("FLAT", 100.0, [(0, 0.5), (390, 1.0)], rvol=1.0),
    ]


class FakeMarket:
    def __init__(self, clock, day: date, seed: int = 7, universe: Optional[list[SimSymbol]] = None,
                 noise_pct: float = 0.04):
        self.clock = clock
        self.session = market_session(day)
        self.u = {s.symbol: s for s in (universe or default_universe())}
        rng = np.random.default_rng(seed)
        n = int(self.session.minutes) + 1
        self.paths, self.vwaps, self.cumvol = {}, {}, {}
        prof_m = [0, 15, 30, 60, 120, 180, 240, 300, 360, 375, 390]
        prof_f = [0, .07, .12, .20, .33, .43, .52, .62, .78, .86, 1.0]
        mins = np.arange(n)
        for s in self.u.values():
            xs, ys = zip(*s.shape)
            pct = np.interp(mins, xs, ys) + np.cumsum(rng.normal(0, noise_pct, n)) * 0.3
            px = s.base * (1 + pct / 100)
            cum = s.avg_volume * s.rvol * np.interp(mins * 390 / (n - 1), prof_m, prof_f)
            vol = np.diff(np.concatenate([[0], cum]))
            pv = np.cumsum(px * vol)
            vw = np.where(cum > 0, pv / np.maximum(cum, 1e-9), px)
            self.paths[s.symbol], self.cumvol[s.symbol], self.vwaps[s.symbol] = px, cum, vw
        self.fail_between: list[tuple[datetime, datetime]] = []
        self.stale_symbols: set[str] = set()
        self.overrides: dict[str, dict] = {}

    def _idx(self) -> int:
        m = (self.clock.now() - self.session.open).total_seconds() / 60
        return int(max(0, min(len(next(iter(self.paths.values()))) - 1, m)))

    def _check(self):
        now = self.clock.now()
        for a, b in self.fail_between:
            if a <= now < b:
                raise DataError("simulated API outage")

    def quote(self, sym: str) -> Quote:
        s, i = self.u[sym], self._idx()
        px = float(self.paths[sym][i])
        half = px * s.spread_pct / 200
        ts = self.clock.now() - (timedelta(minutes=10) if sym in self.stale_symbols else timedelta(0))
        q = Quote(sym, px, round(px - half, 4), round(px + half, 4), s.base, float(self.cumvol[sym][i]),
                  s.avg_volume, s.market_cap, s.exchange, s.quote_type, float(self.vwaps[sym][i]), ts)
        if sym in self.overrides:
            from dataclasses import replace
            q = replace(q, **self.overrides[sym])
        return q

    def movers(self) -> list[Quote]:
        self._check()
        qs = [self.quote(s) for s in self.u if s != "SPY"]
        return [q for q in qs if q.change_pct >= 3.0 and q.price >= 1.0]

    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        self._check()
        return {s: self.quote(s) for s in symbols}

    def spy_price(self) -> float:
        self._check()
        return self.quote("SPY").price


@dataclass
class FakeNews:
    items: dict = field(default_factory=dict)       # symbol -> [Headline]
    fail: bool = False

    def headlines(self, symbol: str, since: datetime) -> list[Headline]:
        if self.fail:
            raise DataError("simulated news outage")
        return [h for h in self.items.get(symbol, []) if h.published >= since]


@dataclass
class FakeFilings:
    items: dict = field(default_factory=dict)

    def filings(self, symbol: str, since: datetime) -> list[Filing]:
        return [f for f in self.items.get(symbol, []) if f.accepted >= since]


@dataclass
class FakeCalendar:
    days: dict = field(default_factory=dict)        # symbol -> [date]; missing symbol = none
    unknown: set = field(default_factory=set)
    kind: str = "earnings"

    def events(self, symbol: str, start: date, end: date):
        if symbol in self.unknown:
            return None
        return [CalendarEvent(self.kind, d) for d in self.days.get(symbol, []) if start <= d <= end]


def default_news(clock, day: date):
    s = market_session(day)
    t = s.open - timedelta(hours=1)
    news = FakeNews({
        "HYPE": [Headline("HYPE could explode 1000% - next Nvidia? \U0001F680", "", t)],
        "MOMO": [Headline("MOMO beats on cloud demand, analysts raise targets", "", t)],
    })
    earnings = FakeCalendar({"ERNS": [s.open.date() + timedelta(days=1)]})
    return news, FakeFilings(), earnings
