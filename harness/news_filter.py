"""News filter: ok / block per ticker. A FILTER ONLY - it can veto a trade,
never cause one. Fails closed: any source error = block (and unhealthy).

Blocks on:
  * earnings within 1 trading day either side (yesterday's report, today, tomorrow)
  * catalyst calendar (FDA/PDUFA etc.) within the same window
  * unknown earnings date for single stocks (can't prove it's safe)
  * negative headlines / SEC filings since the previous session's open
  * pump-style hype headlines
  * headlines describing an imminent binary catalyst or pending deal
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .clock import ET, market_session, next_trading_day, previous_trading_day
from .data.base import DataError
from .models import NewsVerdict


def _rx(words):
    return re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(w) for w in words) + r")(?![a-z0-9])", re.I)


NEGATIVE = _rx([
    "downgrade", "downgraded", "downgrades", "cut to sell", "underperform", "lawsuit", "class action",
    "investigation", "probe", "subpoena", "sec charges", "fraud", "restatement", "restate",
    "accounting irregularities", "bankruptcy", "chapter 11", "going concern", "delisting", "delisted",
    "public offering", "secondary offering", "stock offering", "share offering", "priced offering",
    "at-the-market", "dilution", "dilutive", "recall", "trading halt", "halted", "short seller",
    "short report", "misses", "missed estimates", "lowers guidance", "cuts guidance", "guidance cut",
    "profit warning", "warns", "resigns", "resignation", "layoffs", "default", "data breach",
    "complete response letter", "clinical hold", "failed trial", "fails to meet",
])
HYPE = _rx([
    "to the moon", "next nvidia", "next tesla", "set to explode", "could explode", "about to explode",
    "massive upside", "huge upside", "1000%", "10x", "100x", "short squeeze", "squeeze play", "meme stock",
    "penny stock", "buy alert", "stock alert", "hot stock", "don't miss", "before it's too late",
    "millionaire", "life-changing", "skyrocket", "skyrocketing",
])
HYPE_EMOJI = re.compile("[\U0001F680\U0001F4B0\U0001F4B8\U0001F525\U0001F48E]")  # rocket, money, fire, gem
CATALYST = _rx([
    "pdufa", "fda decision", "fda approval decision", "advisory committee", "adcom", "topline",
    "top-line", "to report earnings", "ahead of earnings", "earnings preview", "reports earnings",
    "to be acquired", "agrees to acquire", "acquisition", "buyout", "tender offer", "merger",
])
# SEC: dilution, distress, auditor, earnings (2.02), delisting, exec departure
BLOCK_FORMS = {"S-1", "S-1/A", "S-3", "S-3/A", "S-3ASR", "F-1", "F-3", "424B1", "424B2", "424B3",
               "424B4", "424B5", "424B7", "NT 10-K", "NT 10-Q", "25-NSE", "SC TO-T", "SC 14D9"}
BLOCK_8K_ITEMS = {"1.03": "bankruptcy", "2.02": "earnings results", "2.04": "debt acceleration",
                  "2.06": "impairment", "3.01": "delisting notice", "4.01": "auditor change",
                  "4.02": "non-reliance on financials", "5.02": "officer/director change"}


_NAME_STOP = {"inc", "corp", "corporation", "co", "company", "ltd", "plc", "holdings", "group", "the",
              "class", "common", "stock", "shares", "technologies", "technology", "systems", "and", "&"}


def _relevance_rx(symbol: str, name: str) -> re.Pattern:
    """Matches the ticker (case-sensitive, as a word or $TICKER) or the first
    distinctive word of the company name (case-insensitive)."""
    pats = [r"(?<![A-Za-z0-9])\$?" + re.escape(symbol) + r"(?![A-Za-z0-9])"]
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9'&.-]+", name or "") if w.lower().strip(".,") not in _NAME_STOP]
    if words and len(words[0]) >= 3:
        pats.append(r"(?i:(?<![a-z0-9])" + re.escape(words[0].strip(".,")) + r"(?![a-z0-9]))")
    return re.compile("|".join(pats))


class NewsFilter:
    def __init__(self, *, news, filings, earnings, catalysts, clock, health, logger=None, ttl_sec=300):
        self.news, self.filings, self.earnings, self.catalysts = news, filings, earnings, catalysts
        self.clock, self.health, self.logger, self.ttl = clock, health, logger, ttl_sec
        self.cache: dict[str, NewsVerdict] = {}

    def latest(self, symbol: str) -> NewsVerdict | None:
        return self.cache.get(symbol)

    def check(self, symbol: str, quote_type: str = "EQUITY", name: str = "") -> NewsVerdict:
        now = self.clock.now()
        c = self.cache.get(symbol)
        if c and c.checked_at and (now - c.checked_at).total_seconds() < self.ttl:
            return c
        try:
            reasons = self._reasons(symbol, quote_type, now, name)
        except DataError as e:
            self.health.record("api_error", "news_filter", f"{symbol}: {e}")
            reasons = [f"news_source_error: {e}"[:200]]
        except Exception as e:  # noqa: BLE001 - unknown failure still blocks
            self.health.record("api_error", "news_filter", f"{symbol}: {type(e).__name__}: {e}")
            reasons = [f"news_filter_exception: {type(e).__name__}"]
        v = NewsVerdict(symbol, "block" if reasons else "ok", tuple(reasons), now)
        self.cache[symbol] = v
        return v

    def _reasons(self, symbol, quote_type, now, name="") -> list[str]:
        r = []
        today = now.date()
        lo, hi = previous_trading_day(today), next_trading_day(today)
        prev_open = market_session(lo).open
        since = prev_open.astimezone(ET)

        if quote_type != "ETF":
            ev = self.earnings.events(symbol, lo, hi)
            if ev is None:
                r.append("earnings_date_unknown")
            else:
                r += [f"earnings_within_1d:{e.day.isoformat()}" for e in ev]
        r += [f"catalyst_within_1d:{e.kind}:{e.day.isoformat()}" for e in self.catalysts.events(symbol, lo, hi)]

        relevant = _relevance_rx(symbol, name)
        for h in self.news.headlines(symbol, since):
            text = f"{h.title} {h.summary}"
            # Ticker feeds include general market stories; only count ones about this name.
            if not relevant.search(h.title) and not relevant.search(h.summary[:300]):
                continue
            if m := NEGATIVE.search(text):
                r.append(f"negative_news:{m.group(0).lower()}: {h.title[:80]}")
            if (m := HYPE.search(text)) or HYPE_EMOJI.search(text):
                r.append(f"hype:{m.group(0).lower() if m else 'emoji'}: {h.title[:80]}")
            if m := CATALYST.search(text):
                r.append(f"catalyst_news:{m.group(0).lower()}: {h.title[:80]}")

        for f in self.filings.filings(symbol, since):
            if f.form in BLOCK_FORMS:
                r.append(f"sec_filing:{f.form}")
            if f.form.startswith("8-K"):
                for it in f.items:
                    if it in BLOCK_8K_ITEMS:
                        r.append(f"sec_8k:{it}:{BLOCK_8K_ITEMS[it]}")
        return list(dict.fromkeys(r))
