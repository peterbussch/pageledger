# Colab runner for PageLedger (Foundry campaign)

Reads scanned volumes through PageLedger's ladder on Colab, with one job per volume
and every reading in its record. The Mac mini image rung (`image_rung.py`) was retired
with OmniRoute on 2026-12-13; git history keeps it.

| File | Runs on | Does |
|---|---|---|
| `prepare_runtime.sh [--upload]` | Mac | builds `MIRROR/runtime/`: pinned tessdata (rus, eng, osd, orus), RapidOCR PP-OCRv5 models, a `git archive` of PageLedger, `MANIFEST.sha256`; uploads it to `DRIVE_ROOT/runtime/` |
| `start.sh SESSION RUN_ID SHARD` | Mac | provisions a high-RAM CPU session (or `--gpu`), uploads the gdrive rclone section, starts `vm_launch.sh` detached |
| `vm_launch.sh`, `vm_runner.py` | VM | setup, then one shard: done markers, restore and resume, a sync every 5 minutes, held pages to `held-pages/`, `STOP`, `DONE.json` or `FAILED.json` |
| `ladder.yml` | both | `local_text` → Tesseract `rus+orus` → RapidOCR. The Hydrogen and Neon image stages (`agy/` routes through OmniRoute) were removed on 2026-12-13; a native image reader (for example `pl-work/adapters/codex_vision.py`) must be configured before paused jobs can be resumed. `ladder-gpu.yml` adds the VM's Qwen4 `local_image` rung |
| `make_shards.py` | Mac | bulk shards from the holdings manifest: scans on Drive with a cleared licence, balanced by page count |
| `wave.sh WAVE PARALLEL SHARD...` | Mac | starts and supervises a wave of shards, a few VMs at once, with the stop conditions; needs `PL_COMMIT` |
| `stage_text.py SHA12...` | Mac | verifies a finished job, exports Markdown and writes it with provenance frontmatter to `staged-text/pageledger/` |

## Why one job can move between machines

A job resumes only at the `root` its `job.json` records, under the same
`package_sha256`. Every recorded path (job, source, tessdata, models) is under
one mirror root, `/Users/peterbusscher/Archives/foundry-2026-12/pl-work`, which
the VM creates as root. Both machines install PageLedger from the same archive.
A zero image limit, written out, pauses the job before its first image call
(commit 517d3cb); the Mini resumes it with `--raise-limit max_image_pages=N`.

## Drive layout (`gdrive:Foundry-2026-12/`)

```
runtime/                     tessdata, models, pageledger-COMMIT12.tar, MANIFEST.sha256
shards/NAME.jsonl            one volume per line: sha256, drive_path, title, kind
pageledger-jobs/SHA12/job/   the job folder
pageledger-jobs/SHA12/volume.json
pageledger-jobs/SHA12/stages/ocr.done | ocr.failed | image.done | image.halted
held-pages/SHA12/            review view of the held pages, with their images
runner/RUN_ID/               launch.out, report.json, STOP, DONE.json | FAILED.json
flags/omniroute-unavailable.json   historical: set by the retired image_rung.py breaker
```

## Before a merge to main

The campaign paths and Drive names are defaults in these scripts. Move them to
a local config before this directory goes to the public repository.
