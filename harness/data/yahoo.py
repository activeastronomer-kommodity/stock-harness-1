"""Free market data / news / earnings dates via Yahoo Finance (yfinance).

Caveats (Yahoo is unofficial and best-effort):
  * bid/ask may be from a single venue and can be 0 -> treated as missing,
    which makes guardrails reject (spread unknown).
  * quote times come from `regularMarketTime`; old ones trip the stale check.
  * Rate limits / schema changes raise DataError -> no new orders that day.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timezone
from typing import Iterable, Optional

from ..clock import ET
from ..models import Quote
from .base import CalendarEvent, DataError, Headline


def _yf():
    try:
        import yfinance as yf
        return yf
    except ImportError as e:  # pragma: no cover
        raise DataError("yfinance not installed: pip install yfinance") from e


def _retry(fn, what: str, attempts: int = 3):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise DataError(f"{what}: {type(last).__name__}: {last}")


def _f(d: dict, *keys) -> Optional[float]:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and math.isfinite(v):
            return float(v)
    return None


def _ts(d: dict) -> datetime:
    t = d.get("regularMarketTime")
    if isinstance(t, (int, float)):
        return datetime.fromtimestamp(t, timezone.utc).astimezone(ET)
    if isinstance(t, datetime):
        return t.astimezone(ET)
    raise DataError(f"{d.get('symbol')}: no regularMarketTime")


def quote_from_yahoo(d: dict, vwap: Optional[float]) -> Quote:
    sym = d.get("symbol")
    price = _f(d, "regularMarketPrice", "currentPrice")
    prev = _f(d, "regularMarketPreviousClose", "previousClose")
    if not sym or price is None or prev is None:
        raise DataError(f"incomplete quote for {sym}")
    qt = (d.get("quoteType") or "").upper()
    cap = _f(d, "marketCap") if qt != "ETF" else _f(d, "marketCap", "totalAssets", "netAssets")
    return Quote(
        symbol=sym.upper(), price=price,
        bid=_f(d, "bid") or 0.0, ask=_f(d, "ask") or 0.0, prev_close=prev,
        day_volume=_f(d, "regularMarketVolume", "volume") or 0.0,
        avg_volume=_f(d, "averageDailyVolume3Month", "averageVolume", "averageDailyVolume10Day") or 0.0,
        market_cap=cap, exchange=(d.get("exchange") or "").upper(), quote_type=qt,
        vwap=vwap, timestamp=_ts(d), currency=(d.get("currency") or "").upper(),
        market_state=(d.get("marketState") or "").upper(),
        name=str(d.get("shortName") or d.get("longName") or ""))


SYNTHETIC_HALF_SPREAD_PCT = 0.15   # assumed half-spread when only a last price exists


def _to_et(t) -> datetime:
    if isinstance(t, (int, float)):
        return datetime.fromtimestamp(t, timezone.utc).astimezone(ET)
    if hasattr(t, "to_pydatetime"):
        t = t.to_pydatetime()
    if isinstance(t, datetime):
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(ET)
    raise DataError(f"bad timestamp {t!r}")


def chart_quote(symbol: str) -> Quote:
    """Quote from Yahoo's chart endpoint, which needs no crumb/cookie and has
    kept working when the quote/quoteSummary endpoints return 401. It has no
    bid/ask, so the book is synthetic (last +/- SYNTHETIC_HALF_SPREAD_PCT)."""
    yf = _yf()

    def fetch():
        t = yf.Ticker(symbol)
        bars = t.history(period="1d", interval="1m", prepost=False, auto_adjust=False)
        meta = t.get_history_metadata() if hasattr(t, "get_history_metadata") else t.history_metadata
        return bars, meta or {}
    bars, m = _retry(fetch, f"yahoo chart {symbol}")
    price, prev = _f(m, "regularMarketPrice"), _f(m, "chartPreviousClose", "previousClose")
    if price is None or prev is None or m.get("regularMarketTime") is None:
        raise DataError(f"incomplete chart quote for {symbol}")
    ts = _to_et(m["regularMarketTime"])
    vwap, vol = None, _f(m, "regularMarketVolume")
    try:
        b = bars.dropna()
        if len(b) and float(b["Volume"].sum()) > 0:
            tp = (b["High"] + b["Low"] + b["Close"]) / 3.0
            vwap = float((tp * b["Volume"]).sum() / b["Volume"].sum())
            vol = vol or float(b["Volume"].sum())
    except Exception:
        pass
    state = "CLOSED"
    try:
        reg = m["currentTradingPeriod"]["regular"]
        now = datetime.now(timezone.utc)
        if _to_et(reg["start"]) <= now < _to_et(reg["end"]):
            state = "REGULAR"
    except Exception:
        pass
    h = price * SYNTHETIC_HALF_SPREAD_PCT / 100
    return Quote(symbol=symbol.upper(), price=price, bid=round(price - h, 4), ask=round(price + h, 4),
                 prev_close=prev, day_volume=vol or 0.0, avg_volume=0.0, market_cap=None,
                 exchange=(m.get("exchangeName") or "").upper(),
                 quote_type=(m.get("instrumentType") or "").upper(), vwap=vwap, timestamp=ts,
                 currency=(m.get("currency") or "").upper(), market_state=state, synthetic_book=True)


class YahooMarketData:
    def __init__(self, screener: str = "day_gainers", count: int = 100, etf_watchlist: Iterable[str] = ()):
        self.screener, self.count = screener, count
        self.etf_watchlist = tuple(s.upper() for s in etf_watchlist)

    def _vwaps(self, symbols: list[str]) -> dict[str, float]:
        if not symbols:
            return {}
        yf = _yf()
        df = _retry(lambda: yf.download(symbols, period="1d", interval="1m", group_by="ticker",
                                        prepost=False, progress=False, auto_adjust=False, threads=True),
                    "yahoo intraday bars")
        out = {}
        for s in symbols:
            try:
                sub = df[s] if len(symbols) > 1 else df
                sub = sub.dropna()
                tp = (sub["High"] + sub["Low"] + sub["Close"]) / 3.0
                vol = sub["Volume"]
                if float(vol.sum()) > 0:
                    out[s] = float((tp * vol).sum() / vol.sum())
            except Exception:  # missing bars -> no VWAP -> signal fails closed
                continue
        return out

    def movers(self) -> list[Quote]:
        yf = _yf()
        res = _retry(lambda: yf.screen(self.screener, count=self.count), "yahoo screener")
        raw = list(res.get("quotes", []))
        if self.etf_watchlist:
            raw += [self._info(s) for s in self.etf_watchlist]
        # Only fetch bars (expensive) for rows that could plausibly pass.
        pre = [d for d in raw if (_f(d, "regularMarketChangePercent") or 0) >= 3.0
               and (_f(d, "regularMarketPrice") or 0) >= 10.0]
        vw = self._vwaps([d["symbol"] for d in pre])
        return [quote_from_yahoo(d, vw.get(d["symbol"])) for d in pre]

    def _info(self, s: str) -> dict:
        yf = _yf()
        info = _retry(lambda: yf.Ticker(s).get_info(), f"yahoo info {s}")
        info.setdefault("symbol", s)
        if "regularMarketChangePercent" not in info and info.get("regularMarketPreviousClose"):
            info["regularMarketChangePercent"] = (
                (info.get("regularMarketPrice", 0) / info["regularMarketPreviousClose"]) - 1) * 100
        return info

    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """Used for open positions (monitoring/exits) only: chart endpoint."""
        return {s.upper(): chart_quote(s.upper()) for s in symbols}

    def spy_price(self) -> float:
        return chart_quote("SPY").price


class YahooNews:
    def headlines(self, symbol: str, since: datetime) -> list[Headline]:
        yf = _yf()
        items = _retry(lambda: yf.Ticker(symbol).get_news(count=30), f"yahoo news {symbol}")
        out = []
        for it in items or []:
            c = it.get("content", it)   # newer yfinance nests under "content"
            title = c.get("title") or ""
            summary = c.get("summary") or c.get("description") or ""
            pub = c.get("pubDate") or c.get("providerPublishTime")
            try:
                if isinstance(pub, (int, float)):
                    ts = datetime.fromtimestamp(pub, timezone.utc)
                else:
                    ts = datetime.fromisoformat(str(pub).replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts >= since:
                prov = c.get("provider", {})
                out.append(Headline(title, summary, ts,
                                    prov.get("displayName", "") if isinstance(prov, dict) else str(prov)))
        return out


class YahooEarnings:
    def events(self, symbol: str, start: date, end: date) -> Optional[list[CalendarEvent]]:
        yf = _yf()
        t = yf.Ticker(symbol)
        days: set[date] = set()
        known = False
        try:
            df = t.get_earnings_dates(limit=12)
            if df is not None and len(df):
                known = True
                days |= {ix.date() for ix in df.index}
        except Exception:
            pass
        try:
            cal = t.get_calendar() or {}
            for d in cal.get("Earnings Date", []) or []:
                known = True
                days.add(d if isinstance(d, date) else d.date())
        except Exception:
            pass
        if not known:
            return None
        return [CalendarEvent("earnings", d) for d in sorted(days) if start <= d <= end]
