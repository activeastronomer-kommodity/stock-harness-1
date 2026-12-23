"""Scanner: pull movers, check universe + signal (using the guardrails' own
pure functions, so the scanner can never disagree with them), and rank."""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import rules
from .clock import Session
from .data.base import DataError, MarketData
from .guardrails import compute_signal, universe_violations
from .models import Quote, SignalResult

# Widespread staleness must persist this many consecutive scans (~1 min apart)
# before it latches the day. One lagging Yahoo batch is not a dead feed, and
# stale rows are already ineligible on every scan, so nothing trades meanwhile.
STALE_SCANS_TO_LATCH = 3


@dataclass(frozen=True)
class Candidate:
    quote: Quote
    signal: SignalResult
    universe_reasons: tuple
    stale: bool

    @property
    def eligible(self) -> bool:
        return not self.universe_reasons and self.signal.passes and not self.stale

    @property
    def score(self) -> float:
        rv = self.signal.relative_volume if math.isfinite(self.signal.relative_volume) else 0.0
        return self.signal.change_pct * min(rv, 10.0) if self.eligible else -1.0


class Scanner:
    def __init__(self, market: MarketData, clock, health, logger=None):
        self.market, self.clock, self.health, self.logger = market, clock, health, logger
        self.last: dict[str, Quote] = {}
        self.stale_streak = 0

    def scan(self, session: Session) -> list[Candidate]:
        try:
            quotes = self.market.movers()
        except DataError as e:
            self.health.record("api_error", "scanner", e)
            return []
        now = self.clock.now()
        out = []
        for q in quotes:
            self.last[q.symbol] = q
            sig = compute_signal(q, now, session)
            uni = tuple(universe_violations(q))
            stale = (now - q.timestamp).total_seconds() > rules.MAX_QUOTE_AGE_SEC
            out.append(Candidate(q, sig, uni, stale))
        # A single stale row is skipped (guardrails also refuse stale quotes).
        # Widespread staleness means the feed itself is stale: no new orders.
        tradable = [c for c in out if not c.universe_reasons]
        n_stale = sum(c.stale for c in tradable)
        if tradable and n_stale * 2 >= len(tradable) and n_stale >= 2:
            self.stale_streak += 1
            if self.logger:
                self.logger.log("stale_scan", n_stale=n_stale, n_tradable=len(tradable),
                                streak=self.stale_streak)
            if self.stale_streak >= STALE_SCANS_TO_LATCH:
                self.health.record("stale_data", "scanner",
                                   f"{n_stale}/{len(tradable)} universe quotes stale "
                                   f"for {self.stale_streak} consecutive scans")
        elif tradable:
            self.stale_streak = 0
        out.sort(key=lambda c: c.score, reverse=True)
        if self.logger:
            self.logger.log("scan", n_quotes=len(quotes), n_eligible=sum(c.eligible for c in out),
                            top=[{"ticker": c.quote.symbol, "chg": round(c.signal.change_pct, 2),
                                  "rvol": round(c.signal.relative_volume, 2)
                                  if math.isfinite(c.signal.relative_volume) else None,
                                  "eligible": c.eligible} for c in out[:10]])
        return out
