"""Authoritative account state for dry-run: cash, positions, P&L baselines,
and halts. Persisted atomically to JSON so halts survive restarts."""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Mapping

from . import rules
from .guardrails import AccountSnapshot, PositionSnapshot
from .models import Fill, Position, Side

PERSISTENT_HALTS = ("weekly_loss", "account_equity", "order_mismatch")


class Ledger:
    def __init__(self, path: str | Path, starting_cash: float = 100.0):
        self.path = Path(path)
        if self.path.exists():
            self.s = json.loads(self.path.read_text())
        else:
            self.s = {
                "cash": starting_cash, "positions": {}, "marks": {},
                "day": None, "week": None, "halts": {}, "inception": None,
                "closed_trades": [],
            }
        self.save()

    # ---- persistence -------------------------------------------------------
    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".ledger")
        with os.fdopen(fd, "w") as f:
            json.dump(self.s, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    # ---- views ---------------------------------------------------------------
    @property
    def cash(self) -> float:
        return self.s["cash"]

    def positions(self) -> dict[str, Position]:
        return {k: Position(**v) for k, v in self.s["positions"].items()}

    def update_marks(self, marks: Mapping[str, float]) -> None:
        for k, v in marks.items():
            if k in self.s["positions"] and v and v > 0:
                self.s["marks"][k] = v

    def equity(self) -> float:
        eq = self.s["cash"]
        for sym, p in self.s["positions"].items():
            eq += p["qty"] * self.s["marks"].get(sym, p["entry_price"])
        return eq

    def day_pnl(self) -> float:
        d = self.s["day"]
        return self.equity() - d["start_equity"] if d else 0.0

    def week_pnl(self) -> float:
        w = self.s["week"]
        return self.equity() - w["start_equity"] if w else 0.0

    def halted_reasons(self) -> tuple:
        r = [k for k, v in self.s["halts"].items() if v]
        if self.s["day"] and self.s["day"].get("halted"):
            r.append("daily_loss")
        return tuple(r)

    def snapshot(self, health) -> AccountSnapshot:
        return AccountSnapshot(
            cash=self.s["cash"], equity=self.equity(),
            positions={k: PositionSnapshot(v["qty"], v["entry_price"]) for k, v in self.s["positions"].items()},
            entries_today=self.s["day"]["entries"] if self.s["day"] else 0,
            day_pnl=self.day_pnl(), week_pnl=self.week_pnl(),
            halted_reasons=self.halted_reasons(),
            health_ok=health.ok, health_reasons=tuple(health.errors))

    # ---- rollover ------------------------------------------------------------
    def roll(self, now: datetime, spy_price: float | None) -> list[str]:
        events = []
        today = now.date().isoformat()
        iso = "%d-W%02d" % now.isocalendar()[:2]
        eq = self.equity()
        if self.s["inception"] is None:
            self.s["inception"] = {"date": today, "equity": eq, "spy": spy_price}
        if not self.s["day"] or self.s["day"]["date"] != today:
            self.s["day"] = {"date": today, "start_equity": eq, "entries": 0, "halted": False,
                             "spy_start": spy_price}
            events.append("new_day")
        elif self.s["day"].get("spy_start") is None and spy_price:
            self.s["day"]["spy_start"] = spy_price
        if not self.s["week"] or self.s["week"]["iso"] != iso:
            self.s["week"] = {"iso": iso, "start_equity": eq}
            events.append("new_week")
        self.save()
        return events

    # ---- fills -----------------------------------------------------------------
    def apply_fill(self, f: Fill, exit_reason: str = "") -> dict | None:
        """Returns the closed-trade record when a position is closed."""
        ps = self.s["positions"]
        if f.side == Side.BUY:
            cost = f.qty * f.price + f.fees
            self.s["cash"] = round(self.s["cash"] - cost, 8)
            stop = f.price * (1 - rules.STOP_LOSS_PCT / 100)
            tid = f"T{f.timestamp:%Y%m%d}-{f.symbol}-{uuid.uuid4().hex[:6]}"
            ps[f.symbol] = asdict(Position(f.symbol, f.qty, f.price, f.timestamp.isoformat(),
                                           stop, f.price, tid, f.fees, False))
            self.s["marks"][f.symbol] = f.price
            self.s["day"]["entries"] += 1
            self.save()
            return None
        p = ps[f.symbol]
        proceeds = f.qty * f.price - f.fees
        self.s["cash"] = round(self.s["cash"] + proceeds, 8)
        frac = f.qty / p["qty"]
        entry_fees = p["entry_fees"] * frac
        gross = (f.price - p["entry_price"]) * f.qty
        net = gross - f.fees - entry_fees
        trade = {"trade_id": p["trade_id"], "symbol": f.symbol, "qty": f.qty,
                 "entry_price": p["entry_price"], "entry_time": p["entry_time"],
                 "exit_price": f.price, "exit_time": f.timestamp.isoformat(),
                 "gross_pnl": round(gross, 6), "fees": round(f.fees + entry_fees, 6),
                 "net_pnl": round(net, 6), "exit_reason": exit_reason}
        p["qty"] -= f.qty
        p["entry_fees"] -= entry_fees
        if p["qty"] <= 1e-9:
            del ps[f.symbol]
            self.s["marks"].pop(f.symbol, None)
        self.s["closed_trades"].append(trade)
        self.save()
        return trade

    def set_position(self, symbol: str, pos: Position) -> None:
        self.s["positions"][symbol] = asdict(pos)
        self.save()

    # ---- halts -----------------------------------------------------------------
    def evaluate_shutdown(self) -> list[str]:
        """Apply shutdown rules; returns newly-triggered halts."""
        new = []
        if self.day_pnl() <= rules.DAILY_LOSS_LIMIT and not self.s["day"]["halted"]:
            self.s["day"]["halted"] = True
            new.append("daily_loss")
        if self.week_pnl() <= rules.WEEKLY_LOSS_LIMIT and not self.s["halts"].get("weekly_loss"):
            self.s["halts"]["weekly_loss"] = True
            new.append("weekly_loss")
        if self.equity() <= rules.ACCOUNT_HALT_EQUITY and not self.s["halts"].get("account_equity"):
            self.s["halts"]["account_equity"] = True
            new.append("account_equity")
        if new:
            self.save()
        return new

    def halt(self, reason: str) -> None:
        self.s["halts"][reason] = True
        self.save()

    def resume(self, reason: str) -> str:
        """Human-only: clear a persistent halt (CLI `resume`)."""
        if not self.s["halts"].get(reason):
            return f"{reason} not set"
        if reason == "account_equity" and self.equity() <= rules.ACCOUNT_HALT_EQUITY:
            return f"refused: equity {self.equity():.2f} still <= {rules.ACCOUNT_HALT_EQUITY}"
        self.s["halts"][reason] = False
        if reason == "weekly_loss" and self.s["week"]:
            self.s["week"]["start_equity"] = self.equity()   # fresh weekly baseline
        self.save()
        return f"{reason} cleared"
