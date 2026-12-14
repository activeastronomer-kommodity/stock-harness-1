from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from . import integrity, logger as jl
from .clock import ET, SimClock, SystemClock, market_session, next_trading_day
from .executor import CostModel
from .health import HealthMonitor
from .ledger import PERSISTENT_HALTS, Ledger
from .news_filter import NewsFilter
from .report import build_report, render_markdown, write_report
from .runner import Harness

ROOT = Path(__file__).resolve().parent.parent



def _paths(state_dir: Path, day: str | None = None):
    """(ledger, today's log file, reports dir). Older logs are gzipped."""
    day = day or datetime.now(ET).date().isoformat()
    return state_dir / "ledger.json", jl.day_log_path(state_dir / "logs", day), state_dir / "reports"


def _open_day_log(logp: Path, clock) -> "jl.JsonlLogger":
    logp.parent.mkdir(parents=True, exist_ok=True)
    jl.compress_old(logp.parent, keep=logp)
    return jl.JsonlLogger(logp, clock)


def _require_integrity() -> None:
    ok, problems = integrity.check()
    if not ok:
        print("REFUSING TO START - guardrail integrity check failed:", *problems, sep="\n  ", file=sys.stderr)
        raise SystemExit(2)


def cmd_run(a) -> int:
    if a.live:
        print("Live mode is disabled in Phase 1 (dry-run only). No broker connection exists.", file=sys.stderr)
        return 2
    _require_integrity()
    from .data.csv_catalysts import CsvCatalysts
    from .data.sec import SecFilings
    from .data.yahoo import YahooEarnings, YahooMarketData, YahooNews

    ua = os.environ.get("SEC_USER_AGENT", "")
    if not ua:
        print("Set SEC_USER_AGENT='appname contact@email' (SEC requires it).", file=sys.stderr)
        return 2
    clock = SystemClock()
    sd = Path(a.state_dir)
    lp, logp, rp = _paths(sd, clock.now().date().isoformat())
    log = _open_day_log(logp, clock)
    health = HealthMonitor(log)
    ledger = Ledger(lp, starting_cash=a.starting_cash)
    costs = CostModel(slippage_pct=a.slippage_pct)
    nf = NewsFilter(news=YahooNews(), filings=SecFilings(ua), earnings=YahooEarnings(),
                    catalysts=CsvCatalysts(a.catalysts), clock=clock, health=health, logger=log)
    h = Harness(clock=clock, market=YahooMarketData(etf_watchlist=a.etf), news_filter=nf, ledger=ledger,
                logger=log, health=health, costs=costs, live=a.live, whole_shares=a.whole_shares,
                book_path=sd / "dryrun_broker_book.json")
    session = h.run_day()
    if session is None:
        print("Market not open today (or already closed).")
        return 0
    rep = build_report(ledger, logp, session.day.isoformat(), h._spy())
    print(render_markdown(rep))
    print(f"\nReport: {write_report(rep, rp)}")
    return 0


def cmd_simulate(a) -> int:
    _require_integrity()
    from .data.csv_catalysts import CsvCatalysts
    from .data.fake import FakeMarket, default_news

    out = Path(a.out)
    if out.exists():
        if not a.fresh:
            print(f"{out} exists; pass --fresh to overwrite", file=sys.stderr)
            return 2
        shutil.rmtree(out)
    lp, logp, rp = _paths(out)
    d = date.fromisoformat(a.date)
    if market_session(d) is None:
        d = next_trading_day(d)
    ledger = Ledger(lp, starting_cash=a.starting_cash)
    for i in range(a.days):
        clock = SimClock(datetime.combine(d, time(9, 0), ET))
        lp, logp, rp = _paths(out, d.isoformat())
        log = _open_day_log(logp, clock)
        health = HealthMonitor(log)
        market = FakeMarket(clock, d, seed=a.seed + i)
        news, filings, earn = default_news(clock, d)
        nf = NewsFilter(news=news, filings=filings, earnings=earn, catalysts=CsvCatalysts(a.catalysts),
                        clock=clock, health=health, logger=log)
        h = Harness(clock=clock, market=market, news_filter=nf, ledger=ledger, logger=log, health=health,
                    costs=CostModel(slippage_pct=a.slippage_pct), book_path=out / "dryrun_broker_book.json")
        session = h.run_day()
        rep = build_report(ledger, logp, d.isoformat(), market.spy_price())
        print(render_markdown(rep))
        print(f"Report: {write_report(rep, rp)}\n")
        d = next_trading_day(d)
    return 0


def cmd_report(a) -> int:
    day = a.date or datetime.now(ET).date().isoformat()
    lp, logp, rp = _paths(Path(a.state_dir), day)
    ledger = Ledger(lp)
    spy = a.spy_end
    if spy is None and not a.offline:
        from .data.yahoo import YahooMarketData
        spy = YahooMarketData().spy_price()
    rep = build_report(ledger, logp, day, spy)
    print(render_markdown(rep))
    write_report(rep, rp)
    return 0


def cmd_status(a) -> int:
    lp, logp, _ = _paths(Path(a.state_dir))
    l = Ledger(lp)
    print(json.dumps({"cash": l.cash, "equity": l.equity(), "positions": l.s["positions"],
                      "halts": l.halted_reasons(), "day": l.s["day"], "week": l.s["week"]}, indent=2))
    print("guardrail integrity:", integrity.check())
    print("log:", jl.verify(logp)[1])
    return 0


def cmd_resume(a) -> int:
    if not sys.stdin.isatty():
        print("resume must be run by a human at an interactive terminal.", file=sys.stderr)
        return 2
    lp, logp, _ = _paths(Path(a.state_dir))
    l = Ledger(lp)
    typed = input(f"Type RESUME {a.reason} to clear the halt: ").strip()
    if typed != f"RESUME {a.reason}":
        print("not confirmed")
        return 1
    msg = l.resume(a.reason)
    _open_day_log(logp, SystemClock()).log("resume", reason=a.reason, result=msg, by="human-cli")
    print(msg)
    return 0


def cmd_lock(a) -> int:
    for k, v in integrity.lock().items():
        print(f"{v}  {k}")
    print(f"wrote {integrity.LOCKFILE}")
    return 0


def cmd_verify(a) -> int:
    if a.path:
        paths = [Path(a.path)]
    else:
        logs = Path(a.state_dir) / "logs"
        paths = sorted(list(logs.glob("*.jsonl")) + list(logs.glob("*.jsonl.gz")))
    bad = 0
    for p in paths:
        ok, msg = jl.verify(p)
        bad += not ok
        print(f"{p.name}: {msg}")
    return 1 if bad else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m harness", description="Dry-run trading agent harness")
    p.add_argument("--state-dir", default=str(ROOT / "state"))
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run one trading day against free live data (dry-run fills)")
    r.add_argument("--live", action="store_true", help="live broker mode (DISABLED in Phase 1)")
    r.add_argument("--starting-cash", type=float, default=100.0)
    r.add_argument("--slippage-pct", type=float, default=0.05)
    r.add_argument("--whole-shares", action="store_true")
    r.add_argument("--etf", nargs="*", default=[], help="ETF watchlist to scan alongside the gainers screener")
    r.add_argument("--catalysts", default=str(ROOT / "data" / "catalysts.csv"))
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("simulate", help="run synthetic trading day(s) offline")
    s.add_argument("--date", default="2026-11-30")
    s.add_argument("--days", type=int, default=1)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--out", default=str(ROOT / "sim_runs" / "latest"))
    s.add_argument("--fresh", action="store_true")
    s.add_argument("--starting-cash", type=float, default=100.0)
    s.add_argument("--slippage-pct", type=float, default=0.05)
    s.add_argument("--catalysts", default=str(ROOT / "data" / "catalysts.csv"))
    s.set_defaults(fn=cmd_simulate)

    rp = sub.add_parser("report", help="(re)build an end-of-day report")
    rp.add_argument("--date")
    rp.add_argument("--spy-end", type=float)
    rp.add_argument("--offline", action="store_true")
    rp.set_defaults(fn=cmd_report)

    sub.add_parser("status").set_defaults(fn=cmd_status)
    rs = sub.add_parser("resume", help="HUMAN ONLY: clear a persistent halt")
    rs.add_argument("reason", choices=PERSISTENT_HALTS)
    rs.set_defaults(fn=cmd_resume)
    sub.add_parser("lock-guardrails", help="HUMAN ONLY: record guardrail file hashes").set_defaults(fn=cmd_lock)
    v = sub.add_parser("verify-log")
    v.add_argument("path", nargs="?")
    v.set_defaults(fn=cmd_verify)

    a = p.parse_args(argv)
    return a.fn(a)
