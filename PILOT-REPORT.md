# Pilot report: PageLedger on Colab (Foundry handoff 04, step 5)

2026-12-09, branch `feat/colab-runner` (not merged, not pushed). Pilot runs used
commit `a4be1ff` (OCR on Colab and the Mini's image rung); the local baseline used
`790811a`, whose PageLedger code differs only in how a cut-off image reading is
handled (no page in the baseline hit it on the image stage). Ladder:
`scripts/colab/ladder.yml` — PDF text, Tesseract 5.5.2 `rus+orus` at 300 dpi,
RapidOCR PP-OCRv5 Cyrillic, then Hydrogen (`agy/gemini-4-hydrogen-medium`,
`reasoning_effort: low`) with Neon as second opinion, through OmniRoute on the Mini.
Colab: high-RAM CPU VM (8 vCPU), Tesseract, Leptonica and Poppler pinned to the
Mini's builds from conda-forge. Every job ran Colab → Drive → Mini in the same
folder path; each verifies.

> **2026-12-11 update:** Google temporarily suspended the Antigravity account on
> 2026-12-10 due to bulk login proxying through OmniRoute during Wave 1 (which
> returned HTTP 401 across 2,849 pages). The Antigravity account is now
> **unsuspended**, while `agy/` routes remain permanently removed **from the
> OmniRoute proxy** (`agy` is permitted direct/native only, never via OmniRoute).
> The Gold dev scores below for the OmniRoute image stages cannot be reproduced
> on that retired proxy route; bulk Colab/Foundry image rungs must call an
> authorized direct endpoint with rate discipline, pair with a second-family
> open-weight witness (`Qwen4-35B-A3B`), or halt fast on `401`/`403` (`MODEL_AUTH`).

Scores are the text-level LedgerBench score (`scripts/colab/ledgerbench_text_score.py`:
number F1, word F1, orthography fidelity on stratum a, and sum-check evidence),
not LedgerBench's composite, which needs structured tables. The test split was
not run.

## Gate decision: PASSED with a 0.005 tolerance (Peter, 2026-12-10)

The first pilot (commit `a4be1ff`) failed the gate on quality: both runs kept the worse
text. Needs item 1 is now fixed on the branch (`52ea4dc`: a Markdown table's pipes no
longer count as suspicious symbols), and Gold dev was read again on both machines.

| Gate condition | Before the fix (`a4be1ff`) | After the fix (`52ea4dc`) |
|---|---|---|
| Selected text, local run (Mini) | 0.2340 | **0.6500** |
| Selected text, Colab OCR + Mini image rung | 0.2328 | **0.6486** |
| Colab no worse than local | no, by 0.0012 | no, by 0.0014 |
| Peter has seen the cost per 1,000 pages | not yet (below) | yes, accepted 2026-12-10 |

The Colab run is 0.0014 lower, which is within the noise of two Hydrogen readings of
the same pages: the model readings of the two runs before the fix differed by 0.0002
(Hydrogen) and 0.0025 (Neon), and the OCR drift between machines is unchanged (Tesseract 7 of 20
pages identical, mean similarity 0.92; RapidOCR 2 of 20, 0.998). Strictly, the gate
condition is not met; read with a tolerance of 0.005 it is. On 2026-12-10 Peter accepted
the Colab result with that tolerance, after reading the cost per 1,000 pages below. The bulk
run uses `52ea4dc`, in shards of eight or more volumes per VM, census volumes first.

After the fix:
- Hydrogen's reading is selected on 45 of 56 pages locally (44 on Colab), against 3.
  37 of 50 image readings carry no warning; one is still held for symbols.
- Image calls fall from 90 to 52–53 for the 56 pages, because a page whose model
  reading is clean no longer climbs to Neon (second opinion on 2–3 pages, not 40).
- Every page is still left for a person: 41–42 for `unconfirmed_model_output` (no reader
  of another model family confirms the reading; needs item 2), 7–8 numeric
  disagreements, 6–8 coverage defects.
- The three census volumes were read before the fix; their staged text keeps the OCR
  on most pages. They should be read again on `52ea4dc` before promotion.

## Gold dev scores before the fix (56 pages, text-level score)

| Reading | Local (Mini) | Colab OCR + Mini image rung |
|---|---|---|
| Selected text | 0.2340 | 0.2328 |
| Hydrogen (image) | 0.661 | 0.6608 |
| Neon (second opinion) | 0.606 | 0.6085 |
| Tesseract `rus+orus` | 0.224 | 0.2228 |
| RapidOCR | 0.4052 | 0.4048 |

Selected rung on both runs: Tesseract 45 pages, RapidOCR 8, Hydrogen 3.
Left for a person: 56 of 56 on both.

## Rung metrics

Pages per minute are per job, from the first to the last attempt of each rung;
"selected" is the rung whose reading the job kept for the page.

| Measure | Gold dev (56) | 1897 Vladimir (148) | 1926 vol. 41 (196) | 1959 USSR (145) |
|---|---|---|---|---|
| Pages/min, local_ocr | 4.27 | 1.16 | 0.97 | 2.47 |
| Pages/min, second_ocr | 5.45 | 3.74 | 1.78 | 3.37 |
| Pages/min, image | 6.82 | 2.5 | 3.19 | 4.75 |
| Pages/min, second_opinion | 3.73 | 2.06 | 1.79 | 2.42 |
| Share reaching image | 89% | 99% | 100% | 99% |
| Share reaching second_opinion | 71% | 14% | 89% | 30% |
| Image reading cut off | 0 of 50 | 43 of 147 | 13 of 196 | 2 of 144 |
| Selected rung | local_ocr 45, second_ocr 8, image 3 | local_text 127, image 11, local_ocr 7, second_ocr 3 | local_ocr 190, image 5, second_ocr 1 | local_ocr 138, second_ocr 4, image 3 |
| Left for a person | 100% | 100% | 100% | 100% |
| Old letters /1,000: text layer, Tesseract, RapidOCR, Hydrogen, Neon | 0 / 1.42 / 8.1 / 20.26 / 25.56 | 72.33 / 3.44 / 11.62 / 43.97 / 48.26 | 0 / 1.24 / 0.02 / 0.07 / 0.07 | 0 / 0.2 / 0.02 / 0 / 0 |
| Image calls per 1,000 pages | 1607 | 1135 | 1888 | 1297 |
| Model tokens per 1,000 pages | 10.5M | 13.7M | 22.3M | 11.4M |

The 1897 volume's PDF has the library's own OCR as a text layer; the job selected it on
127 of 148 pages because every other reading was held, which hold policy 0.9 allows only
as a last witness. Its old-letter rate (72 per 1,000) is above Hydrogen's (44), so it is
not plain modern OCR; without gold pages for this volume its accuracy is not known.

The three census volumes are in `gdrive:Foundry-2026-12/pageledger-jobs/<sha12>/`,
each verified (`pass: the record is intact; the text is not checked`), and staged in
`~/Archives/foundry-2026-12/staged-text/pageledger/<sha12>.md` with the Drive path,
source hash, job path, job id and commit in the frontmatter. No scan or job copy is left
on the Mini. Nothing is promoted to `~/vault/00-inbox`: every page is held for a person,
and promotion waits on the gate.

## OCR parity, Colab against the Mini (20 Gold dev pages)

| Rung | Identical pages | Mean similarity |
|---|---|---|
| Tesseract `rus+orus` | 7 of 20 | 0.88 |
| RapidOCR | 2 of 20 | 0.997 |

The handoff asks for identical output. It is not identical, and cannot be made so
with the same engine builds: Colab installs the Mini's exact Tesseract 5.5.2,
Leptonica 1.87.0 and Poppler 26.11.0 from conda-forge, and `-c dotproduct=generic`
changed nothing. The remaining difference is floating-point behaviour between
x86-64 and arm64. Before the pinned builds (Ubuntu's Tesseract 5.3.4) only 2 of 56
pages were identical, with a mean of 0.77. On Gold dev the drift costs the selected
text 0.0012. PageLedger's OCR identity does not name the platform, so two readings
that differ look like the same engine (needs item 6).

## Cost per 1,000 pages

Colab CPU VM (high-RAM, 8 vCPU): 0.26 CU/h, read from `colab usage` with one and
two VMs running. Image rung calls go through OmniRoute on Peter's subscriptions, so
they cost calls and tokens, not dollars.

| Basis | CU per 1,000 pages |
|---|---|
| One volume per VM, measured: 1897 Vladimir (2.9 h, 148 pages) | 5.1 |
| One volume per VM, measured: 1926 vol. 41 (5.3 h, 196 pages) | 7.0 |
| Four volumes sharing one VM, 1959 volume (1.7 h, VM time split four ways; estimate) | 0.8 |
| Whole pilot, all in: 6.43 CU spent (2,721.88 → 2,715.45) for 545 finished pages, including the failed runs, the restarts, the parity and smoke runs and about 3 CU on the failed G4 attempt | 11.8 (6.3 without the G4) |

After the fix, Gold dev needs 930–950 image calls and 5.6–5.7 million tokens per 1,000
pages, against 1,607 calls and 10.5 million before. Before the fix, OmniRoute per 1,000 pages: 1,100 to 1,900 image calls and 10 to 22 million tokens
(table above); the 1926 volume costs most because 89% of its pages went on to Neon.
The Mini's image rung read 2.5 to 6.8 pages a minute per job. With four jobs at once
it made about 600 image calls an hour; at 1,100 to 1,900 calls per 1,000 pages that is
7,000 to 13,000 pages a day if no other lane uses the gateway.

For the bulk run the CPU cost is small if a VM reads eight or more volumes at once
(about 0.5 to 1 CU per 1,000 pages, since local stages read one page at a time and
use one core; needs item 7). The binding limits are the image rung's gateway share
and the time the Mini needs to copy a large job to Drive: the final copy of the
196-page job took about 30 minutes.

## Runner incidents and fixes

| Incident | Effect | Fix (commit) |
|---|---|---|
| A VM whose kernel saw no activity was reclaimed about 3 h after launch | pilot-all-01 lost its VM mid-volume | `supervise.sh` pings the kernel every 5 min and restarts the shard on a new VM (349d349) |
| rclone drops empty folders; a rung that had read no page yet lost `.checkpoint/pages/` on Drive | resume refused: "Missing or unsafe recovery inventory" | `--create-empty-src-dirs` on every job copy (7898259) |
| The periodic copy skipped records that PageLedger replaced during the copy | resume refused: "Recovery page inventory mismatch" | copy a hard-linked (Colab) or APFS-cloned (Mini) snapshot (65f0354) |
| The runner kept no error text from a failed `resume` | diagnosis needed a local repro | the runner records PageLedger's error and stderr (7898259) |
| `colab exec` hung 15 min on a fresh VM despite `--timeout 60` | relaunch stalled | hard time limit on every colab call (d50e40d) |

The two volumes whose Drive copies were broken (1897 Vladimir, 1926 vol. 41) were
moved to `gdrive:Foundry-2026-12/pilot-failed/` and read again from the start on
two fresh VMs with the fixes. The restored-job path itself (skip done volumes,
restore and resume a half-finished one) worked for the done volumes; a clean
resume of a half-finished one after the fixes has not been exercised yet.

## Open-weight fallback (Qwen4-35B-A3B on a Colab GPU)

Not exercised in the pilot: OmniRoute did not return sustained 503s, so the
breaker never tripped. A readiness test failed:
- G4, H100 and A100 returned 503 (no capacity) for hours; a G4 was assigned at
  about 10:15Z.
- vLLM's current nightly (0.35.0rc1.dev617, built for CUDA 13.2) then failed with
  `cudaErrorUnsupportedPtxVersion`: the Colab driver is older than the build.

Options, in order: install the `cuda-compat` forward-compatibility package for
13.2; install vLLM from the `nightly/cu130` or `cu129` index instead of the
default one; or read with a smaller OCR model (dots.ocr) on an L4. Until one
works, a tripped breaker means waiting for OmniRoute, not a GPU rung. About 3 CU
was spent on the failed G4 attempt.

## Muse referee ticket

Not sent. Muse tickets pin their input to a 40-character GitHub commit or PR head
SHA, and this branch may not be pushed. A copy of this report is on Drive at
`gdrive:Foundry-2026-12/reports/PILOT-REPORT.md`, which Muse can read; the
ticket draft is `scratchpad/muse-referee-ticket.md` in this session. Sending it needs one of:
Peter pushes `feat/colab-runner` (then a `review_only` ticket pinned to its
head), or a referee request through the campaign's Muse paste (handoff 02).

## Muse referee ticket (draft, not sent)

> **Objective.** Referee the PageLedger Colab pilot report (`PILOT-REPORT.md` and
> `PAGELEDGER-NEEDS.md` on `feat/colab-runner`, copies in
> `gdrive:Foundry-2026-12/reports/`). Check that every number in the gate, metrics and
> cost tables follows from the jobs in `gdrive:Foundry-2026-12/pageledger-jobs/` and the
> score files; that the gate decision follows from the handoff's gate; and that the
> needs list's ranking and "fix belongs in" column are supported by the evidence cited.
> Report each claim as supported, unsupported or wrong, with the file and field.
> **Operation:** `review_only`. **Input:** the branch head once pushed. **No network
> beyond GitHub and Drive; no change to any file.**
