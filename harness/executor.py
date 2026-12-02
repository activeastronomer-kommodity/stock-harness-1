"""Executors. Every order must arrive as a Gate-signed ApprovedOrder.

DryRunExecutor simulates fills against the current quote:
  * BUY  LIMIT: fills only if ask <= limit, at min(limit, ask * (1 + slippage)).
  * SELL LIMIT: fills only if bid >= limit, at max(limit, bid * (1 - slippage)).
  * SELL STOP : fills only if bid <= stop,  at bid * (1 - slippage) (gaps through
    the stop are filled at the worse price, as a real stop-market would).
  Orders are immediate-or-cancel: an unfilled order is cancelled, never left
  resting. It keeps its own position book (the simulated "broker side") so the
  runner can reconcile it against the ledger, exactly as it will against a
  real broker.

LiveExecutor is intentionally not implemented. Phase 1 must not connect to a
broker.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import rules
from .guardrails import ApprovalVerifier, ApprovedOrder
from .models import Fill, Intent, Quote, Side

LIVE_TRADING_ENABLED = False   # Phase 1: hard off. Flip only when the human says so.


@dataclass(frozen=True)
class ExecResult:
    status: str                  # filled | not_filled | rejected
    fill: Optional[Fill] = None
    reason: str = ""


@dataclass(frozen=True)
class CostModel:
    slippage_pct: float = 0.05           # assumed adverse slippage per fill, %
    commission_per_order: float = 0.0
    sec_fee_per_million: float = 27.80   # on sells; ASSUMED - check current SEC rate
    taf_per_share: float = 0.000166      # FINRA TAF on sells; ASSUMED
    taf_max: float = 8.30

    def fees(self, side: Side, qty: float, price: float) -> float:
        f = self.commission_per_order
        if side == Side.SELL:
            f += qty * price * self.sec_fee_per_million / 1e6
            f += min(qty * self.taf_per_share, self.taf_max)
        return round(f, 6)


class DryRunExecutor:
    mode = "dry_run"

    def __init__(self, verifier: ApprovalVerifier, clock, costs: CostModel = CostModel(),
                 book_path: Optional[Path] = None):
        self._verifier, self._clock, self.costs = verifier, clock, costs
        self.book_path = Path(book_path) if book_path else None
        self.book: dict[str, float] = {}
        if self.book_path and self.book_path.exists():
            self.book = {k: float(v) for k, v in json.loads(self.book_path.read_text()).items()}

    def _save(self) -> None:
        if not self.book_path:
            return
        self.book_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.book_path.parent, prefix=".book")
        with os.fdopen(fd, "w") as f:
            json.dump(self.positions(), f)
        os.replace(tmp, self.book_path)

    def positions(self) -> dict[str, float]:
        return {k: v for k, v in self.book.items() if v > 1e-9}

    def execute(self, approved: ApprovedOrder, quote: Optional[Quote]) -> ExecResult:
        now = self._clock.now()
        err = self._verifier.verify(approved, now)
        if err:
            return ExecResult("rejected", reason=err)
        o = approved.order
        if quote is None or quote.symbol != o.symbol:
            return ExecResult("rejected", reason="no_quote_at_execution")
        if (now - quote.timestamp).total_seconds() > rules.MAX_QUOTE_AGE_SEC:
            return ExecResult("rejected", reason="stale_quote_at_execution")
        slip = self.costs.slippage_pct / 100.0

        if o.side == Side.BUY and quote.synthetic_book:
            return ExecResult("rejected", reason="synthetic_quote_buy")
        if o.side == Side.BUY and o.order_type == "LIMIT":
            if not quote.ask > 0 or quote.ask > o.limit_price:
                return ExecResult("not_filled", reason="ask above limit (IOC cancelled)")
            px = min(o.limit_price, quote.ask * (1 + slip))
        elif o.side == Side.SELL and o.order_type == "LIMIT":
            if not quote.bid > 0 or quote.bid < o.limit_price:
                return ExecResult("not_filled", reason="bid below limit (IOC cancelled)")
            px = max(o.limit_price, quote.bid * (1 - slip))
        elif o.side == Side.SELL and o.order_type == "STOP":
            if not quote.bid > 0 or quote.bid > o.stop_price:
                return ExecResult("not_filled", reason="stop not triggered")
            px = quote.bid * (1 - slip)
        else:
            return ExecResult("rejected", reason="unsupported order form")

        if o.side == Side.SELL and o.qty > self.book.get(o.symbol, 0.0) + 1e-9:
            return ExecResult("rejected", reason="broker_side_insufficient_position")
        fees = self.costs.fees(o.side, o.qty, px)
        self.book[o.symbol] = self.book.get(o.symbol, 0.0) + (o.qty if o.side == Side.BUY else -o.qty)
        self._save()
        return ExecResult("filled", Fill(o.symbol, o.side, o.qty, round(px, 6), fees, now,
                                         o.client_id, o.intent))


class LiveExecutor:
    mode = "live"

    def __init__(self, *_, **__):
        raise RuntimeError(
            "Live trading is disabled in Phase 1. No broker connection exists in this "
            "codebase. Do not implement one until the account owner explicitly approves.")


def make_executor(live: bool, verifier: ApprovalVerifier, clock, costs: CostModel = CostModel(),
                  book_path: Optional[Path] = None):
    if live:
        if not LIVE_TRADING_ENABLED:
            raise RuntimeError("--live requested but LIVE_TRADING_ENABLED is False (Phase 1).")
        return LiveExecutor(verifier, clock)
    return DryRunExecutor(verifier, clock, costs, book_path)
