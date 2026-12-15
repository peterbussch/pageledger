# Run and job artifacts

Runs and jobs are directories of plain files that you can inspect
with a text editor or command-line tools. JSON/JSONL artifacts validate
against schemas in [`schemas/`](../schemas/); YAML artifacts use documented
field contracts, also tested in CI. The [glossary](glossary.md) defines the
terms used here.

## Jobs

`process` creates a job directory containing its attempts and combined report:

```text
jobs/book/
├── job.json          # saved policy, source identity, attempts, and review state
├── document.json     # document report used to render report.md
├── report.md         # human rendering of document.json
├── transcript.md     # selected text with source-page and attempt links
├── attempts/         # ordinary resumable runs for the processing stages
├── partials/         # when a stage failed with partial output: kept, never selected
├── contested/        # with processing.contest: where a model and the literal engine differ
├── witnesses/        # with tiling: the literal engine's text rearranged to the tile plan
├── editions/         # a model's reading with its adjudicated changes applied
├── corrections/      # texts a reviewer corrected, each named by its own SHA-256
└── .job/             # exact child configuration snapshots
```

Use `inspect` to read the report, `verify` to check its retained evidence,
and `review --apply` to apply human review receipts. A job's `completed` status does
not mean every page has passed review. See [document processing](processing-spec.md)
and the [report contract](document-report-spec.md).

## Individual runs

```text
runs/run-001/
├── manifest.json        # run record
├── config-snapshot.yml  # the exact config that produced the run
├── route-map.yml        # which page went where, and why
├── raw/
│   └── doc_0001_page_0002.txt
├── normalized/          # schema-aligned records, one JSON file per structured page
│   └── doc_0001_page_0002.json
├── audit.json           # review + quarantine queues
├── audit.md             # human rendering of audit.json
├── provenance.jsonl     # one line per extracted page
├── quality.jsonl        # one line of diagnostics per page
├── cost.json            # usage and cost rollup, with cost_basis
├── run.log              # JSONL, one line per extractor call
└── rerun-manifest.yml   # executable plan for re-extracting flagged pages
```

Runs started with `--resumable` also keep these recovery files:

```text
checkpoint.json             # immutable job identity and complete page plan
.checkpoint/pages/
    doc_0001_page_0002.json  # durable attempt, response and completion evidence
.resume.lock                # advisory writer lock; the file can outlive the process
```

See the [checkpoint specification](checkpoint-spec.md) for how these files are
used during recovery.

Recovery files are separate from the portable artifact inventory. Bundles
retain the finalized extraction ledger; they do not transport an executable
recovery journal. See [`checkpoint-spec.md`](checkpoint-spec.md).

`pageledger classify --out route-map.yml` produces a reviewable pair before
a run directory exists:

```text
route-map.yml                 # complete classifier-produced routing plan
route-map.evidence.jsonl      # one text-free signal/decision record per page
```

The evidence filename always uses `<out-stem>.evidence.jsonl`. Passing the
route map to `pageledger run --routes route-map.yml` executes the classified
plan and copies its decisions into the run artifacts.

These records identify skipped pages, adapter settings, cost evidence,
failures, and pages needing review or re-extraction.

## What each file answers

`manifest.json` answers what ran. Run id, status, inputs with checksums and
page counts (plus the `--pages` selection when one was used), the config
snapshot's checksum, extractor identities (engine, version, options), and
summary counts. Runs configured with `run.adapter_order` also record an
optional `escalation` block with the chain's adapter names and this
generation's zero-based `step`. One chain entry is the effective adapter for
the whole generation. Start here for the run record.
Spec: [`run-manifest-spec.md`](run-manifest-spec.md).

`config-snapshot.yml` records what you asked for. It is a verbatim copy of the
config, including one synthesized by `run --adapter`. Reproducing the run
starts from this file.

`route-map.yml` records where each page went. It contains page ids, source
hashes, types, actions, prompts, reasons, and classifier confidence. Built-in
run routing uses the configured default action and null confidence;
`pageledger classify` emits structural decisions with real, deliberately
uncalibrated confidence where the rule has one. `run --routes` executes and
preserves reviewed decisions from the built-in classifier, a custom classifier
hook, a human, or another external classifier. Extracted pages copy the value
to `provenance.jsonl` as `route.route_confidence`.
Spec: [`route-map-spec.md`](route-map-spec.md).

`<out-stem>.evidence.jsonl` explains a classifier-produced route map without
retaining page text. Each line joins the stable page identity to:

- `signals`: structural counts and ratios used by the decision;
- `probe`: adapter, adapter version, model, and result format; and
- `decision`: type, confidence, reason, action, and prompt.

The route map remains the executable artifact; the sibling evidence file is
the diagnostic sidecar. Evidence lines validate against
[`schemas/classify-evidence-line.schema.json`](../schemas/classify-evidence-line.schema.json).

`raw/` holds extractor output, one file per page, named by page id. Page ids
carry the source page number (`doc_0001_page_0081` is page 81 of the first
document), including under `--pages` selection and across reruns.

`provenance.jsonl` records what produced each page: source path and checksum,
engine and version, prompt hash, measured extraction seconds, usage, and
the raw artifact path. Months later,
`grep doc_0001_page_0042 runs/run-001/provenance.jsonl` answers what made
that page and how long it took.
Spec: [`provenance-spec.md`](provenance-spec.md).

`quality.jsonl` records how each page looks: character and word counts,
engine-reported confidence with per-word statistics, lexical shape,
script/orthography evidence, conservative output-integrity evidence,
a warning list (`empty_text`, `low_confidence`, `instruction_echo`,
`output_inflation`, and others), and a grade
(`A`–`F` with `grade_basis` and per-axis detail). These are diagnostics
for a human, not accuracy scores; a grade is a deterministic summary of
this evidence, comparable only when the effective extractor identity matches.
Spec: [`provenance-spec.md`](provenance-spec.md) (companion section).

`normalized/` holds what the schema aligner extracted, one
`{page_id}.json` per structured page: records keyed by declared columns,
matched/missing/extra headers, coercion errors with the raw strings,
structural-loss issues, and arithmetic-check results. Written during
`pageledger run` when the config
has a `schema` section, and rewritten by `pageledger align`. Plain-text
pages produce no normalized file.
Spec: [`normalized-spec.md`](normalized-spec.md).

`cost.json` records what it cost and how we know. It has usage totals plus
`cost_basis`: `adapter_reported` (the adapter supplied it), `configured_rate`
(derived from your configured prices), `mixed`, or `none` (cost is unknown or
unreported; this can be a free local engine or an adapter that omitted cost
evidence).

Three optional 0.1-compatible fields add operational detail:

- `alerts` records the first warning-threshold crossing per unit (`pages`,
  `tokens`, or `usd`), including threshold kind, current value, page id, and
  timestamp. Absolute `warn_*` thresholds can alert without a hard cap;
  `warn_at_percent` is relative to a configured cap.
- `by_adapter` groups usage and resolved cost by
  `provenance.extractor.adapter`.
- `by_page_type` groups the same fields by `provenance.route.type`.

Each rollup contains `pages`, `tokens`, `compute_seconds`, `cost_usd`, and
`cost_known`. Both mappings are derived from provenance, so they count
successfully extracted pages only: skipped, review-only, failed, and
not-attempted pages do not create buckets. They are absent when there are no
provenance entries.

`run.log` records what happened in order. It has one JSON line per extractor call
with timestamp, page id, adapter, status, and any error, so partial or
failed runs stay greppable.

`audit.json` and `audit.md` record what needs human eyes. They contain pages queued for review
and pages held out of reruns by `quarantine_if`. Policy reasons use stable
strings such as `rerun_if:grade_below` and
`quarantine_if:missing_required_columns`. `audit.md` is a rendering of
`audit.json`, never a second source of truth. Queue entries preserve route
confidence, including real confidence from `pageledger classify`; null still
means the classifier could not make a confident decision or no classifier
ran.
`verify` regenerates the Markdown rendering in memory and fails when
`audit.md` is stale or edited. It also requires and verifies
`result.raw_sha256` for every provenance line; records from older versions
that lack it stay readable but fail integrity verification.
Spec: [`audit-spec.md`](audit-spec.md).

Record human decisions outside the run directory, keyed by `run_id` and
`page_id`. A project spreadsheet can add the source/page, decision, reason,
reviewer/date, and selected downstream output without inventing a new
PageLedger artifact. Editing `audit.md`, `audit.json`, `raw/`, `normalized/` or
`quality.jsonl` in place changes verified evidence and makes the run fail
integrity checks.

`verify` does not take the derived files on trust. From the raw readings,
provenance and config snapshot it derives again each page's normalized record,
its grade and the review and quarantine queues, as the run did, and fails when
a file differs. A later release may grade the same text differently, so each
derivation carries the first release whose rules it shares: a run written by
that release or later must match exactly, and an older run whose files differ
gets the warning `derived_evidence_differs`, naming the file, and still passes.
Text quality signals themselves (shape, repetition, language and model-remark
warnings) are not derived again, since that would need the source PDF, the
parent run and the declared language; verify does check each quality line's
confidence and the engine's own warnings against the provenance. In a resumable
run, each quality line must also be the one its page's recovery record holds,
apart from the grade fields that grading adds. `cost.json` is built again from
the provenance and the config. Each JSON, JSONL and YAML file must be exactly
the bytes PageLedger writes for the values in it, and from 0.10.1 the manifest
records the SHA-256 of each file artifact, so a byte changed, removed or added
in any of them fails. Every file under `evidence/` must be an image a record
names. Hidden files under `raw/`, `normalized/` or `evidence/`, such as the
`.DS_Store` and `._` files Finder and exFAT copies leave, are named in a
`stray_file` warning and otherwise ignored. See the executable
[first-run review example](first-run.md#record-review-decisions-outside-the-run).

`rerun-manifest.yml` records what to do next. It is an executable list of flagged
pages that `pageledger rerun` re-extracts with the config you give it,
preserving page ids and lineage. Each item records `previous_grade`; a
page flagged for more than one reason appears once, reasons joined
(`quality_warning+grade_below_threshold`). Pages in the quarantine queue
do not appear in rerun items, even if they also have review reasons.
For adapter chains, its optional `escalation` block adds the planned
`next_adapter`. If candidates remain after the chain ends, status is
`chain_exhausted`, items are cleared, and the audit review queue remains the
human worklist. The config supplied to `rerun` takes precedence; a mismatch
with the recorded plan produces an escalation warning and the config wins.
The rerun remains a separate ledger; PageLedger does not automatically merge it
with the parent or decide which output belongs in a corrected corpus.
Spec: [`rerun-manifest-spec.md`](rerun-manifest-spec.md).

## Re-alignment

`pageledger align <run-dir>` updates an existing run
directory: it re-derives `normalized/`, the grade fields in
`quality.jsonl`, the grade-threshold audit entries, and the rerun
manifest from the untouched `raw/` evidence. `--dry-run` previews the same
derived result without changing the run. Applied output is staged before
replacement, individual artifact writes are atomic, the mutation is logged
in `run.log` (`status: aligned`), and `manifest.json` is written last with an
`alignment` block (timestamp, schema source and hash, PageLedger version) as
the commit point. A crash between artifact writes can leave an incomplete update that verification
will detect. An
external `--schema` file is snapshotted as `align-schema-snapshot.yml` only
when the preview is applied.

## Verification

`pageledger verify <run-dir>` checks whether the files in a run agree about
identifiers, hashes, page counts, output references, quality totals, review and
rerun queues, adapter chains, and cost. Internal inconsistency is an error;
missing or changed source files are warnings. It also checks raw-byte hashes and
that `audit.md` matches `audit.json`. Verification does not judge OCR accuracy
or replace the build-time schema tests. `compare` also rejects symbolic
links in the files it reads. See the [manifest specification](run-manifest-spec.md)
for containment and compatibility details.

## Verified replay bundle

`pageledger bundle` creates a directory transport only from a verified,
generation-zero execute run. Its contract is intentionally inspectable:

```text
bundle/
├── bundle.json                 # index, baseline manifest hash, file inventory
├── baseline/                   # unchanged run artifacts and config snapshot
│   ├── manifest.json
│   ├── config-snapshot.yml
│   ├── route-map.yml
│   ├── raw/ normalized/ ...
├── sources/                    # copied source bytes, with recorded hashes
└── replay-route-map.yml        # same page decisions, relocated source paths
```

`bundle.json` is the sole bundle index. `baseline` identifies the unchanged
manifest and its SHA-256; `baseline.extractor` carries the effective identity
and optional reproducibility profile; `sources` carries source
path/size/hash/page metadata. `files` inventories every transported regular
file except `bundle.json` itself, avoiding a self-hash cycle. The baseline
manifest and all artifacts are retained so the bundle does not create a second
run ledger. The portable route map preserves page IDs, page selection, and
route decisions while replacing source paths with the bundled copies.

`pageledger replay` validates this index and inventory before running the normal
adapter path. It writes the replay run plus `replay.json`, which links the
baseline and replay IDs, bundle index hash, local/baseline extractor
identities, profile match, raw equal/different/missing counts, and the complete
comparison evidence. The replay linkage hash is the exact `bundle.json` index
bytes, not the baseline manifest hash. Outcomes are `exact` (deterministic raw
bytes match),
`evidence_compared` (for non-deterministic or cloud adapters), or
`deterministic_mismatch`. A source may be moved or removed after bundling;
replay uses only the copied source bytes. The bundle is not an archive and does
not install an environment, code, model, provider identity, or credentials.
Profiles attest only adapter-declared materials, and the checks observe files
at rest rather than locking them against concurrent mutation. See the
[replay boundary](capabilities-and-limits.md#verified-replay-boundary).

## Compatibility

Artifact fields follow the compatibility policy in
[`run-manifest-spec.md`](run-manifest-spec.md): additions are backward
compatible within a schema version. The current package therefore retains
`schema_version: "0.1"` for its optional classifier, escalation, alert, and
rollup, and replay-linkage fields. The schemas in
[`schemas/`](../schemas/) define the machine-readable contract, enforced by
`tests/pageledger/test_schemas.py`. `tests/pageledger/test_stability.py`
checks that each schema still accepts everything the 0.8.0 schema did; see
[stability](stability.md). Built wheels install the same contracts under the
environment's `share/pageledger/schemas/` directory.
