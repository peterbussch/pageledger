#!/usr/bin/env bash
# Keep one shard's Colab VM alive until its runner writes DONE.json or FAILED.json.
# Runs on the Mac.
#
#   bash scripts/colab/supervise.sh SESSION RUN_ID SHARD [start.sh options ...]
#
# Follows MapBot's colab_supervisor.sh. Every PL_PING seconds (300) it runs a one-line
# cell on the VM's kernel: the pilot's CPU VM, whose kernel ran no cell after launch,
# was reclaimed three hours in. When DRIVE_ROOT/runner/RUN_ID/ holds DONE.json or
# FAILED.json it stops the session and exits 0 or 1. When three pings in a row fail
# and `colab sessions` no longer lists the session, it runs start.sh again with the
# same arguments: the fresh VM skips volumes with a done marker and resumes a
# half-finished job from its copy on Drive. Exit 78 means Colab auth expired.
set -euo pipefail

[[ $# -ge 3 ]] || { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
SESSION="$1"; RUN_ID="$2"; SHARD="$3"; shift 3
HERE="$(cd "$(dirname "$0")" && pwd)"
COLAB_BIN="${COLAB_BIN:-$HOME/.local/bin/colab}"
MIRROR="${PL_MIRROR:-$HOME/Archives/foundry-2026-12/pl-work}"
DRIVE_ROOT="${PL_DRIVE_ROOT:-gdrive:Foundry-2026-12}"
VAR="${PL_COLAB_VAR:-$MIRROR/colab}"
CONFIG="$VAR/colab-$SESSION.json"
RUN_REMOTE="$DRIVE_ROOT/runner/$RUN_ID"
PING="${PL_PING:-300}"
LOG="$VAR/$SESSION.supervise.log"
mkdir -p "$VAR"

ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
say() { echo "[$(ts)] $*" | tee -a "$LOG"; }
limit() { perl -e 'alarm shift; exec @ARGV' "$@"; }
colab() { limit 300 "$COLAB_BIN" --auth adc --config "$CONFIG" "$@" </dev/null; }
on_drive() { rclone lsf "$RUN_REMOTE/$1" 2>/dev/null | grep -q .; }
auth_error() { grep -Eiq 'invalid_grant|reauth|unauthenticated|(^|[^0-9])40[13]([^0-9]|$)' "$1"; }

say "supervising $SESSION, run $RUN_ID, shard $SHARD, ping ${PING}s"
FAILS=0
OUT="$(mktemp)"
trap 'rm -f "$OUT" "$OUT.sessions"' EXIT
while true; do
  if on_drive FAILED.json; then
    say "FAILED.json on Drive; stopping $SESSION"; colab stop -s "$SESSION" || true; exit 1
  fi
  if on_drive DONE.json; then
    say "DONE.json on Drive; stopping $SESSION"; colab stop -s "$SESSION" || true; exit 0
  fi
  if echo "print('alive')" | limit 120 "$COLAB_BIN" --auth adc --config "$CONFIG" exec \
      -s "$SESSION" --timeout 60 >"$OUT" 2>&1; then
    FAILS=0
  else
    FAILS=$((FAILS + 1))
    say "ping failed ($FAILS): $(tail -1 "$OUT")"
    if auth_error "$OUT"; then say "Colab auth expired; re-authenticate and run again"; exit 78; fi
    # "Gone" needs an answer from Colab that omits the session: when the Mac itself is
    # offline (DNS failed on 2026-12-10), `colab sessions` fails and proves nothing.
    if (( FAILS >= 3 )) && colab sessions >"$OUT.sessions" 2>/dev/null \
        && ! grep -Fq "[$SESSION] " "$OUT.sessions"; then
      say "$SESSION is gone; starting a fresh VM for the same run"
      colab stop -s "$SESSION" >/dev/null 2>&1 || true
      bash "$HERE/start.sh" "$SESSION" "$RUN_ID" "$SHARD" "$@" 2>&1 | tail -2 | tee -a "$LOG" || true
      FAILS=0
    fi
  fi
  sleep "$PING"
done
