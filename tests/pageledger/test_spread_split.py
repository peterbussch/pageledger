"""A spread cut keeps every page tied to the archival PDF that supplied it."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

import jsonschema
import pytest
import yaml
from test_image_evidence import image_descriptor

from pageledger import adapters as adapters_module
from pageledger import processing, runner, spread_split
from pageledger.adapters import ExtractionResult
from pageledger.artifacts import artifact_digests, json_text, jsonl_text
from pageledger.checkpoint import read_record, write_record
from pageledger.export import export_job
from pageledger.image_source import carrier_page
from pageledger.processing import process, resume_job, verify_job
from pageledger.processing_config import processing_config
from pageledger.verify import verify_run

TEXT = "A complete synthetic reading with enough plain words to remain useful. " * 8
SCHEMAS = Path(__file__).parents[2] / "schemas"
HAS_POPPLER = shutil.which("pdftoppm") is not None and shutil.which("pdfinfo") is not None
needs_poppler = pytest.mark.skipif(not HAS_POPPLER, reason="Poppler is unavailable")

# One audit hook for the module: a hook cannot be removed, so it stays idle until a
# test names the source it watches. It notes each open of that file and every
# subprocess started meanwhile.
_WATCH: dict = {"path": None, "opens": [], "argv": []}


def _audit(event: str, args: tuple) -> None:
    watched = _WATCH["path"]
    if watched is None:
        return
    if event == "open":
        target = args[0]
        if isinstance(target, (str, bytes, os.PathLike)) and os.path.realpath(target) == watched:
            _WATCH["opens"].append(str(target))
    elif event == "subprocess.Popen":
        _WATCH["argv"].append([str(argument) for argument in args[1] or []])


sys.addaudithook(_audit)


@contextmanager
def _watching(source: Path):
    """Count opens of `source` by path, and collect subprocess arguments, inside the block."""
    _WATCH.update(path=os.path.realpath(source), opens=[], argv=[])
    try:
        yield _WATCH
    finally:
        _WATCH["path"] = None


def _png(width: int, height: int, shade: bytes = b"\xff") -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        )

    row = b"\0" + shade * 3 * width
    raw = row * height
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _pdf(tmp_path: Path, sizes: list[tuple[float, float]]) -> Path:
    pypdf = pytest.importorskip("pypdf")
    writer = pypdf.PdfWriter()
    for width, height in sizes:
        writer.add_blank_page(width=width, height=height)
    path = tmp_path / "source.pdf"
    with path.open("wb") as stream:
        writer.write(stream)
    return path


class _SpreadAdapter:
    name = "test_spread"
    version = "1"
    deterministic = True
    input_types = ("pdf",)
    output_types = ("text",)
    capabilities = ("ocr", "local")

    def __init__(self, calls: list) -> None:
        self.calls = calls

    def supports(self, action: str) -> bool:
        return action == "transcribe_text"

    def reproducibility_profile(self) -> dict:
        return {"materials": []}

    def extract(self, source, *, page_id, page_number, action, prompt=None):
        image = carrier_page(source, page_number)
        assert image is not None and image.data is not None
        self.calls.append((page_number, image.width, image.height, len(image.data)))
        return ExtractionResult(
            TEXT,
            "text",
            1.0,
            "test-spread",
            [],
            {"pages": 1, "tokens": None, "cost_usd": None},
        )


class _Staged(_SpreadAdapter):
    """One reader per stage, named by its adapter: `t_text` flags every page so the job
    climbs to the next stage, and `t_image` keeps the image evidence an image stage owes."""

    def __init__(self, stage: str, calls: list, options: dict | None = None, hook=None) -> None:
        super().__init__(calls)
        self.stage = stage
        self.evidence_dir = (options or {}).get("evidence_dir")
        self.hook = hook
        if stage == "t_image":
            self.capabilities = ("generative",)

    def extract(self, source, *, page_id, page_number, action, prompt=None):
        image = carrier_page(source, page_number)
        assert image is not None and image.data is not None
        self.calls.append((self.stage, page_number))
        if self.hook is not None:
            self.hook(self.stage, page_number)
        evidence = (
            image_descriptor(Path(self.evidence_dir).parent, source, page_number, prompt)
            if self.stage == "t_image"
            else None
        )
        return ExtractionResult(
            f"{TEXT} page {page_number}",
            "text",
            1.0,
            "gemini-test-returned" if evidence else "test-spread",
            ["coverage_defect"] if self.stage == "t_text" else [],
            {"pages": 1, "tokens": None, "cost_usd": None},
            input_evidence=evidence,
        )


def _staged(monkeypatch, calls: list, hook=None) -> None:
    monkeypatch.setattr(
        runner,
        "load_adapter",
        lambda name, *args, **kwargs: _Staged(name, calls, args[0] if args else None, hook),
    )


TWO_STAGES = {"local_text": {"adapter": "t_text"}, "local_ocr": {"adapter": "t_ocr"}}


def _config(
    tmp_path: Path,
    *,
    keep_whole: str | None = None,
    stages: dict | None = None,
    split: dict | None = None,
) -> Path:
    cut = {"aspect_threshold": 1.15, "order": "ltr", "dpi": 72, "max_side": 256, **(split or {})}
    if keep_whole is not None:
        cut["keep_whole"] = keep_whole
    path = tmp_path / "config.yml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "processing": {
                    "local_text": {"adapter": "test_spread"},
                    "local_ocr": None,
                    "image": None,
                    "limits": {"max_attempt_pages": 40},
                    "spread_split": cut,
                    **(stages or {}),
                },
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
            }
        ),
        encoding="utf-8",
    )
    return path


def _fakes(monkeypatch, sizes: list[tuple[float, float]], calls, renders: list | None = None):
    """Replace Poppler's two calls: sizes come from `sizes`, a cut is a PNG of the size asked."""

    def render(data, row, settings):
        if renders is not None:
            renders.append((hashlib.sha256(data).hexdigest(), row["output_page"]))
        return _png(*spread_split.render_arguments(row, settings)[1])

    monkeypatch.setattr(processing.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(spread_split, "page_sizes", lambda data, count, **kwargs: sizes[:count])
    monkeypatch.setattr(spread_split, "renderer_version", lambda: "pdftoppm test build")
    monkeypatch.setattr(spread_split, "render_png", render)
    monkeypatch.setattr(runner, "load_adapter", lambda *args, **kwargs: _SpreadAdapter(calls))


def _fake_poppler(monkeypatch, sizes: list[tuple[float, float]], *, delay: float = 0.0) -> dict:
    """Stand in for pdfinfo and pdftoppm at the subprocess call itself, so the render
    lock, the size check and the session's geometry cache all run for real.

    The returned state counts the calls, tracks how many ran at once, and takes a
    `mode` that makes pdftoppm fail the way Poppler does.
    """
    state: dict = {"mode": "ok", "active": 0, "peak": 0, "calls": []}
    guard = threading.Lock()
    real_run = subprocess.run

    def run(argv, *args, **kwargs):
        tool = Path(str(argv[0])).name
        if tool not in {"pdfinfo", "pdftoppm"} or argv[-1] != "-":
            return real_run(argv, *args, **kwargs)
        with guard:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            state["calls"].append((tool, hashlib.sha256(kwargs["input"]).hexdigest()))
        try:
            if delay:
                time.sleep(delay)
            if tool == "pdfinfo":
                count = int(argv[argv.index("-l") + 1])
                lines = [f"Pages:           {len(sizes)}"]
                for number, (width, height) in enumerate(sizes[:count], start=1):
                    lines.append(f"Page {number:4d} rot:  0")
                    lines.append(f"Page {number:4d} MediaBox: 0.00 0.00 {width:.2f} {height:.2f}")
                return subprocess.CompletedProcess(argv, 0, "\n".join(lines).encode(), b"")
            mode = state["mode"]
            if mode == "timeout":
                raise subprocess.TimeoutExpired(argv, 180)
            if mode == "exit1":
                return subprocess.CompletedProcess(argv, 1, b"", b"Syntax Error: broken xref")
            if mode == "empty":
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            width, height = (int(argv[argv.index(flag) + 1]) for flag in ("-W", "-H"))
            if mode == "whole_page":
                width *= 2
            elif mode == "off_by_two":
                width -= 2
            body = _png(width, height, b"\xee" if mode == "other_pixels" else b"\xff")
            if mode == "other_chunks":
                body = _other_chunks(body)
            return subprocess.CompletedProcess(argv, 0, body, b"")
        finally:
            with guard:
                state["active"] -= 1

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(adapters_module, "_require_binary", lambda name: name)
    monkeypatch.setattr(processing.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(spread_split, "renderer_version", lambda: "pdftoppm test build")
    return state


def _other_chunks(png: bytes) -> bytes:
    """The same pixels in another file: a carrier made from it has the same bytes."""
    body = b"Comment\x00other build"
    chunk = (
        struct.pack(">I", len(body))
        + b"tEXt"
        + body
        + struct.pack(">I", zlib.crc32(b"tEXt" + body))
    )
    return png[:-12] + chunk + png[-12:]


def _text_pdf(tmp_path: Path, texts: list[str], size: tuple[float, float] = (842, 595)) -> Path:
    """A PDF of spreads with a text layer of its own on every page."""
    pypdf = pytest.importorskip("pypdf")
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pypdf.PdfWriter()
    for text in texts:
        page = writer.add_blank_page(width=size[0], height=size[1])
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        chunks = [text[index : index + 90] for index in range(0, len(text), 90)]
        operations = (
            "BT /F1 8 Tf 20 500 Td "
            + " ".join(f"({chunk}) Tj 0 -10 Td" for chunk in chunks)
            + " ET"
        )
        stream = DecodedStreamObject()
        stream.set_data(operations.encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "source.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != ".resume.lock"
    }


def _quality(root: Path, stage: dict) -> list[dict]:
    lines = (root / stage["run_path"] / "quality.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _interrupt_between_pages(monkeypatch, source: Path, config: Path, out: Path) -> None:
    """Stop a new job inside its first stage: page 1 is complete, page 2 has its reading
    saved and no record yet, and the rest wait. Resume continues such a stage."""
    real = runner._build_quality_entry
    seen: list[int] = []

    def crash(**kwargs):
        seen.append(1)
        if len(seen) == 2:
            raise KeyboardInterrupt
        return real(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_build_quality_entry", crash)
        with pytest.raises(KeyboardInterrupt):
            process(source=source, config_path=config, out_dir=out)


def test_plan_records_single_and_both_halves_in_reading_order():
    settings = {"aspect_threshold": 1.15}
    rows = spread_split.plan([(420, 595), (842, 595)], settings)
    assert [(row["output_page"], row["source_pdf_page"], row["half"]) for row in rows] == [
        (1, 1, "single"),
        (2, 2, "left"),
        (3, 2, "right"),
    ]
    assert rows[1]["crop_box"] == {
        "units": "pdf_points",
        "x": 0.0,
        "y": 0.0,
        "width": 421.0,
        "height": 595,
    }


def test_rtl_and_keep_whole_are_recorded_in_the_map():
    rows = spread_split.plan([(842, 595), (842, 595)], {"order": "rtl", "keep_whole": "2"})
    assert [row["half"] for row in rows] == ["right", "left", "single"]
    record = spread_split.make_record([(842, 595), (842, 595)], {"order": "rtl", "keep_whole": "2"})
    assert record["keep_whole"] == [2]
    assert spread_split.check_record(record, {"order": "rtl", "keep_whole": "2"})


def test_threshold_is_strict_and_settings_reject_invalid_values():
    assert spread_split.plan([(460, 400)], {"aspect_threshold": 1.15})[0]["half"] == "single"
    for invalid in (
        {"order": []},
        {"aspect_threshold": float("nan")},
        {"dpi": True},
        {"keep_whole": "1,1"},
        {"unknown": 1},
    ):
        with pytest.raises(ValueError):
            spread_split.settings(invalid)


def test_record_hash_and_size_limit_fail_closed(tmp_path, monkeypatch):
    record = spread_split.make_record([(400, 200)], {})
    assert record["sha256"] == spread_split.make_record([(400, 200)], {})["sha256"]
    path = tmp_path / "source.pdf"
    path.write_bytes(b"verified bytes")
    data, digest = spread_split.read_verified(path, hashlib.sha256(b"verified bytes").hexdigest())
    assert data == b"verified bytes"
    assert digest == hashlib.sha256(data).hexdigest()
    # The refusal states the limit in force, whatever it is.
    with pytest.raises(ValueError, match="exceeds the 2 bytes spread source limit"):
        spread_split.read_verified(path, None, limit=2)
    assert spread_split.byte_size(spread_split.MAX_SOURCE_BYTES) == "2 GiB"
    assert spread_split.byte_size(1947 * 10**6) == "1.81 GiB"


def test_job_uses_archival_hash_map_and_carrier_provenance(tmp_path, monkeypatch):
    sizes = [(200, 300), (400, 200)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path)
    calls: list[tuple[int, int, int, int]] = []
    _fakes(monkeypatch, sizes, calls)
    out = tmp_path / "job"

    process(source=source, config_path=config, out_dir=out)

    job = processing._load(out)
    assert job["source"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert job["source"]["page_count"] == 3
    assert "kind" not in job["source"]
    assert job["pages"][1]["source_sha256"] == job["source"]["sha256"]
    report = json.loads((out / "document.json").read_text(encoding="utf-8"))
    assert report["counts"]["source_pdf_pages"] == 2
    assert [page["source_page"] for page in report["pages"]] == [
        {"number": 1, "half": "single"},
        {"number": 2, "half": "left"},
        {"number": 2, "half": "right"},
    ]
    manifest = json.loads(
        (out / job["stages"][0]["run_path"] / "manifest.json").read_text(encoding="utf-8")
    )
    source_input = manifest["inputs"][0]
    assert source_input["sha256"] == job["source"]["sha256"]
    stage = job["stages"][0]
    assert source_input["spread_split"]["pages"] == [
        job["source"]["spread_split"]["pages"][number - 1] for number in stage["pages"]
    ]
    assert source_input["carrier"]["pages"] == [1, 2, 3]
    provenance = json.loads(
        (out / job["stages"][0]["run_path"] / "provenance.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[1]
    )
    assert provenance["source"]["sha256"] == source_input["carrier"]["sha256"]
    assert provenance["source"]["spread"]["source_pdf_page"] == 2
    schemas = SCHEMAS
    jsonschema.validate(
        json.loads((out / "job.json").read_text()),
        json.loads((schemas / "job.schema.json").read_text()),
    )
    jsonschema.validate(report, json.loads((schemas / "document.schema.json").read_text()))
    jsonschema.validate(manifest, json.loads((schemas / "manifest.schema.json").read_text()))
    checkpoint = json.loads(
        (out / stage["run_path"] / "checkpoint.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(checkpoint, json.loads((schemas / "checkpoint.schema.json").read_text()))
    jsonschema.validate(
        provenance, json.loads((schemas / "provenance-line.schema.json").read_text())
    )
    assert verify_job(out)["status"] == "pass"
    assert not list(out.rglob("*.png"))
    assert not list(out.rglob("split.pdf"))
    assert len(calls) == 3


def test_add_pages_reuses_the_spread_map_and_preserves_page_numbering(tmp_path, monkeypatch):
    sizes = [(200, 300), (400, 200)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path)
    calls: list[tuple[int, int, int, int]] = []
    _fakes(monkeypatch, sizes, calls)
    out = tmp_path / "job"
    process(source=source, config_path=config, out_dir=out, pages="1")
    map_before = processing._load(out)["source"]["spread_split"]

    result = resume_job(out, add_pages="2-3")

    after = processing._load(out)
    assert result["added_pages"] == [2, 3]
    assert after["source"]["spread_split"] == map_before
    assert [page["page_number"] for page in after["pages"]] == [1, 2, 3]
    assert verify_job(out)["status"] == "pass"


def test_keep_whole_preserves_a_landscape_foldout_as_one_page(tmp_path, monkeypatch):
    sizes = [(400, 200)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path, keep_whole="1")
    calls: list[tuple[int, int, int, int]] = []
    _fakes(monkeypatch, sizes, calls)
    out = tmp_path / "job"

    process(source=source, config_path=config, out_dir=out)

    job = processing._load(out)
    record = job["source"]["spread_split"]
    assert record["keep_whole"] == [1]
    assert record["pages"][0]["half"] == "single"
    assert job["source"]["page_count"] == 1
    assert len(calls) == 1


def test_pdf_text_stage_reads_blank_without_rendering_a_cut(tmp_path, monkeypatch):
    source = _pdf(tmp_path, [(400, 200)])
    config = tmp_path / "config.yml"
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "processing": {
                    "local_text": {"adapter": "pdf_text"},
                    "local_ocr": None,
                    "image": None,
                    "limits": {"max_attempt_pages": 2},
                    "spread_split": {},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(processing.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(spread_split, "page_sizes", lambda data, count, **kwargs: [(400, 200)])
    monkeypatch.setattr(spread_split, "renderer_version", lambda: "pdftoppm test build")
    monkeypatch.setattr(
        spread_split,
        "render_png",
        lambda *args, **kwargs: pytest.fail("pdf_text must not render spread crops"),
    )
    out = tmp_path / "job"

    process(source=source, config_path=config, out_dir=out)

    job = processing._load(out)
    page = job["pages"][0]
    raw = out / page["attempts"][0]["raw_artifact"]
    assert raw.read_bytes() == b""
    assert "no_text_layer" in page["attempts"][0]["warnings"]
    manifest = json.loads((out / job["stages"][0]["run_path"] / "manifest.json").read_text())
    assert manifest["inputs"][0]["carrier"]["pages"] == []
    assert verify_job(out)["status"] == "pass"


def test_changed_source_and_over_limit_source_never_reach_the_renderer(tmp_path, monkeypatch):
    sizes = [(400, 200)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path)
    calls: list[tuple[int, int, int, int]] = []
    _fakes(monkeypatch, sizes, calls)
    out = tmp_path / "job"
    process(source=source, config_path=config, out_dir=out)
    previous_calls = len(calls)
    source.write_bytes(source.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="source changed or is missing"):
        resume_job(out)
    assert len(calls) == previous_calls

    oversize = tmp_path / "oversize.pdf"
    oversize.write_bytes(b"too large")
    monkeypatch.setattr(spread_split, "MAX_SOURCE_BYTES", 2)
    with pytest.raises(ValueError, match="is 9 bytes; .* takes at most 2 bytes"):
        process(source=oversize, config_path=config, out_dir=tmp_path / "oversize-job")
    assert not (tmp_path / "oversize-job").exists()


def test_export_and_review_link_each_cut_to_its_pdf_page(tmp_path, monkeypatch):
    sizes = [(400, 200)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path)
    calls: list[tuple[int, int, int, int]] = []
    _fakes(monkeypatch, sizes, calls)
    out = tmp_path / "job"
    process(source=source, config_path=config, out_dir=out)

    jsonl = tmp_path / "export.jsonl"
    export_job(out, jsonl, format="jsonl")
    pages = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
    assert [page["source_page"] for page in pages] == [
        {"number": 1, "half": "left"},
        {"number": 1, "half": "right"},
    ]
    tei = tmp_path / "export.xml"
    export_job(out, tei, format="tei")
    assert tei.read_text(encoding="utf-8").count("source.pdf#page=1") == 2
    assert "spreads were cut at the middle" in tei.read_text(encoding="utf-8")

    from pageledger import review_html

    monkeypatch.setattr(review_html, "_find_pdftoppm", lambda which: "/fake/pdftoppm")
    monkeypatch.setattr(
        spread_split, "render_jpeg", lambda data, row, **kwargs: b"\xff\xd8\xffspread"
    )
    view = tmp_path / "review"
    review_html.write_review_html(out, view)
    page = (view / "index.html").read_text(encoding="utf-8")
    assert "left half of PDF page 1" in page
    assert "right half of PDF page 1" in page
    assert len(list((view / "images").glob("*.jpg"))) == 2


@needs_poppler
def test_real_poppler_reads_exact_crops_from_stdin(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    from pypdf.generic import DecodedStreamObject, NameObject

    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=200, height=100)
    stream = DecodedStreamObject()
    stream.set_data(b"0 0 0 rg 100 0 100 100 re f")
    page[NameObject("/Contents")] = writer._add_object(stream)
    source = tmp_path / "painted.pdf"
    with source.open("wb") as handle:
        writer.write(handle)
    data, sha256 = spread_split.read_verified(source, None)
    rows = spread_split.plan(spread_split.page_sizes(data, 1), {})
    left = spread_split.render_png(data, rows[0], {})
    right = spread_split.render_png(data, rows[1], {})
    assert sha256 == hashlib.sha256(data).hexdigest()
    assert left != right
    assert _pixel(left, 0.5, 0.5) == (255, 255, 255)
    assert _pixel(right, 0.5, 0.5) == (0, 0, 0)


def _pixel(data: bytes, x_ratio: float, y_ratio: float) -> tuple[int, int, int]:
    """Decode one RGB pixel from a Poppler PNG without an image package."""
    offset, compressed = 8, bytearray()
    while offset < len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        kind = data[offset + 4 : offset + 8]
        body = data[offset + 8 : offset + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color, _compression, _filter, _interlace = struct.unpack(
                ">IIBBBBB", body
            )
        elif kind == b"IDAT":
            compressed.extend(body)
        elif kind == b"IEND":
            break
        offset += 12 + length
    assert depth == 8 and color == 2 and _interlace == 0
    raw = zlib.decompress(compressed)
    stride, previous = width * 3, bytearray(width * 3)
    selected = None
    for y in range(height):
        start = y * (stride + 1)
        kind = raw[start]
        row = bytearray(raw[start + 1 : start + 1 + stride])
        for index in range(stride):
            left = row[index - 3] if index >= 3 else 0
            above = previous[index]
            upper_left = previous[index - 3] if index >= 3 else 0
            if kind == 1:
                row[index] = (row[index] + left) & 255
            elif kind == 2:
                row[index] = (row[index] + above) & 255
            elif kind == 3:
                row[index] = (row[index] + (left + above) // 2) & 255
            elif kind == 4:
                estimate = left + above - upper_left
                distances = (
                    abs(estimate - left),
                    abs(estimate - above),
                    abs(estimate - upper_left),
                )
                predictor = (
                    left
                    if distances[0] <= min(distances[1:])
                    else (above if distances[1] <= distances[2] else upper_left)
                )
                row[index] = (row[index] + predictor) & 255
            else:
                assert kind == 0
        if y == int(height * y_ratio):
            pixel = int(width * x_ratio) * 3
            selected = tuple(row[pixel : pixel + 3])
        previous = row
    assert selected is not None
    return selected


# -- The cut rule and its settings (spec B-T04 to B-T08) -------------------------


def test_plan_and_its_hash_are_deterministic():
    sizes = [(420.0, 595.0), (841.89, 595.28)]
    first, second = (spread_split.make_record(sizes, {"dpi": 150}) for _ in range(2))
    assert first == second
    for changed in ({"dpi": 151}, {"order": "rtl"}, {"aspect_threshold": 1.5}, {"max_side": 512}):
        assert spread_split.make_record(sizes, {"dpi": 150, **changed})["sha256"] != first["sha256"]


def test_no_cut_is_larger_than_max_side():
    sizes = [(420.0, 595.0), (841.89, 595.28), (2384.0, 1684.0), (72.0, 72.0), (3000.0, 20.0)]
    for dpi in (72, 300, 1200):
        for max_side in (256, 2048, 4096):
            settings = {"dpi": dpi, "max_side": max_side}
            for row in spread_split.plan(sizes, settings):
                _argv, (width, height), resolution = spread_split.render_arguments(row, settings)
                assert 1 <= width <= max_side and 1 <= height <= max_side
                assert 0 < resolution <= dpi


def test_settings_defaults_ranges_and_unknown_keys():
    assert spread_split.settings({}) == spread_split.DEFAULTS
    refused = {
        "aspect_threshold must be finite from 1 to 4": [
            {"aspect_threshold": 0.99},
            {"aspect_threshold": 4.01},
            {"aspect_threshold": "1.2"},
            {"aspect_threshold": True},
        ],
        "order must be ltr or rtl": [{"order": "LTR"}, {"order": None}],
        "dpi must be an integer from 72 to 1200": [{"dpi": 71}, {"dpi": 1201}, {"dpi": 72.0}],
        "max_side must be an integer from 256 to 4096": [{"max_side": 255}, {"max_side": 4097}],
        "takes aspect_threshold, order, dpi, max_side and keep_whole": [{"gutter": 1}],
        "keep_whole must be a page number or a page-range string": [
            {"keep_whole": ""},
            {"keep_whole": "x"},
            {"keep_whole": "2-1"},
            {"keep_whole": "0"},
            {"keep_whole": [2]},
            {"keep_whole": True},
            # Digits of another script would be recorded for good in the job's map.
            {"keep_whole": "٢"},
        ],
        "keep_whole cannot repeat a PDF page": [{"keep_whole": "1,1"}, {"keep_whole": "1-2,2-3"}],
    }
    for message, values in refused.items():
        for value in values:
            with pytest.raises(ValueError, match=message):
                spread_split.settings(value)
    with pytest.raises(ValueError, match="takes aspect_threshold"):
        spread_split.settings("yes")


def test_keep_whole_takes_a_single_page_written_as_a_number():
    """`keep_whole: 12` is how a person writes one page, and YAML reads it as an integer."""
    sizes = [(400.0, 200.0)] * 3
    as_number = spread_split.make_record(sizes, {"keep_whole": 2})
    as_text = spread_split.make_record(sizes, {"keep_whole": "2"})
    assert as_number == as_text
    assert [row["half"] for row in as_number["pages"]] == [
        "left",
        "right",
        "single",
        "left",
        "right",
    ]
    assert spread_split.check_record(as_number, {"keep_whole": 2})
    policy = processing_config(
        yaml.safe_load("processing:\n  spread_split:\n    keep_whole: 2\n"), pdf=True
    )
    assert policy["spread_split"]["keep_whole"] == "2"
    with pytest.raises(ValueError, match="keep_whole page 4 is past the PDF end"):
        spread_split.make_record(sizes, {"keep_whole": 4})


def test_a_config_without_the_key_compiles_as_before():
    plain = {"processing": {"local_text": {"adapter": "pdf_text"}}}
    assert "spread_split" not in processing_config(plain, pdf=True)
    explicit_null = {"processing": {"local_text": {"adapter": "pdf_text"}, "spread_split": None}}
    assert processing_config(explicit_null, pdf=True) == processing_config(plain, pdf=True)
    configured = {"processing": {"local_text": {"adapter": "pdf_text"}, "spread_split": {}}}
    assert processing_config(configured, pdf=True)["spread_split"] == spread_split.DEFAULTS


def test_tiling_with_spread_split_is_refused():
    data = {
        "processing": {
            "local_text": {"adapter": "pdf_text"},
            "image": {"adapter": "t_image"},
            "spread_split": {},
            "tiling": {"stages": ["image"], "layout": "local_text"},
        }
    }
    with pytest.raises(ValueError, match="tiling cannot be combined with processing.spread_split"):
        processing_config(data, pdf=True)


def test_a_carrier_has_one_page_for_every_cut_page(monkeypatch):
    """Called with the job's own map, the carrier is as long as the cut pages are many,
    not as the PDF pages are: the last cut page is rendered, not dropped."""
    record = spread_split.make_record([(400.0, 200.0)] * 2, {"dpi": 72, "max_side": 256})
    assert "output_page_count" not in record and record["source_page_count"] == 2
    monkeypatch.setattr(
        spread_split,
        "render_png",
        lambda data, row, settings: _png(*spread_split.render_arguments(row, settings)[1]),
    )
    source = spread_split.image_source(Path("book.pdf"), b"%PDF", record, [4])
    assert len(source.pages) == 4
    assert [page.data is not None for page in source.pages] == [False, False, False, True]
    assert source.pages[3].name == "page-0004-right.png"


# -- One verified read (spec B.5, B-T10 to B-T15) --------------------------------


def test_source_is_opened_once_and_no_later_step_reads_it_by_path(tmp_path, monkeypatch):
    """Spec B-T11. Over a whole two-stage job the archival PDF is opened exactly once,
    by the verified read; every cut is made from the bytes that read returned."""
    texts = ["alpha " * 200, "bravo " * 800]
    source = _text_pdf(tmp_path, texts)
    sizes = [(842.0, 595.0)] * 2
    config = _config(tmp_path, stages=TWO_STAGES)
    calls: list = []
    renders: list = []
    _fakes(monkeypatch, sizes, calls, renders)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"

    with _watching(source) as seen:
        result = process(source=source, config_path=config, out_dir=out)

    assert result["status"] == "completed"
    job = processing._load(out)
    assert {stage["stage"] for stage in job["stages"]} == {"local_text", "local_ocr"}
    assert len(job["stages"]) == 5 and len(calls) == 8
    assert len(seen["opens"]) == 1, seen["opens"]
    assert not any(str(source) in argument for argv in seen["argv"] for argument in argv)
    assert len(renders) == 8
    assert {sha256 for sha256, _page in renders} == {job["source"]["sha256"]}
    assert job["source"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert verify_job(out)["status"] == "pass"


def test_a_resumed_session_also_opens_the_source_once(tmp_path, monkeypatch):
    source = _text_pdf(tmp_path, ["alpha " * 200, "bravo " * 800])
    config = _config(tmp_path, stages={**TWO_STAGES, "limits": {"max_attempt_pages": 5}})
    calls: list = []
    renders: list = []
    _fakes(monkeypatch, [(842.0, 595.0)] * 2, calls, renders)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    assert process(source=source, config_path=config, out_dir=out)["status"] == "paused_budget"
    renders.clear()

    with _watching(source) as seen:
        result = resume_job(out, raise_limits={"max_attempt_pages": 40})

    assert result["status"] == "completed"
    assert len(seen["opens"]) == 1, seen["opens"]
    assert renders and {sha256 for sha256, _page in renders} == {
        processing._load(out)["source"]["sha256"]
    }


def test_a_cut_page_is_not_compared_with_a_pdf_text_layer(tmp_path, monkeypatch):
    """The stop-ship of the 0.10.0 review. A cut page's number is not a PDF page number,
    so its reading has no text layer to be measured against: no comparison is recorded
    and no page is held for a difference that was never there."""
    # PDF page 2 carries a layer eight times the length of one half's reading. Read by
    # cut-page number, it would be compared with cut page 2, the right half of PDF page 1.
    source = _text_pdf(tmp_path, ["alpha " * 200, "bravo " * 800])
    config = _config(tmp_path)
    calls: list = []
    _fakes(monkeypatch, [(842.0, 595.0)] * 2, calls)
    out = tmp_path / "job"

    process(source=source, config_path=config, out_dir=out)

    job = processing._load(out)
    assert job["source"]["page_count"] == 4
    lines = _quality(out, job["stages"][0])
    assert [line["page_number"] for line in lines] == [1, 2, 3, 4]
    for line in lines:
        assert line["embedded_text_comparison"] is None
        assert "suspicious_embedded_text_delta" not in line["warnings"]
    for page in job["pages"]:
        assert page["disposition"] != "coverage_defect"
        assert "coverage_defect" not in page["review_reasons"]
    assert "far longer or shorter" not in (out / "report.md").read_text(encoding="utf-8")
    assert verify_job(out)["status"] == "pass"


def test_nothing_derived_is_written_to_the_job_or_left_in_tmp(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    sizes = [(200.0, 300.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path, stages=TWO_STAGES)
    calls: list = []
    _fakes(monkeypatch, sizes, calls)
    seen_carriers: list[str] = []

    def note(stage, page_number):
        seen_carriers.extend(path.name for path in scratch.glob("pageledger-carrier-*"))
        if stage == "t_ocr" and page_number == 3:
            raise RuntimeError("the engine stopped")

    _staged(monkeypatch, calls, note)
    out = tmp_path / "job"

    process(source=source, config_path=config, out_dir=out)

    # A carrier existed while each stage read, and none outlived its stage: neither the
    # stages that finished nor the one whose engine raised.
    assert seen_carriers
    assert list(scratch.glob("pageledger-carrier-*")) == []
    for pattern in ("*.pdf", "*.png", "*.jpg", "spread-map*", "*carrier*"):
        assert list(out.rglob(pattern)) == [], pattern
    assert not (tmp_path / "split.pdf").exists()


def test_bytes_that_change_after_the_first_read_never_reach_the_renderer(tmp_path, monkeypatch):
    sizes = [(400.0, 200.0)] * 2
    source = _pdf(tmp_path, sizes)
    recorded = source.read_bytes()
    config = _config(tmp_path, stages=TWO_STAGES)
    calls: list = []
    renders: list = []
    _fakes(monkeypatch, sizes, calls, renders)

    def swap(stage, page_number):
        # The file is replaced by other bytes of the same length while the job runs.
        if (stage, page_number) == ("t_text", 1):
            source.write_bytes(recorded[::-1])

    _staged(monkeypatch, calls, swap)

    with pytest.raises(ValueError, match="Document job source changed or is missing"):
        process(source=source, config_path=config, out_dir=tmp_path / "job")

    assert renders
    assert {sha256 for sha256, _page in renders} == {hashlib.sha256(recorded).hexdigest()}


def test_a_read_error_on_resume_is_named_and_changes_nothing(tmp_path, monkeypatch):
    """A drive that drops out mid-read stops the resume before any page is cut, says
    what the system said, and leaves the job as it was for the next resume."""
    sizes = [(400.0, 200.0)] * 2
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path, stages={**TWO_STAGES, "limits": {"max_attempt_pages": 5}})
    calls: list = []
    renders: list = []
    _fakes(monkeypatch, sizes, calls, renders)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    assert process(source=source, config_path=config, out_dir=out)["status"] == "paused_budget"
    before = _tree(out)
    renders.clear()

    def unreadable(path, sha256, limit=spread_split.MAX_SOURCE_BYTES):
        raise OSError(errno.EIO, "Input/output error", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(spread_split, "read_verified", unreadable)
        with pytest.raises(ValueError, match="could not be read: Input/output error") as refusal:
            resume_job(out, raise_limits={"max_attempt_pages": 40})
    assert str(source) in str(refusal.value)
    assert "changed or is missing" not in str(refusal.value)
    assert renders == [] and _tree(out) == before

    assert resume_job(out, raise_limits={"max_attempt_pages": 40})["status"] == "completed"
    assert verify_job(out)["status"] == "pass"


def test_a_stat_eio_on_resume_is_named_and_changes_nothing(tmp_path, monkeypatch):
    """An EIO raised during stat() on a spread source must surface the system
    error rather than collapsing into a missing-source error."""
    sizes = [(400.0, 200.0)] * 2
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path, stages={**TWO_STAGES, "limits": {"max_attempt_pages": 5}})
    calls: list = []
    renders: list = []
    _fakes(monkeypatch, sizes, calls, renders)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    assert process(source=source, config_path=config, out_dir=out)["status"] == "paused_budget"
    before = _tree(out)
    renders.clear()

    real_stat = Path.stat
    target = source.resolve()

    def failing_stat(self, *args, **kwargs):
        if self == source or self == target:
            raise OSError(errno.EIO, "Input/output error", str(self))
        return real_stat(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", failing_stat)
        with pytest.raises(ValueError, match="could not be read: Input/output error") as refusal:
            resume_job(out, raise_limits={"max_attempt_pages": 40})
    assert str(source) in str(refusal.value)
    assert "changed or is missing" not in str(refusal.value)
    assert renders == [] and _tree(out) == before

    assert resume_job(out, raise_limits={"max_attempt_pages": 40})["status"] == "completed"
    assert verify_job(out)["status"] == "pass"


def test_a_missing_source_is_still_called_missing(tmp_path, monkeypatch):
    sizes = [(400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    _fakes(monkeypatch, sizes, [])
    out = tmp_path / "job"
    process(source=source, config_path=_config(tmp_path), out_dir=out)
    source.rename(tmp_path / "elsewhere.pdf")
    with pytest.raises(ValueError, match="^Document job source changed or is missing$"):
        resume_job(out)


# -- Poppler's answers are checked (spec B-T16, B-T17) ----------------------------


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        # A crop that starts outside the page comes back as the whole page.
        ("whole_page", "wrong cut size for PDF page 1"),
        ("off_by_two", "wrong cut size for PDF page 1"),
        ("exit1", "pdftoppm failed cutting PDF page 1: Syntax Error: broken xref"),
        ("empty", "no valid PNG image"),
        ("timeout", "pdftoppm failed cutting PDF page 1: .*timed out after 180 seconds"),
    ],
)
def test_a_cut_poppler_did_not_make_as_asked_is_refused(monkeypatch, mode, message):
    sizes = [(400.0, 200.0)]
    poppler = _fake_poppler(monkeypatch, sizes)
    settings = {"dpi": 72, "max_side": 256}
    row = spread_split.plan(sizes, settings)[0]
    assert spread_split.render_png(b"%PDF", row, settings)[:4] == b"\x89PNG"
    poppler["mode"] = mode
    with pytest.raises(spread_split.CutError, match=message):
        spread_split.render_png(b"%PDF", row, settings)


@pytest.mark.parametrize("mode", ["whole_page", "exit1", "empty"])
def test_a_failed_cut_stops_a_new_stage_before_anything_is_recorded(tmp_path, monkeypatch, mode):
    sizes = [(400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    poppler = _fake_poppler(monkeypatch, sizes)
    calls: list = []
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    poppler["mode"] = mode

    result = process(source=source, config_path=_config(tmp_path), out_dir=out)

    job = processing._load(out)
    assert result["status"] == "halted" and calls == []
    assert job["stages"][0]["status"] == "not_started"
    assert "stage could not start" in job["next_action"]
    assert "Nothing was read or sent" in job["next_action"]
    assert all(page["attempts"] == [] for page in job["pages"])
    assert not (out / job["stages"][0]["run_path"] / "checkpoint.json").exists()

    poppler["mode"] = "ok"
    assert resume_job(out)["status"] == "completed"
    assert [page for _stage, page in calls] == [1, 2]
    assert verify_job(out)["status"] == "pass"


# -- Geometry is asked once, and Poppler runs one at a time (spec B.5, B.8) --------


def test_a_job_session_asks_pdfinfo_once(tmp_path, monkeypatch):
    """Every stage of a session checks Poppler's page sizes against the map under one
    key, the whole source's, so pdfinfo is fed the PDF once however many stages run."""
    sizes = [(400.0, 200.0), (200.0, 300.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path, stages={**TWO_STAGES, "limits": {"max_attempt_pages": 7}})
    poppler = _fake_poppler(monkeypatch, sizes)
    calls: list = []
    _staged(monkeypatch, calls)
    out = tmp_path / "job"

    assert process(source=source, config_path=config, out_dir=out)["status"] == "paused_budget"

    job = processing._load(out)
    assert len(job["stages"]) == 3
    tools = [tool for tool, _sha256 in poppler["calls"]]
    assert tools.count("pdfinfo") == 1, tools
    assert tools.count("pdftoppm") == 7

    poppler["calls"].clear()
    assert resume_job(out, raise_limits={"max_attempt_pages": 40})["status"] == "completed"
    tools = [tool for tool, _sha256 in poppler["calls"]]
    assert tools.count("pdfinfo") == 1, tools
    assert tools.count("pdftoppm") == 3
    assert {sha256 for _tool, sha256 in poppler["calls"]} == {job["source"]["sha256"]}
    assert verify_job(out)["status"] == "pass"


def test_poppler_is_fed_the_source_one_call_at_a_time(tmp_path, monkeypatch):
    """Spec B-T19. With three image stages running at once, no two of pdfinfo and
    pdftoppm hold the source's bytes at the same time, and pdfinfo still runs once."""
    sizes = [(400.0, 200.0)] * 3
    source = _pdf(tmp_path, sizes)
    config = _config(
        tmp_path,
        stages={
            "start_stage": "image",
            "local_text": None,
            "image": {"adapter": "t_image"},
            "limits": {"max_attempt_pages": 40, "max_image_pages": 40},
            "batch": {"pages": 6, "concurrent": 3},
        },
    )
    poppler = _fake_poppler(monkeypatch, sizes, delay=0.02)
    calls: list = []
    overlap = {"active": 0, "peak": 0}
    guard = threading.Lock()

    def slow(stage, page_number):
        with guard:
            overlap["active"] += 1
            overlap["peak"] = max(overlap["peak"], overlap["active"])
        time.sleep(0.05)
        with guard:
            overlap["active"] -= 1

    _staged(monkeypatch, calls, slow)
    out = tmp_path / "job"

    assert process(source=source, config_path=config, out_dir=out)["status"] == "completed"

    assert sorted(page for _stage, page in calls) == [1, 2, 3, 4, 5, 6]
    # The stages did overlap, so the lock, not the schedule, kept Poppler serial.
    assert overlap["peak"] > 1
    assert poppler["peak"] == 1
    tools = [tool for tool, _sha256 in poppler["calls"]]
    assert tools.count("pdfinfo") == 1 and tools.count("pdftoppm") == 6
    assert verify_job(out)["status"] == "pass"


# -- An interrupted stage that cannot be cut again stays resumable ---------------


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    """A three-spread job stopped inside its only stage, with Poppler faked at the call."""
    sizes = [(400.0, 200.0)] * 3
    source = _pdf(tmp_path, sizes)
    poppler = _fake_poppler(monkeypatch, sizes)
    calls: list = []
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    config = _config(tmp_path, stages={"local_text": {"adapter": "t_ocr"}})
    _interrupt_between_pages(monkeypatch, source, config, out)
    assert [page for _stage, page in calls] == [1, 2]
    calls.clear()
    return out, poppler, calls


def _states(out: Path) -> dict[str, str]:
    pages = out / "attempts" / "local_text" / ".checkpoint" / "pages"
    return {path.stem[-4:]: read_record(path)["state"] for path in sorted(pages.glob("*.json"))}


def test_an_interrupted_stage_is_continued(interrupted):
    out, _poppler, calls = interrupted
    assert _states(out) == {
        "0001": "completed",
        "0002": "response",
        "0003": "pending",
        "0004": "pending",
        "0005": "pending",
        "0006": "pending",
    }
    assert resume_job(out)["status"] == "completed"
    assert [page for _stage, page in calls] == [3, 4, 5, 6]
    assert verify_job(out)["status"] == "pass"


@pytest.mark.parametrize("retry_failed", [False, True])
def test_a_render_that_times_out_during_recovery_does_not_strand_the_job(interrupted, retry_failed):
    """A 180-second render timeout on a busy machine is ordinary. It stops the resume,
    says so, and the next resume finishes the job: nothing was sent meanwhile."""
    out, poppler, calls = interrupted
    before = _states(out)
    poppler["mode"] = "timeout"

    stopped = resume_job(out)

    job = processing._load(out)
    assert stopped["status"] == "halted" and calls == []
    assert job["halt_reason"] == "attempt_stopped:local_text:CutError"
    assert job["stages"][0]["status"] == "running"
    assert _states(out) == before
    assert (
        "The local_text stage could not go on: pdftoppm failed cutting PDF page 1"
        in (stopped["next_action"])
    )
    assert "timed out after 180 seconds" in stopped["next_action"]
    assert stopped["next_action"].endswith(
        "Nothing more was read or sent for its pages. Put that right, then run: "
        "pageledger resume JOB_DIR"
    )
    held = verify_job(out)
    assert held["status"] == "pass" and held["job_status"] == "halted"

    # Still failing: the job stays where it is, and stays resumable.
    assert resume_job(out)["status"] == "halted"
    assert _states(out) == before and calls == []

    poppler["mode"] = "ok"
    finished = resume_job(out, retry_failed=retry_failed)

    assert finished["status"] == "completed"
    assert [page for _stage, page in calls] == [3, 4, 5, 6]
    assert set(_states(out).values()) == {"completed"}
    result = verify_job(out)
    assert result["status"] == "pass"
    assert result["page_coverage"]["completed_pages"] == 6
    assert result["page_coverage"]["failed_pages"] == []
    assert result["page_coverage"]["pending_pages"] == []


@pytest.mark.parametrize("mode", ["other_pixels", "other_chunks"])
def test_another_poppler_is_named_and_the_recording_one_finishes_the_job(
    interrupted, monkeypatch, mode
):
    """Spec B-T24. On a machine whose Poppler cuts other bytes the stage is not
    continued, the message names both builds, and following it finishes the job."""
    out, poppler, calls = interrupted
    before = _states(out)
    with monkeypatch.context() as patch:
        patch.setattr(spread_split, "renderer_version", lambda: "pdftoppm version 0.0.1")
        poppler["mode"] = mode
        stopped = resume_job(out)

    assert stopped["status"] == "halted" and calls == []
    assert (
        "This stage was cut with pdftoppm test build; this machine has pdftoppm version "
        "0.0.1. Finish it with the Poppler that cut it." in stopped["next_action"]
    )
    assert "pageledger resume JOB_DIR" in stopped["next_action"]
    assert _states(out) == before
    assert "Finish it with the Poppler that cut it" in (out / "report.md").read_text(
        encoding="utf-8"
    )

    poppler["mode"] = "ok"
    assert resume_job(out)["status"] == "completed"
    assert [page for _stage, page in calls] == [3, 4, 5, 6]
    assert verify_job(out)["status"] == "pass"


@pytest.mark.parametrize("mode", ["other_pixels", "other_chunks"])
def test_cuts_that_differ_under_the_same_poppler_are_refused_and_resumable(interrupted, mode):
    out, poppler, calls = interrupted
    poppler["mode"] = mode

    stopped = resume_job(out)

    assert stopped["status"] == "halted" and calls == []
    assert "the cuts differ from the recorded ones" in stopped["next_action"]
    poppler["mode"] = "ok"
    assert resume_job(out)["status"] == "completed"
    assert verify_job(out)["status"] == "pass"


def test_a_source_that_cannot_be_read_again_leaves_a_stage_run_as_it_was(interrupted, monkeypatch):
    """A stage run resumed on its own reads its source again before it cuts."""
    out, _poppler, calls = interrupted
    before = _states(out)

    def unreadable(path, sha256, limit=spread_split.MAX_SOURCE_BYTES):
        raise OSError(errno.EIO, "Input/output error", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(spread_split, "read_verified", unreadable)
        with pytest.raises(spread_split.CutError, match="Cannot read input file"):
            runner.resume(out / "attempts" / "local_text")

    assert _states(out) == before and calls == []


def test_resume_refuses_page_sizes_that_differ_from_the_map(tmp_path, monkeypatch):
    """Spec B-T25. The bytes are the recorded bytes, so other sizes can only come from
    the tool: the resume is refused before anything is cut or changed."""
    sizes = [(400.0, 200.0)] * 2
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path, stages={**TWO_STAGES, "limits": {"max_attempt_pages": 5}})
    calls: list = []
    renders: list = []
    _fakes(monkeypatch, sizes, calls, renders)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    process(source=source, config_path=config, out_dir=out)
    before = _tree(out)
    renders.clear()
    monkeypatch.setattr(
        spread_split, "page_sizes", lambda data, count, **kwargs: [(401.0, 200.0)] * count
    )

    with pytest.raises(
        ValueError,
        match=r"page sizes this Poppler does not report \(page 1: 401.0 x 200.0, recorded "
        r"400.0 x 200.0\). Resume it with the Poppler that started it.",
    ):
        resume_job(out, raise_limits={"max_attempt_pages": 40})

    assert renders == [] and _tree(out) == before


# -- A stage run of a spread job cannot be rerun or bundled ----------------------


@pytest.fixture
def flagged_job(tmp_path, monkeypatch):
    """A finished two-stage spread job whose first stage flagged every page."""
    sizes = [(200.0, 300.0), (400.0, 200.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    calls: list = []
    _fakes(monkeypatch, sizes, calls)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    process(source=source, config_path=_config(tmp_path, stages=TWO_STAGES), out_dir=out)
    return out, source, calls


def _run_config(tmp_path: Path) -> Path:
    path = tmp_path / "run.yml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "run": {"adapter": "t_rerun"},
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_a_stage_run_of_a_spread_job_cannot_be_rerun(flagged_job, tmp_path):
    """The second stop-ship of the 0.10.0 review. A rerun has the archival PDF and no
    carrier: it would read whole PDF pages under the cut pages' numbers and verify."""
    out, _source, calls = flagged_job
    child = out / "attempts" / "local_text"
    plan = yaml.safe_load((child / "rerun-manifest.yml").read_text(encoding="utf-8"))
    # The stage flagged five pages, so without the cuts this queue would be executable.
    audit = json.loads((child / "audit.json").read_text(encoding="utf-8"))
    assert len(audit["review_queue"]) == 5
    assert plan["rerun_executable"] is False
    assert plan["rerun_status"] == "spread_stage"
    assert plan["items"] == []
    assert verify_run(child)["status"] == "pass"

    calls.clear()
    target = tmp_path / "rerun"
    with pytest.raises(ValueError, match="is a stage run of a spread job") as refusal:
        runner.rerun(parent_dir=child, config_path=_run_config(tmp_path), out_dir=target)

    assert "cannot be rerun on its own" in str(refusal.value)
    assert "pageledger resume JOB_DIR" in str(refusal.value)
    assert calls == [] and not target.exists()
    assert verify_job(out)["status"] == "pass"


def test_a_rerun_plan_that_calls_a_spread_stage_executable_is_refused(flagged_job, tmp_path):
    """A stage run written before this rule, or edited, may still advertise a rerun."""
    out, _source, calls = flagged_job
    child = out / "attempts" / "local_text"
    plan_path = child / "rerun-manifest.yml"
    plan = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    audit = json.loads((child / "audit.json").read_text(encoding="utf-8"))
    plan.update(
        rerun_executable=True,
        rerun_status="executable",
        items=[
            {
                "page_id": item["page_id"],
                "page_number": item["page_number"],
                "source": str(_source),
                "action": item["action"],
                "reason": item["reason"],
                "previous_grade": None,
            }
            for item in audit["review_queue"]
        ],
    )
    plan_path.write_text(yaml.safe_dump(plan, sort_keys=False), encoding="utf-8")

    report = verify_run(child)
    assert report["status"] == "fail"
    assert "rerun_plan_mismatch" in {error["code"] for error in report["errors"]}
    calls.clear()
    with pytest.raises(ValueError, match="is a stage run of a spread job"):
        runner.rerun(
            parent_dir=child, config_path=_run_config(tmp_path), out_dir=tmp_path / "rerun"
        )
    assert calls == [] and not (tmp_path / "rerun").exists()


def test_a_stage_run_of_a_page_image_job_reruns_on_its_own_images(tmp_path, monkeypatch):
    """The matching case for page images is sound: a rerun reads the image folder
    again, builds its own carrier, and gives the engine each page's own image."""
    from test_image_sources import png

    images = tmp_path / "scans"
    images.mkdir()
    (images / "page-1.png").write_bytes(png())
    (images / "page-2.png").write_bytes(png(left=b"\x00\x00\xff", right=b"\xff\x00\x00"))
    config = tmp_path / "config.yml"
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "processing": {
                    "local_text": {"adapter": "t_text"},
                    "local_ocr": {"adapter": "t_ocr"},
                    "limits": {"max_attempt_pages": 10},
                },
            }
        ),
        encoding="utf-8",
    )
    seen: list = []

    class Reader(_SpreadAdapter):
        def __init__(self, stage: str) -> None:
            self.stage = stage

        def extract(self, source, *, page_id, page_number, action, prompt=None):
            seen.append((self.stage, page_number, carrier_page(source, page_number).sha256))
            return ExtractionResult(
                TEXT,
                "text",
                1.0,
                "test-spread",
                ["coverage_defect"] if self.stage == "t_text" else [],
                {"pages": 1, "tokens": None, "cost_usd": None},
            )

    monkeypatch.setattr(runner, "load_adapter", lambda name, *args, **kwargs: Reader(name))
    out = tmp_path / "job"
    process(source=images, config_path=config, out_dir=out)
    job = processing._load(out)
    child = out / job["stages"][0]["run_path"]
    plan = yaml.safe_load((child / "rerun-manifest.yml").read_text(encoding="utf-8"))
    assert plan["rerun_status"] == "executable" and len(plan["items"]) == 2

    seen.clear()
    target = tmp_path / "rerun"
    runner.rerun(parent_dir=child, config_path=_run_config(tmp_path), out_dir=target)

    recorded = [image["sha256"] for image in job["source"]["images"]]
    assert seen == [("t_rerun", 1, recorded[0]), ("t_rerun", 2, recorded[1])]
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["inputs"][0]["kind"] == "page_images"
    assert manifest["inputs"][0]["carrier"]["pages"] == [1, 2]
    assert verify_run(target)["status"] == "pass"


def test_a_stage_run_of_a_spread_job_is_not_bundleable(flagged_job, tmp_path):
    from pageledger.replay import ReplayError, bundle_run

    out, _source, _calls = flagged_job
    with pytest.raises(ReplayError, match="page-image or spread sources") as refusal:
        bundle_run(out / "attempts" / "local_text", tmp_path / "bundle")
    assert refusal.value.code == "image_source_unsupported"
    assert not (tmp_path / "bundle").exists()


# -- Cut pages are the job's pages (spec B-T20 to B-T23, B-T28 to B-T30) ----------


def test_pages_option_and_add_pages_count_cut_pages(tmp_path, monkeypatch):
    """A PDF of one single page and one spread is a job of three pages. `--pages` and
    `--add-pages` both name those three, never the two PDF pages."""
    sizes = [(200.0, 300.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    config = _config(tmp_path)
    calls: list = []
    _fakes(monkeypatch, sizes, calls)
    out = tmp_path / "job"

    process(source=source, config_path=config, out_dir=out, pages="3")

    job = processing._load(out)
    assert job["selected_pages"] == [3]
    assert [call[0] for call in calls] == [3]
    document = json.loads((out / "document.json").read_text(encoding="utf-8"))
    assert document["pages"][0]["source_page"] == {"number": 2, "half": "right"}
    # The count in the refusal is the job's three cut pages, not the PDF's two.
    with pytest.raises(ValueError, match="Page 4 is past the end: the source has 3 pages"):
        resume_job(out, add_pages="4")
    # PDF page 2 is cut pages 2 and 3: adding "2" adds its left half only.
    resume_job(out, add_pages="2")
    assert processing._load(out)["selected_pages"] == [2, 3]
    document = json.loads((out / "document.json").read_text(encoding="utf-8"))
    assert [page["source_page"] for page in document["pages"]] == [
        {"number": 2, "half": "left"},
        {"number": 2, "half": "right"},
    ]
    assert verify_job(out)["status"] == "pass"

    with pytest.raises(ValueError, match="Page 4 is past the end: the source has 3 pages"):
        process(source=source, config_path=config, out_dir=tmp_path / "other", pages="4")


def test_sources_and_adapters_that_cannot_take_a_cut_are_refused(tmp_path, monkeypatch):
    sizes = [(400.0, 200.0)]
    config = _config(tmp_path)
    _fakes(monkeypatch, sizes, [])
    text = tmp_path / "notes.txt"
    text.write_text("plain text", encoding="utf-8")
    with pytest.raises(ValueError, match="spread_split cuts the pages of a PDF"):
        process(source=text, config_path=config, out_dir=tmp_path / "a")
    from test_image_sources import png

    folder = tmp_path / "scans"
    folder.mkdir()
    (folder / "page-1.png").write_bytes(png())
    with pytest.raises(ValueError, match="spread_split cuts the pages of a PDF"):
        process(source=folder, config_path=config, out_dir=tmp_path / "b")

    class ImagesOnly(_SpreadAdapter):
        input_types = ("image",)

    monkeypatch.setattr(runner, "load_adapter", lambda *args, **kwargs: ImagesOnly([]))
    with pytest.raises(ValueError, match="the pages of a spread job are not files"):
        process(source=_pdf(tmp_path, sizes), config_path=config, out_dir=tmp_path / "c")
    for name in ("a", "b", "c"):
        assert not (tmp_path / name / "job.json").exists()


def test_two_readers_of_one_pdf_agree_on_source_and_map(tmp_path, monkeypatch):
    """Two jobs that read one PDF with different engines name the same source bytes
    and the same map, so their pages can be compared page for page."""
    sizes = [(200.0, 300.0), (400.0, 200.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    _fakes(monkeypatch, sizes, [])
    documents, adapters = [], []
    for name, stages in (("one", None), ("two", {"local_text": {"adapter": "t_ocr"}})):
        folder = tmp_path / name
        folder.mkdir()
        if stages:
            _staged(monkeypatch, [])
        out = folder / "job"
        process(source=source, config_path=_config(folder, stages=stages), out_dir=out)
        documents.append(json.loads((out / "document.json").read_text(encoding="utf-8")))
        adapters.append(processing._load(out)["policy"]["local_text"]["adapter"])
    first, second = documents
    assert adapters == ["test_spread", "t_ocr"]
    assert first["source"]["sha256"] == second["source"]["sha256"]
    assert first["source"]["spread_split"]["sha256"] == second["source"]["spread_split"]["sha256"]
    assert first["source"]["spread_split"]["pages"] == second["source"]["spread_split"]["pages"]
    for left, right in zip(first["pages"], second["pages"], strict=True):
        assert left["page_number"] == right["page_number"]
        assert left["source_page"] == right["source_page"]
        assert {left["source_sha256"], right["source_sha256"]} == {first["source"]["sha256"]}


def test_two_orders_share_the_source_hash_and_differ_in_the_map_hash(tmp_path, monkeypatch):
    sizes = [(400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    _fakes(monkeypatch, sizes, [])
    jobs = []
    for order in ("ltr", "rtl"):
        folder = tmp_path / order
        folder.mkdir()
        out = folder / "job"
        process(source=source, config_path=_config(folder, split={"order": order}), out_dir=out)
        jobs.append(processing._load(out))
    ltr, rtl = jobs
    assert ltr["source"]["sha256"] == rtl["source"]["sha256"]
    assert ltr["source"]["spread_split"]["sha256"] != rtl["source"]["spread_split"]["sha256"]
    assert [row["half"] for row in ltr["source"]["spread_split"]["pages"]] == ["left", "right"]
    assert [row["half"] for row in rtl["source"]["spread_split"]["pages"]] == ["right", "left"]


def test_verify_passes_without_the_source_and_says_it_is_missing(tmp_path, monkeypatch):
    """Verify re-derives the map from the recorded page sizes and needs no Poppler and
    no PDF. What only the PDF could show, the cuts themselves, it reports as unchecked."""
    sizes = [(200.0, 300.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    _fakes(monkeypatch, sizes, [])
    out = tmp_path / "job"
    process(source=source, config_path=_config(tmp_path), out_dir=out)
    source.unlink()

    def no_poppler(*args, **kwargs):
        raise AssertionError("verify asked Poppler")

    monkeypatch.setattr(spread_split, "page_sizes", no_poppler)
    monkeypatch.setattr(spread_split, "render_png", no_poppler)

    result = verify_job(out)

    assert result["status"] == "pass"
    assert [warning["code"] for warning in result["warnings"]] == ["source_missing"]


def test_a_damaged_pdf_takes_the_container_path(tmp_path, monkeypatch):
    pytest.importorskip("pypdf")
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.4\nthis is not a PDF body\n")
    calls: list = []
    _fakes(monkeypatch, [], calls)
    out = tmp_path / "job"

    result = process(source=source, config_path=_config(tmp_path), out_dir=out)

    job = processing._load(out)
    assert result["status"] == "halted"
    assert job["halt_reason"].startswith("source_container_invalid:")
    assert "spread_split" not in job["source"] and job["source"]["page_count"] is None
    assert calls == []
    assert verify_job(out)["status"] == "pass"


def test_spread_artifacts_validate_against_their_schemas(flagged_job):
    out, _source, _calls = flagged_job
    child = out / "attempts" / "local_text"

    def check(name: str, value) -> None:
        schema = json.loads((SCHEMAS / name).read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(value)

    check("job.schema.json", json.loads((out / "job.json").read_text(encoding="utf-8")))
    check("document.schema.json", json.loads((out / "document.json").read_text(encoding="utf-8")))
    check("manifest.schema.json", json.loads((child / "manifest.json").read_text(encoding="utf-8")))
    check(
        "checkpoint.schema.json",
        json.loads((child / "checkpoint.json").read_text(encoding="utf-8")),
    )
    lines = (child / "provenance.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    for line in lines:
        check("provenance-line.schema.json", json.loads(line))


@pytest.mark.parametrize(
    "name",
    [
        "job.schema.json",
        "document.schema.json",
        "manifest.schema.json",
        "checkpoint.schema.json",
        "provenance-line.schema.json",
    ],
)
def test_no_schema_takes_a_crop_that_starts_below_the_page(name):
    """A cut spans the page's height, so its box starts at 0 in every artifact."""
    text = (SCHEMAS / name).read_text(encoding="utf-8")
    schema = json.loads(text)

    def boxes(node):
        if isinstance(node, dict):
            if set(node.get("required", [])) == {"units", "x", "y", "width", "height"}:
                yield node
            for value in node.values():
                yield from boxes(value)
        elif isinstance(node, list):
            for value in node:
                yield from boxes(value)

    found = list(boxes(schema))
    assert found
    for box in found:
        validator = jsonschema.Draft202012Validator({**box, "$defs": schema.get("$defs", {})})
        crop = {"units": "pdf_points", "x": 0, "y": 0, "width": 200.0, "height": 200.0}
        assert validator.is_valid(crop)
        assert not validator.is_valid({**crop, "y": -1})
        assert not validator.is_valid({**crop, "x": -1})


def test_report_states_the_cut_once_and_in_whole_sentences(tmp_path, monkeypatch):
    sizes = [(200.0, 300.0), (400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    _fakes(monkeypatch, sizes, [])
    out = tmp_path / "job"
    process(source=source, config_path=_config(tmp_path), out_dir=out)

    lines = (out / "report.md").read_text(encoding="utf-8").splitlines()

    assert sum(line.startswith("Source:") for line in lines) == 1
    cut = "The PDF has 2 pages, read here as 3 pages: 1 two-page spread cut at the middle, left page first."
    assert cut in lines
    assert lines[lines.index(cut) + 1] == ""


# -- Tamper matrix (spec B-M01 to B-M15) ------------------------------------------

TAMPER_SIZES = [(200.0, 300.0), (400.0, 200.0), (400.0, 200.0), (420.0, 200.0)]


def _rehash(record: dict) -> None:
    record["sha256"] = spread_split._digest(
        {key: value for key, value in record.items() if key != "sha256"}
    )


def _replan(job: dict, **changed) -> None:
    """Change a setting everywhere it is recorded and plan the rows again to match."""
    record = job["source"]["spread_split"]
    for key, value in changed.items():
        record[key] = value
        job["policy"]["spread_split"][key] = value
        job["config"]["processing"]["spread_split"][key] = value
    job["config_sha256"] = processing.digest(job["config"])
    record["pages"] = spread_split.plan(TAMPER_SIZES, job["policy"]["spread_split"])
    _rehash(record)


def _m01(job):
    job["source"]["spread_split"]["pages"][1]["half"] = "right"


def _m02(job):
    rows = job["source"]["spread_split"]["pages"]
    rows[1], rows[2] = rows[2], rows[1]
    rows[1]["output_page"], rows[2]["output_page"] = 2, 3


def _m03(job):
    job["source"]["spread_split"]["pages"][2]["crop_box"]["x"] += 10


def _m03y(job):
    job["source"]["spread_split"]["pages"][2]["crop_box"]["y"] = 50.0


def _m04(job):
    job["source"]["spread_split"]["pages"][1]["source_w_pt"] = 410.0


def _m04b(job):
    for row in job["source"]["spread_split"]["pages"][1:3]:
        row["source_w_pt"] = 420.0


def _m05(job):
    job["source"]["spread_split"]["pages"].pop()
    job["source"]["page_count"] -= 1


def _m06(job):
    job["source"]["spread_split"]["order"] = "rtl"


def _m09(job):
    del job["source"]["spread_split"]


def _m10(job):
    job["source"]["sha256"] = "a" * 64
    for page in job["pages"]:
        page["source_sha256"] = "a" * 64


def _downgrade(job):
    del job["source"]["spread_split"]
    del job["policy"]["spread_split"]
    del job["config"]["processing"]["spread_split"]
    job["config_sha256"] = processing.digest(job["config"])


@pytest.fixture
def tamper_job(tmp_path, monkeypatch):
    source = _pdf(tmp_path, TAMPER_SIZES)
    _fakes(monkeypatch, TAMPER_SIZES, [])
    out = tmp_path / "job"
    process(source=source, config_path=_config(tmp_path), out_dir=out)
    assert verify_job(out)["status"] == "pass"
    return out


@pytest.mark.parametrize(
    ("mutate", "rehash", "message"),
    [
        pytest.param(_m01, True, "page inventory changed", id="M01-half"),
        pytest.param(_m02, True, "page inventory changed", id="M02-rows-swapped"),
        pytest.param(_m03, True, "page inventory changed", id="M03-crop-x"),
        pytest.param(_m03y, True, "page inventory changed", id="M03-crop-y"),
        pytest.param(_m04, True, "page inventory changed", id="M04-width-one-row"),
        pytest.param(_m04b, True, "page inventory changed", id="M04-width-both-rows"),
        pytest.param(_m05, True, "page", id="M05-last-row-dropped"),
        pytest.param(_m06, True, "page inventory changed", id="M06-order-in-record"),
        pytest.param(
            lambda job: _replan(job, order="rtl"),
            False,
            "changed|disagrees",
            id="M07-order-everywhere",
        ),
        pytest.param(
            lambda job: _replan(job, dpi=150), False, "changed|disagrees", id="M07-dpi-everywhere"
        ),
        pytest.param(
            lambda job: job["source"]["spread_split"].__setitem__("sha256", "f" * 64),
            False,
            "page inventory changed",
            id="M08-hash-only",
        ),
        pytest.param(_m09, False, "page inventory changed", id="M09-map-removed"),
        pytest.param(_m10, False, "changed|disagrees", id="M10-source-hash"),
        pytest.param(_downgrade, False, "unexpected spread map", id="map-removed-everywhere"),
    ],
)
def test_a_changed_job_map_fails_verify(tamper_job, mutate, rehash, message):
    """Each edit is made the careful way: the map's own hash and the job record's
    envelope are recomputed, so only the checks on the map's content can catch it."""
    out = tamper_job
    job = read_record(out / "job.json")
    mutate(job)
    if rehash:
        _rehash(job["source"]["spread_split"])
    write_record(out / "job.json", job)

    result = verify_job(out)

    assert result["status"] == "fail"
    assert re.search(message, result["error"]), result["error"]
    with pytest.raises(ValueError):
        resume_job(out)


def _reseal(child: Path) -> None:
    """Hash an edited stage run again, as a forger who knows PageLedger's format would,
    so the check under test, not the hash chain, is what refuses the edit."""
    path = child / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if "artifact_sha256" in manifest:
        manifest["artifact_sha256"] = artifact_digests(
            {key: child / relative for key, relative in manifest["artifacts"].items()}
        )
    path.write_text(json_text(manifest), encoding="utf-8")
    root = child.parent.parent
    job = read_record(root / "job.json")
    for stage in job["stages"]:
        if root / stage["run_path"] == child and "manifest_sha256" in stage:
            stage["manifest_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_record(root / "job.json", job)


def _edit_manifest(child: Path, change) -> None:
    path = child / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    change(manifest["inputs"][0])
    path.write_text(json_text(manifest), encoding="utf-8")
    _reseal(child)


def _edit_provenance(child: Path, change, page_number: int = 2) -> None:
    path = child / "provenance.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for line in lines:
        if line["source"]["page_number"] == page_number:
            change(line["source"])
    path.write_text(jsonl_text(lines), encoding="utf-8")
    _reseal(child)


@pytest.mark.parametrize(
    ("edit", "change"),
    [
        pytest.param(
            _edit_provenance,
            lambda source: source["spread"].__setitem__("half", "right"),
            id="M12-provenance-half",
        ),
        pytest.param(
            _edit_provenance,
            lambda source: source["spread"]["crop_box"].__setitem__("y", 5.0),
            id="M12-provenance-crop-y",
        ),
        pytest.param(
            _edit_provenance,
            lambda source: source["spread"].__setitem__("source_pdf_page", 3),
            id="M12-provenance-pdf-page",
        ),
        # The run rendered this cut into its carrier, so its line owes the cut's image.
        pytest.param(
            _edit_provenance,
            lambda source: source["spread"].pop("image"),
            id="provenance-image-dropped",
        ),
        pytest.param(
            _edit_manifest,
            lambda entry: entry["spread_split"]["pages"][1].__setitem__("half", "right"),
            id="M11-manifest-row-half",
        ),
        pytest.param(
            _edit_manifest,
            lambda entry: entry["spread_split"]["pages"].pop(),
            id="manifest-row-dropped",
        ),
        pytest.param(
            _edit_manifest,
            lambda entry: entry["carrier"].__setitem__("pages", [9]),
            id="M15-carrier-page-not-in-run",
        ),
        # A page of the run, yet not every page the engine read.
        pytest.param(
            _edit_manifest,
            lambda entry: entry["carrier"].__setitem__("pages", [1]),
            id="M15-carrier-pages-too-few",
        ),
        pytest.param(
            _edit_manifest,
            lambda entry: entry["carrier"].__setitem__("pages", []),
            id="M15-carrier-pages-emptied",
        ),
        pytest.param(
            _edit_manifest,
            lambda entry: entry["carrier"].__setitem__("sha256", "b" * 64),
            id="carrier-hash",
        ),
        pytest.param(
            _edit_manifest,
            lambda entry: entry["spread_split"].__setitem__("sha256", "c" * 64),
            id="manifest-map-hash",
        ),
    ],
)
def test_a_changed_stage_record_fails_verify(flagged_job, edit, change):
    out, _source, _calls = flagged_job
    child = out / "attempts" / "local_text"
    edit(child, change)

    report = verify_run(child)

    job = verify_job(out)
    assert job["status"] == "fail", job
    if report["status"] == "fail":
        # A changed provenance line also differs from its page's recovery record.
        codes = {error["code"] for error in report["errors"]} - {"recovery_record_mismatch"}
        assert codes == {"source_identity_mismatch"}
    else:
        # A stage run alone cannot know the job's map: the job's own check binds it.
        assert "spread map disagrees" in job["error"]


def test_a_changed_checkpoint_row_fails_the_job(flagged_job):
    """Spec B-M11. A stage's recovery record carries its rows; the job compares them
    with its map before it verifies or resumes anything."""
    out, _source, _calls = flagged_job
    path = out / "attempts" / "local_text" / "checkpoint.json"
    checkpoint = read_record(path)
    checkpoint["inputs"][0]["spread_split"]["pages"][1]["half"] = "right"
    write_record(path, checkpoint)

    result = verify_job(out)

    assert result["status"] == "fail"
    assert result["error"] == "Child run spread map disagrees with document job"


@pytest.mark.parametrize(
    "change",
    [
        lambda page: page["source_page"].__setitem__("half", "right"),
        lambda page: page["source_page"].__setitem__("number", 3),
        lambda page: page.pop("source_page"),
        lambda page: page.__setitem__("source_link", "../source.pdf#page=3"),
    ],
    ids=["half", "number", "dropped", "link"],
)
def test_a_changed_source_page_in_the_document_fails_verify(flagged_job, change):
    out, _source, _calls = flagged_job
    path = out / "document.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    change(document["pages"][1])
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    result = verify_job(out)

    assert result["status"] == "fail"
    assert "differs from" in result["error"] or "does not match" in result["error"]


def test_changed_image_evidence_of_a_cut_fails_verify(tmp_path, monkeypatch):
    sizes = [(400.0, 200.0)]
    source = _pdf(tmp_path, sizes)
    config = _config(
        tmp_path,
        stages={
            "start_stage": "image",
            "local_text": None,
            "image": {"adapter": "t_image"},
            "limits": {"max_attempt_pages": 40, "max_image_pages": 40},
        },
    )
    calls: list = []
    _fakes(monkeypatch, sizes, calls)
    _staged(monkeypatch, calls)
    out = tmp_path / "job"
    process(source=source, config_path=config, out_dir=out)
    assert verify_job(out)["status"] == "pass"
    evidence = sorted(out.glob("attempts/*/evidence/*.jpg"))
    assert len(evidence) == 2

    evidence[0].write_bytes(evidence[0].read_bytes() + b"\x00")

    assert verify_job(out)["status"] == "fail"


def test_verify_checks_the_recorded_cuts_and_does_not_make_them_again(flagged_job):
    """What `docs/run-manifest-spec.md` says of verify, held to its word.

    Verify has no Poppler and needs no PDF. A cut's image hash and the renderer's
    name are records of what the run saw: verify checks their form and that they
    agree with the rows, and it cannot tell a changed record of them from a true one.
    """
    out, _source, _calls = flagged_job
    child = out / "attempts" / "local_text"

    def forged(source: dict) -> None:
        source["spread"]["image"]["sha256"] = "a" * 64

    _edit_provenance(child, forged)
    # The page's recovery record holds its provenance line too, so a forger edits both.
    for path in sorted((child / ".checkpoint" / "pages").glob("*.json")):
        record = read_record(path)
        provenance = (record.get("completion") or {}).get("provenance")
        if provenance and provenance["source"]["page_number"] == 2:
            forged(provenance["source"])
            write_record(path, record)
    _edit_manifest(
        child, lambda entry: entry["spread_split"].__setitem__("renderer", "pdftoppm version 9")
    )
    assert verify_run(child)["status"] == "pass"
    # The job holds a stage's manifest to its recovery record, so one edit alone shows.
    assert verify_job(out)["error"] == "Child run spread map disagrees with document job"
    checkpoint = read_record(child / "checkpoint.json")
    checkpoint["inputs"][0]["spread_split"]["renderer"] = "pdftoppm version 9"
    write_record(child / "checkpoint.json", checkpoint)

    assert verify_run(child)["status"] == "pass"
    assert verify_job(out)["status"] == "pass"

    # Their form is checked.
    _edit_provenance(child, lambda source: source["spread"]["image"].__setitem__("sha256", "a"))
    assert verify_run(child)["status"] == "fail"


# -- Real Poppler (spec B-P02 to B-P06) -------------------------------------------


def _painted_pdf(
    path: Path,
    media: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
    *,
    rotate: int = 0,
) -> Path:
    """One page with a black box at `box`, given as x, y, width and height in user space."""
    pypdf = pytest.importorskip("pypdf")
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        FloatObject,
        NameObject,
        NumberObject,
    )

    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(width=media[2] - media[0], height=media[3] - media[1])
    page[NameObject("/MediaBox")] = ArrayObject(FloatObject(value) for value in media)
    if rotate:
        page[NameObject("/Rotate")] = NumberObject(rotate)
    stream = DecodedStreamObject()
    stream.set_data("0 0 0 rg {:g} {:g} {:g} {:g} re f".format(*box).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


@needs_poppler
def test_stdin_render_equals_path_render(tmp_path):
    """Feeding Poppler the verified bytes cuts the same image as naming the file."""
    source = _painted_pdf(tmp_path / "painted.pdf", (0, 0, 200, 100), (100, 0, 100, 100))
    data, _sha256 = spread_split.read_verified(source, None)
    settings = {"dpi": 150, "max_side": 1024}
    for row in spread_split.plan(spread_split.page_sizes(data, 1), settings):
        argv, _size, _resolution = spread_split.render_arguments(
            row, settings, executable=shutil.which("pdftoppm")
        )
        by_path = subprocess.run([*argv[:-1], str(source)], capture_output=True, check=True)
        assert spread_split.render_png(data, row, settings) == by_path.stdout


@needs_poppler
@pytest.mark.parametrize(
    ("media", "box", "rotate"),
    [
        pytest.param((0, 0, 400, 200), (200, 0, 200, 200), 0, id="plain"),
        # The media box starts left of and below the origin: the midline is the middle
        # of the box, not x = 200 of user space.
        pytest.param((-100, -50, 300, 150), (100, -50, 200, 200), 0, id="negative-origin"),
        # A portrait box turned a quarter is the landscape page Poppler renders; its
        # upper half lands on the right.
        pytest.param((0, 0, 200, 400), (0, 200, 200, 200), 90, id="rotated"),
    ],
)
def test_page_sizes_and_halves_follow_the_page_poppler_renders(tmp_path, media, box, rotate):
    from pageledger.alto_adapter import rendered_page_size

    source = _painted_pdf(tmp_path / "page.pdf", media, box, rotate=rotate)
    data, _sha256 = spread_split.read_verified(source, None)

    sizes = spread_split.page_sizes(data, 1)

    assert sizes == [rendered_page_size(source, 1)] == [(400.0, 200.0)]
    settings = {"dpi": 72, "max_side": 512}
    rows = spread_split.plan(sizes, settings)
    assert [row["half"] for row in rows] == ["left", "right"]
    left, right = (spread_split.render_png(data, row, settings) for row in rows)
    assert spread_split._png_size(left) == spread_split._png_size(right) == (200, 200)
    for x_ratio in (0.1, 0.5, 0.9):
        assert _pixel(left, x_ratio, 0.5) == (255, 255, 255)
        assert _pixel(right, x_ratio, 0.5) == (0, 0, 0)


@needs_poppler
def test_carrier_page_has_the_cut_size_and_number(tmp_path):
    """The engine is given a PDF whose page 2 is cut page 2 and nothing else."""
    from pageledger.image_source import carrier

    source = _painted_pdf(tmp_path / "painted.pdf", (0, 0, 400, 200), (200, 0, 200, 200))
    data, _sha256 = spread_split.read_verified(source, None)
    record = spread_split.make_record(spread_split.page_sizes(data, 1), {"dpi": 72})
    images = spread_split.image_source(source, data, record, [2])

    with carrier(images, [2]) as (path, _carrier_sha256):
        listing = subprocess.run(
            [shutil.which("pdfinfo"), "-f", "1", "-l", "2", "-box", str(path)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        pictures = subprocess.run(
            [shutil.which("pdfimages"), "-list", str(path)], capture_output=True, text=True
        ).stdout
        cut = subprocess.run(
            [shutil.which("pdftoppm"), "-f", "2", "-l", "2", "-r", "72", "-png", str(path)],
            capture_output=True,
            check=True,
        ).stdout

    assert re.search(r"^Pages:\s+2$", listing, re.MULTILINE)
    assert len(re.findall(r"MediaBox:\s+0\.00\s+0\.00\s+200\.00\s+200\.00", listing)) == 2
    image_pages = [line.split()[0] for line in pictures.splitlines()[2:]]
    assert image_pages == ["2"]
    assert _pixel(cut, 0.5, 0.5) == (0, 0, 0)


@needs_poppler
def test_review_view_shows_each_half(tmp_path, monkeypatch):
    from pageledger import review_html

    source = _painted_pdf(tmp_path / "painted.pdf", (0, 0, 400, 200), (200, 0, 200, 200))
    calls: list = []
    monkeypatch.setattr(runner, "load_adapter", lambda *args, **kwargs: _SpreadAdapter(calls))
    out = tmp_path / "job"
    process(source=source, config_path=_config(tmp_path), out_dir=out)
    assert [call[:3] for call in calls] == [(1, 200, 200), (2, 200, 200)]
    view = tmp_path / "review"

    review_html.write_review_html(out, view)

    pictures = sorted((view / "images").glob("*.jpg"))
    assert len(pictures) == 2
    assert pictures[0].read_bytes() != pictures[1].read_bytes()
    assert all(picture.read_bytes()[:3] == b"\xff\xd8\xff" for picture in pictures)
    page = (view / "index.html").read_text(encoding="utf-8")
    assert "left half of PDF page 1" in page and "right half of PDF page 1" in page
    assert verify_job(out)["status"] == "pass"


@needs_poppler
def test_truncated_bytes_fail_and_never_render_a_blank_page(tmp_path):
    source = _painted_pdf(tmp_path / "painted.pdf", (0, 0, 400, 200), (200, 0, 200, 200))
    data, _sha256 = spread_split.read_verified(source, None)
    row = spread_split.plan(spread_split.page_sizes(data, 1), {})[0]
    half = data[: len(data) // 2]

    with pytest.raises(spread_split.CutError, match="pdfinfo could not read the spread source"):
        spread_split.page_sizes(half, 1)
    with pytest.raises(spread_split.CutError, match="pdftoppm failed cutting PDF page 1"):
        spread_split.render_png(half, row, {})


@needs_poppler
def test_a_real_spread_job_never_names_its_source_to_a_subprocess(tmp_path, monkeypatch):
    """Spec B-T11 with Poppler itself: one open of the PDF, every Poppler call fed on
    stdin, and the halves an engine was given are the halves of the page."""
    source = _painted_pdf(tmp_path / "painted.pdf", (0, 0, 400, 200), (200, 0, 200, 200))
    seen: list = []
    _staged(monkeypatch, [])
    real = carrier_page

    def keep(path, page_number):
        image = real(path, page_number)
        if image is not None and image.data is not None:
            seen.append((page_number, _pixel(image.data, 0.5, 0.5)))
        return image

    monkeypatch.setattr(sys.modules[__name__], "carrier_page", keep)
    out = tmp_path / "job"

    with _watching(source) as watched:
        result = process(
            source=source, config_path=_config(tmp_path, stages=TWO_STAGES), out_dir=out
        )

    assert result["status"] == "completed"
    assert len(watched["opens"]) == 1, watched["opens"]
    poppler = [argv for argv in watched["argv"] if Path(argv[0]).name in {"pdfinfo", "pdftoppm"}]
    # Apart from asking pdftoppm its version, every call reads the PDF from stdin.
    fed = [Path(argv[0]).name for argv in poppler if argv[-1] == "-"]
    assert fed.count("pdfinfo") == 1 and fed.count("pdftoppm") == 4
    assert all(argv[-1] in {"-", "-v"} for argv in poppler)
    assert not any(str(source) in argument for argv in watched["argv"] for argument in argv)
    assert seen == [(1, (255, 255, 255)), (2, (0, 0, 0))] * 2
    assert verify_job(out)["status"] == "pass"
