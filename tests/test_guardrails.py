"""Every guardrail must reject an order that violates it.

Pattern: start from a fully valid order/context (asserted approved), break
exactly one rule, assert rejection AND that the specific violation is named."""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from conftest import NOW, mk_account, mk_ctx, mk_order, mk_quote
from harness import rules
from harness.clock import ET
from harness.guardrails import PositionSnapshot, evaluate
from harness.models import Intent, NewsVerdict, Side


def rejects(order, ctx, violation):
    d = evaluate(order, ctx)
    assert not d.approved, f"expected rejection for {violation}"
    assert any(v.startswith(violation) for v in d.violations), d.violations
    return d


def test_baseline_valid_order_is_approved():
    d = evaluate(mk_order(), mk_ctx())
    assert d.approved, d.violations


# ---------------- Universe ----------------
@pytest.mark.parametrize("q,violation", [
    (dict(price=9.99, bid=9.98, ask=10.0, prev_close=9.5, vwap=9.6), "price_below_min"),
    (dict(market_cap=1.99e9), "market_cap_below_min"),
    (dict(market_cap=None), "market_cap_below_min"),
    (dict(avg_volume=1_999_999, day_volume=3e6), "avg_volume_below_min"),
    (dict(price=12.0, bid=11.999, ask=12.001, prev_close=11.5, vwap=11.8, avg_volume=4_000_000, day_volume=5e6),
     "avg_dollar_volume_below_min"),
    (dict(exchange="PNK"), "exchange_not_allowed"),
    (dict(exchange="OQX"), "exchange_not_allowed"),
    (dict(exchange="OQB"), "exchange_not_allowed"),
    (dict(exchange="LSE"), "exchange_not_allowed"),
    (dict(quote_type="OPTION"), "instrument_type_not_allowed"),
    (dict(quote_type="MUTUALFUND"), "instrument_type_not_allowed"),
    (dict(currency="CAD"), "non_usd"),
])
def test_universe_rules(q, violation):
    quote = mk_quote(**q)
    order = mk_order(limit_price=round(quote.ask, 2), qty=round(20 / quote.ask, 4))
    rejects(order, mk_ctx(quote=quote), violation)


def test_limit_price_below_min_rejected_even_if_quote_ok():
    rejects(mk_order(limit_price=9.99), mk_ctx(), "price_below_min")


# ---------------- Cash only: no margin, shorting, options ----------------
def test_no_margin_order_bigger_than_cash():
    rejects(mk_order(qty=0.4), mk_ctx(account=mk_account(cash=15.0, equity=100.0)), "insufficient_cash_no_margin")


def test_no_short_sell_short_side():
    rejects(mk_order(side=Side.SELL_SHORT), mk_ctx(), "short_selling_not_allowed")


def test_no_short_entry_with_sell_side():
    rejects(mk_order(side=Side.SELL), mk_ctx(), "short_selling_not_allowed")


def test_no_short_exit_without_position():
    o = mk_order(side=Side.SELL, intent=Intent.EXIT)
    rejects(o, mk_ctx(), "exit_without_position")


def test_no_short_exit_more_than_held():
    acct = mk_account(positions={"ABCD": PositionSnapshot(0.3, 50.0)})
    o = mk_order(side=Side.SELL, intent=Intent.EXIT, qty=0.31)
    rejects(o, mk_ctx(account=acct), "exit_qty_exceeds_position")


def test_exit_must_be_sell():
    acct = mk_account(positions={"ABCD": PositionSnapshot(0.3, 50.0)})
    rejects(mk_order(intent=Intent.EXIT, qty=0.3), mk_ctx(account=acct), "exit_must_be_sell")


def test_exit_market_order_type_rejected():
    acct = mk_account(positions={"ABCD": PositionSnapshot(0.3, 50.0)})
    o = mk_order(side=Side.SELL, intent=Intent.EXIT, qty=0.3, order_type="MARKET")
    rejects(o, mk_ctx(account=acct), "exit_order_type_not_allowed")


@pytest.mark.parametrize("ac", ["option", "us_option", "future", "crypto"])
def test_no_options_or_other_asset_classes(ac):
    rejects(mk_order(asset_class=ac), mk_ctx(), "asset_class_not_allowed")


@pytest.mark.parametrize("qty", [0, -1, float("nan"), float("inf")])
def test_invalid_qty(qty):
    rejects(mk_order(qty=qty), mk_ctx(), "invalid_qty")


@pytest.mark.parametrize("sym", ["", "abcd", "TOOLONG", "AB CD", "ABCD.PINK"])
def test_invalid_symbol(sym):
    rejects(mk_order(symbol=sym), mk_ctx(), "invalid_symbol")


# ---------------- Signal ----------------
def test_signal_change_below_3pct():
    q = mk_quote(prev_close=48.6)  # +2.88%
    rejects(mk_order(), mk_ctx(quote=q), "signal_change_below_min")


def test_signal_relative_volume_below_2x():
    # at 10:30 the profile expects 20% of 5M = 1M; 1.9M is 1.9x
    q = mk_quote(day_volume=1_900_000)
    rejects(mk_order(), mk_ctx(quote=q), "signal_rvol_below_min")


def test_signal_below_vwap():
    rejects(mk_order(), mk_ctx(quote=mk_quote(vwap=50.5)), "signal_not_above_vwap")


def test_signal_missing_vwap_fails_closed():
    rejects(mk_order(), mk_ctx(quote=mk_quote(vwap=None)), "signal_not_above_vwap")


# ---------------- Entry timing / order form ----------------
def test_entry_before_945():
    t = datetime(2026, 12, 1, 9, 44, 59, tzinfo=ET)
    rejects(mk_order(), mk_ctx(now=t, quote=mk_quote(timestamp=t, day_volume=3e6)), "before_entry_window")


def test_entry_exactly_945_allowed():
    t = datetime(2026, 12, 1, 9, 45, tzinfo=ET)
    d = evaluate(mk_order(), mk_ctx(now=t, quote=mk_quote(timestamp=t, day_volume=3e6)))
    assert d.approved, d.violations


def test_entry_at_or_after_flatten_time():
    t = datetime(2026, 12, 1, 15, 45, tzinfo=ET)
    rejects(mk_order(), mk_ctx(now=t, quote=mk_quote(timestamp=t, day_volume=2e7)), "after_entry_cutoff")


def test_entry_early_close_day_cutoff_1245():
    t = datetime(2026, 12, 24, 12, 50, tzinfo=ET)
    rejects(mk_order(), mk_ctx(now=t, quote=mk_quote(timestamp=t, day_volume=2e7)), "after_entry_cutoff")


@pytest.mark.parametrize("t", [
    datetime(2026, 12, 5, 11, 0, tzinfo=ET),   # Saturday
    datetime(2026, 12, 25, 11, 0, tzinfo=ET),  # Christmas
    datetime(2026, 12, 1, 16, 1, tzinfo=ET),   # after close
    datetime(2026, 12, 1, 8, 0, tzinfo=ET),    # pre-market
])
def test_entry_market_closed(t):
    rejects(mk_order(), mk_ctx(now=t, quote=mk_quote(timestamp=t)), "market_closed")


@pytest.mark.parametrize("ot", ["MARKET", "STOP", "STOP_LIMIT", "MOC"])
def test_entry_must_be_limit(ot):
    rejects(mk_order(order_type=ot), mk_ctx(), "entry_must_be_limit")


def test_entry_missing_limit_price():
    rejects(mk_order(limit_price=None), mk_ctx(), "missing_limit_price")


def test_spread_above_0_3pct():
    q = mk_quote(bid=49.92, ask=50.08)   # 0.32%
    rejects(mk_order(limit_price=50.08, qty=0.49), mk_ctx(quote=q), "spread_too_wide")


def test_spread_missing_bid_ask_fails_closed():
    rejects(mk_order(), mk_ctx(quote=mk_quote(bid=0.0, ask=0.0)), "spread_too_wide")


def test_limit_far_above_ask_rejected():
    rejects(mk_order(limit_price=50.20, qty=0.49), mk_ctx(), "limit_too_far_above_ask")


@pytest.mark.parametrize("pct", [None, 0.0, 5.0, 10.0])
def test_entry_requires_4pct_protective_stop(pct):
    rejects(mk_order(stop_loss_pct=pct), mk_ctx(), "protective_stop_required")


# ---------------- Size ----------------
def test_max_25_per_trade():
    rejects(mk_order(qty=0.51), mk_ctx(), "notional_above_max")   # 0.51*50.03 = 25.52


def test_max_3_open_positions():
    pos = {s: PositionSnapshot(0.4, 50) for s in ("AAA", "BBB", "CCC")}
    rejects(mk_order(), mk_ctx(account=mk_account(positions=pos, entries_today=2)), "max_open_positions")


def test_max_3_trades_per_day():
    rejects(mk_order(), mk_ctx(account=mk_account(entries_today=3)), "max_trades_per_day")


def test_keep_25_cash_reserve():
    # 49 cash - 24.5 notional = 24.5 < 25
    rejects(mk_order(), mk_ctx(account=mk_account(cash=49.0, equity=100)), "cash_reserve_breach")


def test_no_doubling_up_same_symbol():
    acct = mk_account(positions={"ABCD": PositionSnapshot(0.4, 48.0)})
    rejects(mk_order(), mk_ctx(account=acct), "already_holding_symbol")


# ---------------- Shutdown ----------------
def test_daily_loss_limit_blocks_entries():
    rejects(mk_order(), mk_ctx(account=mk_account(day_pnl=-5.0, equity=95)), "daily_loss_limit")


def test_weekly_loss_limit_blocks_entries():
    rejects(mk_order(), mk_ctx(account=mk_account(week_pnl=-15.0, equity=85)), "weekly_loss_limit")


def test_account_at_or_below_70_full_halt():
    rejects(mk_order(), mk_ctx(account=mk_account(equity=70.0, cash=70.0)), "account_halt_equity")


@pytest.mark.parametrize("h", ["daily_loss", "weekly_loss", "account_equity", "order_mismatch"])
def test_ledger_halts_block_entries(h):
    rejects(mk_order(), mk_ctx(account=mk_account(halted_reasons=(h,))), f"trading_halted:{h}")


def test_exits_still_allowed_while_halted():
    acct = mk_account(positions={"ABCD": PositionSnapshot(0.3, 50.0)}, halted_reasons=("daily_loss",),
                      health_ok=False, health_reasons=("api_error:x",), day_pnl=-9, equity=60)
    o = mk_order(side=Side.SELL, intent=Intent.EXIT, qty=0.3, order_type="STOP", limit_price=None, stop_price=48)
    assert evaluate(o, mk_ctx(account=acct)).approved


# ---------------- Data health ----------------
def test_api_error_or_unhealthy_blocks_entries():
    acct = mk_account(health_ok=False, health_reasons=("api_error:scanner",))
    rejects(mk_order(), mk_ctx(account=acct), "system_unhealthy")


def test_order_mismatch_blocks_entries():
    acct = mk_account(health_ok=False, health_reasons=("order_mismatch:reconcile",))
    rejects(mk_order(), mk_ctx(account=acct), "system_unhealthy")


def test_stale_quote():
    q = mk_quote(timestamp=NOW - timedelta(seconds=rules.MAX_QUOTE_AGE_SEC + 1))
    rejects(mk_order(), mk_ctx(quote=q), "stale_quote")


def test_quote_from_the_future():
    rejects(mk_order(), mk_ctx(quote=mk_quote(timestamp=NOW + timedelta(seconds=30))), "stale_quote")


def test_no_quote():
    rejects(mk_order(), mk_ctx(quote=None), "no_quote")


def test_quote_symbol_mismatch():
    rejects(mk_order(), mk_ctx(quote=mk_quote(symbol="WXYZ")), "quote_symbol_mismatch")


def test_not_regular_market_state():
    rejects(mk_order(), mk_ctx(quote=mk_quote(market_state="POST")), "not_regular_session")


# ---------------- News filter result ----------------
def test_news_unchecked():
    rejects(mk_order(), mk_ctx(news=None), "news_unchecked")


def test_news_block():
    rejects(mk_order(), mk_ctx(news=NewsVerdict("ABCD", "block", ("earnings",), NOW)), "news_block")


def test_news_stale():
    rejects(mk_order(), mk_ctx(news=NewsVerdict("ABCD", "ok", (), NOW - timedelta(minutes=11))), "news_stale")


def test_news_for_other_symbol():
    rejects(mk_order(), mk_ctx(news=NewsVerdict("WXYZ", "ok", (), NOW)), "news_symbol_mismatch")


def test_unknown_intent():
    rejects(replace(mk_order(), intent="YOLO"), mk_ctx(), "unknown_intent")


def test_rules_are_read_only():
    with pytest.raises(TypeError):
        rules.RULES["MAX_NOTIONAL_PER_TRADE"] = 1000


def test_synthetic_book_quote_cannot_be_used_for_entry():
    rejects(mk_order(), mk_ctx(quote=mk_quote(synthetic_book=True)), "synthetic_quote_not_tradable_for_entry")
