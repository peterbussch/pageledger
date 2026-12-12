# PageLedger needs list (Foundry campaign, handoff 04)

2026-12-09, from the pilot on branch `feat/colab-runner`. Evidence: LedgerBench
v1 Gold dev (56 pages) read twice through `scripts/colab/ladder.yml` (all on the
Mac mini; OCR on Colab with the image rung on the Mini), a 20-page OCR parity run,
the Colab smoke volume (istmat 1989, 49 pages), and three whole census volumes
(1897 Vladimir gubernia, 1926 vol. 41 Far East/Yakutia, 1959 USSR summary).
Volume counts are in `PILOT-REPORT.md`. Scores
are the text-level LedgerBench score (`scripts/colab/ledgerbench_text_score.py`),
not LedgerBench's composite. Items 1–9 are ranked by pages affected; 10–14 are
runner and record problems. Items 15–17 come from bulk wave 1 (2026-12-10,
`reports/WAVE-bulk1.md`); item 15 hit more pages than any other.

| # | Failure seen | Pages hit | master-problems.md | Fix belongs in |
|---|---|---|---|---|
| 1 | **The job kept the worse text (fixed on the branch, `52ea4dc`).** The vision model's reading is held for `suspicious_symbol_density` because the Markdown table rules it writes (`\|`, `---`) count as damage, so the job selects Tesseract or RapidOCR instead. On Gold dev, Hydrogen's readings score 0.661 and the selected text 0.234; on 44 of 56 pages that is the model reading's only hold cause. `suspicious_symbol_density` is the cause on 161 of 237 holds. After the fix Gold dev scores 0.650 locally and 0.649 on Colab (from 0.234), Hydrogen's reading is selected on 44–45 of 56 pages, and image calls fall from 90 to 52. | 44 of 56 dev pages (79%); on the census volumes the image reading was selected on only 11 of 148 (1897), 5 of 196 (1926) and 3 of 145 (1959) pages, with `suspicious_symbol_density` the most frequent hold cause (287, 697 and 348 times) | L-2 (same mechanism, now measured), Q2 | PageLedger: done, `suspicious_symbol_density` skips the cell pipes of a Markdown table (header row, delimiter row, rows); the held-reading ranking (`_ranked`) still counts them, which only matters when every reading is held, and changing it needs a new hold policy
| 2 | **Every page is left for a person.** 56 of 56 dev pages end `review`. Item 1 accounts for most; the rest are pages read by only one model family (`unconfirmed_model_output`, 3) and numeric disagreements (2). | 56 of 56 dev pages and all 489 pages of the three census volumes | Q7 (hold budget), Q2 | PageLedger (item 1), then the campaign config: a reader from another family (Qwen4) as the corroborating witness |
| 3 | **Tesseract `rus+orus` keeps almost no pre-reform letters.** Old letters (ѣ і ѳ ѵ) per 1,000 Cyrillic letters: Gold 19.1; Hydrogen 20.3–20.8; Neon 25.6–26.6; RapidOCR 8.1; Tesseract `rus+orus` 1.4–1.5. With both models loaded the modern `rus` model wins nearly every word. | every pre-1918 page. 1897 Vladimir: Tesseract 3.4, RapidOCR 11.6, Hydrogen 44.0, Neon 48.3 per 1,000 | S1-6, S1-15 | adapter config: `orus` alone for pre-1918 volumes (route by `census_year`); reader model (LedgerBench) |
| 4 | **A dense page does not fit in one image reading.** Hydrogen at its default reasoning spent all 16,384 output tokens (OmniRoute's cap) on reasoning and wrote nothing. With `reasoning_effort: low` it reads most pages, but the 1897 Vladimir tables still cut off on 43 of 147 pages (29%), the 1926 volume on 13 of 196 (Neon 19 of 174), 1959 on 2 of 144. Before `a4be1ff` one such page halted the whole job; now it is held and the job goes on. | 58 image pages and 23 second opinions on three volumes | L-4 (related); spreads and two-column pages (same remedy) | PageLedger: read a dense table in horizontal bands with its header repeated. `processing.tiling` exists but cuts at column gutters, which separates a table's rows from their labels; banded tiles for tables are the missing mode; done: page held, job goes on (`a4be1ff`), `reasoning_effort: low` in the ladder |
| 5 | **A refusal halted the job.** Hydrogen ended 1 of 4 job calls with `content_filter` mid-word on a printed 1989 form; 24 of the volume's 28 image-bound pages were left unread. | 24 of 49 (smoke volume) | new | PageLedger: done on the branch (`225e4e4`) |
| 6 | **OCR is not the same on two machines.** Same Tesseract 5.5.2, Leptonica 1.87.0 and Poppler 26.11.0 builds (conda-forge on Colab), same tessdata: 7 of 20 Tesseract pages byte-identical (mean similarity 0.88), RapidOCR 2 of 20 (mean 0.997). `dotproduct=generic` changes nothing. Ubuntu's Tesseract 5.3.4 gave 2 of 56 (mean 0.77). The engine identity string is the same on both machines, so two readings that differ name the same engine. Gold dev score: 0.2328 (Colab) against 0.2340 (Mini). | all OCR pages | none | PageLedger: put the platform (arm64, x86-64) in the engine identity; 1.0 decision: a reading made elsewhere is its own witness |
| 7 | **A volume reads one page at a time.** Local stages read pages one after another, so a Colab VM (8 vCPU) reads a volume at ~2.4 pages/min (dev) or 0.6–1.2 pages/min (census PDFs at 300 dpi); the Mini reads dev at ~5 pages/min. Throughput comes only from many volumes per VM. | every volume | L-3 (speed) | runner: shards of ≥ 8 volumes per VM; PageLedger: parallel pages in local stages |
| 8 | **No sum check on a transcript.** The handoff's "sum-check pass rate" cannot be read from a job: PageLedger checks totals only in schema runs. Measured on Gold instead (share of gold sum checks whose numbers all appear): Hydrogen 0.98, Neon 0.92, RapidOCR 0.41, Tesseract 0.18. | every table page | S1-1, S1-3 | PageLedger (table-aware checks on model Markdown tables) or the reader model (structured tables) |
| 9 | **A halted job names only the exception type** (`attempt_stopped:image-0007:RuntimeError`); the code is in the attempt's files. | every halted job | near S3-5 | PageLedger: `halt_reason` and the report carry the code |
| 10 | **A job copied while it runs is not a job.** rclone drops empty folders and skips files that PageLedger replaces during the copy, so the Drive copies of the two volumes on the reclaimed VM lacked `.checkpoint/pages/` and page receipts, and `resume` refused them ("Missing or unsafe recovery inventory", then "Recovery page inventory mismatch"). Both volumes were read again from the start, which took 8.2 VM hours. | 2 of 3 volumes on the reclaimed VM | none | runner: done, copies keep empty folders (`7898259`) and upload a hard-linked or cloned snapshot (`65f0354`); PageLedger 1.0: a `snapshot` or `pack` command that writes a consistent copy of a running job |
| 11 | **A split job needs a pause before the image stage.** Done: `max_image_pages: 0` written out pauses the job; `resume --raise-limit` on the Mini continues it (`517d3cb`). | all image-bound pages | none | PageLedger: done on the branch |
| 12 | **A large job copies slowly.** A finished 196-page job is thousands of small files; the Mini's final copy to Drive took about 30 minutes, longer than ten minutes of its image rung. | every job, growing with pages | none | runner: copy the job as one tar per stage; PageLedger: fewer files per attempt |
| 13 | **Exported Markdown links to the scan where the job ran.** Each page's "Source page" link is a relative path to the PDF on the Mini, which is deleted after the run; only the frontmatter carries the Drive path. | every staged page | near S3 (export) | PageLedger: `export --source-url BASE` |
| 14 | **RapidOCR's runtime can abort at exit (fixed on the branch).** onnxruntime's `PosixEnv` destructor raised `recursive_mutex lock failed` as Python exited, after the job had been written (1 of 3 local dev runs); `process` then exits 134 for a finished job, which a runner reads as an error. | 1 of 3 local runs | none | PageLedger: done (`RapidOCRAdapter.close()` + `atexit` session release before C++ teardown); runner: trust the job's JSON status over the exit code |
| 15 | **A refused credential reads as 2,849 failed pages, and the job completes (fixed on the branch).** OmniRoute answered every image request of wave 1 with HTTP 401 (Google temporarily suspended the Antigravity account the night before for bulk login proxying through OmniRoute; the account is now unsuspended for direct/native `agy`, while `agy/*` routes remain permanently removed from OmniRoute). PageLedger retried each page once, held it as `provider_failure`, and completed the job. `resume` does not read a held page again, so the volumes need new jobs, OCR included. A quota error (429) already halts the job. | 2,849 pages, 29 volumes, 5,528 requests | none | PageLedger: done (`VisionAdapter` classifies HTTP 401/403 as `MODEL_AUTH` and `process` halts the job like `MODEL_QUOTA`, so `resume` reads the pages once the credential works); runner: done on the branch (breaker counts 401/403, a canary must answer 200 before a job starts, a rung that read nothing is `image.halted`) |
| 16 | **A damaged PDF on Drive.** Two harvested 1920 TsSU issues are noise after the first object header; pypdf and Poppler cannot read them. PageLedger halted each job at once with a clear `next_action`. | 27 pages, 2 volumes | none | harvest (handoff 01): fetch again and check each PDF opens before it is hashed into the manifest |
| 17 | **A supervisor offline is not a VM gone.** During a DNS outage on the Mini, three supervisors read a failed `colab sessions` as "VM gone" and tried to start new VMs (each stopped at its first Drive check). | none lost | none | runner: done (`supervise.sh` needs an answer from Colab) |

## Branch and release state

- `feat/colab-runner` holds the runner, the three PageLedger changes (zero image
  limit, refusals and cut-off readings held per page), and the merge of
  `fix/plain-bugs`. Gate (`sh scripts/check.sh`): 2,715 passed at `65f0354`.
  Not merged, not tagged, not pushed.
- `fix/plain-bugs`: its 8 commits exist (tip `984e65a`, 2026-11-19, never
  pushed; the worktree is gone). Merged into this branch without conflicts
  (`cf840e3`); its gate passed alone (2,703). It holds S1-5 (scans at 360 or
  600 dpi read at native resolution lose content), which bears on census scans.
  After the merge one repo invariant failed (conftest cleared the adapter caches
  through a tuple the invariant cannot read); fixed in `e1397ee`.
- 0.9.1 has no tag. `origin/main` (`da8860b`, PR #12) carries "Version 0.9.1";
  only `v0.9.0` exists on GitHub. Local `main` is 6 commits ahead of `origin`.

## What a Colab runner means for the 1.0 decisions

- A job moves between machines today through identical absolute paths and an
  identical package hash. It works (the pilot ran every job that way), but 1.0
  should either document it or let `resume` take a new root for an intact job.
- A job records its image reader's URL and model when it starts, so a fallback
  reader is chosen per shard, not mid-job.
- Item 6 means a job's OCR readings depend on the machine as well as the engine
  version. Hold policy (Q2) should treat readings from two machines as the same
  engine, not as corroboration, and the identity should say which machine.
- Items 1–2 decide whether the campaign is worth running at scale: with today's
  hold policy the image rung's better text is paid for and then not selected.
