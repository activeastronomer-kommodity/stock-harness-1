# Trading agent harness — Phase 1 (DRY-RUN ONLY)

No broker connection exists in this codebase. `--live` is refused, and
`LiveExecutor` raises on construction. Fills are simulated.

## Layout

```
harness/
  rules.py         hard-coded rules (the only place numbers live)          [locked]
  guardrails.py    pure evaluate(order, ctx) + Gate that HMAC-signs approvals [locked]
  executor.py      DryRunExecutor (accepts only signed approvals); live stub  [locked]
  integrity.py     sha256 lock of the files above; runner refuses on mismatch [locked]
  scanner.py       movers -> universe + signal (reuses guardrail functions) -> rank
  news_filter.py   ok/block per ticker; fails closed
  strategy.py      proposes entries only
  runner.py        loop: monitor 10s, scan 60s, exits, shutdowns, reconcile
  ledger.py        cash/positions/P&L baselines/halts (persisted JSON)
  logger.py        append-only, hash-chained JSONL
  report.py        end-of-day report
  data/            yahoo.py (quotes/news/earnings), sec.py (EDGAR),
                   csv_catalysts.py (FDA calendar), fake.py (offline sim)
data/catalysts.csv manual FDA/PDUFA/other catalyst dates
GUARDRAILS.lock    hashes of the locked files
```

## Order path (the only one)

`strategy/agent -> Harness.place_order -> Gate.review -> evaluate() -> signed ApprovedOrder -> Executor -> Ledger`

* The Gate builds the context itself from the ledger, the latest quote, the news verdict and health. The agent supplies only the order.
* `evaluate()` recomputes the signal from the quote. It does not trust a claimed signal.
* The executor verifies the HMAC signature, a 10 s expiry and single use. Raw or modified orders are rejected.
* Exits are allowed while halted so the harness can always flatten. They can never open a short.
* After every fill, the ledger is reconciled against the executor's own book. Any mismatch is a persistent halt.

## Commands

```bash
pip install -r requirements.txt
python -m pytest -q                                  # 136 tests
python -m harness simulate --fresh [--days 5]        # offline synthetic day(s)
export SEC_USER_AGENT="myharness you@example.com"    # required by SEC
python -m harness run [--etf SPY QQQ XLK ...]        # one real day, dry-run fills
python -m harness status
python -m harness report --date 2026-12-01
python -m harness verify-log
python -m harness resume weekly_loss                 # HUMAN ONLY (interactive TTY + typed confirm)
python -m harness lock-guardrails                    # HUMAN ONLY, after reviewing a rule change
```

Run `run` once per trading day, for example from cron at 09:25 ET. It waits for the open, trades, flattens by 15:45, waits for the close and writes `state/reports/YYYY-MM-DD.md` and `.json`.

## Rule interpretations to review

| Rule | How it is implemented |
|---|---|
| "volume >= 2x normal" | today's volume / (avg daily volume x expected cumulative fraction at this time of day). Uses a U-shaped intraday profile in `rules.CUM_VOLUME_PROFILE`, so 2x at 10:00 is a fair comparison |
| ETF market cap | uses Yahoo `totalAssets`/`netAssets` |
| Spread | (ask-bid)/mid. A missing bid or ask counts as an infinite spread and is rejected |
| Limit orders | entries are IOC limit orders at ask + slippage (capped at 0.1% over ask) |
| 4% stop | fill x 0.96, set at fill. Trailing stop arms at +4% and sits 3% below the high-water bid. It only ratchets up |
| Close by 3:45 | 15:45 ET, or close - 15 min on 1 pm early-close days |
| -$5 day / -$15 week | equity (cash + positions marked at bid) vs the day/ISO-week start. Day: flatten + stop. Week: flatten + persistent halt until `resume` (which resets the weekly baseline) |
| <= $70 | persistent full halt; `resume` refuses while equity <= 70 |
| API error / stale data / mismatch | latches "no new orders" for the rest of the day (exits continue). A mismatch also sets a persistent halt |
| "catalyst within 1 day" | earnings or catalyst-CSV events from the previous trading day through the next one. Single stocks with **unknown** earnings dates are blocked |
| News window | headlines and SEC filings since the previous session's open |
| 3 trades/day | counts entries |
| Fractional shares | on by default (only $10–25 stocks can be bought whole with $25). `--whole-shares` turns it off |

## Known limits

* **Open positions are priced from Yahoo's chart endpoint**, because the per-ticker quote endpoint returns 401 "Invalid Crumb" from cloud IPs. The chart endpoint has no bid/ask, so exits use an estimated book (last ±0.15%), flagged `synthetic_book`. Guardrails and the executor refuse any *entry* on such a quote. Entries still need the screener's real bid/ask.
* **Yahoo data is unofficial.** The yfinance adapter is unit-tested for parsing but was **not run against live Yahoo here** because the build sandbox's network blocks it. Run `python -m harness run` on a market day and read the log before trusting it. Yahoo bid/ask can be single-venue or zero. Zero is rejected.
* **No free FDA calendar exists.** `data/catalysts.csv` is maintained by hand. News keywords (PDUFA, adcom, topline, ...) are a backstop.
* Keyword news classification is crude and will produce false blocks. That is acceptable for a filter.
* Dry-run stops are checked every 10 s on the bid, so intrabar wicks between polls are missed. A real broker stop would behave differently.
* SEC/FINRA fee rates in `CostModel` are assumptions. Check the current rates.
* The tamper protection is a hash lock plus signed approvals. It stops accidental or agent edits only if the agent has no shell access to this checkout. For real isolation, run any LLM agent as a different OS user with read-only access to `harness/` and the lockfile.
* The calendar covers 2026–2027 only and refuses other years. Verify the dates against nyse.com.

## Daily cloud run

`scripts/daily_dryrun.sh` runs one dry-run day. It restores state (ledger, simulated broker
book, logs, reports) from the `dryrun-state` branch and pushes it back on exit, so
P&L, weekly baselines and halts carry over between fresh cloud containers. A scheduled
Claude Code session runs it at 09:12 ET on weekdays. On holidays it exits immediately.
