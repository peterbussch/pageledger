#!/usr/bin/env bash
# Runs ON the Colab VM; start.sh starts it detached. Setup, then the shard; the log
# goes to DRIVE_ROOT/runner/RUN_ID/launch.out every minute and at the end. A failed
# setup writes FAILED.json, as vm_runner.py run does for its own failures.
#   bash vm_launch.sh --mirror DIR --drive-root REMOTE --commit SHA --shard NAME --run-id ID --ladder FILE [--workers N]
set -uo pipefail
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mirror) MIRROR="$2" ;; --drive-root) DRIVE_ROOT="$2" ;; --commit) COMMIT="$2" ;;
    --shard) SHARD="$2" ;; --run-id) RUN_ID="$2" ;; --ladder) LADDER="$2" ;; --workers) WORKERS="$2" ;;
    --reader) READER="$2" ;; --namespace) NAMESPACE="$2" ;;
    *) echo "unknown argument $1" >&2; exit 2 ;;
  esac
  shift 2
done
HERE="$(cd "$(dirname "$0")" && pwd)"
RUN_REMOTE="$DRIVE_ROOT/runner/$RUN_ID"
LOG="$HERE/launch.out"
( while sleep 60; do
    rclone copyto "$LOG" "$RUN_REMOTE/launch.out" >/dev/null 2>&1
    [[ -f "$HERE/vllm.log" ]] && rclone copyto "$HERE/vllm.log" "$RUN_REMOTE/vllm.log" >/dev/null 2>&1
  done ) &
SHIPPER=$!
python3 "$HERE/vm_runner.py" setup --mirror "$MIRROR" --drive-root "$DRIVE_ROOT" --commit "$COMMIT" \
  --reader "${READER:-none}"
rc=$?
if (( rc != 0 )); then
  printf '{"stage": "setup", "exit_code": %d, "utc": "%s"}\n' "$rc" "$(date -u +%FT%TZ)" >"$HERE/FAILED.json"
  rclone copyto "$HERE/FAILED.json" "$RUN_REMOTE/FAILED.json"
else
  EXTRA=()
  [[ -n "${WORKERS:-}" ]] && EXTRA=(--workers "$WORKERS")
  [[ -n "${NAMESPACE:-}" ]] && EXTRA+=(--namespace "$NAMESPACE")
  python3 "$HERE/vm_runner.py" run --mirror "$MIRROR" --drive-root "$DRIVE_ROOT" --shard "$SHARD" \
    --run-id "$RUN_ID" --config "$LADDER" "${EXTRA[@]}"
  rc=$?
fi
kill "$SHIPPER" 2>/dev/null
rclone copyto "$LOG" "$RUN_REMOTE/launch.out"
[[ -f "$HERE/vllm.log" ]] && rclone copyto "$HERE/vllm.log" "$RUN_REMOTE/vllm.log"
exit "$rc"
