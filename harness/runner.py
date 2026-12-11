"""The harness loop. Orders flow strategy -> place_order -> Gate -> Executor
-> Ledger. `place_order` is the single tool an (LLM) agent would be given."""
from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timedelta

from . import rules
from .clock import Session, market_session
from .data.base import DataError
from .executor import CostModel, make_executor
from .guardrails import Gate
from .models import Intent, OrderRequest, Position, Side
from .scanner import Scanner
from .strategy import RuleStrategy, floor_to

FLATTEN_HALTS = {"daily_loss", "weekly_loss", "account_equity"}
STALE_POSITION_LATCH_SEC = 300   # a held position's quote this old = the feed is stale
OPEN_GRACE_MIN = 5               # first minutes after the open still show yesterday's close


class Harness:
    def __init__(self, *, clock, market, news_filter, ledger, logger, health,
                 costs: CostModel = CostModel(), live: bool = False, whole_shares: bool = False,
                 scan_interval: int = 60, monitor_interval: int = 10, book_path=None):
        self.clock, self.market, self.news = clock, market, news_filter
        self.ledger, self.log, self.health, self.costs = ledger, logger, health, costs
        self.scan_interval, self.monitor_interval = scan_interval, monitor_interval
        self.scanner = Scanner(market, clock, health, logger)
        self.quotes: dict = {}
        self.gate = Gate(clock=clock, session_for=lambda t: market_session(t.date()),
                         account=lambda: ledger.snapshot(health),
                         quote=lambda s: self.quotes.get(s), news=news_filter.latest)
        self.executor = make_executor(live, self.gate.issue_verifier(), clock, costs, book_path)
        self.strategy = RuleStrategy(costs.slippage_pct, whole_shares)
        self.stopped_reason: str | None = None
        self.cooldown: dict[str, datetime] = {}   # symbol -> no retry before (after a rejection)

    # ------------------------------------------------------------------
    # The ONLY order path
    # ------------------------------------------------------------------
    def place_order(self, order: OrderRequest, exit_reason: str = "") -> dict:
        decision, approved = self.gate.review(order)
        if approved is None:
            return {"status": "rejected", "reason": decision.reason, "decision": decision}
        q = self.quotes.get(order.symbol)
        res = self.executor.execute(approved, q)
        out = {"status": res.status, "reason": res.reason or "approved", "decision": decision}
        if res.status == "rejected":
            self.health.record("order_mismatch" if "broker_side" in res.reason else "execution_error",
                               "executor", f"{order.symbol}: {res.reason}")
        if res.status != "filled":
            return out
        f = res.fill
        slip = f.qty * ((f.price - q.ask) if f.side == Side.BUY else (q.bid - f.price))
        self.log.log("fill", ticker=f.symbol, side=f.side.value, qty=f.qty, price=f.price, fees=f.fees,
                     slippage_cost=round(slip, 6), intent=f.intent.value, mode=self.executor.mode,
                     bid=q.bid, ask=q.ask)
        out["fill"] = f
        out["trade"] = self.ledger.apply_fill(f, exit_reason)
        self.reconcile()
        return out

    # ------------------------------------------------------------------
    def reconcile(self) -> bool:
        mine = {k: p.qty for k, p in self.ledger.positions().items()}
        theirs = self.executor.positions()
        keys = set(mine) | set(theirs)
        bad = {k: (mine.get(k, 0), theirs.get(k, 0)) for k in keys
               if abs(mine.get(k, 0) - theirs.get(k, 0)) > 1e-6}
        if bad:
            self.health.record("order_mismatch", "reconcile", str(bad))
            self.ledger.halt("order_mismatch")
            self.log.log("halt", reason="order_mismatch", detail=str(bad))
        return not bad

    def _spy(self):
        try:
            return self.market.spy_price()
        except DataError as e:
            self.health.record("api_error", "spy", e)
            return None

    # ------------------------------------------------------------------
    def run_day(self):
        now = self.clock.now()
        session = market_session(now.date())
        if session is None:
            self.log.log("no_session", date=now.date().isoformat())
            return None
        if now >= session.close:
            self.log.log("session_already_closed", date=now.date().isoformat())
            return None
        self.health.roll(now.date())
        if now < session.open:
            self.clock.sleep((session.open - now).total_seconds())
        self.ledger.roll(self.clock.now(), self._spy())
        self.log.log("session_start", mode=self.executor.mode, cash=self.ledger.cash,
                     equity=self.ledger.equity(), halts=list(self.ledger.halted_reasons()),
                     rules={k: str(v) for k, v in rules.RULES.items() if k != "CUM_VOLUME_PROFILE"})

        next_mon = self.clock.now()
        next_scan = session.entry_earliest
        while self.clock.now() < session.close:
            now = self.clock.now()
            if now >= next_mon:
                self.monitor(session)
                next_mon = now + timedelta(seconds=self.monitor_interval)
            if now >= session.flatten:
                if self.ledger.positions():
                    self.flatten_all("eod_flatten")
                elif self.stopped_reason is None:
                    self.stopped_reason = "eod_flatten_complete"
            elif now >= next_scan and self.stopped_reason is None:
                self.scan_and_trade(session)
                next_scan = now + timedelta(seconds=self.scan_interval)
            if self.stopped_reason and not self.ledger.positions():
                break
            wake = min(next_mon, next_scan if next_scan > now else next_mon, session.close)
            self.clock.sleep(max(1.0, (wake - self.clock.now()).total_seconds()))

        # If we stopped early, idle (in live) until flatten time only if positions remain.
        while self.ledger.positions() and self.clock.now() < session.close:
            self.monitor(session)
            self.flatten_all(self.stopped_reason or "eod_flatten")
            self.clock.sleep(self.monitor_interval)
        if self.clock.now() < session.close and self.stopped_reason:
            self.log.log("stopped_for_day", reason=self.stopped_reason)
        if self.clock.now() < session.close:
            self.clock.sleep((session.close - self.clock.now()).total_seconds())
        self.log.log("session_end", equity=self.ledger.equity(), cash=self.ledger.cash,
                     open_positions=list(self.ledger.positions()))
        return session

    # ------------------------------------------------------------------
    def monitor(self, session: Session) -> None:
        pos = self.ledger.positions()
        if pos:
            try:
                fresh = self.market.quotes(list(pos))
            except DataError as e:
                self.health.record("api_error", "monitor", e)
                fresh = {}
            now = self.clock.now()
            for s, q in fresh.items():
                age = (now - q.timestamp).total_seconds()
                if age > rules.MAX_QUOTE_AGE_SEC:
                    # Chart quotes carry the last *trade* time, which can lag a few
                    # minutes on quieter names, and still shows yesterday's close for
                    # the first minutes after the open. Skip this tick (guardrails and
                    # the executor refuse stale quotes anyway); only a persistently
                    # stale feed counts as a health error.
                    if age > STALE_POSITION_LATCH_SEC and now >= session.open + timedelta(minutes=OPEN_GRACE_MIN):
                        self.health.record("stale_data", "monitor", f"{s} {q.timestamp.isoformat()}")
                    else:
                        self.log.log("stale_quote_skipped", ticker=s, quote_time=q.timestamp.isoformat(),
                                     age_sec=round(age))
                    continue
                self.quotes[s] = q
            self.ledger.update_marks({s: q.bid for s, q in fresh.items() if s in self.quotes and self.quotes[s] is q})
            for s, p in pos.items():
                q = self.quotes.get(s)
                if q is None or q is not fresh.get(s) or not q.bid > 0:
                    continue
                self._manage_exit(p, q)
        for h in self.ledger.evaluate_shutdown():
            self.log.log("halt", reason=h, day_pnl=round(self.ledger.day_pnl(), 4),
                         week_pnl=round(self.ledger.week_pnl(), 4), equity=round(self.ledger.equity(), 4))
            if h in FLATTEN_HALTS:
                self.stopped_reason = self.stopped_reason or h
                self.flatten_all(h)
        if any(r in self.ledger.halted_reasons() for r in FLATTEN_HALTS) and self.stopped_reason is None:
            self.stopped_reason = "halted:" + ",".join(self.ledger.halted_reasons())

    def _manage_exit(self, p: Position, q) -> None:
        bid = q.bid
        changed = False
        if bid > p.high_water:
            p = replace(p, high_water=bid)
            changed = True
        if not p.trail_active and bid >= p.entry_price * (1 + rules.TRAIL_ACTIVATE_PCT / 100):
            p = replace(p, trail_active=True)
            changed = True
            self.log.log("trail_armed", ticker=p.symbol, entry=p.entry_price, bid=bid)
        if p.trail_active:
            trail = p.high_water * (1 - rules.TRAIL_PCT / 100)
            if trail > p.stop_price:
                p = replace(p, stop_price=trail)
                changed = True
        if changed:
            self.ledger.set_position(p.symbol, p)
        if bid <= p.stop_price:
            why = "trailing_stop" if p.trail_active else "stop_loss"
            o = OrderRequest(p.symbol, Side.SELL, p.qty, "STOP", Intent.EXIT, stop_price=round(p.stop_price, 4),
                             reason=why)
            self._exit(o, p, why)

    def flatten_all(self, reason: str) -> None:
        pos = self.ledger.positions()
        if not pos:
            return
        try:
            fresh = self.market.quotes(list(pos))
            now = self.clock.now()
            for s, q in fresh.items():
                if (now - q.timestamp).total_seconds() <= rules.MAX_QUOTE_AGE_SEC:
                    self.quotes[s] = q
        except DataError as e:
            self.health.record("api_error", "flatten", e)
        for s, p in pos.items():
            q = self.quotes.get(s)
            if q is None or not q.bid > 0:
                self.log.log("exit_retry", ticker=s, reason=f"{reason}: no usable quote")
                continue
            limit = floor_to(q.bid * 0.99, 0.01)   # marketable limit; fill modelled at bid - slippage
            o = OrderRequest(s, Side.SELL, p.qty, "LIMIT", Intent.EXIT, limit_price=round(limit, 2), reason=reason)
            self._exit(o, p, reason)

    def _exit(self, o: OrderRequest, p: Position, why: str) -> None:
        r = self.place_order(o, exit_reason=why)
        t = r.get("trade")
        self.log.decision(ticker=p.symbol, signal=None, news=None,
                          entry={"price": p.entry_price, "time": p.entry_time},
                          stop=round(p.stop_price, 4), size={"qty": p.qty, "notional": round(p.qty * p.entry_price, 4)},
                          outcome="closed" if t else r["status"],
                          reason=f"exit:{why}" + ("" if t else f" ({r['reason']})"),
                          trade=t, trade_id=p.trade_id)

    # ------------------------------------------------------------------
    def scan_and_trade(self, session: Session) -> None:
        halts = self.ledger.halted_reasons()
        if halts or not self.health.ok:
            self.log.log("scan_skipped", halts=list(halts), health=list(self.health.errors),
                         reason="no new orders")
            if any(h in FLATTEN_HALTS for h in halts):
                self.stopped_reason = self.stopped_reason or "halted:" + ",".join(halts)
            return
        cands = self.scanner.scan(session)
        for c in cands:
            self.quotes[c.quote.symbol] = c.quote
        acted = False
        for c in cands:
            q = c.quote
            base = dict(ticker=q.symbol, signal=c.signal.to_dict(), entry=None, stop=None, size=None)
            if not c.eligible:
                why = list(c.universe_reasons) + list(c.signal.reasons) + (["stale_quote"] if c.stale else [])
                self.log.decision(**base, news=None, outcome="skipped", reason="; ".join(why))
                continue
            nv = self.news.check(q.symbol, q.quote_type, q.name)
            base["news"] = nv.to_dict()
            if not nv.ok:
                self.log.decision(**base, outcome="skipped", reason="news_block: " + " | ".join(nv.reasons))
                continue
            if not self.health.ok:
                self.log.decision(**base, outcome="skipped", reason="system_unhealthy")
                continue
            acct = self.ledger.snapshot(self.health)
            if acted:
                self.log.decision(**base, outcome="skipped", reason="one entry per scan")
                continue
            if q.symbol in acct.positions:
                self.log.decision(**base, outcome="skipped", reason="already holding")
                continue
            if self.cooldown.get(q.symbol, session.open) > self.clock.now():
                self.log.decision(**base, outcome="skipped", reason="cooldown after guardrail rejection")
                continue
            if len(acct.positions) >= rules.MAX_OPEN_POSITIONS or acct.entries_today >= rules.MAX_ENTRIES_PER_DAY:
                self.log.decision(**base, outcome="skipped",
                                  reason=f"capacity: {len(acct.positions)} open, {acct.entries_today} trades today")
                continue
            order = self.strategy.entry_for(c, acct.cash)
            if order is None:
                self.log.decision(**base, outcome="skipped", reason="no size available within cash reserve")
                continue
            r = self.place_order(order)
            acted = True
            if r["status"] == "rejected":
                self.cooldown[q.symbol] = self.clock.now() + timedelta(minutes=15)
            f = r.get("fill")
            pos = self.ledger.positions().get(q.symbol)
            self.log.decision(
                **{**base, "entry": {"limit": order.limit_price, "fill": f.price if f else None},
                   "stop": round(pos.stop_price, 4) if (f and pos) else round(order.limit_price * (1 - rules.STOP_LOSS_PCT / 100), 4),
                   "size": {"qty": order.qty, "notional": round(order.qty * (f.price if f else order.limit_price), 4)}},
                outcome={"filled": "filled", "not_filled": "not_filled"}.get(r["status"], "rejected"),
                reason=r["reason"], guardrail_violations=list(r["decision"].violations),
                trade_id=pos.trade_id if (f and pos) else None)
