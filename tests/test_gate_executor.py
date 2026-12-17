"""The executor only accepts Gate-signed, unexpired, single-use approvals;
live mode cannot be turned on in Phase 1."""
from dataclasses import replace
from datetime import timedelta

import pytest

from conftest import NOW, mk_account, mk_order, mk_quote
from harness.clock import SimClock, market_session
from harness.executor import DryRunExecutor, LiveExecutor, make_executor
from harness.guardrails import ApprovedOrder, Gate
from harness.models import NewsVerdict, Side


def setup(account=None):
    clock = SimClock(NOW)
    gate = Gate(clock=clock, session_for=lambda t: market_session(t.date()),
                account=lambda: account or mk_account(),
                quote=lambda s: mk_quote(timestamp=clock.now()),
                news=lambda s: NewsVerdict(s, "ok", (), clock.now()))
    ex = DryRunExecutor(gate.issue_verifier(), clock)
    return clock, gate, ex


def test_approved_order_fills_at_ask_plus_slippage():
    clock, gate, ex = setup()
    d, ap = gate.review(mk_order())
    assert d.approved
    r = ex.execute(ap, mk_quote(timestamp=clock.now()))
    assert r.status == "filled"
    assert r.fill.price == pytest.approx(min(50.03, 50.01 * 1.0005))


def test_gate_rejection_yields_no_approval():
    _, gate, _ = setup()
    d, ap = gate.review(mk_order(order_type="MARKET"))
    assert not d.approved and ap is None


def test_forged_approval_rejected():
    clock, _, ex = setup()
    fake = ApprovedOrder(mk_order(), clock.now(), "n" * 32, "0" * 64)
    assert ex.execute(fake, mk_quote(timestamp=clock.now())).reason == "bad_signature"


def test_tampered_approval_rejected():
    clock, gate, ex = setup()
    _, ap = gate.review(mk_order())
    bigger = replace(ap, order=replace(ap.order, qty=100.0))
    assert ex.execute(bigger, mk_quote(timestamp=clock.now())).reason == "bad_signature"


def test_raw_order_request_rejected():
    clock, _, ex = setup()
    assert ex.execute(mk_order(), mk_quote(timestamp=clock.now())).reason == "not_an_approved_order"


def test_replayed_approval_rejected():
    clock, gate, ex = setup()
    _, ap = gate.review(mk_order())
    assert ex.execute(ap, mk_quote(timestamp=clock.now())).status == "filled"
    assert ex.execute(ap, mk_quote(timestamp=clock.now())).reason == "approval_replayed"


def test_expired_approval_rejected():
    clock, gate, ex = setup()
    _, ap = gate.review(mk_order())
    clock.sleep(11)
    assert ex.execute(ap, mk_quote(timestamp=clock.now())).reason == "approval_expired"


def test_verifier_can_only_be_issued_once():
    _, gate, _ = setup()
    with pytest.raises(RuntimeError):
        gate.issue_verifier()


def test_guardrail_exception_is_a_rejection():
    clock = SimClock(NOW)

    def boom():
        raise ValueError("bad account read")
    gate = Gate(clock=clock, session_for=lambda t: market_session(t.date()), account=boom,
                quote=lambda s: None, news=lambda s: None)
    d, ap = gate.review(mk_order())
    assert ap is None and d.violations == ("guardrail_error:ValueError",)


def test_stale_quote_at_execution_rejected():
    clock, gate, ex = setup()
    _, ap = gate.review(mk_order())
    r = ex.execute(ap, mk_quote(timestamp=clock.now() - timedelta(minutes=5)))
    assert r.status == "rejected" and r.reason == "stale_quote_at_execution"


def test_buy_limit_below_ask_not_filled():
    clock, gate, ex = setup()
    _, ap = gate.review(mk_order(limit_price=50.0))
    assert ex.execute(ap, mk_quote(timestamp=clock.now())).status == "not_filled"


def test_live_mode_off_by_default_and_cannot_be_enabled():
    clock = SimClock(NOW)
    gate = Gate(clock=clock, session_for=lambda t: None, account=mk_account, quote=lambda s: None,
                news=lambda s: None)
    with pytest.raises(RuntimeError):
        make_executor(True, None, clock)
    with pytest.raises(RuntimeError):
        LiveExecutor()
    assert make_executor(False, gate.issue_verifier(), clock).mode == "dry_run"


def test_executor_refuses_buy_on_synthetic_quote():
    clock, gate, ex = setup()
    _, ap = gate.review(mk_order())
    r = ex.execute(ap, mk_quote(timestamp=clock.now(), synthetic_book=True))
    assert r.status == "rejected" and r.reason == "synthetic_quote_buy"


@pytest.mark.parametrize("ask", [10.00, 11.36, 19.99, 32.07, 43.12, 250.55, 999.99])
def test_entry_limit_always_charges_full_slippage_and_passes_guardrail(ask):
    from harness.strategy import RuleStrategy
    from harness.scanner import Candidate
    from harness.guardrails import compute_signal, evaluate
    from conftest import mk_ctx
    q = mk_quote(price=ask, bid=round(ask * 0.9995, 4), ask=ask, prev_close=ask / 1.06, vwap=ask * 0.99,
                 avg_volume=10e6 if ask < 25 else 5e6)
    c = Candidate(q, compute_signal(q, NOW, market_session(NOW.date())), (), False)
    o = RuleStrategy(slippage_pct=0.05).entry_for(c, cash=100.0)
    assert evaluate(o, mk_ctx(quote=q)).approved, evaluate(o, mk_ctx(quote=q)).violations
    fill = min(o.limit_price, ask * 1.0005)
    assert fill == pytest.approx(ask * 1.0005)      # full assumed slippage charged
