"""Default rule-based strategy. It only PROPOSES orders; guardrails decide.
An LLM agent could replace this, using the same single `place_order` tool."""
from __future__ import annotations

import math

from . import rules
from .models import Intent, OrderRequest, Side


def floor_to(x: float, step: float) -> float:
    return math.floor(x / step + 1e-9) * step


def ceil_to(x: float, step: float) -> float:
    return math.ceil(x / step - 1e-9) * step


class RuleStrategy:
    def __init__(self, slippage_pct: float, whole_shares: bool = False):
        self.slip = slippage_pct / 100.0
        self.whole_shares = whole_shares

    def entry_for(self, cand, cash: float) -> OrderRequest | None:
        q = cand.quote
        # Round UP so the limit never caps the assumed slippage (rounding down let
        # some dry-run buys fill at the bare ask), but stay within the guardrail's
        # max-above-ask cap.
        cap = floor_to(q.ask * (1 + rules.MAX_LIMIT_ABOVE_ASK_PCT / 100), 0.01)
        limit = max(q.ask, min(ceil_to(q.ask * (1 + self.slip), 0.01), cap))
        budget = min(rules.MAX_NOTIONAL_PER_TRADE, cash - rules.MIN_CASH_RESERVE)
        if budget <= 0 or limit <= 0:
            return None
        qty = math.floor(budget / limit) if self.whole_shares else floor_to(budget / limit, 0.0001)
        qty = round(qty, 4)
        if qty <= 0:
            return None
        return OrderRequest(q.symbol, Side.BUY, qty, "LIMIT", Intent.ENTRY, limit_price=round(limit, 2),
                            stop_loss_pct=rules.STOP_LOSS_PCT,
                            reason=f"chg {cand.signal.change_pct:.2f}% rvol {cand.signal.relative_volume:.2f}")
