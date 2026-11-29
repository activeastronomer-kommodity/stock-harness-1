"""Append-only, hash-chained JSONL decision log.

Each record carries `seq`, `prev_hash` and its own `hash` (sha256 over the
record without `hash`). Editing or deleting any earlier line breaks the chain,
which `verify()` (and `python -m harness verify-log`) detects. The file is only
ever opened with O_APPEND and fsync'd after each write.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

GENESIS = "0" * 64


def _digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class JsonlLogger:
    def __init__(self, path: str | Path, clock):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._seq, self._prev = 0, GENESIS
        if self.path.exists() and self.path.stat().st_size:
            last = None
            with self.path.open("rb") as f:
                for line in f:
                    if line.strip():
                        last = line
            rec = json.loads(last)
            self._seq, self._prev = rec["seq"], rec["hash"]

    def log(self, event: str, **fields) -> dict:
        rec = {"seq": self._seq + 1, "ts": self.clock.now().isoformat(), "event": event,
               **fields, "prev_hash": self._prev}
        rec["hash"] = _digest(rec)
        line = (json.dumps(rec, default=str, sort_keys=False) + "\n").encode()
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._seq, self._prev = rec["seq"], rec["hash"]
        return rec

    def decision(self, *, ticker, signal, news, entry, stop, size, outcome, reason, **extra):
        """The required per-decision record."""
        return self.log("decision", ticker=ticker, signal=signal, news=news, entry=entry,
                        stop=stop, size=size, outcome=outcome, reason=reason, **extra)


def read(path: str | Path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def verify(path: str | Path) -> tuple[bool, str]:
    prev, seq = GENESIS, 0
    for i, rec in enumerate(read(path), 1):
        if rec.get("prev_hash") != prev:
            return False, f"line {i}: chain broken (prev_hash mismatch)"
        if rec.get("seq") != seq + 1:
            return False, f"line {i}: sequence gap"
        if _digest(rec) != rec.get("hash"):
            return False, f"line {i}: record altered (hash mismatch)"
        prev, seq = rec["hash"], rec["seq"]
    return True, f"ok ({seq} records)"
