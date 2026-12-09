# Agent Guide

- Gate: `sh scripts/check.sh` (`--all-lanes` before pushing).
- Artifact contract: when adding or changing an artifact field, update its `schemas/*.schema.json`, matching `docs/*-spec.md`, and tests together. Never break the 1.0 contract in `docs/stability.md`.
- Scope boundary: PageLedger owns the process around extraction, not extraction itself. Adapters stay thin wrappers; no OCR engines, provider SDKs, or pricing catalogs belong in core.
- Epistemic rule: record uncertainty, never silently fix it.
- Honesty rule: docs must not describe unimplemented behavior as current; design targets belong in `docs/design.md`.
- Review HTML UI (`pageledger/review_html.py`): archival proofreading ledger aesthetic — no decorative chrome, pill badges, or eyebrow kickers; keep plain human wording outside disclosures and inspect rendered light/dark output after UI edits.
- Mechanical invariants (PyYAML-only core, lazy optional imports, `conftest.py` cache clearing, review-HTML WCAG AA contrast / accessibility / offline purity, schema & stability checks, version sync) are enforced in `tests/pageledger/`.
