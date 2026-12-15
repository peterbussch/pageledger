"""Read-only source inventory; annotation presence is separate from extracted body text."""

from __future__ import annotations

import codecs
import io
from pathlib import Path

from . import adapters
from .adapters import _reading_pdf, text_pages
from .image_source import KIND, is_image_source

PDF = "pdf"
TEXT = "text"
_SOURCES = (
    "A source is a PDF, a UTF-8 text file (pages separated by form feeds), "
    "one JPEG or PNG page image, or a folder of them."
)
_OFFICE_SUFFIXES = {
    ".doc": "Word document",
    ".docx": "Word document",
    ".odt": "OpenDocument text file",
    ".rtf": "Rich Text file",
}


def source_kind(source: Path) -> str:
    """What a document job reads: ``pdf``, ``page_images`` or ``text``; anything else is refused.

    A PDF is known by its suffix, so a damaged one still becomes a job that
    records why it cannot be read. Text is any file that decodes as UTF-8.
    """
    if not source.exists():
        raise ValueError(f"Source file was not found: {source}")
    if is_image_source(source):
        return KIND
    if source.is_dir():
        raise ValueError(f"{source} is a folder with no page images in it. {_SOURCES}")
    if source.stat().st_size == 0:
        raise ValueError(f"{source} is empty (0 bytes), so there is nothing to read.")
    suffix = source.suffix.lower()
    if suffix == ".pdf":
        return PDF
    if suffix in _OFFICE_SUFFIXES:
        raise ValueError(
            f"{source} is a {_OFFICE_SUFFIXES[suffix]}, not a PDF, a page image or UTF-8 text, "
            "so PageLedger cannot process it. Export or save it as a PDF or UTF-8 plain text "
            f"first. {_SOURCES}"
        )
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        raise ValueError(
            f"{source} is not a PDF, a page image or UTF-8 text, so PageLedger cannot "
            "process it. If it is a text file in another encoding (such as Latin-1 or "
            f"Windows-1251), save it with the encoding UTF-8 first. {_SOURCES}"
        ) from None
    return TEXT


def require_pdf_support() -> None:
    """Refuse a PDF before its job exists when this install cannot read one."""
    try:
        adapters._load_pypdf()
    except ValueError:
        raise ValueError(
            "This install of PageLedger cannot read PDFs. Add PDF support, then run the "
            'command again: pip install "pageledger[pdf]"'
        ) from None


def inspect_source(source: Path, *, data: bytes | None = None) -> tuple[int, dict]:
    if source.suffix.lower() != ".pdf":
        return len(text_pages(source)), {"status": "none", "count": 0}
    stream = io.BytesIO(data) if data is not None else source.open("rb")
    with stream:
        # Reading the page list here surfaces a needed password or missing AES
        # support as a typed diagnostic before the inventory checks below.
        with _reading_pdf(source) as open_pdf:
            reader = open_pdf(stream, strict=True)
            page_total = len(reader.pages)
        seen = set()

        def count_tree(reference):
            node = reference.get_object()
            identity = id(node)
            if identity in seen:
                raise ValueError("Repeated or cyclic PDF page-tree node")
            seen.add(identity)
            if node.get("/Type") == "/Page":
                return 1
            if node.get("/Type") != "/Pages" or "/Kids" not in node:
                raise ValueError("Invalid PDF page tree")
            count = sum(count_tree(child) for child in node["/Kids"])
            declared = node.get("/Count")
            if not isinstance(declared, int) or declared != count:
                raise ValueError("Declared PDF page count differs from actual page inventory")
            return count

        catalog = reader.trailer["/Root"]
        if not isinstance(catalog, dict) or "/Pages" not in catalog:
            raise ValueError("Invalid PDF catalog")
        count = count_tree(catalog["/Pages"])
        if count < 1 or page_total != count:
            raise ValueError("PDF page inventory mismatch")
        annotations = 0
        for page in reader.pages:
            values = page.get("/Annots")
            if values is not None:
                values = values.get_object()
                if not isinstance(values, list):
                    raise ValueError("Invalid PDF annotation inventory")
                annotations += len(values)
        return count, {"status": "present" if annotations else "none", "count": annotations}
