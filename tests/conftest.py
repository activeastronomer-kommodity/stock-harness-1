import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness.clock import ET, market_session
from harness.guardrails import AccountSnapshot, GuardContext, PositionSnapshot
from harness.models import Intent, NewsVerdict, OrderRequest, Quote, Side

DAY = datetime(2026, 12, 1, tzinfo=ET).date()        # a Tuesday
NOW = datetime(2026, 12, 1, 10, 30, tzinfo=ET)


def mk_quote(**kw) -> Quote:
    base = dict(symbol="ABCD", price=50.0, bid=49.99, ask=50.01, prev_close=47.0,
                day_volume=6_000_000, avg_volume=5_000_000, market_cap=20e9, exchange="NMS",
                quote_type="EQUITY", vwap=49.0, timestamp=NOW, currency="USD", market_state="REGULAR")
    base.update(kw)
    return Quote(**base)


def mk_order(**kw) -> OrderRequest:
    base = dict(symbol="ABCD", side=Side.BUY, qty=0.49, order_type="LIMIT", intent=Intent.ENTRY,
                limit_price=50.03, stop_loss_pct=4.0)
    base.update(kw)
    return OrderRequest(**base)


def mk_account(**kw) -> AccountSnapshot:
    base = dict(cash=100.0, equity=100.0, positions={}, entries_today=0, day_pnl=0.0, week_pnl=0.0)
    base.update(kw)
    return AccountSnapshot(**base)


def mk_ctx(now=NOW, quote="default", news="default", account=None, session="default") -> GuardContext:
    return GuardContext(
        now=now,
        session=market_session(now.date()) if session == "default" else session,
        account=account or mk_account(),
        quote=mk_quote(timestamp=now) if quote == "default" else quote,
        news=NewsVerdict("ABCD", "ok", (), now) if news == "default" else news,
    )
