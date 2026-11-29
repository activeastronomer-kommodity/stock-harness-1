"""Offline check of the Yahoo field mapping (no network)."""
import pytest

from harness.data.base import DataError
from harness.data.yahoo import quote_from_yahoo

ROW = {"symbol": "abcd", "regularMarketPrice": 52.3, "bid": 52.29, "ask": 52.31,
       "regularMarketPreviousClose": 50.0, "regularMarketVolume": 4_000_000,
       "averageDailyVolume3Month": 3_000_000, "marketCap": 9e9, "exchange": "NMS",
       "quoteType": "EQUITY", "regularMarketTime": 1764686400, "currency": "USD", "marketState": "REGULAR"}


def test_maps_fields():
    q = quote_from_yahoo(ROW, 51.0)
    assert (q.symbol, q.exchange, q.quote_type, q.vwap) == ("ABCD", "NMS", "EQUITY", 51.0)
    assert q.change_pct == pytest.approx(4.6)


def test_etf_uses_total_assets_for_size():
    q = quote_from_yahoo({**ROW, "quoteType": "ETF", "marketCap": None, "totalAssets": 5e9}, None)
    assert q.market_cap == 5e9


def test_missing_bid_ask_becomes_zero_so_guardrails_reject():
    q = quote_from_yahoo({k: v for k, v in ROW.items() if k not in ("bid", "ask")}, None)
    assert q.spread_pct == float("inf")


def test_missing_timestamp_is_an_error():
    with pytest.raises(DataError):
        quote_from_yahoo({k: v for k, v in ROW.items() if k != "regularMarketTime"}, None)
