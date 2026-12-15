# Checkpoint specification

`pageledger run --resumable` retains per-page recovery records for an original
run, not a rerun. `pageledger resume RUN_DIR` continues that run in
place. Jobs created with `process` retain checkpoints automatically.
Both were added in 0.5.0 and use artifact schema version 0.1.

## Get started

Recovery requires a POSIX system such as macOS or Linux.

Try recovery with the built-in text adapter:

```bash
printf 'A first source page.\fA second source page.\n' > sample.txt
pageledger run sample.txt --adapter text --resumable --out runs/recoverable
pageledger resume runs/recoverable
pageledger verify runs/recoverable
```

This small run will usually finish before you can interrupt it. Resuming a
finished run verifies and returns its existing result. For a longer run, use
`--adapter pdf_ocr` with a PDF, or supply a config with zero retries and
`on_page_error: stop`. After an interruption, run `resume` in the same environment
with the same source files and output directory.

Resume reuses verified responses and completed pages. If a request started but
no response was saved, it records `outcome_unknown` and stops. Investigate that
request with the adapter or provider before starting any new work; resume does
not automatically retry an uncertain call.

For jobs, use `pageledger resume jobs/book` followed by
`pageledger inspect jobs/book` and `pageledger verify jobs/book`. See
[document processing](processing-spec.md) for job-level status and review.

## Files and records

`checkpoint.json` records immutable job identity and the complete ordered page
plan. `.checkpoint/pages/PAGE_ID.json` records one page's durable attempt and
response. Every planned page receives an initial record before the job
checkpoint is committed and before any extraction call. A missing page record
is corruption, not permission to call an adapter again.

Each record is a JSON envelope:

```json
{
  "schema_version": "0.1",
  "sha256": "<SHA-256 of canonical payload JSON>",
  "payload": {}
}
```

The digest uses UTF-8 JSON with sorted keys, unescaped Unicode, compact
separators and no NaN or infinite values. A record must also be exactly the
bytes PageLedger writes for it (sorted keys, two-space indent, one final
newline), so whitespace or anything else added to the file makes it invalid. The
hash detects inconsistent bytes; it is not a signature or proof of authorship. See
[`checkpoint.schema.json`](../schemas/checkpoint.schema.json) and
[`checkpoint-page.schema.json`](../schemas/checkpoint-page.schema.json).

Writes use a temporary file in the destination directory, file flush/fsync,
atomic replacement and directory fsync. Responses live in individual page
files so advancing one page does not rewrite every earlier transcript.
`.resume.lock` uses a nonblocking POSIX advisory lock to exclude another
recovery writer. Process termination releases the lock; the retained lock file
does not mean a writer is still active. Resumable execution currently requires
POSIX support.

Before resuming, PageLedger removes its own `.pending-*` temporary files
that no record names, left by a write that was cut off, under the writer lock.
A run's `config-snapshot.yml` names its adapter; on resume a custom adapter is
imported only from a folder you pass with `--adapter-path`, and a vision model
server off this machine is used only when you name it with `--trust-endpoint`
(see [jobs, runs and bundles you receive](share-and-cite.md#jobs-runs-and-bundles-you-receive)).

Until the run is finalized, resume trusts only the recovery journal. Final
`provenance.jsonl`, `quality.jsonl`, cost, audit and rerun artifacts are derived
from the saved responses and frozen context. The final manifest is published
last. Neither page completion nor manifest publication certifies extraction
accuracy; quality warnings and review queues still apply.

Once the final manifest exists, the ordinary run artifacts are the record of
the run.
Resume rechecks original source bytes and verifies a finalized successful run
without replaying its historical checkpoint or loading an adapter. Valid later
`align` changes are preserved. Failed finalized runs are refused. For a
finalized run, `verify` reads every retained recovery record and requires each
provenance line, and each quality line apart from the grade fields that grading
adds later, to be the one its page's record holds (`recovery_record_mismatch`).
An interrupted run with valid recovery records is still reported as incomplete.

Recovery checks every file under `evidence/` as it checks `raw/` and
`normalized/`: a saved result or partial result must name it. A request that
failed or ended with an unknown outcome leaves no record of the image it sent,
so while the run has such a page, a JPEG file directly in `evidence/` is
accepted too. Any other file, or a symbolic link, is refused as an unexpected
recovery evidence artifact. Hidden files are ignored.

## Frozen job identity

All of these `checkpoint.json.payload` fields are required:

| Field | Shape |
| --- | --- |
| `run_id`, `started_at` | Original run identifier and UTC run start time. |
| `root` | Absolute original output directory. |
| `config_sha256`, `config_source_path` | Exact retained config digest and original config reference. |
| `identity` | Adapter `name`, `version`, `code_sha256`, PageLedger `package_sha256`, optional `profile`, and declared `metadata`. Adapter/profile values may be null for route-only work. |
| `inputs` | Ordered source objects with `path`, `sha256`, full `page_count`, and optional `pages` selection expression. A source of page images adds `kind`, `images`, `iiif` for a IIIF snapshot and, when an engine reads a carrier, `carrier`, as in the [run manifest](run-manifest-spec.md#page-image-sources). A spread stage adds the map hash, Poppler renderer version and rows for its pages; resume rebuilds its in-memory carrier and refuses if the hash differs. |
| `documents` | Ordered source objects with `source`, `source_sha256`, `page_count` and planned `pages`; each page retains its route fields. |
| `imported_routes` | Retained imported route-map object, or null. |
| `route_warnings` | List of routing warnings. |
| `routing` | Original imported route reference (`source_path`, `sha256`, `source_run_id`), or null. |
| `log_level` | One of DEBUG, INFO, WARNING or ERROR. |
| `skipped_inputs` | Optional. Names of hidden files skipped while expanding input directories, carried so a resumed run reports the same list. |

`identity.metadata` contains `input_types`, `output_types`, `capabilities`
and `deterministic`. The config snapshot pins adapter options, prompt, grading and budget
policy. Resume reads that retained snapshot even when the original config was
a temporary file generated by `run --adapter`.

Resume verifies these identities, every expected page record and retained
output before further adapter calls. Changed source bytes, a changed config,
adapter/package changes, altered output, missing records or incompatible
lineage stop recovery. Sources are hashed again after processing, before final
publication. Full source page counts remain distinct from selected-page
counts. Recovery is in place: moving a run directory is outside this
contract. A job's stage runs are the exception for reading: the job
checks that each stage's `root` is the job's recorded `root` plus the stage's
`attempts/` path, wherever the job is now (see
[moved and copied jobs](processing-spec.md#moved-and-copied-jobs)). A source file that has moved can be found by its hash through a
[source index](#moved-source-files).

Spread-job source identity remains the archival PDF's SHA-256; the stage's
`carrier` hash identifies the file its adapter read. The input map rows bind
each cut-page number to the source PDF page and crop box. The carrier itself is
temporary and is never checkpointed to disk.

## Moved source files

Recovery records, run manifests and jobs name each source by absolute
path and SHA-256, and moving the original does not rewrite them. A source index
tells PageLedger where the same bytes are now. It is a UTF-8 text file with one
tab-separated `sha256` and absolute `path` per line:

```text
sha256	path
9f2c…41d0	/Volumes/Archive/library/SDC-076 Collected decrees.pdf
```

A header line, lines starting with `#`, columns after the path, relative paths
and blank lines are ignored. Set `PAGELEDGER_SOURCE_INDEX` to one index file,
or several separated by the platform path separator (`:` on macOS and Linux).
When the variable is unset, PageLedger reads
`~/.config/pageledger/source-index.tsv` if it exists; setting the variable to
an empty value turns the index off. Missing or unreadable index files are
skipped.

The recorded path is always tried first. When it is missing or no longer holds
the recorded bytes, PageLedger uses the first indexed file with the recorded
SHA-256. A file whose digest differs is never read, so a wrong or stale index
entry fails the same way a missing source does.

A source of page images is identified by the hash of its page manifest, which
is the `sha256` of its entry in the run manifest or the job. Its index line
pairs that hash with the folder's (or the image file's) path, and the folder is
used only when its images hash to it again.

| Command | With a moved source and a matching index entry |
| --- | --- |
| `resume RUN_DIR` | Verifies and reads the indexed file. `checkpoint.json`, provenance and the final manifest keep the recorded path. |
| `resume JOB_DIR`, `verify JOB_DIR` | Same for jobs: `job.json` keeps the recorded path. A stage first started after the move records the path it read; the job binds stages to its source by SHA-256. `verify` reports `source_relocated`, or `source_missing` when neither path holds the bytes. |
| `verify RUN_DIR` | Reports warning `source_relocated`, with the recorded `source` and the `located` file, instead of `source_missing`. |
| `rerun`, `bundle` | Use the indexed file when the recorded path is missing. A rerun records the path it read; a bundle copies the bytes as usual. |

Reports, exports and review sheets still name the recorded path.

## Page states

| State | Saved record and next action |
| --- | --- |
| `pending` | The planned page has no started extraction request. A route that calls an adapter may execute. Review/skip routes do not call it. |
| `started` | A request-start record was committed before adapter invocation. No durable outcome exists. |
| `outcome_unknown` | Resume found a started request without a durable outcome. All further calls are refused. |
| `response` | The complete valid `ExtractionResult`, original start time and measured duration are saved. Resume can publish page artifacts without calling the adapter. |
| `completed` | The response plus raw byte identity, provenance, quality signals and optional alignment are saved. Resume verifies them before reuse. |
| `failed` | A typed, redacted failure is retained, including HTTP status when available and unknown cost as null. Queued calls are stopped. |

Every page payload includes `run_id`, `page_id` and `state`. All states except
`pending` include `started_at`. `response` and `completed` add `result` and
`extraction_seconds`; `completed` also adds `completion`, with `provenance`,
`quality` and nullable `alignment`. `failed` adds `error`, with the safe
exception `type`, normalized `code`, nullable integer `http_status` (100–599)
and nullable `cost_usd`. A typed failure can also include `partial_result` and
`extraction_seconds` together. The partial result has the same shape and
validation as a successful result, including optional `input_evidence`; its
cost, if reported, must equal the error cost. Without a validated partial
result, error cost remains null. These state-specific fields are required; extra envelope
and page-payload fields are rejected. The schemas define the complete shapes
and allowed diagnostic codes.

Successful response records preserve content, format, confidence, actual
returned model, warnings, usage, optional confidence detail, optional image
input evidence and an optional `layout` (the boxes where the engine found the
text; see the [adapter protocol](adapter-protocol.md#result-fields)). A result
without a layout is saved without the `layout` key, and records written before
either optional field existed still load. This record is where a run keeps a
layout: a completed page's provenance holds its `layout_sha256`, and recovery
refuses a layout that no longer hashes to it. Reported numeric usage values are finite and non-negative;
unknown values remain null. Partial failure results are retained in the failure receipt,
never counted as completed or eligible for automatic retry. Final
provenance still contains one successful extraction record per page; recovery
does not add duplicate page rows or count reused responses as new calls.
Aggregates reconstruct the original successful-page usage, timing and budget
crossings. A process interruption cannot reset the budget. Resumable runs stop
before a pending request when accumulated usage has reached a configured cap;
saved responses and completed pages can still be recovered at that cap. Under
`max_tokens` or `max_usd`, a page whose adapter (unless it declares `local`) did
not report that unit also stops the run before the next request, with an ERROR
`budget_exceeded` line in `run.log`.

A raw file written before completion is checked against the saved response.
A valid saved response can be published after interruption. Raw output without
a valid response does not establish success. A completion record that is
missing or disagrees with its output blocks recovery rather than silently
re-extracting or replacing the record.

## Failure boundary

Resumable mode requires zero automatic retries and stop-on-error policy.
`started` is persisted before the adapter call, so even an interruption just
before invocation is conservatively unknown. Once a provider might have
received a request, a missing response is not evidence that nothing happened.
No automatic possibly charged retry or provider-side exactly-once guarantee
is made.

Keep an unknown or failed run, and check with the provider or adapter
operator before deliberately starting new work. There is no force-retry,
outcome-reconciliation or budget-override flag. Adapter-controlled error
messages and stdout/stderr are not retained. A successful later request does
not establish the cause of an earlier failure.

## Compatibility and limits

- Only an original run (not a rerun) started with `--resumable` can recover.
  Dry runs, runs started without `--resumable` and reruns cannot.
- Resume retains the run id and generation; `run.adapter_order` continues to
  select one adapter per generation. It is not a per-page fallback list.
- Resume finishes interrupted work; it does not re-extract pages whose output
  is poor. Use the review queue and `pageledger rerun` for that.
- The frozen config and code must remain compatible. Resume cannot account
  for unreported provider state, undeclared adapter dependencies or hidden
  adapter retry loops.
- Recovery records are operational history, separate from the files included
  in a bundle. A bundle transports the finalized run artifacts and its ordinary replay
  behavior, not the live recovery journal.
- The checks detect inconsistent records, not a complete history rewritten on
  purpose. Advisory locks coordinate cooperating recovery writers; they
  do not prevent unrelated tools from editing files or remote execution.
- Input image evidence follows [`image-evidence-spec.md`](image-evidence-spec.md).
  Recovery validates provenance and byte identity; it does not certify OCR
  accuracy or storage custody.

## Verification evidence

Focused recovery tests cover process termination, saved-response reuse,
unknown outcomes, altered or missing evidence, budgets, imported routes,
concurrent writers and finalized alignment. A separate local acceptance check
sent one synthetic page to an image model, terminated after response
persistence and again after page completion, then resumed to a verified final
run without another model request. This establishes the tested recovery
control flow. It is not a provider accuracy comparison, proof of hidden
provider execution counts, or physical power-loss certification.
