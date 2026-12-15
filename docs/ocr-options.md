# OCR and VLM options

PageLedger is provider-agnostic. It records page routing, adapter metadata,
provenance, quality signals, usage, cost rollups, and failure evidence. The OCR
or VLM engine is a pluggable choice made by the user.

The examples below show local, hosted, and mixed extraction paths.

## Decision matrix

| Tier | Example path | Runs local | Typical cost | Good fit | PageLedger integration |
|---|---|---:|---|---|---|
| Born-digital PDF | `pdf_text` | yes | free | PDFs with a real embedded text layer | Built-in adapter via `pageledger[pdf]`. |
| Scanned PDF, plain text | `pdf_ocr` (Tesseract) | yes | free, plus compute | Image-only or noisy-layer scans where plain text is enough | Built-in adapter; needs poppler + Tesseract installed. `dpi`, `lang` and `max_render_pixels` via `run.adapter_options`. |
| Scanned PDF, CPU OCR | `rapidocr` (RapidOCR, PP-OCRv5) | yes | free, plus compute | Printed scans, including Cyrillic with pre-reform letters, where Tesseract is weak | Built-in adapter via `pageledger[rapidocr]`; needs Poppler and a PP-OCRv5 recognizer. See [engine recipes](engine-recipes.md). |
| Scanned PDF, CPU OCR with layout | `indra` (Indra OCR) | yes | free, plus compute; weights licence limits commercial use | Fast first reading of printed scans in 80+ languages, tilted or sideways pages, broken font maps; reading order; its layout blocks are kept in the reading's details, not offered for tiling | Built-in adapter via `pageledger[indra]`. Weak on degraded typescript and handwriting. See [engine recipes](engine-recipes.md#indra-ocr-macos-and-linux-cpu). |
| Library OCR published as ALTO | `alto` | yes | free | Scans a library has already read, such as Library of Congress items and newspapers; one more witness beside your own OCR | Built-in adapter; reads one ALTO file per page from a folder and needs Poppler's `pdfinfo`. See [engine recipes](engine-recipes.md#alto-from-a-library-any-platform-no-engine). |
| Scanned PDF, read by a vision model | `vision` | yes, or hosted | free locally, plus compute; provider rates when hosted | Tables, mixed scripts and damaged print that Tesseract misreads; every page needs review | Built-in adapter; needs Poppler and an OpenAI-compatible endpoint. See [Read pages with a vision model](vision-adapter.md). |
| Baseline OCR preprocessing | OCRmyPDF + Tesseract | yes | free, plus compute | Producing a searchable PDF for other tools too | External preprocessing, then `pdf_text`. |
| Local-LLM cleanup | Tesseract + local model (mlx_lm, llama.cpp, Ollama) | yes | free, plus compute | Fixing character-level OCR errors without sending pages anywhere | Custom adapter; see [`local_llm_cleanup_adapter.py`](../examples/local_llm_cleanup_adapter.py) or [`ollama_cleanup_adapter.py`](../examples/ollama_cleanup_adapter.py). `rerun` handles flagged pages only. |
| Local document conversion | Docling | yes | free/open, plus compute | PDF/document conversion with layout-aware output | Functional machine-level example in [`docling_adapter.py`](../examples/docling_adapter.py), returning page-level Markdown. |
| Markdown/JSON extraction | Marker | yes | free/open, plus compute | Markdown, JSON, tables, equations, forms, images | Custom adapter returning Markdown or JSON. |
| Local OCR/layout/tables | Surya | yes | free/open, often heavier compute | OCR, reading order, layout, table recognition | Custom adapter with `capabilities=("ocr", "layout", "tables", "local")`. |
| Cloud OCR/document AI | User-chosen provider | no | provider-defined | Managed OCR, forms, tables, enterprise pipelines | Custom adapter with redacted env checks and configured pricing. |
| Hybrid | Local first, cloud only for weak pages | mixed | controlled | Large collections with a small hard subset | Use `quality.jsonl` and review queues to decide reruns. |

## Recommended workflow

1. Run `pageledger doctor` to see local commands, optional packages, PATH, and
   redacted cloud environment status.
2. Use `pdf_text` for born-digital PDFs.
3. Use `pdf_ocr` for scans when plain text is enough.
4. Use Docling, Marker, or Surya through a custom adapter when layout, tables,
   Markdown, or richer JSON matter.
5. Use the [`vision` adapter](vision-adapter.md) with a local or hosted model
   when Tesseract's reading is weak, as it often is on historical print; the
   [engine recipes](engine-recipes.md) compare the models measured. Every
   reading it makes needs review, and a hosted model sends the pages off the
   machine.
6. Inspect `quality.jsonl`, `provenance.jsonl`, `run.log`, and `cost.json`
   before deciding whether to rerun pages with a stronger adapter.

For automatic local-text/OCR stages with optional bounded image escalation,
use [document processing jobs](processing-spec.md). Use separate `run` and
`rerun` commands when you want to choose each generation's adapter yourself.

New runs record the concrete built-in backend identity in per-page provenance:
`pdf_text` includes the installed pypdf version; `pdf_ocr` includes Tesseract,
Poppler/pdftoppm, DPI, and language. A custom OCR/VLM adapter should put the
equivalent model/revision and material runtime settings in `ExtractionResult.model`.

### Page size and rendering

`dpi` is the number of pixels per inch at which a page is rendered for OCR.
Begin around 300 DPI for ordinary print, then compare a sample at a lower or
higher resolution when the type is small, faint or unusually detailed, using
the same pages each time. A higher DPI can make small type more legible, but
costs time and memory and does not restore detail the scan lacks.

`pdf_ocr` checks each page's size before rendering it, because scanned PDFs
often declare page sizes that have little to do with the paper.

- **Too large.** An Internet Archive scan of a 1911 memorial book declares
  pages 1.75 by 2.47 metres, about 600 megapixels each at 300 DPI. When a page
  would exceed `max_render_pixels` (60,000,000 by default; an A2 sheet at 300
  DPI is about 35 million), it is rendered at the highest DPI that fits. Its
  quality line gets the warning `render_dpi_capped`, and its `model` string
  records both values, for example `dpi=94 (requested 300)`. A page that would
  need less than 72 DPI stops the run with `render_limit`; raise
  `max_render_pixels` or split the page.
- **Too small.** An 1872 volume declares 18 by 29 mm pages holding scans about
  440 pixels wide. At 300 DPI such a page renders about 217 pixels wide, half
  the scan's own resolution. When pypdf is installed and a page's declared long
  side is under 4 inches (1,200 pixels at 300 DPI), `pdf_ocr` reads the pixel
  size of its embedded images, without decoding them, and renders at the
  largest image's own resolution instead, up to 1200 DPI. The `model`
  string records the reason, for example `dpi=621 (requested 300, native image)`.
  The pixel cap still applies afterwards. Pages already declared at normal paper
  sizes keep the requested DPI even when their embedded scans are 360 or 600 DPI.

Born-digital pages, pages without images, and installations without pypdf keep
the requested DPI.

A page image (see [a folder of page scans](process-a-collection.md#page-images))
is sized by the density it declares, so `pdf_ocr` renders it at the higher of
`dpi` and that density, without needing pypdf. To fit `max_render_pixels` it
may go below 72 DPI, down to half the image's own density, before it stops
with `render_limit`. Rendering well above the image's own pixels adds the
warning `render_upsampled`.

### Docling: standard first, VLM selectively

Install the heavy Docling stack as a machine tool, not in PageLedger core:

```bash
uv tool install docling
```

In standard mode the example runs Docling once per source document and caches
its structured result, because loading the standard models once per page is
prohibitively expensive. In VLM mode it passes a one-page range for each page
PageLedger actually requests; this makes selective reruns possible without
converting the entire source. Start with `pipeline: standard` for local OCR,
layout, and tables. Escalate selected difficult pages with `pipeline: vlm` and
the tested local preset (`smoldocling`). Remote services
and external plugins remain disabled. Both lanes are uncalibrated extractors:
inspect PageLedger's warnings and the rendered source rather than assuming that
richer layout output is automatically more accurate. The VLM lane always emits
`docling_vlm_uncalibrated`, so plausible-looking generative OCR cannot silently
receive a no-review A grade from shape signals alone.

Standard mode supports `transcribe_text` and `extract_table`; only VLM mode
supports `vlm_table`. The example rejects non-null route prompts because it
does not pass them to Docling.

For a worked example of steps 2–3 and the rerun loop on a scanned
document, see [the archive walkthrough](examples/jfk-scanned-archive.md) (including the
local-LLM and cloud-VLM escalation tiers measured on the same pages).
For non-English and historical documents (language packs, DPI, pre-1918
Russian orthography), see [multilingual OCR](multilingual-ocr.md).

## Two-page spreads

Some scanned books put two facing pages in one PDF page. OCR sees the whole
spread as one page, which can scramble reading order and tables. For a document
job, PageLedger can cut these pages in memory from the verified archival PDF
with `processing.spread_split`; it records both halves against the original PDF
page and leaves no split file behind. The native option is limited to 2 GiB PDFs
and does not split a PDF's text layer per half. See
[Read two-page spreads as pages](processing-spec.md#read-two-page-spreads-as-pages).

For `pageledger run`, or when working with a separate image collection, split
the spread before extraction:

```bash
bash examples/split_spreads.sh scans/book.pdf work/book-halves 300
```

The script uses Poppler's `pdfinfo` and `pdftoppm` commands. It writes files
such as `page_0007_left.png` and `page_0007_right.png`. Use those images with
an image-capable custom adapter, or assemble them into a derived PDF first.

Splitting changes page numbering. Keep the output filenames or a separate
mapping with the run so each half still points back to its source spread.
The script also shows an optional `qpdf --split-pages` command for inspecting
one source spread at a time. qpdf does not perform the half-page crop.

## Adapter capability hints

Adapters should declare what they can do:

```python
input_types = ("pdf", "image")
output_types = ("text", "markdown", "json")
capabilities = ("ocr", "layout", "tables", "cloud")  # or "local"
deterministic = False
```

For PDF-backed adapters, expose:

```python
def page_count(self, source: Path) -> int:
    ...
```

That lets PageLedger plan pages before extraction without knowing the provider.

## Pricing

Do not hard-code provider pricing in adapters. Prefer this order:

1. Pass through `usage.cost_usd` only if the backend returns an actual cost.
2. Configure project-local unit rates such as `run.pricing.cost_per_page`.
3. Leave cost unknown and still report pages, tokens, and compute seconds.

## Trust model

No OCR/VLM path is automatically trustworthy. PageLedger treats output as
evidence:

- `provenance.jsonl` says what produced each page.
- `quality.jsonl` gives basic per-page signals such as character count, word
  count, short/empty warnings, and embedded-text deltas when available.
- `run.log` classifies operational failures.
- `cost.json` keeps cost and usage separate from provider marketing claims.

The best default is usually hybrid: run cheap local extraction first, then route
only suspicious or high-value pages to a stronger OCR/VLM path.

For symptom-based recovery, see [Troubleshooting](troubleshooting.md). To
assemble and share usable job text, see [Export document text](export.md) and
[Share and cite results](share-and-cite.md).
