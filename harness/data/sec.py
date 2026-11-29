"""SEC EDGAR filings (free; requires a descriptive User-Agent with contact
info per SEC fair-access policy - set SEC_USER_AGENT="yourapp you@example.com")."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import requests

from .base import DataError, Filing

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"


class SecFilings:
    def __init__(self, user_agent: str, timeout: float = 10.0):
        if not user_agent or "@" not in user_agent:
            raise DataError("SEC_USER_AGENT must be set to 'appname contact@email'")
        self.h = {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"}
        self.timeout = timeout
        self._cik: dict[str, int] | None = None
        self._cik_at = 0.0

    def _get(self, url: str) -> dict:
        last = None
        for i in range(3):
            try:
                r = requests.get(url, headers=self.h, timeout=self.timeout)
                if r.status_code == 404:
                    return {}
                r.raise_for_status()
                time.sleep(0.12)  # stay well under 10 req/s
                return r.json()
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(1.0 * (i + 1))
        raise DataError(f"SEC {url}: {last}")

    def cik(self, symbol: str) -> int | None:
        if self._cik is None or time.time() - self._cik_at > 86400:
            data = self._get(TICKERS_URL)
            self._cik = {v["ticker"].upper().replace(".", "-"): int(v["cik_str"]) for v in data.values()}
            self._cik_at = time.time()
        return self._cik.get(symbol.upper().replace(".", "-"))

    def filings(self, symbol: str, since: datetime) -> list[Filing]:
        cik = self.cik(symbol)
        if cik is None:
            return []            # ETFs/trusts often have no ticker mapping
        rec = self._get(SUBMISSIONS_URL.format(cik=cik)).get("filings", {}).get("recent", {})
        out = []
        forms = rec.get("form", [])
        for i, form in enumerate(forms):
            try:
                acc = datetime.fromisoformat(rec["acceptanceDateTime"][i].replace("Z", "+00:00"))
            except (KeyError, IndexError, ValueError):
                continue
            if acc.tzinfo is None:
                acc = acc.replace(tzinfo=timezone.utc)
            if acc < since:
                continue
            items = tuple(x.strip() for x in (rec.get("items", [""] * len(forms))[i] or "").split(",") if x.strip())
            out.append(Filing(form, items, acc))
        return out
