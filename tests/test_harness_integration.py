"""End-to-end runs of the harness on the synthetic market."""
import shutil
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from harness import integrity, logger as jl, rules
from harness.clock import ET, SimClock, market_session
from harness.data.csv_catalysts import CsvCatalysts
from harness.data.fake import FakeMarket, SimSymbol, default_news, default_universe
from harness.health import HealthMonitor
from harness.ledger import Ledger
from harness.news_filter import NewsFilter
from harness.report import build_report
from harness.runner import Harness

DAY = datetime(2026, 12, 1).date()


def build(tmp_path, universe=None, seed=7, ledger=None, start=time(9, 0)):
    clock = SimClock(datetime.combine(DAY, start, ET))
    log = jl.JsonlLogger(tmp_path / "d.jsonl", clock)
    health = HealthMonitor(log)
    market = FakeMarket(clock, DAY, seed=seed, universe=universe)
    news, filings, earn = default_news(clock, DAY)
    (tmp_path / "c.csv").write_text("symbol,date,kind,note\n")
    nf = NewsFilter(news=news, filings=filings, earnings=earn, catalysts=CsvCatalysts(tmp_path / "c.csv"),
                    clock=clock, health=health, logger=log)
    ledger = ledger or Ledger(tmp_path / "l.json")
    h = Harness(clock=clock, market=market, news_filter=nf, ledger=ledger, logger=log, health=health)
    return h, market, clock


def events(tmp_path, kind=None):
    r = jl.read(tmp_path / "d.jsonl")
    return [x for x in r if kind is None or x["event"] == kind]


def test_full_day_obeys_all_rules(tmp_path):
    h, market, clock = build(tmp_path)
    h.run_day()
    fills = events(tmp_path, "fill")
    buys = [f for f in fills if f["side"] == "BUY"]
    assert 1 <= len(buys) <= rules.MAX_ENTRIES_PER_DAY
    for b in buys:
        t = datetime.fromisoformat(b["ts"])
        assert t.time() >= rules.ENTRY_EARLIEST
        assert b["qty"] * b["price"] <= rules.MAX_NOTIONAL_PER_TRADE + 1e-6
    # flat by 15:45, and every exit at or before the flatten time + one monitor tick
    assert not h.ledger.positions()
    for s in [f for f in fills if f["side"] == "SELL"]:
        assert datetime.fromisoformat(s["ts"]).time() <= time(15, 45, 10)
    # cash reserve never breached
    cash = 100.0
    for f in fills:
        cash += (-1 if f["side"] == "BUY" else 1) * f["qty"] * f["price"] - f["fees"]
        assert cash >= rules.MIN_CASH_RESERVE
    # news filter blocked the pump and the earnings name; universe filter stopped junk
    dec = events(tmp_path, "decision")
    traded = {b["ticker"] for b in buys}
    assert not traded & {"HYPE", "ERNS", "PENY", "OTCX", "SMAL", "FLAT", "WIDE"}
    assert any(d["ticker"] == "WIDE" and "spread_too_wide" in d.get("guardrail_violations", []) for d in dec)
    assert jl.verify(tmp_path / "d.jsonl")[0]
    rep = build_report(h.ledger, tmp_path / "d.jsonl", DAY.isoformat(), market.spy_price())
    assert rep["n_trades"] == len(buys) and rep["spy"]["return_pct"] is not None


def test_gap_down_triggers_daily_loss_flatten_and_stop(tmp_path):
    u = [s for s in default_universe() if s.symbol in ("SPY", "MOMO", "TRND")] + [
        SimSymbol("CRSH", 30.0, [(0, 5.0), (30, 6.0), (31, -30.0), (390, -30.0)], rvol=9.0)]
    h, market, clock = build(tmp_path, universe=u)
    h.run_day()
    halts = [e["reason"] for e in events(tmp_path, "halt")]
    assert "daily_loss" in halts
    assert not h.ledger.positions()                       # flattened
    assert events(tmp_path, "stopped_for_day")
    halt_t = datetime.fromisoformat(events(tmp_path, "halt")[0]["ts"])
    late_buys = [f for f in events(tmp_path, "fill") if f["side"] == "BUY" and datetime.fromisoformat(f["ts"]) > halt_t]
    assert not late_buys


def test_api_outage_means_no_new_orders_rest_of_day(tmp_path):
    h, market, clock = build(tmp_path)
    s = market_session(DAY)
    market.fail_between = [(s.open, s.open + timedelta(minutes=14))]   # outage before entry window
    h.run_day()
    assert not [f for f in events(tmp_path, "fill") if f["side"] == "BUY"]
    assert events(tmp_path, "health_error")


def test_api_outage_mid_day_keeps_managing_exits(tmp_path):
    h, market, clock = build(tmp_path)
    s = market_session(DAY)
    market.fail_between = [(s.open + timedelta(minutes=20), s.open + timedelta(minutes=21))]
    h.run_day()
    err_t = datetime.fromisoformat(events(tmp_path, "health_error")[0]["ts"])
    fills = events(tmp_path, "fill")
    assert not [f for f in fills if f["side"] == "BUY" and datetime.fromisoformat(f["ts"]) > err_t]
    assert not h.ledger.positions()     # still flattened at 15:45


def test_stale_data_means_no_new_orders(tmp_path):
    h, market, clock = build(tmp_path)
    market.stale_symbols = {s.symbol for s in default_universe()}
    h.run_day()
    assert not events(tmp_path, "fill")
    assert any(e["kind"] == "stale_data" for e in events(tmp_path, "health_error"))


def test_order_mismatch_halts_persistently(tmp_path):
    h, market, clock = build(tmp_path)
    h.executor.book["ZZZZ"] = 1.0       # broker shows a position we don't know about
    assert not h.reconcile()
    assert "order_mismatch" in h.ledger.halted_reasons()
    assert "order_mismatch" in Ledger(tmp_path / "l.json").halted_reasons()


def test_agent_cannot_reach_executor_without_gate(tmp_path):
    h, market, clock = build(tmp_path, start=time(10, 30))
    from conftest import mk_order
    r = h.executor.execute(mk_order(), market.quote("MOMO"))
    assert r.status == "rejected"


def test_integrity_check_detects_modified_guardrails(tmp_path, monkeypatch):
    pkg = tmp_path / "pkg"
    shutil.copytree(integrity.PKG, pkg)
    monkeypatch.setattr(integrity, "PKG", pkg)
    monkeypatch.setattr(integrity, "LOCKFILE", tmp_path / "GUARDRAILS.lock")
    integrity.lock()
    assert integrity.check()[0]
    (pkg / "rules.py").write_text((pkg / "rules.py").read_text().replace("MAX_NOTIONAL_PER_TRADE = 25.00",
                                                                         "MAX_NOTIONAL_PER_TRADE = 2500.00"))
    ok, problems = integrity.check()
    assert not ok and "rules.py" in problems[0]


def test_repo_guardrails_match_lockfile():
    assert integrity.check() == (True, [])


def test_restart_mid_day_with_open_positions_does_not_fake_a_mismatch(tmp_path):
    book = tmp_path / "book.json"
    clock = SimClock(datetime.combine(DAY, time(10, 30), ET))
    from harness.executor import DryRunExecutor
    from harness.guardrails import Gate
    from conftest import mk_account, mk_order, mk_quote
    from harness.models import NewsVerdict
    gate = Gate(clock=clock, session_for=lambda t: market_session(t.date()), account=mk_account,
                quote=lambda s: mk_quote(timestamp=clock.now()), news=lambda s: NewsVerdict(s, "ok", (), clock.now()))
    ex = DryRunExecutor(gate.issue_verifier(), clock, book_path=book)
    _, ap = gate.review(mk_order())
    assert ex.execute(ap, mk_quote(timestamp=clock.now())).status == "filled"
    ex2 = DryRunExecutor(None, clock, book_path=book)   # "restart"
    assert ex2.positions() == {"ABCD": 0.49}


def test_single_stale_row_skips_ticker_but_keeps_trading(tmp_path):
    h, market, clock = build(tmp_path)
    market.stale_symbols = {"WIDE"}
    h.run_day()
    assert not any(e["kind"] == "stale_data" for e in events(tmp_path, "health_error"))
    assert [f for f in events(tmp_path, "fill") if f["side"] == "BUY"]
    assert not [f for f in events(tmp_path, "fill") if f["ticker"] == "WIDE"]


def test_briefly_lagging_position_quote_does_not_halt_entries(tmp_path):
    from dataclasses import replace as dc_replace
    h, market, clock = build(tmp_path)
    orig = market.quotes

    def lagging(symbols):
        # position quotes lag 2 minutes (last-trade time), as Yahoo chart quotes do
        return {s: dc_replace(q, timestamp=q.timestamp - timedelta(seconds=120)) for s, q in orig(symbols).items()}
    market.quotes = lagging
    h.run_day()
    assert not any(e["kind"] == "stale_data" for e in events(tmp_path, "health_error"))
    assert len([f for f in events(tmp_path, "fill") if f["side"] == "BUY"]) >= 2   # kept trading after first entry


def test_persistently_stale_position_quote_halts_entries(tmp_path):
    from dataclasses import replace as dc_replace
    h, market, clock = build(tmp_path)
    orig = market.quotes
    market.quotes = lambda syms: {s: dc_replace(q, timestamp=q.timestamp - timedelta(minutes=10))
                                  for s, q in orig(syms).items()}
    h.run_day()
    assert any(e["kind"] == "stale_data" for e in events(tmp_path, "health_error"))


def _scanner(tmp_path):
    from harness.scanner import Scanner
    clock = SimClock(datetime.combine(DAY, time(11, 0), ET))
    log = jl.JsonlLogger(tmp_path / "s.jsonl", clock)
    health = HealthMonitor(log)
    market = FakeMarket(clock, DAY, seed=7)
    return Scanner(market, clock, health, log), market, clock, health, market_session(DAY)


def test_one_stale_batch_does_not_latch_the_day(tmp_path):
    from harness.scanner import STALE_SCANS_TO_LATCH
    sc, market, clock, health, sess = _scanner(tmp_path)
    all_syms = {s.symbol for s in default_universe()}
    for i in range(10):                         # a blip every other scan never builds a streak
        market.stale_symbols = all_syms if i % 2 else set()
        cands = sc.scan(sess)
        if i % 2:
            assert not any(c.eligible for c in cands)   # stale rows still never tradable
        clock.sleep(60)
    assert health.ok
    market.stale_symbols = all_syms             # a feed that stays stale does latch
    for _ in range(STALE_SCANS_TO_LATCH):
        sc.scan(sess)
        clock.sleep(60)
    assert not health.ok
