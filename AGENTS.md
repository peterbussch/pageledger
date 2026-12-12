# PageLedger

Auditable page-by-page document transcription and provenance ledger (`pageledger/`, `schemas/`, `tests/pageledger/`).

## Development & Runtime Rules

- **Clean `main` & linked worktrees:** Keep the primary checkout on clean `main` so downstream callers and release checks run against a known state; develop feature branches in linked Git worktrees.
- **Bounded OCR concurrency:** Run heavy OCR sweeps and PDF renders one job at a time under background scheduling priority (`nice -n 19`) and verify Poppler `pdftoppm` renders non-embedded fonts cleanly before batch runs.
- **Provider failure classification:** Classify HTTP `401`/`403` authentication and authorization failures from vision endpoints as hard `MODEL_AUTH` halts (`resumable` after credential repair), never as completed `provider_failure` holds.

## Architecture & Epistemic Judgment

- **Process, not engine:** Core stays PyYAML-only (`pypdf[crypto]` behind `[pdf]`). Adapters stay thin wrappers; no OCR engines, cloud SDKs, or pricing tables in core.
- **Record uncertainty, never silently fix it:** Keep printed misprints and pre-1918 Cyrillic (`ѣ`, `і`, `ѳ`, `ѵ`) as printed (`orus` alone for pre-1918 scans; `rus+orus` suppresses old letters).
- **Schema lockstep:** Any artifact field change must update `schemas/*.schema.json`, `docs/*-spec.md`, and `tests/pageledger/` together without breaking `docs/stability.md`.
- **Honesty & UI:** Docs describe only shipped behavior (future design notes live in `docs/design.md`). Keep `pageledger/review_html.py` offline-pure with an archival proofreading-ledger aesthetic and WCAG AA contrast.

## Verify (Offline)

Mechanical invariants (lazy imports, `conftest.py` cache clearing, schema/version parity, WCAG AA review HTML, tutorial execution) live in `tests/pageledger/`.

```bash
sh scripts/check.sh              # standard CI locked gate
sh scripts/check.sh --all-lanes  # required before pushing or tagging
```
