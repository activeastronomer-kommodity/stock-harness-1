#!/usr/bin/env bash
# One dry-run trading day. State (ledger, simulated broker book, logs, reports)
# lives on the `dryrun-state` branch so it survives fresh cloud containers.
# Never connects to a broker.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
WT="$REPO/../dryrun-state"
cd "$REPO"
git config user.name  >/dev/null || git config user.name  "stock-harness dry-run"
git config user.email >/dev/null || git config user.email "noreply@anthropic.com"

if git -C "$WT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  # Reuse an existing worktree (same container as a previous run); take remote if it's ahead.
  git -C "$WT" fetch -q origin dryrun-state 2>/dev/null && git -C "$WT" merge -q --ff-only FETCH_HEAD 2>/dev/null || true
elif git fetch -q --depth 1 origin dryrun-state 2>/dev/null; then
  git worktree add -q -f "$WT" FETCH_HEAD && git -C "$WT" checkout -q -B dryrun-state
else
  git worktree add -q -f --orphan -b dryrun-state "$WT" 2>/dev/null || {
    git worktree add -q -f --detach "$WT" && git -C "$WT" checkout -q --orphan dryrun-state && git -C "$WT" rm -rq . ; }
fi

push_state() {
  cd "$WT" || return
  git add -A state
  git commit -qm "dry-run state $(TZ=America/New_York date +%F' '%H:%M) ET" || true
  for i in 1 2 3 4; do git -c push.negotiate=true push -q -u origin dryrun-state && break; sleep $((2**i)); done
}
trap 'kill $CKPT 2>/dev/null; push_state' EXIT

# Checkpoint state to GitHub every 20 min, so a container shutdown mid-day
# loses at most 20 minutes (the exit trap can't run if the container dies).
( trap 'kill $SL 2>/dev/null; exit 0' TERM
  while :; do sleep 1200 & SL=$!; wait $SL; (push_state); done ) >/dev/null 2>&1 </dev/null &
CKPT=$!

export SEC_USER_AGENT="${SEC_USER_AGENT:-stock-harness-dryrun admin@example.com}"
cd "$REPO"
python -m harness --state-dir "$WT/state" run
