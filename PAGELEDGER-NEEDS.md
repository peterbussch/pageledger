# PageLedger needs list (Foundry campaign, handoff 04)

2026-12-09, from the pilot on branch `feat/colab-runner`. Evidence: LedgerBench
v1 Gold dev (56 pages) read twice through `scripts/colab/ladder.yml` (all on the
Mac mini; OCR on Colab with the image rung on the Mini), a 20-page OCR parity run,
the Colab smoke volume (istmat 1989, 49 pages), and three whole census volumes
(1897 Vladimir gubernia, 1926 vol. 41 Far East/Yakutia, 1959 USSR summary).
Volume counts are in `PILOT-REPORT.md` and are added below as they finish. Scores
are the text-level LedgerBench score (`scripts/colab/ledgerbench_text_score.py`),
not LedgerBench's composite. Ranked by pages affected.

| # | Failure seen | Pages hit | master-problems.md | Fix belongs in |
|---|---|---|---|---|
| 1 | **The job keeps the worse text.** The vision model's reading is held for `suspicious_symbol_density` because the Markdown table rules it writes (`\|`, `---`) count as damage, so the job selects Tesseract or RapidOCR instead. On Gold dev, Hydrogen's readings score 0.661 and the selected text 0.234; on 44 of 56 pages that is the model reading's only hold cause. `suspicious_symbol_density` is the cause on 161 of 237 holds. | 44 of 56 dev pages (79%) | L-2 (same mechanism, now measured), Q2 | PageLedger: score symbol density on the text inside table syntax, not on the rules; or let a model reading that a second family confirms be selected |
| 2 | **Every page is left for a person.** 56 of 56 dev pages end `review`. Item 1 accounts for most; the rest are pages read by only one model family (`unconfirmed_model_output`, 3) and numeric disagreements (2). | 56 of 56 dev pages | Q7 (hold budget), Q2 | PageLedger (item 1), then the campaign config: a reader from another family (Qwen4) as the corroborating witness |
| 3 | **Tesseract `rus+orus` keeps almost no pre-reform letters.** Old letters (ѣ і ѳ ѵ) per 1,000 Cyrillic letters: Gold 19.1; Hydrogen 20.3–20.8; Neon 25.6–26.6; RapidOCR 8.1; Tesseract `rus+orus` 1.4–1.5. With both models loaded the modern `rus` model wins nearly every word. | every pre-1918 page (dev stratum a; the 1897 volume) | S1-6, S1-15 | adapter config: `orus` alone for pre-1918 volumes (route by `census_year`); reader model (LedgerBench) |
| 4 | **A cut-off reading halted the job.** Hydrogen at its default reasoning spent all 16,384 output tokens (OmniRoute's cap) on reasoning for dense 1897 tables and wrote nothing (2 of 2 pages). With `reasoning_effort: low` it read them whole, but still cut off 1 of 16 dense pages in one job (a page it read whole in the other), and Neon 1 of 40. Before `a4be1ff` one such page halted the whole job. | 1–2 per dense volume; the job before the fix | L-4 (related), new | PageLedger: done on the branch (page held, job goes on); ladder: `reasoning_effort: low`, `max_tokens: 16384` |
| 5 | **A refusal halted the job.** Hydrogen ended 1 of 4 job calls with `content_filter` mid-word on a printed 1989 form; 24 of the volume's 28 image-bound pages were left unread. | 24 of 49 (smoke volume) | new | PageLedger: done on the branch (`225e4e4`) |
| 6 | **OCR is not the same on two machines.** Same Tesseract 5.5.2, Leptonica 1.87.0 and Poppler 26.11.0 builds (conda-forge on Colab), same tessdata: 7 of 20 Tesseract pages byte-identical (mean similarity 0.88), RapidOCR 2 of 20 (mean 0.997). `dotproduct=generic` changes nothing. Ubuntu's Tesseract 5.3.4 gave 2 of 56 (mean 0.77). The engine identity string is the same on both machines, so two readings that differ name the same engine. Gold dev score: 0.2328 (Colab) against 0.2340 (Mini). | all OCR pages | none | PageLedger: put the platform (arm64, x86-64) in the engine identity; 1.0 decision: a reading made elsewhere is its own witness |
| 7 | **A volume reads one page at a time.** Local stages read pages one after another, so a Colab VM (8 vCPU) reads a volume at ~2.4 pages/min (dev) or 0.6–1.2 pages/min (census PDFs at 300 dpi); the Mini reads dev at ~5 pages/min. Throughput comes only from many volumes per VM. | every volume | L-3 (speed) | runner: shards of ≥ 8 volumes per VM; PageLedger: parallel pages in local stages |
| 8 | **No sum check on a transcript.** The handoff's "sum-check pass rate" cannot be read from a job: PageLedger checks totals only in schema runs. Measured on Gold instead (share of gold sum checks whose numbers all appear): Hydrogen 0.98, Neon 0.92, RapidOCR 0.41, Tesseract 0.18. | every table page | S1-1, S1-3 | PageLedger (table-aware checks on model Markdown tables) or the reader model (structured tables) |
| 9 | **A halted job names only the exception type** (`attempt_stopped:image-0007:RuntimeError`); the code is in the attempt's files. | every halted job | near S3-5 | PageLedger: `halt_reason` and the report carry the code |
| 10 | **Live job files change while they are copied.** The runner's 5-minute sync of a running job sees `source file is being updated` and md5 mismatches on `job.json` and checkpoints; the final sync after the job ends is clean. | periodic copies only | none | runner: copy only at stage boundaries; PageLedger: write checkpoints by rename |
| 11 | **A split job needs a pause before the image stage.** Done: `max_image_pages: 0` written out pauses the job; `resume --raise-limit` on the Mini continues it (`517d3cb`). | all image-bound pages | none | PageLedger: done on the branch |

## Branch and release state

- `feat/colab-runner` holds the runner, the three PageLedger changes (zero image
  limit, refusals and cut-off readings held per page), and the merge of
  `fix/plain-bugs`. Gate (`sh scripts/check.sh`): 2,715 passed at `538b9ed`.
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
