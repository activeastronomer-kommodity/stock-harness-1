from datetime import datetime, timedelta

import pytest

from conftest import NOW
from harness import logger as jl
from harness.clock import ET, SimClock, UnknownCalendarYear, market_session
from harness.data.base import DataError, Filing, Headline
from harness.data.csv_catalysts import CsvCatalysts
from harness.data.fake import FakeCalendar, FakeFilings, FakeNews
from harness.health import HealthMonitor
from harness.ledger import Ledger
from harness.models import Fill, Intent, Side
from harness.news_filter import NewsFilter


# ---------------- Ledger / shutdown ----------------
def buy(ledger, sym, qty, px, t=NOW):
    ledger.apply_fill(Fill(sym, Side.BUY, qty, px, 0.0, t, "x", Intent.ENTRY))


def test_stop_is_placed_at_4pct_below_fill(tmp_path):
    l = Ledger(tmp_path / "l.json")
    l.roll(NOW, 600)
    buy(l, "ABCD", 0.5, 50.0)
    assert l.positions()["ABCD"].stop_price == pytest.approx(48.0)


def test_daily_loss_triggers_and_resets_next_day(tmp_path):
    l = Ledger(tmp_path / "l.json")
    l.roll(NOW, 600)
    buy(l, "ABCD", 0.5, 50.0)
    l.update_marks({"ABCD": 39.9})          # -5.05
    assert "daily_loss" in l.evaluate_shutdown()
    assert "daily_loss" in Ledger(tmp_path / "l.json").halted_reasons()   # persisted
    l.roll(NOW + timedelta(days=1), 600)
    assert "daily_loss" not in l.halted_reasons()


def test_weekly_loss_persists_until_human_resume(tmp_path):
    l = Ledger(tmp_path / "l.json", starting_cash=100)
    l.roll(NOW, 600)
    l.s["cash"] = 84.9
    assert "weekly_loss" in l.evaluate_shutdown()
    l.roll(NOW + timedelta(days=7), 600)    # next week: still halted
    assert "weekly_loss" in l.halted_reasons()
    assert l.resume("weekly_loss") == "weekly_loss cleared"
    assert "weekly_loss" not in l.halted_reasons()


def test_account_halt_cannot_be_resumed_while_below_70(tmp_path):
    l = Ledger(tmp_path / "l.json")
    l.roll(NOW, 600)
    l.s["cash"] = 70.0
    assert "account_equity" in l.evaluate_shutdown()
    assert l.resume("account_equity").startswith("refused")


# ---------------- News filter ----------------
def nf(clock, news=None, filings=None, earnings=None, cat=None, tmp_path=None):
    p = tmp_path / "c.csv"
    p.write_text(cat or "symbol,date,kind,note\n")
    return NewsFilter(news=news or FakeNews(), filings=filings or FakeFilings(),
                      earnings=earnings or FakeCalendar(), catalysts=CsvCatalysts(p),
                      clock=clock, health=HealthMonitor(), ttl_sec=0)


def test_news_ok_when_clean(tmp_path):
    assert nf(SimClock(NOW), tmp_path=tmp_path).check("ABCD").ok


def test_earnings_tomorrow_blocks(tmp_path):
    e = FakeCalendar({"ABCD": [NOW.date() + timedelta(days=1)]})
    v = nf(SimClock(NOW), earnings=e, tmp_path=tmp_path).check("ABCD")
    assert not v.ok and v.reasons[0].startswith("earnings_within_1d")


def test_earnings_yesterday_blocks(tmp_path):
    e = FakeCalendar({"ABCD": [NOW.date() - timedelta(days=1)]})
    assert not nf(SimClock(NOW), earnings=e, tmp_path=tmp_path).check("ABCD").ok


def test_earnings_next_week_ok(tmp_path):
    e = FakeCalendar({"ABCD": [NOW.date() + timedelta(days=6)]})
    assert nf(SimClock(NOW), earnings=e, tmp_path=tmp_path).check("ABCD").ok


def test_unknown_earnings_blocks_stocks_not_etfs(tmp_path):
    e = FakeCalendar(unknown={"ABCD"})
    f = nf(SimClock(NOW), earnings=e, tmp_path=tmp_path)
    assert f.check("ABCD", "EQUITY").reasons == ("earnings_date_unknown",)
    f.cache.clear()
    assert f.check("ABCD", "ETF").ok


def test_fda_catalyst_csv_blocks(tmp_path):
    csv = f"symbol,date,kind,note\nABCD,{NOW.date().isoformat()},fda,PDUFA\n"
    v = nf(SimClock(NOW), cat=csv, tmp_path=tmp_path).check("ABCD")
    assert not v.ok and "catalyst_within_1d:fda" in v.reasons[0]


@pytest.mark.parametrize("title,tag", [
    ("ABCD announces $200M public offering of common stock", "negative_news"),
    ("ABCD downgraded to underperform at BigBank", "negative_news"),
    ("SEC opens investigation into ABCD", "negative_news"),
    ("ABCD set to explode? This could be the next Nvidia", "hype"),
    ("Penny stock ABCD \U0001F680\U0001F680", "hype"),
    ("ABCD PDUFA date approaches", "catalyst_news"),
    ("ABCD agrees to be acquired - merger at $55", "catalyst_news"),
])
def test_headline_blocks(tmp_path, title, tag):
    news = FakeNews({"ABCD": [Headline(title, "", NOW - timedelta(hours=1))]})
    v = nf(SimClock(NOW), news=news, tmp_path=tmp_path).check("ABCD")
    assert not v.ok and any(r.startswith(tag) for r in v.reasons), v.reasons


def test_old_headlines_ignored(tmp_path):
    news = FakeNews({"ABCD": [Headline("ABCD downgraded", "", NOW - timedelta(days=5))]})
    assert nf(SimClock(NOW), news=news, tmp_path=tmp_path).check("ABCD").ok


@pytest.mark.parametrize("form,items", [("8-K", ("2.02",)), ("8-K", ("4.02",)), ("S-3", ()), ("424B5", ())])
def test_sec_filings_block(tmp_path, form, items):
    fl = FakeFilings({"ABCD": [Filing(form, items, NOW - timedelta(hours=2))]})
    assert not nf(SimClock(NOW), filings=fl, tmp_path=tmp_path).check("ABCD").ok


def test_news_source_error_fails_closed_and_marks_unhealthy(tmp_path):
    f = nf(SimClock(NOW), news=FakeNews(fail=True), tmp_path=tmp_path)
    v = f.check("ABCD")
    assert not v.ok and "news_source_error" in v.reasons[0]
    assert not f.health.ok


# ---------------- Logger ----------------
def test_log_is_hash_chained_and_tamper_evident(tmp_path):
    p = tmp_path / "d.jsonl"
    log = jl.JsonlLogger(p, SimClock(NOW))
    for i in range(3):
        log.decision(ticker="ABCD", signal={}, news={}, entry=1, stop=2, size=3, outcome="x", reason=str(i))
    jl.JsonlLogger(p, SimClock(NOW)).log("reopen")   # continues chain after restart
    assert jl.verify(p)[0]
    lines = p.read_text().splitlines()
    p.write_text("\n".join([lines[0], lines[1].replace('"reason": "1"', '"reason": "9"'), *lines[2:]]) + "\n")
    ok, msg = jl.verify(p)
    assert not ok and "altered" in msg
    p.write_text("\n".join([lines[0], *lines[2:]]) + "\n")   # deleted a line
    assert not jl.verify(p)[0]


def test_decision_record_has_required_fields(tmp_path):
    p = tmp_path / "d.jsonl"
    rec = jl.JsonlLogger(p, SimClock(NOW)).decision(ticker="A", signal={}, news={}, entry=1, stop=2,
                                                    size=3, outcome="o", reason="r")
    for k in ("ticker", "signal", "news", "entry", "stop", "size", "outcome", "reason", "ts", "hash"):
        assert k in rec


# ---------------- Calendar ----------------
def test_early_close_flatten_is_1245():
    s = market_session(datetime(2026, 11, 27).date())
    assert (s.close.hour, s.flatten.hour, s.flatten.minute) == (13, 12, 45)


def test_unknown_calendar_year_fails_closed():
    with pytest.raises(UnknownCalendarYear):
        market_session(datetime(2031, 3, 3).date())


def test_unrelated_market_headline_does_not_block(tmp_path):
    news = FakeNews({"ABCD": [Headline("Cloudflare CEO warns on AI traffic; bitcoin recall fears", "", NOW - timedelta(hours=1))]})
    assert nf(SimClock(NOW), news=news, tmp_path=tmp_path).check("ABCD", "EQUITY", "Abcd Robotics Inc.").ok


def test_headline_naming_company_blocks(tmp_path):
    news = FakeNews({"ABCD": [Headline("Robotics maker Abcd announces public offering", "", NOW - timedelta(hours=1))]})
    v = nf(SimClock(NOW), news=news, tmp_path=tmp_path).check("ABCD", "EQUITY", "Abcd Robotics Inc.")
    assert not v.ok


def test_lowercase_word_matching_ticker_is_not_relevant(tmp_path):
    news = FakeNews({"SNOW": [Headline("Heavy snow warns of shipping delays", "", NOW - timedelta(hours=1))]})
    assert nf(SimClock(NOW), news=news, tmp_path=tmp_path).check("SNOW", "EQUITY", "Snowflake Inc.").ok


def test_log_rotation_gzips_old_days_and_keeps_chains(tmp_path):
    logs = tmp_path / "logs"
    d1, d2 = jl.day_log_path(logs, "2026-12-01"), jl.day_log_path(logs, "2026-12-02")
    logs.mkdir()
    for p in (d1, d2, logs / "decisions.jsonl"):           # legacy single file too
        lg = jl.JsonlLogger(p, SimClock(NOW))
        for i in range(3):
            lg.log("x", i=i)
    done = jl.compress_old(logs, keep=d2)
    assert sorted(p.name for p in done) == ["decisions-2026-12-01.jsonl.gz", "decisions.jsonl.gz"]
    assert d2.exists() and not d1.exists()
    assert jl.verify(d1)[0] and len(jl.read(d1)) == 3       # read/verify find the .gz
    assert jl.verify(logs / "decisions.jsonl.gz")[0]
