"""Data/API health. Any API error, stale data, or order mismatch latches
'no new orders' for the rest of the trading day (mismatches also set a
persistent ledger halt)."""
from __future__ import annotations

from datetime import date


class HealthMonitor:
    def __init__(self, logger=None):
        self.logger = logger
        self.day: date | None = None
        self.errors: list[str] = []

    def roll(self, d: date) -> None:
        if d != self.day:
            self.day, self.errors = d, []

    def record(self, kind: str, source: str, detail: str) -> None:
        tag = f"{kind}:{source}"
        if tag not in self.errors:
            self.errors.append(tag)
        if self.logger:
            self.logger.log("health_error", kind=kind, source=source, detail=str(detail)[:500],
                            effect="no new orders for rest of day")

    @property
    def ok(self) -> bool:
        return not self.errors
