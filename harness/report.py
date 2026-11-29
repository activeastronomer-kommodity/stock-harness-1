"""End-of-day report: trades, win rate, P&L after costs, vs. holding SPY."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from . import logger as jl


def build_report(ledger, log_path, day: str, spy_end: float | None) -> dict:
    recs = [r for r in jl.read(log_path) if r["ts"][:10] == day]
    trades = [t for t in ledger.s["closed_trades"] if t["exit_time"][:10] == day]
    fills = [r for r in recs if r["event"] == "fill"]
    decisions = [r for r in recs if r["event"] == "decision"]
    wins = [t for t in trades if t["net_pnl"] > 0]
    net = sum(t["net_pnl"] for t in trades)
    fees = sum(f["fees"] for f in fills)
    slip = sum(f["slippage_cost"] for f in fills)

    d = ledger.s["day"] or {}
    start_eq = d.get("start_equity")
    spy_start = d.get("spy_start")
    spy_ret = (spy_end / spy_start - 1) if (spy_start and spy_end) else None
    inc = ledger.s.get("inception") or {}
    inc_ret = (spy_end / inc["spy"] - 1) if (inc.get("spy") and spy_end) else None

    rejections = Counter()
    for r in decisions:
        if r["outcome"] == "rejected":
            for v in r.get("guardrail_violations", []):
                rejections[v] += 1
    news_blocks = sorted({r["ticker"] for r in decisions if str(r["reason"]).startswith("news_block")})

    rep = {
        "date": day,
        "mode": next((r["mode"] for r in recs if r["event"] == "session_start"), "dry_run"),
        "trades": trades,
        "n_trades": len(trades),
        "wins": len(wins),
        "losses": len(trades) - len(wins),
        "win_rate": (len(wins) / len(trades)) if trades else None,
        "pnl_after_costs": round(net, 4),
        "costs": {"fees": round(fees, 4), "slippage": round(slip, 4), "total": round(fees + slip, 4)},
        "start_equity": start_eq,
        "end_equity": round(ledger.equity(), 4),
        "open_positions_at_report": list(ledger.positions()),
        "spy": {"start": spy_start, "end": spy_end,
                "return_pct": round(spy_ret * 100, 4) if spy_ret is not None else None,
                "buy_hold_pnl": round(start_eq * spy_ret, 4) if (spy_ret is not None and start_eq) else None},
        "vs_spy": round(net - start_eq * spy_ret, 4) if (spy_ret is not None and start_eq) else None,
        "since_inception": {
            "start_date": inc.get("date"), "start_equity": inc.get("equity"),
            "pnl": round(ledger.equity() - inc["equity"], 4) if inc.get("equity") is not None else None,
            "spy_buy_hold_pnl": round(inc["equity"] * inc_ret, 4) if inc_ret is not None else None,
        },
        "guardrail_rejections": dict(rejections),
        "news_blocked": news_blocks,
        "halts": [r for r in recs if r["event"] == "halt"],
        "health_errors": [f'{r["kind"]}:{r["source"]}' for r in recs if r["event"] == "health_error"],
        "log_integrity": jl.verify(log_path)[1],
    }
    return rep


def _m(x, money=True):
    if x is None:
        return "n/a"
    return f"${x:+.2f}" if money else f"{x}"


def render_markdown(rep: dict) -> str:
    L = [f"# End-of-day report - {rep['date']} ({rep['mode'].upper()})", ""]
    wr = f"{rep['win_rate']*100:.0f}%" if rep["win_rate"] is not None else "n/a"
    s = rep["spy"]
    L += [
        "| Metric | Value |", "|---|---|",
        f"| Trades | {rep['n_trades']} ({rep['wins']}W / {rep['losses']}L) |",
        f"| Win rate | {wr} |",
        f"| P&L after costs | {_m(rep['pnl_after_costs'])} |",
        f"| Costs (fees + slippage) | ${rep['costs']['total']:.4f} (fees ${rep['costs']['fees']:.4f}, slippage ${rep['costs']['slippage']:.4f}) |",
        f"| Equity start -> end | ${rep['start_equity'] or 0:.2f} -> ${rep['end_equity']:.2f} |",
        f"| SPY same period | {s['return_pct'] if s['return_pct'] is not None else 'n/a'}% -> {_m(s['buy_hold_pnl'])} on same capital |",
        f"| Strategy minus SPY | {_m(rep['vs_spy'])} |",
        f"| Since inception ({rep['since_inception']['start_date']}) | strategy {_m(rep['since_inception']['pnl'])} vs SPY {_m(rep['since_inception']['spy_buy_hold_pnl'])} |",
        "",
    ]
    if rep["trades"]:
        L += ["## Trades", "", "| Ticker | Qty | Entry | Exit | Net P&L | Exit reason |", "|---|---|---|---|---|---|"]
        for t in rep["trades"]:
            L.append(f"| {t['symbol']} | {t['qty']} | {t['entry_price']:.2f} @ {t['entry_time'][11:16]} | "
                     f"{t['exit_price']:.2f} @ {t['exit_time'][11:16]} | {_m(t['net_pnl'])} | {t['exit_reason']} |")
        L.append("")
    if rep["guardrail_rejections"]:
        L += ["## Guardrail rejections", ""] + [f"- `{k}`: {v}" for k, v in rep["guardrail_rejections"].items()] + [""]
    if rep["news_blocked"]:
        L += ["## News-filter blocks", "", ", ".join(rep["news_blocked"]), ""]
    if rep["halts"]:
        L += ["## Halts", ""] + [f"- {h['ts'][11:19]} `{h['reason']}`" for h in rep["halts"]] + [""]
    if rep["health_errors"]:
        L += ["## Health errors (no new orders after first)", ""] + [f"- {e}" for e in rep["health_errors"]] + [""]
    if rep["open_positions_at_report"]:
        L += [f"**WARNING: open positions at report time: {rep['open_positions_at_report']}**", ""]
    L += [f"Log integrity: {rep['log_integrity']}", ""]
    return "\n".join(L)


def write_report(rep: dict, out_dir) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{rep['date']}.json").write_text(json.dumps(rep, indent=2, default=str))
    p = out / f"{rep['date']}.md"
    p.write_text(render_markdown(rep))
    return p
