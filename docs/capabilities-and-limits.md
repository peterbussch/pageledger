# Capabilities and limits

This page lists supported workflows, adapters you supply, and limits on what
the recorded files can establish. See the [glossary](glossary.md) for terms
used across the reference.

## Supported workflows

| Task | Built-in support | What remains your responsibility |
|---|---|---|
| Extract pages | `text`, `pdf_text`, `pdf_ocr`, `rapidocr`, `indra`, `vision` and `alto` (a library's ALTO OCR); custom adapters use the adapter protocol. | Select the extractor, configure it, and judge its output. |
| Route pages | `classify` assigns structural types and writes a route map and text-free sidecar. | Review decisions; domain labels require a classifier hook. |
| Process a document | `process` manages local text, OCR and optional image stages with shared limits and retained attempts. | Without a config the job uses Tesseract in English (no OCR for a text file); for anything else, write the config (`init` starts one) and supply adapter code and credentials where needed. |
| Review and export | Job reports, source-bound review receipts, review sheets and verified `txt`, `md`, `jsonl`, or `tei` exports. | A human makes and records review decisions. |
| Align structured output | Schema alignment supports `markdown_table`, `json`, and `csv` output. | Produce structured output and declare columns/checks. Plain text is not aligned. |
| Compare or replay | `compare` reports page differences; bundles and replay check transport and recorded identities. | Comparison is conditional; replay does not reproduce external services or certify accuracy. |

## Built in and tested

### Extract pages

| Supported | What to rely on | Limit |
|---|---|---|
| `run` with `text`, `pdf_text`, `pdf_ocr`, `rapidocr`, `indra`, `vision` or `alto`; custom adapters follow the adapter protocol. | Page-level attempts and recorded source, extractor, quality and cost details. `--pages` preserves source page numbers. | `pdf_text` reads a text layer; `pdf_ocr` needs locally installed Poppler and Tesseract. Quality signals do not establish accuracy. See [PDF first run](pdf-ocr-first-run.md) and [quality warnings](provenance-spec.md#warning-taxonomy). |
| Page images: a JPEG or PNG file is a one-page document, and a folder of them one document in natural order of file name. | Each image is hashed and the source's identity is a hash of the page list, so `verify` names an image that changed, went missing or was added. The engines read a PDF carrier that holds the images' own bytes. | JPEG and PNG only; TIFF and JPEG 2000 must be converted first. See [a folder of page scans](process-a-collection.md#page-images). |
| Built-in adapter defaults, `adapter_options`, `--adapter-path`, and dry-run planning. | Defaults are recorded; dry runs do not call extractors. | Only explicitly supplied configuration is read. See [CLI](cli.md), [adapter protocol](adapter-protocol.md), and [OCR options](ocr-options.md). |
| Page budgets, retries and optional continue-on-error. | Page, token and dollar limits; under a token or dollar limit, a run stops before the next request when a paid adapter did not report what the last page used (`run.budget.unknown_usage`). Failed or unattempted pages can enter rerun work. | Cost may be unknown or estimated, not provider-billed spend. See [plan time and cost](plan-time-and-cost.md) and [warnings](warnings.md). |
| `alto`: a library's ALTO OCR, one file per page, as a page's text layer. | Text from word boxes in column order (a Hebrew or Arabic-script row is written from its right-hand end), word confidences (the page's confidence only when every word is scored; `unscored_count` says how many were not), its word boxes as the reading's layout (for tiling), and the file's name, SHA-256 and declared software in the provenance. In a job it is an inherited OCR layer: the page is read again by local OCR. A missing or unusable file gives an empty reading with `alto_missing` or `alto_invalid`; boxes that do not fit the page give `alto_geometry_mismatch`. Files are found by page number (`{page:04d}.xml`) or, for page images, by the image's own name (`{stem}.xml`); `{page}` is refused for page images whose names carry numbers that are not their page numbers. | Only boxes that misfit the page's shape or edges are caught here; a box placed wrongly inside the page is caught only when tiling compares the words with the job's OCR (`alto_layout_rejected`). Verification does not re-read the ALTO file. `{page}` cannot tell that page images were renumbered after a page was dropped. One page per file; no hOCR or PAGE XML; not used as the contest witness; not found from IIIF manifests. See [the recipe](engine-recipes.md#alto-from-a-library-any-platform-no-engine). |
| Text-quality warnings, OCR confidence, historical-orthography signals and grades. | Diagnostics identify some risks and can guide review. RapidOCR warns when rows mode joins several page columns; choose `reading_order: columns` for such pages. | They are not calibrated accuracy measures. See [warnings](warnings.md) and [multilingual OCR](multilingual-ocr.md). |

### Route pages

| Supported | What to rely on | Limit |
|---|---|---|
| `classify` followed by `run --routes`; built-in structural types or a user classifier hook. | Route maps can be reviewed before extraction and are checked against the source and configured actions. | Built-in labels are structural, not semantic; probe mode has no run budget or cost ledger. See [classifier](classifier.md). |

### Process a document

`process` manages configured local-text, OCR and optional image stages, shared
limits, retained attempts and review holds. It keeps the attempts available for
inspection; completion does not mean that the text is accurate or reviewed.
Its report accounts for configured stages that read no pages, and startup notes
when the configured ladder could exceed the attempt limit. See
[document processing](processing-spec.md) for stages and limits.

Pages climb on warning holds and, when configured, on a lexicon's judgement
(`rough`: the Russian pymorphy3 dictionary, or a plain word list you supply for
any language), engine disagreement or every page (`always`). A general word list
judges prose; on telephone directories, where names and abbreviations are most
of the words, it does not separate good readings from bad. With
`processing.contest`, a model's reading is compared word by word with the
literal OCR reading; rules settle look-alike letters and listed glyph confusions,
and `pageledger adjudicate` settles the rest against the page image through
packets an agent or a person answers, optionally only the spans near named
terms. Settled pages are `adjudicated_text`, kept apart from `reviewed_text`.
Contest compares words, not punctuation or the order of words that moved
together; its glyph pairs cover RapidOCR's Cyrillic model (`ru-print-0.1`,
`ru-print-0.2`, `ru-print-0.3`) and its English model (`latin-print-0.1`) only.
`ru-print-0.3` and `latin-print-0.1` keep accents and other combining marks
inside words and rejoin a word hyphenated at a line end in any script; the
older Cyrillic sets keep their spans exactly, so old jobs rebuild as before. On the
English directory pages measured the Latin rules settled 7% of spans, leaving
numbers and split exchange names open; an adjudicator can be wrong, which is why it should
come from another model family than the reader. See
[contest](processing-spec.md#contest-a-models-reading).

With `processing.tiling`, a dense page is read by `vision` in tiles cut along
the whitespace of the job's OCR layout (`rapidocr`) or of an ALTO file: one
image and one request per tile, bounded by `limits.max_image_requests`. The
plan, every tile image and where each tile's text lies are kept and checked by
`verify`, and contest compares the reading with the OCR regrouped in tile
order. Tiles follow a layout only (no blind grid), every tile of a page is read
and a retried page is read again whole, the model gets the stage's prompt
without the entry heading a tile continues, the OCR still reads the whole page,
column order assumes left-to-right print, only the `image` stage is read in
tiles (not `local_image` or `second_opinion`), and `vision` is the only built-in
adapter that reads tiles. An engine comparison outside contest compares a tiled
reading with the OCR in each reading's own order. See
[Read dense pages in tiles](processing-spec.md#read-dense-pages-in-tiles).

### Review and export

| Supported | What to rely on | Limit |
|---|---|---|
| Job reports, human review receipts, review sheets, corrections of a page's text, `verify`, and verified `txt`, `md`, `jsonl`, or `tei` exports. | A receipt binds a human decision to the page and selected output; a person's corrected text is kept as a new reading bound to the reading it was made from, which stays unchanged; exports preserve page boundaries and review state, mark corrected text, and leave out the machine text of a page a person recorded as blank, an illustration, handwriting, unreadable or a source defect. A job verifies, exports and can be reviewed after its directory is moved or copied, and records changes made away from where it was written. | A person makes the review decision. Verification and export do not certify transcription accuracy. See [review](processing-spec.md#review-in-a-spreadsheet), [report and receipt](document-report-spec.md), and [export](export.md). |
| A static HTML review view (`review --out`): each page's image beside its selected text, other readings compared word by word, open contested spans marked, a text box to correct each page, and decisions downloaded as `review.json` or, without corrections, as a review sheet. | The view embeds the rows and binding `review --sheet` writes, so `review --apply` checks its decisions like any sheet's. | A rendering, not evidence: decisions and corrections count only once `review --apply` applies them. The word changes it marks are a guide; `review --apply` counts them again. A reading a browser text box cannot hold exactly, or one holding control or text-direction characters, is corrected through a file instead; soft hyphens and zero-width spaces stay editable and are counted on the page. Readings of more than about 5,000 words each are shown in full but not compared word by word. Page images are rendered with Poppler's `pdftoppm`, for PDFs and for page images alike; without it, a view of page images links to each image instead. Decisions in progress stay in one browser's storage, where other HTML files opened from disk in the same browser may be able to read them (Chrome treats such files as one site); apply or clear them on a shared machine. See [review beside the page image](processing-spec.md#review-beside-the-page-image). |

### Align structured output

Schema alignment maps `markdown_table`, `json`, or `csv` output to declared
columns and checks. It records failed coercions and checks rather than silently
correcting them. Plain text is not aligned. See [normalized records](normalized-spec.md)
and [CLI alignment](cli.md#align).

### Compare or replay

| Supported | What to rely on | Limit |
|---|---|---|
| `compare`, verified bundles and replay. | Comparisons show changes; replay records the locally available extractor and compares output bytes. | Directional comparisons require matching identities. Replay does not recreate external services or certify accuracy. See [comparison](cli.md#compare) and [the replay boundary](#verified-replay-boundary). |

### Recover interrupted work

`run --resumable` and `pageledger resume` recover an interrupted run from its
saved outcomes. A request with no saved outcome is not retried; it is reported
as `outcome_unknown`. See [checkpoint specification](checkpoint-spec.md).

### Fetch page images from IIIF

| Supported | What to rely on | Limit |
|---|---|---|
| `fetch` for Presentation API 2 and 3 manifests and Image API 2 and 3 services. | A snapshot folder of page JPEGs at native size or the largest the server allows, with a record binding each file's hash to its URLs; `--resume` checks what is there and fetches only what is missing. A URL carrying a key, token or password in its query is refused, and such values in a URL a server redirects to are recorded as `redacted`. `run` and `process` read the snapshot as a folder of page images, and the job records the fetch record's hash, URL, status and each page's canvas. | No authentication, JPEG only, whole images only (no regions), no ALTO or other OCR discovered from the manifest. Only the host you name may be on your own network; a service on another local host is refused. Under an https URL, `http://` services are fetched over https. The snapshot must be kept for its record to mean anything. See [the IIIF how-to](iiif.md#limits). |

## Adapter-supported, user-supplied

- OCRmyPDF preprocessing, or any external engine wrapped as a custom
  adapter.
- Cloud OCR/VLM adapters. You provide API keys, adapter code, and pricing.
- Local document-conversion engines (Docling, Marker, Surya) through custom
  adapters.
- Local-LLM cleanup of OCR output (see
  [`examples/local_llm_cleanup_adapter.py`](../examples/local_llm_cleanup_adapter.py)
  and
  [`examples/ollama_cleanup_adapter.py`](../examples/ollama_cleanup_adapter.py)).
- PDF page counting for custom adapters that expose `page_count(source)`.
- Domain-specific page taxonomies through a classifier hook. Core supplies the
  structural signals and route-map process, while the project supplies the
  semantic decision.

## Verified replay boundary

Verified replay checks a bundle's files and compares a run made with the
locally available adapter. It does not install or recreate the original
environment. Its limits are:

- Bundle hashes show that files agree with the bundle's recorded hashes. They
  do not establish who made the bundle or whether it is authentic.
- A reproducibility profile covers PageLedger's recorded details and materials
  declared by the adapter. It may omit dependencies, and does not establish
  that the listed materials are authentic.
- Replay does not isolate network access, credentials or other external effects.
  Credentials are not bundled, cloud identity is not established, and external
  services may change.
- File checks happen as files are read. They do not prevent another process
  changing files during the check.
- `exact` means the replay produced the same bytes as the original on every
  page. When `raw.equal` is 0, no page produced any output (every page was
  skipped, for example), so `exact` shows nothing about the engine.
- Replay startup does not process editable-install `.pth` hooks. A custom
  adapter, installed or not, runs only from the folder given with
  `--adapter-path`; for an adapter installed with pip that is its own package
  folder inside site-packages, never site-packages itself.
- Replay runs code a bundle names only from a folder you give with
  `--adapter-path`, and sends pages to a model server off this machine only if
  you name it with `--trust-endpoint`; see
  [jobs, runs and bundles you receive](share-and-cite.md#jobs-runs-and-bundles-you-receive).
- A bundle replays exactly only on a machine whose reproducibility profile
  matches the one recorded, down to the operating system's release and Python's
  patch version, so an OS point update or a Python bug-fix release makes replay
  refuse with `incompatible_environment`.
- The profile hashes the `tesseract` found on PATH, which may be a wrapper
  script, and not the Tesseract libraries behind it, so an engine library
  update can leave the recorded identity unchanged.

Replay checks the locally available adapter identity and rejects changed
baseline, source, route, config, profile or inventory files. Cloud adapters,
adapters not declared deterministic, and deterministic local adapters that
record no reproducibility profile (`alto`, `rapidocr`, `indra`) always get
`evidence_compared`: the
outputs were compared, but identical bytes were not expected. No outcome is a
claim about accuracy. PageLedger does not perform licensing, privacy or legal
review. [Verified replay](design.md#verified-replay) in the design notes shows
the commands.

## Known limits

### Inputs and routing

- `pdf_text` reads existing text layers. It does not OCR. For scanned PDFs
  use `pdf_ocr` or wrap a stronger engine as a custom adapter.
- `pdf_ocr` needs Poppler and Tesseract installed. PageLedger never
  installs OCR engines; it fails with an install hint when they are
  missing, and refuses to start when `run.adapter_options.lang` names a
  language pack that is not installed. OCR quality is Tesseract's, at the
  DPI and language you configure.
- Encrypted PDFs are read when they open without a password, which covers
  files that only restrict printing or copying. `pageledger[pdf]` includes
  the `cryptography` package that pypdf needs for AES. PageLedger does not
  take passwords: a file that needs one, or that uses a non-standard
  encryption handler such as an Internet Archive lending copy, stops the run
  before any page with `unsupported_encryption`. A damaged file stops it with
  `malformed_pdf`; PageLedger never repairs a source. One unreadable file
  stops the whole run, so remove it from the inputs or run it on its own.
- The built-in classifier is structural, not semantic. It has no image model,
  language model, document-domain labels, or region-level routing. Domain types
  require a project hook.
- Classifier confidences are fixed, uncalibrated scores. They rank the
  built-in rule outcomes but are not probabilities, and they are not directly
  comparable with a hook's confidence scale.
- Table classification uses structured-result format, pipe density, or the
  combination of column spacing and digit density. The
  `table_column_line_ratio: 0.015` default recovered six known OCR table
  spreads in a small census test. This is not broad accuracy testing; layout
  loss and digit-heavy prose can still produce false negatives or positives.
- An empty `pdf_text` probe cannot distinguish a visually blank PDF page from
  an image-only page. It emits `unknown` with null confidence and routes to
  review. An OCR or text probe can emit `blank`, but that remains a text-output
  judgment rather than proof about page pixels.
- `classify` probe mode has no retry, budget enforcement, cost ledger, or run
  directory. A `pdf_ocr` probe still spends OCR time per page. Probe failures
  become `unknown`/`review`; classifier-hook failures abort the command.
- `classify --from-run` accepts only a full-coverage, non-dry-run original run.
  Missing retained data for an individual page becomes `unknown`/`review`;
  reruns and `--pages` partial runs are rejected
  rather than emitting an incomplete map.
- A custom classification probe and the later run adapter may count pages
  differently. `run --routes` fails its complete-coverage check in that case;
  PageLedger does not renumber or reconcile the map silently.

### Page images

- Only JPEG and PNG are read. TIFF, JPEG 2000, GIF, BMP, WebP and HEIC are
  refused with `unsupported_image`; convert them losslessly to PNG, and the
  converted files become the recorded source. So are a 12-bit, lossless or
  arithmetic-coded JPEG, an interlaced PNG, a palette PNG with partial
  transparency or with transparent colours that are not consecutive palette
  entries, and an image stored mirrored (EXIF orientations 2, 4, 5 and 7).
- A folder is read at its top level only, as one document. Pages follow the
  file names, so the names must sort into page order; PageLedger does not read
  page numbers from the images or from any metadata file.
- Page size comes from the density an image declares. An image that declares a
  wrong density is sized wrongly, and `pdf_ocr`, which renders at a DPI, renders
  it at the wrong scale; the engines that render to a pixel size are not
  affected. An image that declares none is taken as 300 pixels per inch.
- ICC colour profiles and PNG gamma are not carried into the carrier, so
  colours may render slightly differently from a colour-managed viewer. A PNG
  with an alpha channel is decompressed in memory to split off its
  transparency, so it costs memory in proportion to its pixels.
- An image larger than 400,000,000 pixels, the largest render
  `max_render_pixels` allows, or a file larger than 1 GiB, is refused with
  `unsupported_image`: split it into pages or scale it down first. `fetch`
  refuses such an image too. A PNG with an alpha channel whose decompressed rows
  would exceed 512 MiB (about 130 million pixels at 8 bits a channel) is refused
  with the command that removes the alpha channel; one whose data is longer or
  shorter than its declared size is refused with `malformed_image`.
- `classify` refuses page images, which have no text layer to probe; run an
  OCR engine and classify that run with `--from-run`. `bundle`, and so
  `replay`, refuse runs of page images.
- The [source index](checkpoint-spec.md#moved-source-files) finds a moved folder
  by its source identity, the manifest hash in the run manifest, not by the
  hash of any one file.
- `render_upsampled` compares a render with the page's source image. For a PDF
  page PageLedger knows that image only when the page's largest image has the
  page's proportions and the `pdf` extra is installed; otherwise it records
  nothing and raises no warning. It does not check how large the image is drawn,
  so a born-digital page whose only image is small but happens to have the
  page's proportions (an 85 by 110 pixel picture on a Letter page) is warned
  about as if it were a low-resolution scan.
- A folder is numbered by position, so a page's number in a job is not always
  the number in its file name: after `fetch --pages "1-8,81"`, `0081.jpg`
  is page 9. Reports, transcripts and the review view show both, as
  `9 (0081.jpg)`.
- A [IIIF snapshot](iiif.md#process-the-snapshot) is read as a folder of page
  images only while its `iiif-fetch.json` lists exactly the folder's images
  with their hashes. Its record is context: the job keeps the record's hash, URL,
  status and each page's canvas, but the source's identity is the images alone.
  Images a later `fetch --resume` adds leave the job verifiable and
  exportable, reviewable and adjudicable, with a warning, but it cannot be
  resumed on the grown folder; start a new job for the added pages.

### Extraction quality and review

- Quality signals are diagnostic, not calibrated. `quality.jsonl` records
  per-page details a human should weigh, not accuracy scores. Shape-based
  heuristics cannot detect word-level misrecognition ("matericl" for
  "material"); Tesseract's own word confidence (`low_confidence`) is the
  closest built-in signal, and it reflects the engine's opinion of
  itself, not ground truth.
- Output-integrity signals are deliberately conservative heuristics. A marker
  or large rerun expansion queues review; it does not prove that an adapter
  hallucinated, and absence of a warning does not prove faithful output.
- Grades are deterministic summaries of the quality signals and, for
  structured output, the schema checks. They do not measure accuracy. Every
  warning counts the same: one warning of any kind, a benign note or a
  repetition loop, grades a page B, two C, three or more D. On the schema
  axis, a required column counts as present when its header matches, so a
  table whose required cells are all empty or fail to convert can still grade
  A, or B when coercion errors cap it.
  Confidence is uncalibrated across engines, versions, models and prompts, so
  an `A` from one extractor and a `B` from another cannot be ranked. Two
  grades are comparable only when the extractor, PageLedger version, grading
  policy, grade basis and, for schema-checked grades, the schema all match. A
  grade from an adapter that reports no confidence rests on warning counts
  alone. The `(signals)` or `(schema)` label says which basis a grade has.
- Schema alignment consumes structured output only. `pdf_ocr` and other
  plain-text adapters grade on signals alone; producing tables is the
  adapter's job (see
  [`examples/tesseract_tsv_table_adapter.py`](../examples/tesseract_tsv_table_adapter.py)
  for a deliberately naive demonstration).
- A text layer in the wrong script throughout, such as Latin-letter OCR of a
  Cyrillic book, raises no warning: its words are consistent, just wrong.
  Compare a few pages with the images when a collection's language is known.
- An earlier OCR in a PDF's text layer is recognised by its font
  (`GlyphLessFont`), by text drawn invisibly or painted under an opaque image
  that covers the page, or by OCR software named as the PDF's producer on such
  a page. A book re-typeset from OCR in ordinary fonts, with no scan behind
  the text, is not recognised, and its slips pass as typeset text.
- One OCR engine's reading of an image-only scan is held only for a warning of
  its own. Misread words that the engine was fairly sure of pass: in the
  2026-11 dogfood, garbled italic surnames in a 1917 directory (24.8% of words
  under confidence 60, against a threshold of 25%), and two-page spreads
  photographed with a phone, read at confidence 0.85 to 0.94 with line ends
  cut and, on one page, the two pages' lines interleaved. A `second_ocr` stage
  has such a reading checked by a second engine. PageLedger does not detect
  spreads automatically. A document job can split them when
  `processing.spread_split` is configured; the midline rule can be wrong for a
  fold-out, so use `keep_whole` for pages that must stay intact.
- When a scan's earlier OCR layer carries a warning of its own (for example words run
  together or split apart, or labels without values), a job written by 0.9 holds
  the page until a second clean reading agrees with the selected one, even when
  the selected OCR carries no warning. With one OCR engine nothing settles it:
  three of four sampled pages of an 1877 English book scanned by the Internet
  Archive were held this way. Compared with their images, the hold was earned
  on two (the OCR had misread dates or terms the layer had right); the third
  had three slips in 411 words. Add a `second_ocr` stage, or accept the pages in
  review; see [hold policy 0.9](processing-spec.md#hold-policy-09).
- The pre-reform letter rule of [hold policy 0.9](processing-spec.md#hold-policy-09)
  needs a reading that kept ѣ to compare with; a scan read once by a model
  that cannot write ѣ is caught only when it writes a capital Ъ or Ь inside
  words (`capital_sign_in_word`). `split_words` and `capital_sign_in_word`
  judge Cyrillic text only.
- Born-digital text layers carry their own defects. Mid-word space
  artifacts («С анкционная» for «Санкционная») pass every shape heuristic;
  they come from the source PDF, not from extraction. A typeset layer held only
  for a few stray characters (`foreign_script_characters`,
  `private_use_characters`) stays the selected text in jobs written by 0.9, and
  the page stays held for a person; jobs written by 0.8 and earlier selected the
  OCR reading instead, and rebuild that way.
- Struck-through or overstamped text (e.g. classification portion
  markings on declassified documents) is silently dropped or garbled by
  OCR without any warning firing. Dropped text is invisible to shape
  heuristics; if portion markings are citable metadata in your workflow,
  verify them against the page images.
- Quality-warning pages land in `audit.json → review_queue` with reason
  `quality_warning`. Dry-run review entries use route-based reasons.
- `run` without `--routes` still sends every page to the configured
  `default_action` (`review` in dry-run mode). Classification is an explicit
  `classify` then `run --routes` workflow so the map can be reviewed.
- A model's reading that a literal engine confirms word for word becomes
  `adjudicated_text` with no person reading it. Both engines can miss the same
  word; contest finds only where they differ.
- Adapter escalation chains advance only when the user runs `pageledger rerun`.
  They do not automatically call every adapter in one run, merge parent and
  child output, or remove unresolved pages from human review.
- Reruns re-extract listed pages; they do not merge results. Combining
  parent and rerun outputs into one corpus is the project's decision, and
  `pageledger compare` shows per-page differences for making it.
- `alto`, RapidOCR's `rows` order and tiled readings write a Hebrew or
  Arabic-script row from its right-hand end, and the reading's engine
  description says how many rows were read that way. Columns are still taken
  left to right, so a right-to-left page in several columns reads its columns
  in the wrong order. RapidOCR gives no cell order, so a right-to-left row
  whose first detected line opens with a Latin word is still written left to
  right.
- PageLedger does not make OCR or VLM output correct. It cannot calibrate
  confidence across unrelated extractors, guarantee accuracy, or make a
  mixed-script, tabular, or handwritten collection work without explicit
  adapter and schema configuration. Its job is narrower:
  preserve enough information that a researcher can see what ran, what
  failed, what is uncertain, and what should be reviewed or rerun.

### Replay and custody

- Replay and bundle limits are described in the
  [verified replay boundary](#verified-replay-boundary).
- A run recorded before PageLedger hashed raw output stays readable, but it
  cannot pass `verify`, so it cannot be bundled or replayed. See
  [verification](artifacts.md#verification).
- `verify` derives a run's normalized records, grades and audit queues again
  and compares them, holding a run to the rules of the PageLedger version its
  manifest records. That version is not itself hashed, so someone who rewrites
  it to an earlier release and edits a normalized page gets only the warning
  `derived_evidence_differs`.
- `verify` does not derive a run's text-quality warnings (shape, repetition,
  language, model remarks) again from the text; it checks them against what
  the engine reported, and the grade and queues against them.
- Source custody, licensing, privacy and legal review remain with the project.
- A job resumes only in the directory it was written in; move it
  back there to resume it. Verifying, exporting and reviewing work anywhere.
  See [share and cite](share-and-cite.md#deposit-a-job).
- `verify` checks a job's source only when it can reach it: without the source
  (or a source index entry for it) it passes with warning `source_missing`, as
  it does for a run. The job's own evidence is checked either way.
  `review --apply` and `adjudicate --decisions` work without the source too,
  with the same warning; `resume` needs it.
- A born-digital PDF page whose text lies under an opaque page-sized image, or
  one made in an OCR program's PDF editor over a page-sized picture, is taken
  for an earlier OCR layer (`text_under_image` or `producer`). When the job's
  OCR agrees with it, the OCR reading is selected and the page is not held,
  though the text layer was exact. A see-through watermark does not do this.

### Network

- `fetch` refuses a host on your own network unless it is the one you named,
  but it checks the address when it looks the name up and the connection looks
  it up again, so a host whose name changes its answer in between is not
  caught.
- `fetch` and the `vision` adapter stop a response whose body arrives too
  slowly, but a server that sends its status line and headers slowly is bounded
  only by the per-read socket timeout.

## Tested scale and documents

PageLedger has been exercised locally on:

- 5,000 synthetic text pages (2.4 s, ~2,100 pages/sec, artifact counts
  verified: raw files = provenance lines = quality lines = pages).
- A 107-page declassified government scan (JFK Assassination Records
  Collection), OCR'd at 1.25 s/page, with a three-tier escalation
  validated on top: free local Tesseract, free local-LLM cleanup, paid
  cloud VLM. Walkthrough:
  [`examples/jfk-scanned-archive.md`](examples/jfk-scanned-archive.md).
- A modern 259-page born-digital Russian report and an 1850 Russian
  military-statistical review (178-page image-only scan, pre-reform
  orthography). Walkthrough: [`multilingual-ocr.md`](multilingual-ocr.md).
- A 72-page born-digital PDF via `pageledger[pdf]`.
- 74 pages of 20 research PDFs (historical Russian print, directories,
  gazettes, scholarship), each classed against its scan, which set
  [hold policy 0.9](processing-spec.md#measured-on-the-74-dogfood-pages):
  pages left wrong and not held fell from 28 under 0.8 to 8, and no right page
  was held. The 12 right pages are all born-digital, so no right OCR page was
  in the sample. This is a measurement on those pages, not an accuracy figure.
- 54 column tiles of a 1934 telephone directory, read by a model and by
  RapidOCR's English model. The `latin-print-0.1` contest rules were chosen on
  these same tiles, so this is not an independent test: they settled 81 of
  1,118 spans, and the 8 settlements checked against a transcription or the
  image were right. See [contest](processing-spec.md#contest-a-models-reading).
- The structural classifier was checked against retained OCR from five
  sampled pages of a 1916 Bessarabia address-calendar and seven sampled 1939
  census spreads. That pass tuned the column-line threshold; it supports the
  default, not a general benchmark.

These historical checks describe the tested documents and workloads. They
are not benchmarks of every current workflow; see [performance](maintainers/performance.md)
for the measured serialization improvement and its limits. Stress
tests are marked `@pytest.mark.stress` and skipped in default CI:

```bash
python -m pytest tests/pageledger/ -m stress
```
