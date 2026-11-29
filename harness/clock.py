"""US equity market calendar and clocks (ET). Fails closed on unknown years."""
from __future__ import annotations

import time as _time
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import rules

ET = ZoneInfo("America/New_York")

# NYSE full-day holidays. Verify against nyse.com each year and extend.
HOLIDAYS = {
    2026: {date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
           date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
           date(2026, 11, 26), date(2026, 12, 25)},
    2027: {date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
           date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
           date(2027, 11, 25), date(2027, 12, 24)},
}
# 1:00pm ET early closes.
EARLY_CLOSES = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}

OPEN = time(9, 30)
CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)


class UnknownCalendarYear(RuntimeError):
    pass


@dataclass(frozen=True)
class Session:
    day: date
    open: datetime
    close: datetime
    flatten: datetime
    entry_earliest: datetime

    def is_open(self, now: datetime) -> bool:
        return self.open <= now < self.close

    @property
    def minutes(self) -> float:
        return (self.close - self.open).total_seconds() / 60.0


def market_session(d: date) -> Session | None:
    if d.year not in HOLIDAYS:
        raise UnknownCalendarYear(f"No market calendar for {d.year}; refusing to trade.")
    if d.weekday() >= 5 or d in HOLIDAYS[d.year]:
        return None
    o = datetime.combine(d, OPEN, ET)
    c = datetime.combine(d, EARLY_CLOSE if d in EARLY_CLOSES else CLOSE, ET)
    flat = min(datetime.combine(d, rules.FLATTEN_TIME, ET),
               c - timedelta(minutes=rules.FLATTEN_MINUTES_BEFORE_CLOSE))
    return Session(d, o, c, flat, datetime.combine(d, rules.ENTRY_EARLIEST, ET))


def previous_trading_day(d: date) -> date:
    x = d - timedelta(days=1)
    for _ in range(10):
        if market_session(x) is not None:
            return x
        x -= timedelta(days=1)
    raise RuntimeError("no trading day found")


def next_trading_day(d: date) -> date:
    x = d + timedelta(days=1)
    for _ in range(10):
        if market_session(x) is not None:
            return x
        x += timedelta(days=1)
    raise RuntimeError("no trading day found")


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc).astimezone(ET)

    def sleep(self, seconds: float) -> None:
        _time.sleep(max(0.0, seconds))


class SimClock:
    """Deterministic clock for simulation/tests: sleep() advances time."""

    def __init__(self, start: datetime):
        self._now = start.astimezone(ET)

    def now(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += timedelta(seconds=max(0.0, seconds))

    def set(self, t: datetime) -> None:
        self._now = t.astimezone(ET)
