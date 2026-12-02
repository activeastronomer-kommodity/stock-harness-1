"""GUARDRAILS: the only path to the executor (and, later, the broker).

`evaluate()` is a pure function: (order, context) -> Decision. No I/O, no
randomness, no LLM. It recomputes the trading signal itself from the quote, so
an agent cannot talk its way past it by claiming a signal.

`Gate` builds the context from authoritative sources (ledger, latest quote,
news verdict, health monitor) - never from the agent - and HMAC-signs approved
orders with a per-process key. Executors refuse anything without a valid,
unexpired, single-use signature.

Do not edit without re-locking: see harness/integrity.py.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Mapping, Optional

from . import rules
from .clock import Session
from .models import Intent, NewsVerdict, OrderRequest, Quote, Side, SignalResult

EPS = 1e-9
SYMBOL_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")
NEWS_MAX_AGE = timedelta(minutes=10)
APPROVAL_TTL = timedelta(seconds=10)


@dataclass(frozen=True)
class PositionSnapshot:
    qty: float
    entry_price: float


@dataclass(frozen=True)
class AccountSnapshot:
    cash: float
    equity: float
    positions: Mapping[str, PositionSnapshot]
    entries_today: int
    day_pnl: float
    week_pnl: float
    halted_reasons: tuple = ()        # persistent/day halts from the ledger
    health_ok: bool = True
    health_reasons: tuple = ()


@dataclass(frozen=True)
class GuardContext:
    now: datetime
    session: Optional[Session]
    account: AccountSnapshot
    quote: Optional[Quote] = None
    news: Optional[NewsVerdict] = None


@dataclass(frozen=True)
class Decision:
    approved: bool
    violations: tuple
    signal: Optional[SignalResult] = None

    @property
    def reason(self) -> str:
        return "approved" if self.approved else "; ".join(self.violations)


# --------------------------------------------------------------------------
# Signal (pure)
# --------------------------------------------------------------------------
def expected_volume_fraction(minutes_since_open: float, session_minutes: float = 390.0) -> float:
    """Cumulative share of a normal day's volume expected by this time."""
    # Scale to the profile's 390-minute day (handles early closes).
    m = max(0.0, min(390.0, minutes_since_open * 390.0 / session_minutes))
    prof = rules.CUM_VOLUME_PROFILE
    for (m0, f0), (m1, f1) in zip(prof, prof[1:]):
        if m0 <= m <= m1:
            return f0 + (f1 - f0) * (m - m0) / (m1 - m0)
    return 1.0


def compute_signal(quote: Quote, now: datetime, session: Optional[Session]) -> SignalResult:
    reasons = []
    chg = quote.change_pct
    if not (math.isfinite(chg) and chg >= rules.MIN_DAY_CHANGE_PCT):
        reasons.append("signal_change_below_min")

    rvol = float("nan")
    if session is not None and quote.avg_volume > 0:
        mins = (now - session.open).total_seconds() / 60.0
        frac = expected_volume_fraction(mins, session.minutes)
        if frac > 0:
            rvol = quote.day_volume / (quote.avg_volume * frac)
    if not (math.isfinite(rvol) and rvol >= rules.MIN_RELATIVE_VOLUME):
        reasons.append("signal_rvol_below_min")

    above = quote.vwap is not None and quote.vwap > 0 and quote.price > quote.vwap
    if rules.REQUIRE_ABOVE_VWAP and not above:
        reasons.append("signal_not_above_vwap")
    return SignalResult(chg, rvol, quote.vwap, above, not reasons, tuple(reasons))


def universe_violations(q: Quote) -> list[str]:
    v = []
    if q.currency != rules.ALLOWED_CURRENCY:
        v.append("non_usd")
    if q.exchange not in rules.ALLOWED_EXCHANGES:
        v.append("exchange_not_allowed")        # includes all OTC
    if q.quote_type not in rules.ALLOWED_QUOTE_TYPES:
        v.append("instrument_type_not_allowed")
    if not (_finite_pos(q.price) and q.price >= rules.MIN_PRICE):
        v.append("price_below_min")
    if q.market_cap is None or not q.market_cap >= rules.MIN_MARKET_CAP:
        v.append("market_cap_below_min")
    if not q.avg_volume >= rules.MIN_AVG_VOLUME_SHARES:
        v.append("avg_volume_below_min")
    if not q.avg_dollar_volume >= rules.MIN_AVG_DOLLAR_VOLUME:
        v.append("avg_dollar_volume_below_min")
    return v


# --------------------------------------------------------------------------
# Order evaluation (pure)
# --------------------------------------------------------------------------
def _finite_pos(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def evaluate(order: OrderRequest, ctx: GuardContext) -> Decision:
    v: list[str] = []
    acct = ctx.account

    # ---- checks for every order ------------------------------------------
    if order.asset_class != rules.ALLOWED_ASSET_CLASS:
        v.append("asset_class_not_allowed")          # options, futures, crypto...
    if order.side == Side.SELL_SHORT:
        v.append("short_selling_not_allowed")
    if not _finite_pos(order.qty):
        v.append("invalid_qty")
    if not isinstance(order.symbol, str) or not SYMBOL_RE.match(order.symbol):
        v.append("invalid_symbol")

    if order.intent == Intent.EXIT:
        v.extend(_exit_checks(order, acct))
        return Decision(not v, tuple(dict.fromkeys(v)))
    if order.intent != Intent.ENTRY:
        v.append("unknown_intent")
        return Decision(False, tuple(v))

    # ---- entries ----------------------------------------------------------
    if order.side != Side.BUY:
        v.append("short_selling_not_allowed")

    # shutdown / health
    for r in acct.halted_reasons:
        v.append(f"trading_halted:{r}")
    if not acct.health_ok:
        v.append("system_unhealthy:" + ",".join(acct.health_reasons or ("unknown",)))
    if acct.day_pnl <= rules.DAILY_LOSS_LIMIT + EPS:
        v.append("daily_loss_limit")
    if acct.week_pnl <= rules.WEEKLY_LOSS_LIMIT + EPS:
        v.append("weekly_loss_limit")
    if acct.equity <= rules.ACCOUNT_HALT_EQUITY + EPS:
        v.append("account_halt_equity")

    # time
    s = ctx.session
    if s is None or not s.is_open(ctx.now):
        v.append("market_closed")
    else:
        if ctx.now < s.entry_earliest:
            v.append("before_entry_window")
        if ctx.now >= s.flatten:
            v.append("after_entry_cutoff")

    # order form
    if order.order_type not in rules.ENTRY_ORDER_TYPES:
        v.append("entry_must_be_limit")
    if not _finite_pos(order.limit_price):
        v.append("missing_limit_price")
    if order.stop_loss_pct is None or abs(order.stop_loss_pct - rules.STOP_LOSS_PCT) > EPS:
        v.append("protective_stop_required")

    # quote / universe
    q = ctx.quote
    signal = None
    if q is None:
        v.append("no_quote")
    else:
        if q.symbol != order.symbol:
            v.append("quote_symbol_mismatch")
        age = (ctx.now - q.timestamp).total_seconds()
        if age > rules.MAX_QUOTE_AGE_SEC or age < -5:
            v.append("stale_quote")
        if q.market_state != "REGULAR":
            v.append("not_regular_session")
        if q.synthetic_book:
            v.append("synthetic_quote_not_tradable_for_entry")
        v.extend(universe_violations(q))
        if _finite_pos(order.limit_price) and order.limit_price < rules.MIN_PRICE:
            v.append("price_below_min")
        if not q.spread_pct <= rules.MAX_SPREAD_PCT + EPS:
            v.append("spread_too_wide")
        if _finite_pos(order.limit_price) and _finite_pos(q.ask) and \
                order.limit_price > q.ask * (1 + rules.MAX_LIMIT_ABOVE_ASK_PCT / 100) + EPS:
            v.append("limit_too_far_above_ask")
        signal = compute_signal(q, ctx.now, s)
        v.extend(signal.reasons)

    # news filter (filter only: it can block, never trigger)
    n = ctx.news
    if n is None:
        v.append("news_unchecked")
    else:
        if n.symbol != order.symbol:
            v.append("news_symbol_mismatch")
        if not n.ok:
            v.append("news_block")
        if n.checked_at is None or ctx.now - n.checked_at > NEWS_MAX_AGE:
            v.append("news_stale")

    # size / cash-only
    notional = order.qty * order.limit_price if _finite_pos(order.limit_price) and _finite_pos(order.qty) else float("inf")
    if notional > rules.MAX_NOTIONAL_PER_TRADE + EPS:
        v.append("notional_above_max")
    if len(acct.positions) >= rules.MAX_OPEN_POSITIONS:
        v.append("max_open_positions")
    if order.symbol in acct.positions:
        v.append("already_holding_symbol")
    if acct.entries_today >= rules.MAX_ENTRIES_PER_DAY:
        v.append("max_trades_per_day")
    if notional > acct.cash + EPS:
        v.append("insufficient_cash_no_margin")
    if acct.cash - notional < rules.MIN_CASH_RESERVE - EPS:
        v.append("cash_reserve_breach")

    return Decision(not v, tuple(dict.fromkeys(v)), signal)


def _exit_checks(order: OrderRequest, acct: AccountSnapshot) -> list[str]:
    """Exits are allowed even while halted (so we can always flatten), but can
    never open or enlarge a short."""
    v = []
    if order.side != Side.SELL:
        v.append("exit_must_be_sell")
    pos = acct.positions.get(order.symbol)
    if pos is None:
        v.append("exit_without_position")
    elif _finite_pos(order.qty) and order.qty > pos.qty + EPS:
        v.append("exit_qty_exceeds_position")
    if order.order_type not in rules.EXIT_ORDER_TYPES:
        v.append("exit_order_type_not_allowed")
    if order.order_type == "LIMIT" and not _finite_pos(order.limit_price):
        v.append("missing_limit_price")
    if order.order_type == "STOP" and not _finite_pos(order.stop_price):
        v.append("missing_stop_price")
    return v


# --------------------------------------------------------------------------
# Gate + signed approvals
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ApprovedOrder:
    order: OrderRequest
    issued_at: datetime
    nonce: str
    signature: str


def _canonical(order: OrderRequest, issued_at: datetime, nonce: str) -> bytes:
    d = {k: (v.value if hasattr(v, "value") else v) for k, v in order.__dict__.items()}
    d["_issued_at"] = issued_at.isoformat()
    d["_nonce"] = nonce
    return json.dumps(d, sort_keys=True, default=str).encode()


class ApprovalVerifier:
    """Held by the executor. Verifies signature, expiry, and single use."""

    def __init__(self, key: bytes):
        self._key = key
        self._used: set[str] = set()

    def verify(self, approved: ApprovedOrder, now: datetime) -> Optional[str]:
        if not isinstance(approved, ApprovedOrder):
            return "not_an_approved_order"
        expected = hmac.new(self._key, _canonical(approved.order, approved.issued_at, approved.nonce),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, approved.signature):
            return "bad_signature"
        if approved.nonce in self._used:
            return "approval_replayed"
        if now - approved.issued_at > APPROVAL_TTL or now < approved.issued_at - timedelta(seconds=1):
            return "approval_expired"
        self._used.add(approved.nonce)
        return None


class Gate:
    def __init__(self, *, clock, session_for: Callable[[datetime], Optional[Session]],
                 account: Callable[[], AccountSnapshot],
                 quote: Callable[[str], Optional[Quote]],
                 news: Callable[[str], Optional[NewsVerdict]]):
        self._key = secrets.token_bytes(32)
        self._verifier_issued = False
        self._clock, self._session_for = clock, session_for
        self._account, self._quote, self._news = account, quote, news

    def issue_verifier(self) -> ApprovalVerifier:
        if self._verifier_issued:
            raise RuntimeError("verifier already issued to an executor")
        self._verifier_issued = True
        return ApprovalVerifier(self._key)

    def context_for(self, order: OrderRequest) -> GuardContext:
        now = self._clock.now()
        if order.intent == Intent.EXIT:
            return GuardContext(now, self._session_for(now), self._account())
        return GuardContext(now, self._session_for(now), self._account(),
                            self._quote(order.symbol), self._news(order.symbol))

    def review(self, order: OrderRequest) -> tuple[Decision, Optional[ApprovedOrder]]:
        try:
            ctx = self.context_for(order)
            decision = evaluate(order, ctx)
        except Exception as e:  # any failure building context or evaluating = reject
            return Decision(False, (f"guardrail_error:{type(e).__name__}",)), None
        if not decision.approved:
            return decision, None
        nonce = secrets.token_hex(16)
        sig = hmac.new(self._key, _canonical(order, ctx.now, nonce), hashlib.sha256).hexdigest()
        return decision, ApprovedOrder(order, ctx.now, nonce, sig)
