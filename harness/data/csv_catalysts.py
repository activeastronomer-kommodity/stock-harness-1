"""Manually maintained catalyst calendar (FDA PDUFA dates, investor days, ...).

There is no reliable free FDA/PDUFA API, so this file is the FDA calendar.
Format: symbol,date,kind,note   (date = YYYY-MM-DD)
"""
from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from .base import CalendarEvent, DataError


class CsvCatalysts:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.exists():
            raise DataError(f"catalyst calendar {self.path} missing (create it, header only is fine)")

    def events(self, symbol: str, start: date, end: date) -> list[CalendarEvent]:
        out = []
        with self.path.open() as f:
            for row in csv.DictReader(f):
                try:
                    d = date.fromisoformat(row["date"].strip())
                except (KeyError, ValueError) as e:
                    raise DataError(f"bad catalyst row {row}: {e}")
                if row["symbol"].strip().upper() == symbol and start <= d <= end:
                    out.append(CalendarEvent(row.get("kind", "other").strip() or "other", d,
                                             row.get("note", "").strip()))
        return out
