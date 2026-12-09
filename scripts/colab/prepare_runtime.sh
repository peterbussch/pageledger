#!/usr/bin/env bash
# Build the runtime folder that vm_runner.py setup copies to every Colab VM. Runs on the Mac.
#
#   bash scripts/colab/prepare_runtime.sh [--upload]
#
# MIRROR/runtime/ receives:
#   tessdata/     this Mac's rus, eng and osd traineddata, and orus from AButon-8/iskra_ocr
#                 (Apache-2.0) at a pinned commit, checked against its SHA-256;
#   models/       the PP-OCRv5 Cyrillic recognizer and the PP-OCRv5 detector (Apache-2.0)
#                 at pinned Hugging Face revisions;
#   pageledger-COMMIT12.tar   git archive of this worktree's HEAD;
#   MANIFEST.sha256           every file above, checked again on the VM.
# Both machines read with these exact files: TESSDATA_PREFIX is MIRROR/runtime/tessdata.
# --upload copies the folder to DRIVE_ROOT/runtime/.
set -euo pipefail

MIRROR="${PL_MIRROR:-$HOME/Archives/foundry-2026-12/pl-work}"
DRIVE_ROOT="${PL_DRIVE_ROOT:-gdrive:Foundry-2026-12}"
ORUS_URL="https://raw.githubusercontent.com/AButon-8/iskra_ocr/02f34dc42af9f78d022848e83e103b182c9af134/orus.traineddata"
ORUS_SHA256="cac59e7e4b8e29de87a1ab8c831c8abff5bfc4492f137adc3bd31ec9e8bf2a13"
REC_REPO="PaddlePaddle/cyrillic_PP-OCRv5_mobile_rec_onnx"
REC_REV="2cef88145434beb8afa9dd82d77d799eb1ad7b29"
DET_REPO="PaddlePaddle/PP-OCRv5_mobile_det_onnx"
DET_REV="e6f4fa85f00e168c862bc462aebca69eef9b3d3d"

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
RUNTIME="$MIRROR/runtime"
umask 077
mkdir -p "$RUNTIME/tessdata" "$RUNTIME/models"

tessdata_src="$(tesseract --list-langs 2>&1 | sed -n 's/^List of available languages in "\(.*\)".*/\1/p')"
[[ -d "$tessdata_src" ]] || { echo "ERROR: cannot find this Mac's tessdata folder" >&2; exit 3; }
for lang in rus eng osd; do
  cp "$tessdata_src/$lang.traineddata" "$RUNTIME/tessdata/$lang.traineddata"
done
if [[ ! -f "$RUNTIME/tessdata/orus.traineddata" ]]; then
  curl -sSfL -o "$RUNTIME/tessdata/orus.traineddata" "$ORUS_URL"
fi
echo "$ORUS_SHA256  $RUNTIME/tessdata/orus.traineddata" | shasum -a 256 -c -

fetch_model() {
  local repo="$1" rev="$2" dir="$RUNTIME/models/${1#*/}" name
  mkdir -p "$dir"
  for name in inference.onnx inference.yml; do
    [[ -f "$dir/$name" ]] || curl -sSfL -o "$dir/$name" "https://huggingface.co/$repo/resolve/$rev/$name"
  done
  printf '%s %s\n' "$repo" "$rev" >"$dir/REVISION"
}
fetch_model "$REC_REPO" "$REC_REV"
fetch_model "$DET_REPO" "$DET_REV"

commit="$(git -C "$REPO" rev-parse HEAD)"
git -C "$REPO" archive --format=tar -o "$RUNTIME/pageledger-${commit:0:12}.tar" "$commit"

(cd "$RUNTIME" && find . -type f ! -name MANIFEST.sha256 | sed 's|^\./||' | LC_ALL=C sort \
  | while IFS= read -r name; do shasum -a 256 "$name"; done) >"$RUNTIME/MANIFEST.sha256"
echo "runtime: $(wc -l <"$RUNTIME/MANIFEST.sha256" | tr -d ' ') files, pageledger ${commit:0:12}"

if [[ "${1:-}" == "--upload" ]]; then
  rclone copy --checkers 8 "$RUNTIME" "$DRIVE_ROOT/runtime"
  rclone check --checkers 8 --one-way "$RUNTIME" "$DRIVE_ROOT/runtime"
  echo "uploaded to $DRIVE_ROOT/runtime"
fi
echo "commit $commit"
