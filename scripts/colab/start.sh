#!/usr/bin/env bash
# Start one PageLedger shard on a Colab VM, detached. Runs on the Mac.
#
#   bash scripts/colab/start.sh SESSION RUN_ID SHARD [--gpu GPU] [--ladder FILE] [--workers N]
#                               [--reader qwen4] [--namespace NAME] [--dry-run]
# --namespace NAME keeps a variant's jobs in DRIVE_ROOT/NAME/pageledger-jobs/ and held-pages/.
# --reader qwen4 (with --gpu G4 and --ladder ladder-gpu.yml) serves Qwen4-35B-A3B on the VM
# with vLLM, the image rung that ladder-gpu.yml reads before Hydrogen.
#
# Follows MapBot's colab_start_e4.sh: only the gdrive section of the local rclone
# config goes to the VM (mode 600, never printed), with vm_runner.py, vm_launch.sh
# and the ladder config. The VM then runs
#   vm_runner.py setup   (tools, runtime from DRIVE_ROOT/runtime, PageLedger COMMIT)
#   vm_runner.py run     (DRIVE_ROOT/shards/SHARD.jsonl)
# and writes DRIVE_ROOT/runner/RUN_ID/DONE.json or FAILED.json last.
# Without --gpu the session is a high-RAM CPU runtime, which the OCR rungs need.
# The session state file is $PL_COLAB_VAR/colab-SESSION.json, so concurrent shards
# do not share one. COMMIT is the newest pageledger-*.tar named in runtime/MANIFEST.sha256
# unless PL_COMMIT is set; prepare_runtime.sh --upload must have run for it.
set -euo pipefail

[[ $# -ge 3 ]] || { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
SESSION="$1"; RUN_ID="$2"; SHARD="$3"; shift 3
GPU=""; LADDER=""; WORKERS=""; READER="none"; NAMESPACE=""; DRY_RUN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --gpu) GPU="$2"; shift 2 ;;
    --ladder) LADDER="$2"; shift 2 ;;
    --workers) WORKERS="$2"; shift 2 ;;
    --reader) READER="$2"; shift 2 ;;
    --namespace) NAMESPACE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "ERROR: unknown argument $1" >&2; exit 2 ;;
  esac
done

HERE="$(cd "$(dirname "$0")" && pwd)"
COLAB_BIN="${COLAB_BIN:-$HOME/.local/bin/colab}"
MIRROR="${PL_MIRROR:-$HOME/Archives/foundry-2026-12/pl-work}"
DRIVE_ROOT="${PL_DRIVE_ROOT:-gdrive:Foundry-2026-12}"
VAR="${PL_COLAB_VAR:-$MIRROR/colab}"
CONFIG="$VAR/colab-$SESSION.json"
LADDER="${LADDER:-$HERE/ladder.yml}"
[[ "$RUN_ID" =~ ^[A-Za-z0-9._-]+$ && "$SHARD" =~ ^[A-Za-z0-9._-]+$ ]] \
  || { echo "ERROR: RUN_ID and SHARD take letters, digits, dot, dash and underscore" >&2; exit 2; }
[[ -f "$LADDER" ]] || { echo "ERROR: $LADDER does not exist" >&2; exit 2; }
COMMIT="${PL_COMMIT:-$(sed -n 's/.*pageledger-\([0-9a-f]\{12\}\)\.tar$/\1/p' "$MIRROR/runtime/MANIFEST.sha256" | tail -1)}"
[[ -n "$COMMIT" ]] || { echo "ERROR: no pageledger-*.tar in $MIRROR/runtime/MANIFEST.sha256" >&2; exit 2; }
mkdir -p "$VAR"

umask 077
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
rclone config show gdrive >"$TMP/rclone.conf" 2>/dev/null || true
grep -qx '\[gdrive\]' "$TMP/rclone.conf" && grep -qx 'type = drive' "$TMP/rclone.conf" \
  || { echo "ERROR: the local rclone config has no gdrive drive remote" >&2; exit 3; }
rclone lsf "$DRIVE_ROOT/shards/$SHARD.jsonl" | grep -q . \
  || { echo "ERROR: $DRIVE_ROOT/shards/$SHARD.jsonl is not on Drive" >&2; exit 3; }
rclone lsf "$DRIVE_ROOT/runtime/pageledger-$COMMIT.tar" | grep -q . \
  || { echo "ERROR: runtime/pageledger-$COMMIT.tar is not on Drive" >&2; exit 3; }

ARGS=(--mirror "$MIRROR" --drive-root "$DRIVE_ROOT" --commit "$COMMIT" --shard "$SHARD"
  --run-id "$RUN_ID" --ladder "/content/pl-colab/$(basename "$LADDER")" --reader "$READER")
[[ -n "$WORKERS" ]] && ARGS+=(--workers "$WORKERS")
[[ -n "$NAMESPACE" ]] && ARGS+=(--namespace "$NAMESPACE")
python3 - "$TMP/start.py" "${ARGS[@]}" <<'PY'
import json, sys
argv = json.dumps(["bash", "/content/pl-colab/vm_launch.sh", *sys.argv[2:]])
open(sys.argv[1], "w").write(f'''import os, shutil, subprocess
dst = "/root/.config/rclone/rclone.conf"
os.makedirs(os.path.dirname(dst), exist_ok=True)
shutil.move("/content/pl-colab/.rclone.conf", dst)
os.chmod(dst, 0o600)
if subprocess.run(["pgrep", "-f", "vm_launch.sh"], capture_output=True).returncode == 0:
    print("LAUNCHER_ALREADY_RUNNING")
    raise SystemExit
log = open("/content/pl-colab/launch.out", "ab")
p = subprocess.Popen({argv}, cwd="/content/pl-colab", stdout=log, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
print("LAUNCHER_PID", p.pid)
''')
PY

if (( DRY_RUN )); then
  echo "dry run: session=$SESSION run=$RUN_ID shard=$SHARD commit=$COMMIT gpu=${GPU:-none (high-RAM CPU)}"
  echo "  ladder: $LADDER"
  echo "  VM: bash /content/pl-colab/vm_launch.sh ${ARGS[*]}"
  python3 -c "import ast, sys; ast.parse(open(sys.argv[1]).read())" "$TMP/start.py"
  echo "  start script parses; nothing was sent"
  exit 0
fi

# Every call has a hard limit: `colab exec` has hung for 15 minutes on a fresh VM despite
# --timeout 60. perl's alarm ends the call; the shell sees exit 142.
colab() { perl -e 'alarm shift; exec @ARGV' "${PL_COLAB_LIMIT:-600}" \
  "$COLAB_BIN" --auth adc --config "$CONFIG" "$@" </dev/null; }
if ! colab sessions 2>/dev/null | grep -Fq "[$SESSION] "; then
  if [[ -n "$GPU" ]]; then colab new -s "$SESSION" --gpu "$GPU"; else colab new -s "$SESSION" --high-mem; fi
fi
echo 'import os; os.makedirs("/content/pl-colab", exist_ok=True)' >"$TMP/mkdir.py"
colab exec -s "$SESSION" --timeout 60 -f "$TMP/mkdir.py" >/dev/null
for file in "$HERE/vm_runner.py" "$HERE/vm_launch.sh" "$LADDER"; do
  colab upload -s "$SESSION" "$file" "/content/pl-colab/$(basename "$file")" >/dev/null
done
colab upload -s "$SESSION" "$TMP/rclone.conf" /content/pl-colab/.rclone.conf >/dev/null
OUT="$(colab exec -s "$SESSION" --timeout 120 -f "$TMP/start.py" 2>&1)"
if grep -q LAUNCHER_ALREADY_RUNNING <<<"$OUT"; then
  echo "launcher already running on $SESSION"
elif grep -q LAUNCHER_PID <<<"$OUT"; then
  echo "$(grep -o 'LAUNCHER_PID [0-9]*' <<<"$OUT") on $SESSION: run $RUN_ID, shard $SHARD, commit $COMMIT"
else
  echo "ERROR: the launcher did not start on $SESSION" >&2
  tail -20 <<<"$OUT" >&2
  exit 1
fi
