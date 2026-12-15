# Run manifest specification

Every completed PageLedger run produces a canonical `manifest.json`. The manifest
is the durable pointer to every other artifact in the run directory.

## Minimal shape

```json
{
  "schema_version": "0.1",
  "pageledger_version": "0.10.1",
  "run_id": "run-20260619T193000000000Z",
  "parent_run_id": null,
  "run_depth": 0,
  "execution_mode": "execute",
  "started_at": "2026-06-19T19:30:00Z",
  "completed_at": "2026-06-19T19:42:00Z",
  "status": "partial",
  "inputs": [
    {
      "path": "scans/volume_01.pdf",
      "sha256": "abc123",
      "page_count": 240
    }
  ],
  "config": {
    "path": "config-snapshot.yml",
    "sha256": "def456",
    "source_paths": ["/absolute/path/to/pageledger.yml"]
  },
  "extractors": [
    {
      "name": "qwen-local",
      "adapter": "pageledger.adapters.qwen",
      "model": "Qwen3.5-VL",
      "version": "recorded-by-adapter",
      "prompt_hash": "ghi789",
      "deterministic": false,
      "input_types": ["pdf"],
      "output_types": ["markdown_table"],
      "capabilities": ["ocr", "tables", "cloud"]
    }
  ],
  "escalation": {
    "adapter_order": [
      "my_project.adapters:QwenLocalAdapter",
      "my_project.adapters:QwenCloudAdapter"
    ],
    "step": 0
  },
  "dataset_citation": {
    "label": "User-provided source citation",
    "text": "Cite the source images or archival collection separately from PageLedger."
  },
  "artifacts": {
    "config_snapshot": "config-snapshot.yml",
    "route_map": "route-map.yml",
    "raw_dir": "raw/",
    "normalized_dir": "normalized/",
    "audit": "audit.json",
    "audit_md": "audit.md",
    "provenance": "provenance.jsonl",
    "quality": "quality.jsonl",
    "cost": "cost.json",
    "run_log": "run.log",
    "rerun_manifest": "rerun-manifest.yml"
  },
  "summary": {
    "pages_total": 240,
    "pages_extracted": 212,
    "pages_skipped": 21,
    "pages_routed_review": 7,
    "pages_quarantined": 0,
    "records_normalized": 0,
    "estimated_cost_usd": 12.44
  }
}
```

## Required fields

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | string | Manifest schema version. |
| `pageledger_version` | string | PageLedger package version that generated the manifest. Current writers always emit it; it is optional only when reading older schema-0.1 artifacts. |
| `run_id` | string | Stable identifier for this run. |
| `parent_run_id` | string or null | Previous run if this is a rerun. |
| `run_depth` | integer | Zero-based rerun generation: `0` for an original run. Current writers always emit it; it is optional only for older schema-0.1 artifacts. |
| `execution_mode` | string | `dry_run` or `execute`. |
| `started_at` | ISO timestamp | Run start time in UTC. |
| `completed_at` | ISO timestamp or null | Run completion time in UTC. |
| `status` | string | `completed`, `failed`, or `partial`. |
| `inputs` | array | Source files and checksums. Each entry carries `path`, `sha256`, and `page_count` (the source's full size). When `--pages` or a rerun limits the run, the entry also carries the selection expression as `pages` (e.g. `"1-8,81"`). A document-job stage reading a spread also carries the job map hash, Poppler renderer, and just the cut rows it reads. |
| `skipped_inputs` | array | Optional. Names of hidden files (such as `.DS_Store` and `._*` sidecars) found in input directories and skipped. Present only when a file was skipped. |
| `config` | object | Run-directory config snapshot path, checksum, and source config paths. |
| `extractors` | array | Extractor adapters and model/version metadata. Current writers may add an optional `reproducibility_profile` containing the profile envelope and `profile_sha256`; it is path-free and omitted when an adapter has no hook. See [the reproducibility profile](#the-reproducibility-profile). |
| `dataset_citation` | object or null | Optional user-provided source citation for the input collection. |
| `artifacts` | object | Relative paths to route, raw, normalized, audit, and provenance artifacts. |
| `artifact_sha256` | object | From 0.10.1. The SHA-256 of each declared file artifact, keyed as in `artifacts`, except `config_snapshot`, which `config.sha256` binds. Files under `raw/` and `normalized/` are bound by provenance and by alignment. `align` and `replay` record it again when they rewrite the run. `verify` checks `pageledger_version` agreement between `manifest.json` and `route-map.yml`, requires `artifact_sha256` whenever `manifest.json`, `route-map.yml`, or `alignment` names 0.10.1 or later (`artifact_hash_missing`), and compares every hash it holds (`artifact_hash_mismatch`). On hashless legacy runs without `artifact_sha256` or recovery records, `quality.jsonl` `confidence_detail` (and its derived `low_confidence` warning) and `embedded_character_count` are absent from `provenance.jsonl`, and on `format="json"` runs `provenance.jsonl` does not distinguish whether an identically formatted raw JSON payload originated as a `str` or `dict` (so `repeated_page_text` allows either interpretation when unhashed); 0.10.1 runs bind `quality.jsonl` via `artifact_sha256`. Because an unanchored standalone run has no external anchor above `manifest.json`, publish the SHA-256 of `manifest.json` externally to prevent a consistent root rewrite or downgrade. |
| `summary` | object | Counts and cost summary for quick inspection. |
| `alignment` | object | Optional. Present only after `pageledger align` re-derived the run's normalized/grade artifacts: `aligned_at`, `schema_source` (`config_snapshot` or the external schema path, snapshotted as `align-schema-snapshot.yml`), `schema_sha256`, `pageledger_version`. |
| `routing` | object | Optional. Present when `--routes` supplied a reviewed map: `source_path`, `sha256`, and the source map's `source_run_id`. |
| `escalation` | object | Optional. Present when `run.adapter_order` selected the effective adapter: `adapter_order` is the ordered list of adapter names/import strings and `step` is this run's zero-based rerun generation. |
| `replay_schema_version` | string | Optional. Present on a replay run; currently `"0.1"`. |
| `baseline_run_id` | string | Optional. Replay linkage to the transported baseline run. |
| `bundle_manifest_sha256` | string | Optional. SHA-256 of the exact `bundle.json` bytes (the bundle index), recorded on a replay run. |
| `outcome` | string | Optional. Replay result: `exact`, `evidence_compared`, or `deterministic_mismatch`. |

Current writers emit `pages_total`, `pages_extracted`, `pages_skipped`,
`pages_routed_review`, `pages_quarantined`, `records_normalized` (rows written
to `normalized/` by the schema aligner), `estimated_cost_usd`, and
`quality_warning_pages`. `pages_routed_review` remains optional in the schema
so older schema-0.1 manifests can still be read; `verify` warns when the
field is absent.

Current writers also emit top-level `pageledger_version`. It remains optional
in the schema only so older schema-0.1 manifests remain readable;
`verify` warns when that generator identity is absent.

Current writers emit `run_depth` on every manifest. For older original runs
without it, generation 0 can be inferred from `parent_run_id: null`. An older
rerun whose manifest lacks `run_depth` remains readable, but PageLedger will
not execute another generation because its lineage depth is ambiguous.

Runs with failures add `pages_failed`; runs halted before every extraction
action was attempted add `pages_not_attempted`. They are omitted when zero so
older successful 0.1 artifacts keep their compact shape.

`pages_quarantined` counts distinct pages that matched at least one
`quarantine_if` rule.

`pages_routed_review` counts pages whose route action was `review`, so no
extractor ran. It is disjoint from `pages_extracted`, `pages_skipped`,
`pages_failed`, and `pages_not_attempted`. New manifests obey:

```text
pages_total = pages_extracted + pages_failed + pages_not_attempted
            + pages_skipped + pages_routed_review
```

The audit review queue can be larger because post-extraction quality warnings
also enter review; those pages remain part of `pages_extracted` and are not
double-counted in `pages_routed_review`.

Use `partial` for dry runs, runs with failures, and execute-mode runs that
intentionally defer one or more pages through a `review` route. `completed`
means every routed extraction/skip decision finished without a review-only gap;
it does not claim extraction accuracy.

## Page-image sources

An input that is an image file or a folder of page images adds three optional
fields to its `inputs` entry, and a IIIF snapshot a fourth. Its `path` is the folder or the file, and its
`sha256` is the hash of the page manifest, not of any one file.

| Field | Type | Meaning |
|---|---|---|
| `kind` | string | `page_images`. |
| `images` | array | The page manifest, one entry per page in page order: `name` (the file name), `sha256` (of the file), `bytes`, `width` and `height` (pixels, from the image header). |
| `carrier` | object | Present when an engine read the pages through a PDF carrier: its `sha256`, `derived: true`, and `pages`, the pages whose images it holds. Absent for a dry run and for an adapter that reads the images themselves. |
| `iiif` | object | Present when the folder is a snapshot `fetch` wrote: `sha256` of its `iiif-fetch.json` as read, `requested_url`, `status` (`complete` or `incomplete`), and `canvases`, one `{name, canvas_index, canvas_id}` per page in page order. Context, not identity: `sha256` above does not cover it. See [reading a snapshot as a source](iiif-fetch-spec.md#reading-a-snapshot-as-a-source). |

The identity is the SHA-256 of the UTF-8 JSON text of
`{"kind": "page_images", "pages": <images>}`, written with keys sorted and no
spaces (Python's `json.dumps(..., sort_keys=True, separators=(",", ":"),
ensure_ascii=False)`). A changed, missing, added or reordered image changes it.
Pages follow the natural order of their file names: runs of digits compare as
numbers and letters without regard to case.

The carrier is a PDF PageLedger writes for the run and deletes afterwards. Each
page it reads holds that page's image: a JPEG's bytes unchanged, a PNG's
compressed data unchanged (an image with an alpha channel is decompressed and
split into an image and a soft mask, each keeping PNG's row filters and stored
in uncompressed deflate blocks, so no zlib build changes the bytes), with the page size the
image's density gives (JFIF, then EXIF, for a JPEG; `pHYs` for a PNG; 300 pixels
per inch when none is declared or the declared density is below 20 or above
4,800) and EXIF rotation as the page's rotation. Pages the run does not read
are empty pages of the same size, and so is every page for the built-in
`pdf_text`, which reads text layers and renders nothing. The same images and pages always give the
same bytes, so `verify` can rebuild a page-image carrier and compare its hash.
A [spread carrier](#spread-inputs) is not rebuilt. The
carrier is never the record of custody: the images are.

## Spread inputs

Only a stage run created by a document job can have `spread_split`; `pageledger
run` does not accept this processing setting. The input `sha256` remains the
archival PDF's SHA-256, and `page_count` is the job's cut-page count. The optional
`spread_split` object contains the full map's `sha256`, the `renderer` version,
and `pages`, the geometry rows for pages routed in this stage. A `carrier` may
also be present when an adapter read pages. It is a temporary PDF built from
crop images rendered in memory from the verified archival bytes. It is not
stored in the run directory. The provenance line records the carrier hash the
adapter read plus the crop locator; the job and report retain the archival hash.

`verify` does not run Poppler, so it separates what it derives again from what
it can only hold to its own record:

| Field | What `verify` establishes |
|---|---|
| `spread_split.pages` | The rows are the pages this run routed, in order. Each provenance line's `source.spread` (`source_pdf_page`, `half`, `crop_box`) equals its row. For a job, `verify` also derives the whole map again from the recorded page sizes and settings and compares every stage's rows and map `sha256` with it. |
| `carrier.pages` | Empty for a text reader that renders nothing; otherwise exactly the pages the run sent to its engine. |
| `source.spread.image` in provenance | Present exactly for the pages in `carrier.pages`, and well formed. Its `sha256`, byte count, pixel size and DPI are the run's record of the cut it rendered; they are not derived again. |
| `carrier.sha256` | Equal to the `source.sha256` of every provenance line of the run. It is the run's record of the file the engine read; the carrier is not rebuilt. |
| `spread_split.renderer` | A non-empty string, equal in the manifest and the job's record of the stage. It is the run's record of the Poppler build. |

Deriving the recorded cuts again needs the archival PDF and the Poppler build
named in `renderer`. `resume` makes that comparison for an interrupted stage,
and refuses to continue it with cuts that differ. `pageledger review` renders
each recorded box from the archival PDF for a person to compare.

A stage run with `spread_split` is not an input for `pageledger rerun` or
`pageledger bundle`: both refuse it, because neither can make the cuts. Its
[rerun manifest](rerun-manifest-spec.md#executability) says so.

## Adapter escalation

`run.adapter_order` is a generation-indexed escalation chain. Generation D
selects `adapter_order[D]`, constructs one effective adapter instance, and
uses that adapter for every extraction in that generation. It does not try
the whole chain per page. The original run records `step: 0`; its first rerun
records `step: 1`, and so on.

The manifest's optional `escalation` block contains names only:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `adapter_order` | array of strings | ✅ | Built-in names or custom import strings in generation order. Per-step `adapter_options` remain in `config-snapshot.yml`. |
| `step` | integer | ✅ | Zero-based generation whose effective adapter produced this run. |

The current generation's effective adapter is also the extractor recorded in
`extractors` and per-page provenance. The companion `rerun-manifest.yml` adds
`next_adapter`, if any, so the planned next generation is inspectable. See
[`rerun-manifest-spec.md`](rerun-manifest-spec.md).

## Design notes

- Keep the v0.1 manifest JSON-native and tool-friendly. DDI, DataCite, TEI,
  PAGE, and ALTO integrations can be exporters later.
- Reruns must set `parent_run_id` and should preserve a link to the parent
  manifest.
- Hashes should cover source inputs and configs, not credential files.
- `config-snapshot.yml` should copy the resolved user config used for the run
  so the manifest's config hash is inspectable later.
- `run.adapter_options` are retained verbatim in `config-snapshot.yml` and,
  when non-empty, in `manifest.extractors[].options`. Never put API keys,
  passwords, tokens, or other credentials in adapter options; adapters should
  resolve credentials from their normal external credential mechanism.
- PageLedger records the copied config snapshot at `config.path` and the
  absolute source config path in `config.source_paths`. If a future project uses
  split config files, record all source inputs there.
- Extractor entries should include `prompt_hash` whenever prompts influence
  output, and `deterministic` should be false unless the adapter can guarantee
  stable output for the same input and config.
- Pricing should be read from user config and recorded in `cost.json`; the
  manifest summary should report the resulting estimate, not hardcode provider
  rates.
- `estimated_cost_usd` sums available per-page cost, preferring adapter-reported
  values over configured rates. Read `cost.json` for `cost_known` and
  `cost_basis`; the manifest summary alone does not establish a complete bill.
- `run.log` should record one JSON line per extractor call with timestamp,
  `page_id`, adapter, status, and any error. It is an operational log, not a
  second audit source.
- `cost.json` reports generated usage rollups with `pages`, `tokens`, and
  `compute_seconds`; reported numeric usage values are non-negative. Provenance
  `usage.cost_usd` remains adapter-reported;
  the separate per-page `cost` object records the resolved accounting value.
  Aggregate `cost_basis` distinguishes reported cost, configured estimates,
  mixed evidence, and unknown cost. Its optional
  `alerts`, `by_adapter`, and `by_page_type` fields are additive 0.1 evidence;
  the rollups contain extracted pages only because they are derived from
  `provenance.jsonl`.

## The reproducibility profile

`extractors[].reproducibility_profile` records what a later replay must find
again to call its output exact. `profile_version` is `"0.1"`; `pageledger`
gives the `version` and a `code_sha256` of the package's code; `adapter` its
`module`, `name`, `version` and `code_sha256`; `runtime` the
`python_implementation`, `python_version`, `system`, `release` (the operating
system's release), `machine`, `preferred_encoding` and `filesystem_encoding`;
and `materials` each binary, package, model or asset the adapter declares, by
`kind`, `name`, `version` and `sha256`. `profile_sha256` is the hash of the
rest. Replay compares the whole profile, so an operating-system update or a
Python bug-fix release makes it refuse with `incompatible_environment`. A
`binary` material is the file found on `PATH`, which may be a wrapper script
rather than the engine and its libraries.

## cost.json

| Field | Meaning |
|---|---|
| `schema_version` | `"0.1"`. |
| `run_id` | The run. |
| `execution_mode` | `execute`, or `dry_run` for a run that extracted nothing. |
| `currency` | Always `USD`. |
| `canonical_unit` | Always `pages`: the one unit every adapter reports. |
| `pages_extracted` | Pages the adapter returned a result for. |
| `tokens_total` | Tokens the adapters reported, summed; 0 when none did. |
| `pricing` | The `run.pricing` rates from the config, or null when none are set. |
| `usage` | Totals: `pages`, `tokens`, `compute_seconds` (adapter-reported) and `extraction_seconds` (measured by PageLedger). A total no adapter reported is null. |
| `cost_usd` | The known part of the cost: the sum over pages whose cost is known. Null when none is known; 0 when nothing was extracted. |
| `cost_known` | True only when every extracted page's cost is known. |
| `cost_basis` | `adapter_reported`, `configured_rate`, `mixed` or `none`. |
| `budget` | Present when a cap is set: for each capped unit, `max`, `current` and `exceeded`; with `warn_at_percent`, also `warn_at` (the amount that warns) and `warning`. |
| `alerts` | The first crossing of each warning: its `unit`, `threshold`, `kind` (`absolute` or `percent`), `current`, `page_id` and `timestamp`. |
| `by_adapter`, `by_page_type` | The same totals grouped by adapter and by routed page type. |

## Compatibility policy

PageLedger artifacts carry `schema_version: "0.1"` as their release contract.
[Stability](stability.md) lists everything else that stays stable from 1.0
(commands, configuration, the adapter protocol, codes) and how it is tested.

The package release and artifact schema are versioned independently.
PageLedger keeps artifact `schema_version: "0.1"`: its newer classifier,
escalation, and cost fields are additive and optional, so existing 0.1
artifacts remain readable. A package minor release does not by itself require
an artifact schema bump.

- Package releases may add new nullable or optional fields to an existing
  artifact schema. Existing fields must not be renamed, removed, or have
  their type or nullability changed without a schema-version bump.
- Compatibility is reader-forward: current schemas and commands accept older
  0.1 artifacts. An older schema file with `additionalProperties: false`
  cannot know fields introduced by a later release, so consumers should validate
  with the PageLedger version that reads the artifact.
- A package release may add optional fields while retaining the artifact
  schema version. Adding required fields, removing fields, or changing field
  types requires a `schema_version` bump; the previous schema version's
  artifacts remain readable but are treated as legacy.
- **Breaking changes** require a `schema_version` increment and a changelog
  entry explaining the migration. Consumers that pin to a specific
  `schema_version` can detect breaking changes by inspecting the field.
- **JSON Schema files** under `schemas/` are the machine-readable authority
  for JSON and JSONL artifacts. YAML artifacts (route-map.yml,
  rerun-manifest.yml, config-snapshot.yml) rely on documented field tables in
  their respective spec documents.
- **CI must fail** if a core artifact field is accidentally renamed or removed
  without a schema-version bump. The `tests/pageledger/test_schemas.py` module
  includes field-presence assertions that serve as a first line of defense.

Additions that do NOT require a schema-version bump:
- New optional/nulled-by-default fields in any artifact.
- Optional evidence blocks such as manifest/rerun `escalation`, cost alerts
  and rollups, and classifier identity/evidence fields shipped in 0.2.0.
- New items in the `warnings` taxonomy for `quality.jsonl`.
- New keys in the `budget` object of `cost.json` when no cap is configured.
- New `reason` values in the `rerun-manifest.yml` or route map.

## Failure recovery and partial-run guarantees

PageLedger is designed to produce inspectable artifacts even when a run fails.
The behavior below describes ordinary `run` and `rerun` execution. Resumable
runs and jobs retain separate request/response checkpoints; see the
[checkpoint specification](checkpoint-spec.md) for their failure states.

### Artifact write order

Artifacts are written in this order, which matters for interrupted-run recovery:

1. `config-snapshot.yml` is copied before extraction.
2. Raw and normalized page artifacts are written as each page succeeds.
3. `route-map.yml` is written after the extraction loop exits, including on
   failure.
4. `audit.json` and `audit.md` are written from the queues at that point.
5. `provenance.jsonl` and `quality.jsonl` contain successful pages only.
6. `cost.json` records partial totals when only some pages succeeded.
7. `rerun-manifest.yml` records the eligible review pages.
8. `run.log` includes the failure entry.
9. `manifest.json` is written last, with `status: "failed"` when needed.

If the process is killed during artifact writing, artifacts written earlier
may survive while later ones do not. The presence of `manifest.json` is the
canonical signal that PageLedger finished writing every artifact it points to;
`pageledger verify` diagnoses an interrupted or manually altered directory.

### Failure scenarios

| Scenario | manifest.status | pages_extracted | provenance | raw/*.txt | run.log |
|---|---|---|---|---|---|
| Preflight budget exceeded | *no run dir created* | n/a | n/a | n/a | n/a |
| Pre-extraction config error | *no run dir created* | n/a | n/a | n/a | n/a |
| Adapter fails on page 1 | `"failed"` | 0 | empty | none | error entry |
| Adapter fails on page N (>1) | `"failed"` | N−1 | N−1 lines | N−1 files | error entry |
| Invalid adapter result | `"failed"` | prior pages | prior pages only | prior pages only | error entry |
| Budget mid-run | `"failed"` | pages up to cap | pages up to cap | pages up to cap | budget entry |
| Retry exhausted, adapter still fails | `"failed"` | prior pages | prior pages only | prior pages only | retry+error entries |
| Page fails with `on_page_error: continue` | `"partial"` | all other successful pages | successful pages only | successful pages only | error + later entries |
| Consecutive-failure breaker opens | `"failed"` | successes before halt | successful pages only | successful pages only | page errors |
| Successful dry run | `"partial"` | 0 | empty | none | summary entry |

### Key invariants

- **No `"completed"` status on failure.** A run that raised an exception or hit
  a budget cap always has `"failed"` or `"partial"` in `manifest.status`.
- **Provenance is written only for successfully extracted pages.** Failed,
  skipped, and review-only pages do not appear in `provenance.jsonl`.
- **Failures remain executable work.** Failed pages enter the audit and rerun
  manifests as `extraction_failed`. Pages left after an adapter or budget halt
  use `not_attempted_after_failure` or `not_attempted_after_budget`.
- **Raw artifacts exist only for successful pages.** The `raw/` directory
  contains output for pages that completed extraction without error.
- **`run.log` always has the failure entry.** Even if only one page failed, the
  log entry carries the adapter name, page ID, error envelope, attempt count,
  and retry status. The `error` field is a serializable dict (not a traceback).
- **Adapter diagnostics fail closed.** `AdapterExecutionError` retains the
  exception class, page, adapter, attempt, and whether stdout/stderr existed.
  Adapter-controlled messages and stdout/stderr contents are replaced with
  `<redacted>` in both `run.log` and terminal output so provider errors cannot
  leak credentials. The exception is a typed diagnostic that a built-in
  adapter raises about its own setup (codes `missing_binary`,
  `missing_language_pack`, `missing_crypto_dependency`,
  `unsupported_encryption`, `malformed_pdf`, `render_limit`, `engine_timeout`).
  PageLedger writes those messages itself, so they are shown in full and the
  page is not retried.
- **Built-in adapters check their setup first.** `pdf_ocr` confirms that
  `pdftoppm`, `tesseract` and every language in `lang` are installed before
  any page runs; a missing one stops the run before its directory is written.
- **Config snapshot is always written before extraction.** If a failure happens
  during extraction, `config-snapshot.yml` exists and can be audited.
- **Artifacts are written whole or not at all.** Each artifact is written to a
  hidden temporary file beside it and then renamed into place, so a full disk
  or a crash leaves the previous file or none, never a truncated one. A failed
  write stops the run with the operating system's error, for example
  `No space left on device`.
- **Each file is exactly what PageLedger writes for its values.** Every JSON,
  JSONL and YAML artifact, normalized page and recovery record is written
  deterministically, so `verify` re-encodes what it read and fails a file with
  any other bytes (`artifact_bytes_invalid`): added whitespace, a comment, a
  second YAML document or a blank JSONL line. This holds for runs of every
  version. From 0.10.1, `artifact_sha256` also binds each file's values.
- **cost.json is derived.** `verify` builds it again from the provenance lines
  and the config snapshot — including `alerts` — and fails a run written by 0.5
  or later (or with an omitted version) whose `cost.json` differs
  (`cost_evidence_mismatch`).
- **Output directory is empty-or-new before extraction starts.** The runner
  rejects non-empty directories at preflight, so a partial run never contaminates
  a prior run's artifacts.

### Common errors and user action

For quality warnings and job dispositions, see the
[warnings reference](warnings.md).

| Error | Likely cause | Action |
|---|---|---|
| `No configured adapter` | Missing adapter selection | Add a supported `run.adapter` or pass `--adapter` |
| `Output directory is not empty` | Reusing a previous run dir | Use a new empty directory |
| `PDF support requires the optional dependency: install pageledger[pdf]` | PDF support is not installed | Run `pip install "pageledger[pdf]"` in the environment running PageLedger |
| Adapter does not support the requested action | Configured route and adapter are incompatible | Choose an adapter that supports the route action, or revise the route map |
| `Cannot read input file` | Permission error or missing file | Check that the path exists and that your account can read it |
| `Budget exceeded after ...` / `Budget reached before ...` | A page, token, or cost limit stopped work | Reduce the input or raise the relevant configured limit; check provider limits for a hard spending cap |
| `--pages requires a single input file` | Page selection was used with multiple inputs | Pass one input file or omit `--pages` |
| `Adapter 'text' cannot read PDF input: ...` | The text adapter was selected for a PDF | Use `pdf_text` or `pdf_ocr` |
| `Adapter 'X' only reads PDF inputs: ...` | A PDF-only adapter was given another file type | Supply a PDF or choose an adapter for that input |
| `Output path exists and is not a directory: ...` | The requested run path is an existing file | Choose a new directory path |
| `missing_binary: ...` | `pdftoppm` or `tesseract` not on `PATH` | Install the package the message names, or run `pageledger doctor` |
| `missing_language_pack: ...` | A `lang` code has no traineddata | Install it, or change `run.adapter_options.lang` to an installed language the message lists |
| `render_limit: ...` | A page is too large to render at 72 DPI within `max_render_pixels` | Raise `run.adapter_options.max_render_pixels`, or split the page |
| `missing_crypto_dependency: ...` | An AES-encrypted PDF, and the `cryptography` package is missing | Reinstall `pageledger[pdf]`, which includes it |
| `unsupported_encryption: ...` | The PDF needs a password, or uses a non-standard encryption handler | Use an unprotected or unencrypted copy |
| `malformed_pdf: ...` | pypdf cannot parse the file | Check the file; a PDF tool such as qpdf can often write a readable copy |
| `engine_timeout: ...` | `pdftoppm` or `tesseract` ran past its time limit on a page (120 s to render, 300 s to OCR) | Look at the page; very large or damaged pages are slow. Lowering `dpi` or `max_render_pixels` helps |
| `Adapter 'X' failed for ...` / `<redacted>` | Adapter exception details may contain private data, so ordinary run output hides them | Inspect the failure code and safe `run.log` fields; debug the adapter locally without sharing secrets |
| `usage must be JSON-serializable` | Adapter returned usage data that cannot be saved | Contact the adapter maintainer or use a compatible adapter |
| `usage.pages must be exactly 1` | Adapter returned an invalid page count | Use a compatible adapter and report the issue to its maintainer |
