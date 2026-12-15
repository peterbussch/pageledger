"""A spread cut keeps every page tied to the archival PDF that supplied it."""

from __future__ import annotations

import hashlib
import json
import shutil
import struct
import zlib
from pathlib import Path

import jsonschema
import pytest
import yaml

from pageledger import processing, spread_split
from pageledger.adapters import ExtractionResult
from pageledger.export import export_job
from pageledger.image_source import carrier_page
from pageledger.processing import process, resume_job, verify_job

TEXT = "A complete synthetic reading with enough plain words to remain useful. " * 8


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        )

    row = b"\0" + b"\xff\xff\xff" * width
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

    def __init__(self, calls: list[tuple[int, int, int, int]]) -> None:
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


def _config(tmp_path: Path, *, keep_whole: str | None = None) -> Path:
    split = {
        "aspect_threshold": 1.15,
        "order": "ltr",
        "dpi": 72,
        "max_side": 256,
    }
    if keep_whole is not None:
        split["keep_whole"] = keep_whole
    path = tmp_path / "config.yml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "processing": {
                    "local_text": {"adapter": "test_spread"},
                    "local_ocr": None,
                    "image": None,
                    "limits": {"max_attempt_pages": 12},
                    "spread_split": split,
                },
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
            }
        ),
        encoding="utf-8",
    )
    return path


def _fakes(monkeypatch, sizes: list[tuple[float, float]], calls):
    monkeypatch.setattr(processing.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(spread_split, "page_sizes", lambda data, count, **kwargs: sizes[:count])
    monkeypatch.setattr(spread_split, "renderer_version", lambda: "pdftoppm test build")
    monkeypatch.setattr(
        spread_split,
        "render_png",
        lambda data, row, settings: _png(*spread_split.render_arguments(row, settings)[1]),
    )

    from pageledger import runner

    monkeypatch.setattr(runner, "load_adapter", lambda *args, **kwargs: _SpreadAdapter(calls))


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
    with pytest.raises(ValueError, match="2 GiB"):
        spread_split.read_verified(path, None, limit=2)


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
    schemas = Path(__file__).parents[2] / "schemas"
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
    with pytest.raises(ValueError, match="at most 2 GiB"):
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


@pytest.mark.skipif(
    shutil.which("pdftoppm") is None or shutil.which("pdfinfo") is None,
    reason="Poppler is unavailable",
)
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
