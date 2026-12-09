# PageLedger needs list (Foundry campaign, handoff 04)

Interim, 2026-12-09. Evidence so far: one Colab smoke volume (istmat 1989
naselenie, 49 pages, an ABBYY text layer) through `scripts/colab/ladder.yml`,
and its image rung resumed on the Mini. The pilot (LedgerBench Gold dev, and
three whole volumes: 1897 provincial, 1926, post-war) has not run; its counts
replace the smoke counts below. Ranked by pages affected.

| # | Failure seen | Pages hit | master-problems.md | Fix belongs in |
|---|---|---|---|---|
| 1 | A refusal from the image reader halts the whole job, and `resume` cannot pass it. Hydrogen via OmniRoute ended 1 of 4 job calls with `finish_reason: content_filter` mid-word (the shape of Gemini's RECITATION stop on printed text); standalone, 3 of 4 calls on page 7 of the same form. The job halted with 24 of its 28 image-bound pages unread. | 24 of 49 (one volume) | new; spec "Failed remote reads" says a refusal halts by design | PageLedger: hold the page as a refusal, keep the partial as evidence, go on to the other pages |
| 2 | A halted job names only the exception type (`attempt_stopped:image-0007:RuntimeError`); `report.md` says "Inspect the retained failure" without the failure code, which sits in the attempt's files. | every halted job | near S3-5 (same hold, different words) | PageLedger: report and `halt_reason` carry the code |
| 3 | After the literal rungs, 28 of 49 pages still need the image rung, and only 20 pass unheld. | 28 of 49 | Q7 (hold budget), L-1 | reader model (LedgerBench); the open-weight rung on Colab |
| 4 | A Gemini-family second opinion (Neon after Hydrogen) cannot confirm a Gemini reading: pages read only by that family stay `unconfirmed_model_output`. | 2 in the smoke job | Q2 | campaign config: an open-weight reader from another family |
| 5 | OCR engine versions differ between machines (Tesseract 5.3.4 on Colab's Ubuntu 24.04, 5.5.2 on the Mini) even with identical tessdata. The 20-page parity check of step 5 has not run. | unmeasured | none | adapter recipe: pin the binary, or record parity per rung |
| 6 | Splitting a job between machines needed a pause before the image stage. Done on this branch: `max_image_pages: 0` written out (517d3cb, gate green). | all image-bound pages | none | PageLedger (done, unmerged) |

## Branch and release state

- `fix/plain-bugs`: its 8 commits exist (tip `984e65a`, 2026-11-19, never
  pushed; the worktree is gone). It merges into current `main` without
  conflicts, and the full gate passes on the branch (2,703 passed,
  2026-12-09). It holds S1-5: scans at 360 or 600 dpi are read at native
  resolution and lose content. That bug bears directly on census scans, so the
  pilot should run with it.
- 0.9.1 has no tag. `origin/main` (`da8860b`, PR #12) carries "Version 0.9.1";
  only `v0.9.0` exists on GitHub. Local `main` is 6 commits ahead of `origin`.

## What a Colab runner means for the 1.0 decisions

- Moving a job between machines works today only through identical absolute
  paths and an identical package hash. 1.0 should either document this as the
  supported way, or let `resume` accept a new root for a job whose record is
  intact.
- A recorded policy names its image reader's URL and model. A fallback reader
  can therefore only be chosen when a job starts, not part-way through.
- Refusals need a page-level outcome (item 1) before any bulk run through a
  hosted reader.
