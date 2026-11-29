from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Optional, Protocol

from ..models import Quote


class DataError(RuntimeError):
    """Any failure to fetch/parse external data. Always treated as unhealthy."""


@dataclass(frozen=True)
class Headline:
    title: str
    summary: str
    published: datetime
    publisher: str = ""


@dataclass(frozen=True)
class Filing:
    form: str
    items: tuple
    accepted: datetime


@dataclass(frozen=True)
class CalendarEvent:
    kind: str          # earnings | fda | other
    day: date
    note: str = ""


class MarketData(Protocol):
    def movers(self) -> list[Quote]: ...
    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]: ...
    def spy_price(self) -> float: ...


class NewsSource(Protocol):
    def headlines(self, symbol: str, since: datetime) -> list[Headline]: ...


class FilingsSource(Protocol):
    def filings(self, symbol: str, since: datetime) -> list[Filing]: ...


class EventCalendar(Protocol):
    def events(self, symbol: str, start: date, end: date) -> Optional[list[CalendarEvent]]:
        """None = unknown (treated as block for single stocks)."""
