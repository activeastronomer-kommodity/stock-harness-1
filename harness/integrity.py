"""Tamper check for the guardrail code.

`lock` writes sha256 hashes of the guardrail files into GUARDRAILS.lock (a
human action). The runner calls `check()` at startup and refuses to run if any
file differs. For real protection, also make these files read-only / owned by
a different OS user than the one running any LLM agent.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

PKG = Path(__file__).resolve().parent
PROTECTED = ("rules.py", "guardrails.py", "executor.py", "integrity.py")
LOCKFILE = PKG.parent / "GUARDRAILS.lock"


def _hashes() -> dict:
    return {n: hashlib.sha256((PKG / n).read_bytes()).hexdigest() for n in PROTECTED}


def lock() -> dict:
    h = _hashes()
    LOCKFILE.write_text(json.dumps(h, indent=2) + "\n")
    return h


def check() -> tuple[bool, list[str]]:
    if not LOCKFILE.exists():
        return False, ["GUARDRAILS.lock missing - run `python -m harness lock-guardrails`"]
    want = json.loads(LOCKFILE.read_text())
    have = _hashes()
    bad = [n for n in PROTECTED if want.get(n) != have[n]]
    return (not bad), [f"{n} modified since lock" for n in bad]
