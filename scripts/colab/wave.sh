#!/usr/bin/env bash
# Run a wave of shards on Colab, at most PARALLEL VMs at once. Runs on the Mac.
#
#   PL_COMMIT=SHA12 bash scripts/colab/wave.sh WAVE_ID PARALLEL SHARD... [-- start.sh options]
#
# For each shard, in order: check the campaign stop conditions and log
# `colab usage`, start the VM with start.sh (session pl-SHARD, run WAVE_ID-SHARD),
# then keep it alive with supervise.sh until DONE.json or FAILED.json. A file named
# STOP_WAVE in the colab state folder stops new shards; running shards finish.
# PL_COMMIT is required: the runtime manifest lists its archives in name order,
# not in order of age.
set -euo pipefail

[[ $# -ge 3 ]] || { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
[[ -n "${PL_COMMIT:-}" ]] || { echo "ERROR: set PL_COMMIT to the PageLedger commit (12 hex)" >&2; exit 2; }
WAVE="$1"; PARALLEL="$2"; shift 2
SHARDS=(); while [[ $# -gt 0 && "$1" != "--" ]]; do SHARDS+=("$1"); shift; done
[[ "${1:-}" == "--" ]] && shift
HERE="$(cd "$(dirname "$0")" && pwd)"
MIRROR="${PL_MIRROR:-$HOME/Archives/foundry-2026-12/pl-work}"
VAR="${PL_COLAB_VAR:-$MIRROR/colab}"
LOG="$VAR/wave-$WAVE.log"
mkdir -p "$VAR"

say() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a "$LOG"; }
free_gib() { df -g /System/Volumes/Data | awk 'NR==2 {print $4}'; }
staging_gib() { du -sg "$MIRROR/.." | awk '{print $1}'; }
running() { jobs -rp | wc -l | tr -d ' '; }

say "wave $WAVE: ${#SHARDS[@]} shards, $PARALLEL at once, commit $PL_COMMIT"
for shard in "${SHARDS[@]}"; do
  while (( $(running) >= PARALLEL )); do sleep 60; done
  if [[ -e "$VAR/STOP_WAVE" ]]; then say "STOP_WAVE found; no new shards"; break; fi
  if (( $(free_gib) < 30 )) || (( $(staging_gib) > 10 )); then
    say "stop condition: $(free_gib) GiB free, $(staging_gib) GiB staged; no new shards"; break
  fi
  say "colab usage before $shard: $(perl -e 'alarm 120; exec @ARGV' "$HOME/.local/bin/colab" --auth adc usage 2>/dev/null | grep -E 'balance|rate' | tr '\n' ' ')"
  session="pl-$shard"; run="$WAVE-$shard"
  # start.sh is safe to repeat: it reuses the session and will not start a second launcher.
  # A fresh VM sometimes drops the kernel connection on its first exec.
  started=0
  for attempt in 1 2 3; do
    if bash "$HERE/start.sh" "$session" "$run" "$shard" "$@" >>"$LOG" 2>&1; then started=1; break; fi
    say "start.sh failed for $shard (attempt $attempt)"; sleep 60
  done
  if (( ! started )); then
    say "$shard did not start; stopping $session so it does not run unsupervised"
    perl -e 'alarm 300; exec @ARGV' "$HOME/.local/bin/colab" --auth adc --config "$VAR/colab-$session.json" \
      stop -s "$session" >>"$LOG" 2>&1 </dev/null || true
    continue
  fi
  say "started $shard on $session (run $run)"
  ( bash "$HERE/supervise.sh" "$session" "$run" "$shard" "$@" >>"$LOG" 2>&1
    say "$shard finished: supervise exit $?" ) &
  sleep 30
done
wait
say "wave $WAVE: every started shard has finished"
