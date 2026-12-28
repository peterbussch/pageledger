"""The vision adapter reading a page in tiles: one image and one request per planned box."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from pageledger import vision
from pageledger.adapters import AdapterFailure
from pageledger.image_evidence import validate_input_evidence, validate_tile_text
from pageledger.layout import GRID
from pageledger.tiling import plan_sha256, plan_tiles

STUB_PDFTOPPM = """\
#!{python}
import json, os, struct, sys
args = sys.argv[1:]
if args == ["-v"]:
    print("pdftoppm version stub", file=sys.stderr)
    sys.exit(0)
with open(os.environ["STUB_PDFTOPPM_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
calls = len(open(os.environ["STUB_PDFTOPPM_LOG"]).read().splitlines())
if "-W" in args:
    width, height = int(args[args.index("-W") + 1]), int(args[args.index("-H") + 1])
else:  # a whole page, -scale-to N
    width = height = int(args[args.index("-scale-to") + 1])
if calls > int(os.environ.get("STUB_PDFTOPPM_GOOD", "999")):
    width -= int(os.environ.get("STUB_PDFTOPPM_SHORT", "0"))
jpeg = (
    b"\\xff\\xd8\\xff\\xc0" + struct.pack(">H B H H B", 17, 8, height, width, 3)
    + b"\\x01\\x11\\x00\\x02\\x11\\x00\\x03\\x11\\x00"
    + b"\\xff\\xda\\x00\\x0c\\x03\\x01\\x00\\x02\\x11\\x03\\x11\\x00\\x3f\\x00\\x00\\xff\\xd9"
)
open(args[-1] + ".jpg", "wb").write(jpeg)
"""


def stub_pdftoppm(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a pdftoppm first on PATH that writes a header-only JPEG of the asked size."""
    directory.mkdir(exist_ok=True)
    script = directory / "pdftoppm"
    script.write_text(STUB_PDFTOPPM.format(python=sys.executable))
    script.chmod(0o755)
    log = directory / "pdftoppm.log"
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STUB_PDFTOPPM_LOG", str(log))
    return log


def column_layout(columns: int = 3, lines: int = 30) -> dict:
    """Numbered lines in ``columns`` columns, each line 1/60 of the page tall."""
    width = GRID // columns
    items = []
    for column in range(columns):
        for line in range(lines):
            y0 = 20_000 + line * 30_000
            items.append(
                {
                    "box": [
                        column * width + 10_000,
                        y0,
                        (column + 1) * width - 10_000,
                        y0 + 16_000,
                    ],
                    "text": f"{column + 1}.{line + 1:02d} entry",
                }
            )
    return {"units": "page_millionths", "level": "line", "items": items, "source": {}}


def column_plan(**settings) -> dict:
    options = {"min_line_pixels": 20, "max_tiles": 24, "max_image_side": 1024, **settings}
    return plan_tiles(column_layout(), page_width=600.0, page_height=800.0, **options)


def reply(text: str, *, model: str = "served", finish: str = "stop", tokens: int = 5) -> dict:
    return {
        "model": model,
        "choices": [{"message": {"content": text}, "finish_reason": finish}],
        "usage": {"total_tokens": tokens},
    }


class Replies:
    """Stands in for VisionAdapter._post: answers each request in turn."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.bodies: list[dict] = []

    def __call__(self, body: bytes) -> dict:
        self.bodies.append(json.loads(body))
        answer = self.answers.pop(0)
        if isinstance(answer, AdapterFailure):
            raise answer
        return answer


@pytest.fixture
def tiled(tmp_path, monkeypatch):
    log = stub_pdftoppm(tmp_path / "bin", monkeypatch)
    source = tmp_path / "page.pdf"
    source.write_bytes(b"%PDF-1.4 stand-in")
    run = tmp_path / "run"
    run.mkdir()
    plan = column_plan()

    def read(answers, plan=plan, page_id="p1", **options):
        adapter = vision.VisionAdapter(
            base_url="http://127.0.0.1:9/v1",
            model="requested",
            max_image_side=plan["settings"]["max_image_side"],
            evidence_dir=str(run / "evidence"),
            tiles=plan,
            **options,
        )
        replies = Replies(answers)
        monkeypatch.setattr(adapter, "_post", replies)
        result = adapter.extract(
            source, page_id=page_id, page_number=1, action="transcribe_text", prompt="Read."
        )
        return result, replies

    return read, plan, run, source, log


def test_each_tile_is_its_own_image_and_request_and_the_texts_join_in_plan_order(tiled):
    read, plan, run, source, log = tiled
    count = len(plan["tiles"])
    assert count > 3
    result, replies = read([reply(f"text {n}") for n in range(count)])
    assert result.content == "\n".join(f"text {n}" for n in range(count))
    assert result.model == "served"
    assert result.usage["tokens"] == 5 * count
    evidence = result.input_evidence
    assert evidence["kind"] == "page_tiles"
    assert evidence["plan_sha256"] == plan_sha256(plan)
    assert [tile["tile_id"] for tile in evidence["tiles"]] == [t["tile_id"] for t in plan["tiles"]]
    validate_input_evidence(evidence, root=run, page_number=1)
    validate_tile_text(evidence, result.content)
    # The same prompt goes with every tile, so the page's prompt hash holds for all.
    assert {body["messages"][0]["content"][0]["text"] for body in replies.bodies} == {"Read."}
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == count
    for tile, planned, args in zip(evidence["tiles"], plan["tiles"], calls, strict=True):
        assert (run / tile["artifact"]).is_file()
        assert tile["artifact"] == f"evidence/p1-{planned['tile_id']}.jpg"
        assert {"-r", "-x", "-y", "-W", "-H", "-jpeg"} <= set(args)
        assert "-scale-to" not in args
        dpi = float(args[args.index("-r") + 1])
        assert max(tile["width"], tile["height"]) <= 1024
        crop, pixel = tile["crop"], 72 / dpi
        for start, size, key in (("x", "width", "x"), ("y", "height", "y")):
            assert abs(crop[start] - planned[key]) <= pixel
            assert abs(crop[start] + crop[size] - planned[key] - planned[size]) <= pixel


def test_a_tile_the_model_will_not_read_is_failed_and_the_page_goes_on(tiled):
    read, plan, run, _, _ = tiled
    count = len(plan["tiles"])
    answers = [reply(f"text {n}") for n in range(count)]
    answers[1] = reply("cut off", finish="length")
    result, _ = read(answers)
    tiles = result.input_evidence["tiles"]
    assert tiles[1]["outcome"] == "failed"
    assert tiles[1]["failure_code"] == "MODEL_OUTPUT_TRUNCATED"
    assert tiles[1]["text_offset"] is None
    assert "cut off" not in result.content
    assert result.content.startswith("text 0\ntext 2\n")
    validate_tile_text(result.input_evidence, result.content)


def test_an_empty_tile_is_read_as_empty_only_where_the_layout_found_nothing(tiled):
    read, plan, *_ = tiled
    answers = [reply(f"text {n}") for n in range(len(plan["tiles"]))]
    answers[0] = reply("")
    result, _ = read(answers)
    assert result.input_evidence["tiles"][0]["failure_code"] == "MODEL_EMPTY_RESPONSE"

    # The top half of one column: the tile below it holds no line.
    layout = column_layout(columns=1, lines=12)
    sparse = plan_tiles(
        layout,
        page_width=600.0,
        page_height=800.0,
        min_line_pixels=20,
        max_tiles=24,
        max_image_side=256,
    )
    blank = [n for n, tile in enumerate(sparse["tiles"]) if not tile["layout_items"]]
    assert blank
    answers = [reply("" if n in blank else f"text {n}") for n in range(len(sparse["tiles"]))]
    result, _ = read(answers, plan=sparse, page_id="p2")
    assert all(tile["outcome"] == "completed" for tile in result.input_evidence["tiles"])

    # Without a layout nothing says a tile is blank, and a page that reads empty fails.
    whole = plan_tiles(
        None,
        page_width=600.0,
        page_height=800.0,
        min_line_pixels=20,
        max_tiles=24,
        max_image_side=1024,
    )
    with pytest.raises(AdapterFailure) as caught:
        read([reply("")], plan=whole, page_id="p3")
    assert caught.value.code == "MODEL_EMPTY_RESPONSE"


@pytest.mark.parametrize(("code", "status"), [("MODEL_QUOTA", 402), ("MODEL_RATE_LIMIT", 429)])
def test_a_quota_or_rate_limit_failure_stops_the_page_with_the_tiles_read_so_far(
    tiled, code, status
):
    read, plan, run, _, log = tiled
    answers = [reply("text 0"), AdapterFailure(code, http_status=status), reply("never")]
    with pytest.raises(AdapterFailure) as caught:
        read(answers)
    assert caught.value.code == code
    partial = caught.value.partial_result
    assert partial.content == "text 0"
    tiles = partial.input_evidence["tiles"]
    assert [(t["tile_id"], t["outcome"], t["failure_code"]) for t in tiles] == [
        ("t01", "completed", None),
        ("t02", "failed", code),
    ]
    # Tiles never sent are neither rendered nor listed; the plan lists them all.
    assert len(log.read_text().splitlines()) == 2
    validate_input_evidence(partial.input_evidence, root=run)
    validate_tile_text(partial.input_evidence, partial.content)


def test_an_auth_failure_stops_the_page_with_the_tiles_read_so_far(tiled):
    read, plan, run, _, log = tiled
    answers = [reply("text 0"), AdapterFailure("MODEL_AUTH", http_status=401), reply("never")]
    with pytest.raises(AdapterFailure) as caught:
        read(answers)
    assert caught.value.code == "MODEL_AUTH"
    partial = caught.value.partial_result
    assert partial.content == "text 0"
    tiles = partial.input_evidence["tiles"]
    assert [(t["tile_id"], t["outcome"], t["failure_code"]) for t in tiles] == [
        ("t01", "completed", None),
        ("t02", "failed", "MODEL_AUTH"),
    ]
    assert len(log.read_text().splitlines()) == 2
    validate_input_evidence(partial.input_evidence, root=run)
    validate_tile_text(partial.input_evidence, partial.content)


def test_tiles_served_by_different_models_fail_the_page(tiled):
    read, plan, _, _, _ = tiled
    answers = [reply(f"text {n}") for n in range(len(plan["tiles"]))]
    answers[2] = reply("text 2", model="other")
    with pytest.raises(AdapterFailure) as caught:
        read(answers)
    assert caught.value.code == "MODEL_INVALID_RESPONSE"


def test_a_render_of_the_wrong_size_is_a_render_error(tiled, monkeypatch):
    read, *_ = tiled
    monkeypatch.setenv("STUB_PDFTOPPM_SHORT", "5")
    monkeypatch.setenv("STUB_PDFTOPPM_GOOD", "0")
    with pytest.raises(AdapterFailure) as caught:
        read([])
    assert caught.value.code == "IMAGE_RENDER_ERROR"
    assert caught.value.partial_result is None


def test_a_render_failure_after_paid_tiles_keeps_them_as_a_partial(tiled, monkeypatch):
    read, _, run, _, _ = tiled
    monkeypatch.setenv("STUB_PDFTOPPM_SHORT", "5")
    monkeypatch.setenv("STUB_PDFTOPPM_GOOD", "2")
    with pytest.raises(AdapterFailure) as caught:
        read([reply("text 0"), reply("text 1")])
    assert caught.value.code == "IMAGE_RENDER_ERROR"
    partial = caught.value.partial_result
    assert [tile["tile_id"] for tile in partial.input_evidence["tiles"]] == ["t01", "t02"]
    assert partial.content == "text 0\ntext 1"
    validate_input_evidence(partial.input_evidence, root=run)


def test_text_that_does_not_match_its_tiles_is_refused(tiled):
    read, plan, *_ = tiled
    result, _ = read([reply(f"text {n}") for n in range(len(plan["tiles"]))])
    for changed in (result.content + "x", result.content.replace("text 1", "text 9", 1)):
        with pytest.raises(ValueError, match="Image evidence invalid"):
            validate_tile_text(result.input_evidence, changed)


def test_tiles_need_evidence_and_the_planned_image_size(tmp_path):
    plan = column_plan()
    base = {"base_url": "http://127.0.0.1:9/v1", "model": "m", "tiles": plan}
    with pytest.raises(ValueError, match="evidence_dir"):
        vision.VisionAdapter(**base, max_image_side=1024)
    evidence = str(tmp_path / "evidence")
    with pytest.raises(ValueError, match="max_image_side"):
        vision.VisionAdapter(**base, max_image_side=2048, evidence_dir=evidence)
    broken = {**plan, "tiles": plan["tiles"][1:]}
    with pytest.raises(ValueError, match="vision tiles"):
        vision.VisionAdapter(
            **{**base, "tiles": broken}, max_image_side=1024, evidence_dir=evidence
        )


# -- The crop conversion, checked on the real renderer ----------------------------

CORNERS = b"1 0 0 rg 0 80 20 20 re f 0 1 0 rg 180 80 20 20 re f 0 0 1 rg 0 0 20 20 re f 0 0 0 rg 180 0 20 20 re f"
COLOURS = {(255, 0, 0): "red", (0, 255, 0): "green", (0, 0, 255): "blue", (0, 0, 0): "black"}


def corner_pdf(path: Path, *, rotate: int = 0, origin: int = 0, cropbox: bool = False) -> Path:
    """A 200 x 100 pt page with a 20 pt square in each corner: red top left, green
    top right, blue bottom left, black bottom right (before /Rotate)."""
    o = origin
    content = b"1 0 0 1 %d %d cm " % (o, o) + CORNERS
    box = b"/MediaBox [%d %d %d %d]" % (o, o, o + 200, o + 100)
    if cropbox:
        box += b" /CropBox [%d %d %d %d]" % (o + 30, o + 10, o + 150, o + 90)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R " + box + b" /Rotate %d /Contents 4 0 R >>" % rotate,
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    data += b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    path.write_bytes(bytes(data))
    return path


def _ppm(path: Path):
    data = path.read_bytes()
    _, width, height, _, pixels = data.split(maxsplit=4)
    width, height = int(width), int(height)

    def colour(x, y):
        index = (y * width + x) * 3
        return COLOURS.get(tuple(pixels[index : index + 3]), "other")

    return width, height, colour


real_poppler = pytest.mark.skipif(
    shutil.which("pdftoppm") is None or shutil.which("pdfinfo") is None,
    reason="needs Poppler (pdftoppm and pdfinfo)",
)


@real_poppler
@pytest.mark.parametrize(
    "rotate, page, corners",
    [
        (0, (200, 100), ("red", "green", "blue", "black")),
        (90, (100, 200), ("blue", "red", "black", "green")),
        (180, (200, 100), ("black", "blue", "green", "red")),
        (270, (100, 200), ("green", "black", "red", "blue")),
    ],
)
@pytest.mark.parametrize("origin", [0, 15])
@pytest.mark.parametrize("dpi", [None, 100.5])
def test_poppler_renders_each_planned_box_at_the_page_corners(
    tmp_path, monkeypatch, rotate, page, corners, origin, dpi
):
    """Tile boxes are in points of the page as rendered (media box, after /Rotate),
    from its top-left corner; ``-r -x -y -W -H`` crops exactly that box."""
    from pageledger.alto_adapter import rendered_page_size

    source = corner_pdf(tmp_path / "page.pdf", rotate=rotate, origin=origin)
    assert rendered_page_size(source, 1) == page
    _spy(tmp_path / "bin", monkeypatch)
    adapter = vision.VisionAdapter(base_url="http://127.0.0.1:9/v1", model="m", max_image_side=256)
    width, height = page
    boxes = [(0, 0), (width - 20, 0), (0, height - 20), (width - 20, height - 20)]
    for (x, y), expected in zip(boxes, corners, strict=True):
        tile = {"x": x, "y": y, "width": 20, "height": 20, "max_dpi": dpi}
        jpeg, used, _, crop = adapter._render_tile(source, 1, tile)
        w, h, colour = _ppm(tmp_path / "bin" / "out.ppm")
        assert (w, h) == vision.jpeg_dimensions(jpeg)
        assert colour(w // 2, h // 2) == expected
        assert {colour(2, 2), colour(w - 3, h - 3)} == {expected}
        assert abs(crop["x"] - x) <= 72 / used and abs(crop["y"] - y) <= 72 / used


@real_poppler
def test_poppler_renders_the_media_box_even_when_a_crop_box_is_smaller(tmp_path, monkeypatch):
    from pageledger.alto_adapter import rendered_page_size

    source = corner_pdf(tmp_path / "page.pdf", cropbox=True)
    assert rendered_page_size(source, 1) == (200, 100)
    _spy(tmp_path / "bin", monkeypatch)
    adapter = vision.VisionAdapter(base_url="http://127.0.0.1:9/v1", model="m", max_image_side=256)
    adapter._render_tile(source, 1, {"x": 180, "y": 80, "width": 20, "height": 20, "max_dpi": 72})
    w, h, colour = _ppm(tmp_path / "bin" / "out.ppm")
    assert (w, h) == (20, 20) and colour(10, 10) == "black"


def _spy(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real pdftoppm as asked, then again without -jpeg so the test can read
    the very crop's pixels (``out.ppm`` in ``directory``)."""
    real = shutil.which("pdftoppm")
    assert real is not None
    directory.mkdir()
    real_run = vision._run_ocr_command

    def run(argv, **kwargs):
        real_run(argv, **kwargs)
        plain = [a for a in argv[1:-1] if a not in ("-jpeg", "-jpegopt")]
        plain = [a for a in plain if not a.startswith("quality=")]
        subprocess.run([real, *plain, str(directory / "out")], check=True)

    monkeypatch.setattr(vision, "_run_ocr_command", run)


def test_stub_jpeg_header_matches_the_reader():
    width, height = 7, 5
    jpeg = (
        b"\xff\xd8\xff\xc0"
        + struct.pack(">H B H H B", 17, 8, height, width, 3)
        + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
        + b"\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00\x00\xff\xd9"
    )
    assert vision.jpeg_dimensions(jpeg) == (width, height)


def test_an_unusable_usage_number_on_one_tile_keeps_every_paid_tile(tiled):
    read, plan, run, _, _ = tiled
    count = len(plan["tiles"])
    answers = [reply(f"text {n}") for n in range(count)]
    # A JSON integer too large for a float, as a broken gateway might report.
    answers[-1]["usage"] = {"total_tokens": 5, "cost_usd": 10**400}
    result, _ = read(answers)
    assert result.content.startswith("text 0")
    assert result.usage["tokens"] == 5 * count and result.usage["cost_usd"] is None
    assert len(result.input_evidence["tiles"]) == count


def test_a_prompt_too_long_for_any_tile_is_refused_before_anything_is_paid(tiled, monkeypatch):
    _, plan, run, source, log = tiled
    adapter = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="requested",
        max_image_side=plan["settings"]["max_image_side"],
        evidence_dir=str(run / "evidence"),
        tiles=plan,
    )
    monkeypatch.setattr(adapter, "_post", lambda body: pytest.fail("nothing may be sent"))
    with pytest.raises(ValueError, match="prompt is too long"):
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="x" * 70_000
        )
    assert not log.exists() or not log.read_text()


# -- Bounded parallel tile extraction ---------------------------------------------


def _stub_tile_jpeg(width: int, height: int = 8) -> bytes:
    return (
        b"\xff\xd8\xff\xc0"
        + struct.pack(">H B H H B", 17, 8, height, width, 3)
        + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
        + b"\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00\x00\xff\xd9"
    )


def _six_tile_plan() -> dict:
    plan = column_plan(max_tiles=6)
    assert len(plan["tiles"]) == 6
    return plan


def _tile_index_from_body(body: bytes) -> int:
    import base64

    url = json.loads(body)["messages"][0]["content"][1]["image_url"]["url"]
    jpeg = base64.b64decode(url.split(",", 1)[1])
    width, _ = vision.jpeg_dimensions(jpeg)
    return width - 100


def _make_parallel_adapter(run: Path, plan: dict, *, tile_concurrency: int) -> vision.VisionAdapter:
    return vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="requested",
        max_image_side=plan["settings"]["max_image_side"],
        evidence_dir=str(run / "evidence"),
        tiles=plan,
        tile_concurrency=tile_concurrency,
    )


def _fake_render_fn(plan: dict, *, on_tile=None):
    index_by_id = {tile["tile_id"]: idx for idx, tile in enumerate(plan["tiles"])}

    def render(_source: Path, _page_number: int, tile: dict):
        idx = index_by_id[tile["tile_id"]]
        if on_tile is not None:
            on_tile(idx, tile)
        jpeg = _stub_tile_jpeg(100 + idx, 8)
        crop = {
            "kind": "box",
            "units": "pdf_points",
            "x": float(tile["x"]),
            "y": float(tile["y"]),
            "width": float(tile["width"]),
            "height": float(tile["height"]),
        }
        return jpeg, 150.0, ["-r", "150.0000"], crop

    return render


@pytest.mark.parametrize("bad", [0, -1, 17, True, "2"])
def test_tile_concurrency_validation_rejects_invalid_values(tmp_path, bad):
    with pytest.raises(ValueError, match="tile_concurrency"):
        vision.VisionAdapter(
            base_url="http://127.0.0.1:9/v1",
            model="m",
            tile_concurrency=bad,
        )


@pytest.mark.parametrize("good", [1, 16])
def test_tile_concurrency_validation_accepts_bounds(good):
    adapter = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        tile_concurrency=good,
    )
    assert adapter.tile_concurrency == good


def test_parallel_tile_extraction_runs_concurrently_and_matches_serial_output(tiled, monkeypatch):
    import threading
    import time

    _, _, base_run, source, _ = tiled
    plan = _six_tile_plan()

    def make_reply(idx: int) -> dict:
        return {
            "model": "served",
            "provider": "p",
            "choices": [{"message": {"content": f"tile-text-{idx}"}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 10 + idx, "cost_usd": 0.01 * (idx + 1)},
        }

    # Serial baseline
    serial_run = base_run / "serial"
    serial_run.mkdir()
    serial_adapter = _make_parallel_adapter(serial_run, plan, tile_concurrency=1)
    monkeypatch.setattr(serial_adapter, "_render_tile", _fake_render_fn(plan))
    monkeypatch.setattr(
        serial_adapter, "_post", lambda body: make_reply(_tile_index_from_body(body))
    )
    serial_res = serial_adapter.extract(
        source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
    )

    # Parallel run with concurrency proof (Barrier) and reversed delays
    par_run = base_run / "parallel"
    par_run.mkdir()
    par_adapter = _make_parallel_adapter(par_run, plan, tile_concurrency=2)
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def parallel_post(body: bytes) -> dict:
        nonlocal in_flight, max_in_flight
        idx = _tile_index_from_body(body)
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            if idx in (0, 1):
                barrier.wait()
            # Reversed delays so later tiles finish before earlier tiles.
            time.sleep(0.02 * (5 - idx))
            return make_reply(idx)
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(par_adapter, "_render_tile", _fake_render_fn(plan))
    monkeypatch.setattr(par_adapter, "_post", parallel_post)
    par_res = par_adapter.extract(
        source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
    )

    assert max_in_flight >= 2
    assert par_res.content == serial_res.content
    assert par_res.usage["tokens"] == serial_res.usage["tokens"]
    assert par_res.usage["cost_usd"] == serial_res.usage["cost_usd"]
    serial_tiles = serial_res.input_evidence["tiles"]
    par_tiles = par_res.input_evidence["tiles"]
    assert [t["tile_id"] for t in par_tiles] == [t["tile_id"] for t in serial_tiles]
    for pt, st in zip(par_tiles, serial_tiles, strict=True):
        assert pt["outcome"] == st["outcome"] == "completed"
        assert pt["text_offset"] == st["text_offset"]
        assert pt["text_length"] == st["text_length"]
        assert pt["text_sha256"] == st["text_sha256"]
    validate_input_evidence(par_res.input_evidence, root=par_run, page_number=1)
    validate_tile_text(par_res.input_evidence, par_res.content)


@pytest.mark.parametrize(("code", "status"), [("MODEL_RATE_LIMIT", 429), ("MODEL_AUTH", 401)])
def test_parallel_tile_extraction_stops_submitting_on_page_stopping_failure(
    tiled, monkeypatch, code, status
):
    import threading

    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)
    barrier = threading.Barrier(2, timeout=5)
    t1_observed = threading.Event()
    rendered: list[int] = []
    sent: list[int] = []
    lock = threading.Lock()
    orig_wait = vision.wait

    def tracked_wait(fs, *args, **kwargs):
        done, not_done = orig_wait(fs, *args, **kwargs)
        if any(f.result().stop_error is not None for f in done):
            t1_observed.set()
        return done, not_done

    def on_tile(idx: int, _tile: dict) -> None:
        with lock:
            rendered.append(idx)

    def post(body: bytes) -> dict:
        idx = _tile_index_from_body(body)
        with lock:
            sent.append(idx)
        if idx in (0, 1):
            barrier.wait()
        if idx == 1:
            raise AdapterFailure(code, http_status=status)
        if idx == 0:
            assert t1_observed.wait(timeout=5)
        return reply(f"text {idx}")

    monkeypatch.setattr(vision, "wait", tracked_wait)
    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan, on_tile=on_tile))
    monkeypatch.setattr(adapter, "_post", post)
    with pytest.raises(AdapterFailure) as caught:
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
        )
    assert caught.value.code == code
    assert caught.value.http_status == status
    assert sorted(rendered) == [0, 1]
    assert sorted(sent) == [0, 1]
    partial = caught.value.partial_result
    assert partial is not None
    assert partial.content == "text 0"
    tiles = partial.input_evidence["tiles"]
    assert [(t["tile_id"], t["outcome"], t["failure_code"]) for t in tiles] == [
        ("t01", "completed", None),
        ("t02", "failed", code),
    ]
    validate_input_evidence(partial.input_evidence, root=run, page_number=1)
    validate_tile_text(partial.input_evidence, partial.content)


def test_parallel_tile_extraction_continues_past_non_stopping_failure(tiled, monkeypatch):
    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)

    def post(body: bytes) -> dict:
        idx = _tile_index_from_body(body)
        if idx == 1:
            return reply("cut off", finish="length")
        return reply(f"text {idx}")

    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan))
    monkeypatch.setattr(adapter, "_post", post)
    result = adapter.extract(
        source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
    )
    tiles = result.input_evidence["tiles"]
    assert [(t["tile_id"], t["outcome"], t["failure_code"]) for t in tiles] == [
        ("t01", "completed", None),
        ("t02", "failed", "MODEL_OUTPUT_TRUNCATED"),
        ("t03", "completed", None),
        ("t04", "completed", None),
        ("t05", "completed", None),
        ("t06", "completed", None),
    ]
    assert result.content == "text 0\ntext 2\ntext 3\ntext 4\ntext 5"
    validate_input_evidence(result.input_evidence, root=run, page_number=1)
    validate_tile_text(result.input_evidence, result.content)


def test_parallel_tile_extraction_render_error_stops_new_tiles_and_keeps_in_flight(
    tiled, monkeypatch
):
    import threading

    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)
    t01_in_post = threading.Event()
    t02_observed = threading.Event()
    rendered: list[int] = []
    lock = threading.Lock()
    orig_wait = vision.wait

    def tracked_wait(fs, *args, **kwargs):
        done, not_done = orig_wait(fs, *args, **kwargs)
        if any(f.result().render_error is not None for f in done):
            t02_observed.set()
        return done, not_done

    def on_tile(idx: int, _tile: dict) -> None:
        with lock:
            rendered.append(idx)
        if idx == 1:
            assert t01_in_post.wait(timeout=5)
            raise AdapterFailure("IMAGE_RENDER_ERROR")

    def post(body: bytes) -> dict:
        idx = _tile_index_from_body(body)
        if idx == 0:
            t01_in_post.set()
            assert t02_observed.wait(timeout=5)
        return reply(f"text {idx}")

    monkeypatch.setattr(vision, "wait", tracked_wait)
    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan, on_tile=on_tile))
    monkeypatch.setattr(adapter, "_post", post)
    with pytest.raises(AdapterFailure) as caught:
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
        )
    assert caught.value.code == "IMAGE_RENDER_ERROR"
    assert sorted(rendered) == [0, 1]
    partial = caught.value.partial_result
    assert partial is not None
    assert partial.content == "text 0"
    assert [t["tile_id"] for t in partial.input_evidence["tiles"]] == ["t01"]
    validate_input_evidence(partial.input_evidence, root=run, page_number=1)
    validate_tile_text(partial.input_evidence, partial.content)


def test_remote_tile_concurrency_above_four_emits_warning():
    import warnings

    with pytest.warns(UserWarning, match=r"tile_concurrency=8.*429"):
        vision.VisionAdapter(
            base_url="https://api.example.com/v1",
            model="m",
            allow_remote=True,
            tile_concurrency=8,
        )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        vision.VisionAdapter(
            base_url="https://api.example.com/v1",
            model="m",
            allow_remote=True,
            tile_concurrency=4,
        )
        vision.VisionAdapter(
            base_url="http://127.0.0.1:9/v1",
            model="m",
            tile_concurrency=16,
        )
    assert not caught


def test_parallel_tile_429_shares_backoff_window_across_workers(monkeypatch):
    import email.message
    import io
    import threading
    import time
    import urllib.error
    import urllib.request

    adapter = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        tile_concurrency=2,
    )
    lock = threading.Lock()
    first_429_at: list[float] = []
    w2_open_at: list[float] = []
    backoff_recorded = threading.Event()
    calls = {"n": 0}
    errors: list[BaseException] = []
    orig_record = adapter._record_rate_limit_backoff

    def tracked_record(delay: float) -> float:
        until = orig_record(delay)
        backoff_recorded.set()
        return until

    class _FakeResponse:
        def __init__(self, payload: dict) -> None:
            self._data = json.dumps(payload).encode("utf-8")
            self._pos = 0

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read1(self, size: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            chunk = self._data[self._pos : None if size < 0 else self._pos + size]
            self._pos += len(chunk)
            return chunk

        read = read1

    class _FakeOpener:
        def open(self, request, timeout=None):
            tag = json.loads(request.data.decode("utf-8"))["messages"][0]["content"]
            now = time.monotonic()
            with lock:
                calls["n"] += 1
                if tag == "w1" and not first_429_at:
                    first_429_at.append(now)
                    hdrs = email.message.Message()
                    hdrs["Retry-After"] = "0.12"
                    raise urllib.error.HTTPError(
                        request.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"")
                    )
                if tag == "w2":
                    w2_open_at.append(now)
            return _FakeResponse(reply(f"ok-{tag}"))

    monkeypatch.setattr(adapter, "_record_rate_limit_backoff", tracked_record)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_kw: _FakeOpener())

    def _run(tag: str) -> None:
        try:
            if tag == "w2":
                assert backoff_recorded.wait(timeout=5)
            body = json.dumps({"messages": [{"role": "user", "content": tag}]}).encode("utf-8")
            res = adapter._post(body)
            assert res["choices"][0]["message"]["content"] == f"ok-{tag}"
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    t1 = threading.Thread(target=_run, args=("w1",))
    t2 = threading.Thread(target=_run, args=("w2",))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not errors
    assert len(first_429_at) == 1
    assert len(w2_open_at) == 1
    elapsed = w2_open_at[0] - first_429_at[0]
    assert elapsed >= 0.08, (
        f"Expected sibling worker to wait out 429 window, elapsed={elapsed:.3f}s"
    )


def test_parallel_tile_429_does_not_resend_early_when_sibling_sets_longer_window(monkeypatch):
    import email.message
    import io
    import time
    import urllib.error
    import urllib.request

    adapter = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        tile_concurrency=2,
    )
    # Sibling already established a 0.16s shared backoff window.
    long_start = time.monotonic()
    adapter._record_rate_limit_backoff(0.16)
    attempts: list[float] = []

    class _FakeResponse:
        def __init__(self, payload: dict) -> None:
            self._data = json.dumps(payload).encode("utf-8")
            self._pos = 0

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read1(self, size: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            chunk = self._data[self._pos : None if size < 0 else self._pos + size]
            self._pos += len(chunk)
            return chunk

        read = read1

    class _FakeOpener:
        def open(self, request, timeout=None):
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                # Simulate another sibling pushing the shared window out while w1 was in flight,
                # while w1 itself receives a much shorter Retry-After.
                adapter._record_rate_limit_backoff(0.16)
                hdrs = email.message.Message()
                hdrs["Retry-After"] = "0.02"
                raise urllib.error.HTTPError(
                    request.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"")
                )
            return _FakeResponse(reply("ok"))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_kw: _FakeOpener())
    body = json.dumps({"messages": [{"role": "user", "content": "w1"}]}).encode("utf-8")
    res = adapter._post(body)
    assert res["choices"][0]["message"]["content"] == "ok"
    assert len(attempts) == 2
    assert attempts[0] - long_start >= 0.12
    retry_gap = attempts[1] - attempts[0]
    assert retry_gap >= 0.12, (
        f"Worker resent early after short Retry-After instead of honoring longer shared window: {retry_gap:.3f}s"
    )


def test_parallel_tile_429_wait_rechecks_extended_shared_window(monkeypatch):
    adapter = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        tile_concurrency=2,
    )
    now = 100.0
    slept: list[float] = []
    adapter._rate_limit_until = 101.0

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        slept.append(seconds)
        now += seconds
        # While this worker slept for the first window, a sibling pushed backoff further out.
        if len(slept) == 1:
            adapter._rate_limit_until = 103.0

    monkeypatch.setattr(vision.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(vision.time, "sleep", fake_sleep)
    until = adapter._wait_for_rate_limit(deadline=200.0, slept_until=0.0)
    assert slept == [1.0, 2.0]
    assert until == 103.0


def test_parallel_tile_unexpected_worker_exception_preserves_paid_partial_result(
    tiled, monkeypatch
):
    import threading

    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)
    t01_in_post = threading.Event()
    t02_observed = threading.Event()
    orig_wait = vision.wait
    orig_atomic = vision.atomic_bytes

    def tracked_wait(fs, *args, **kwargs):
        done, not_done = orig_wait(fs, *args, **kwargs)
        if any(f.result().unexpected_error is not None for f in done):
            t02_observed.set()
        return done, not_done

    def failing_atomic(path: Path, data: bytes) -> None:
        if path.name.endswith("-t02.jpg"):
            assert t01_in_post.wait(timeout=5)
            raise OSError("No space left on device")
        orig_atomic(path, data)

    def post(body: bytes) -> dict:
        idx = _tile_index_from_body(body)
        if idx == 0:
            t01_in_post.set()
            assert t02_observed.wait(timeout=5)
        return reply(f"paid {idx}")

    monkeypatch.setattr(vision, "wait", tracked_wait)
    monkeypatch.setattr(vision, "atomic_bytes", failing_atomic)
    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan))
    monkeypatch.setattr(adapter, "_post", post)

    with pytest.raises(AdapterFailure) as caught:
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
        )
    assert caught.value.code == "IMAGE_EVIDENCE_INVALID"
    assert isinstance(caught.value.__cause__, OSError)
    partial = caught.value.partial_result
    assert partial is not None
    assert partial.content == "paid 0"
    assert [t["tile_id"] for t in partial.input_evidence["tiles"]] == ["t01"]
    validate_input_evidence(partial.input_evidence, root=run, page_number=1)
    validate_tile_text(partial.input_evidence, partial.content)


def test_parallel_tile_unexpected_post_exception_preserves_paid_partial_result(tiled, monkeypatch):
    import threading

    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)
    t01_in_post = threading.Event()
    t02_failed = threading.Event()
    orig_wait = vision.wait

    def tracked_wait(fs, *args, **kwargs):
        done, not_done = orig_wait(fs, *args, **kwargs)
        if any(f.result().unexpected_error is not None for f in done):
            t02_failed.set()
        return done, not_done

    def post(body: bytes) -> dict:
        idx = _tile_index_from_body(body)
        if idx == 0:
            t01_in_post.set()
            assert t02_failed.wait(timeout=5)
            return reply("paid 0")
        assert t01_in_post.wait(timeout=5)
        raise RuntimeError("unexpected decoder boom")

    monkeypatch.setattr(vision, "wait", tracked_wait)
    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan))
    monkeypatch.setattr(adapter, "_post", post)

    with pytest.raises(AdapterFailure) as caught:
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
        )
    assert caught.value.code == "IMAGE_EVIDENCE_INVALID"
    assert isinstance(caught.value.__cause__, RuntimeError)
    partial = caught.value.partial_result
    assert partial is not None
    assert partial.content == "paid 0"
    assert [
        (t["tile_id"], t["outcome"], t["failure_code"]) for t in partial.input_evidence["tiles"]
    ] == [
        ("t01", "completed", None),
        ("t02", "failed", "IMAGE_EVIDENCE_INVALID"),
    ]
    validate_input_evidence(partial.input_evidence, root=run, page_number=1)
    validate_tile_text(partial.input_evidence, partial.content)


def test_parallel_tile_unexpected_exception_without_paid_tiles_reraises_raw(tiled, monkeypatch):
    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)

    def post(_body: bytes) -> dict:
        raise RuntimeError("boom before any paid tile")

    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan))
    monkeypatch.setattr(adapter, "_post", post)

    with pytest.raises(RuntimeError, match="boom before any paid tile"):
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
        )


def test_parallel_tile_429_records_backoff_on_long_retry_after_and_final_attempt(monkeypatch):
    import email.message
    import io
    import urllib.error
    import urllib.request

    # 1. Long non-retryable Retry-After: 120 with default timeout_seconds=300.0 still records
    # shared backoff and fails fast on siblings under advancing clocks without sleeping.
    now = 1000.0
    monkeypatch.setattr(vision.time, "monotonic", lambda: now)
    monkeypatch.setattr(
        vision.time,
        "sleep",
        lambda sec: pytest.fail(f"unexpected sleep({sec}) on long Retry-After"),
    )
    opens = {"n": 0}

    class _Long429Opener:
        def open(self, request, timeout=None):
            opens["n"] += 1
            hdrs = email.message.Message()
            hdrs["Retry-After"] = "120"
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"")
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_kw: _Long429Opener())
    adapter = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        tile_concurrency=2,
    )
    assert adapter.timeout_seconds == 300.0
    body = json.dumps({"messages": [{"role": "user", "content": "w1"}]}).encode("utf-8")
    with pytest.raises(AdapterFailure) as first_err:
        adapter._post(body)
    assert first_err.value.code == "MODEL_RATE_LIMIT"
    assert first_err.value.http_status == 429
    assert adapter._rate_limit_until == 1120.0

    # Sibling / next page call starts slightly later and fails fast (remaining >= 60) without sleeping.
    now += 0.05
    opens_before = opens["n"]
    with pytest.raises(AdapterFailure) as gated_err:
        adapter._post(body)
    assert gated_err.value.code == "MODEL_RATE_LIMIT"
    assert gated_err.value.http_status == 429
    assert opens["n"] == opens_before

    # 2. Final-attempt (attempt == 2) 429 also records shared backoff
    now2 = 2000.0

    def _adv_sleep(sec: float) -> None:
        nonlocal now2
        now2 += sec

    monkeypatch.setattr(vision.time, "monotonic", lambda: now2)
    monkeypatch.setattr(vision.time, "sleep", _adv_sleep)
    attempts = {"n": 0}

    class _Three429Opener:
        def open(self, request, timeout=None):
            attempts["n"] += 1
            hdrs = email.message.Message()
            hdrs["Retry-After"] = "5" if attempts["n"] == 3 else "1"
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"")
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_kw: _Three429Opener())
    adapter2 = vision.VisionAdapter(
        base_url="http://127.0.0.1:9/v1",
        model="m",
        tile_concurrency=2,
        timeout_seconds=60.0,
    )
    with pytest.raises(AdapterFailure) as final_err:
        adapter2._post(body)
    assert final_err.value.code == "MODEL_RATE_LIMIT"
    assert attempts["n"] == 3
    assert adapter2._rate_limit_until == now2 + 5.0


def test_parallel_tile_earliest_stopping_failure_wins_over_lower_plan_index(tiled, monkeypatch):
    import threading

    _, _, run, source, _ = tiled
    plan = _six_tile_plan()
    adapter = _make_parallel_adapter(run, plan, tile_concurrency=2)
    t1_failed = threading.Event()
    orig_next_seq = adapter._next_failure_seq

    def tracked_next_seq() -> int:
        seq = orig_next_seq()
        if seq == 1:
            t1_failed.set()
        return seq

    def on_tile(idx: int, _tile: dict) -> None:
        if idx == 0:
            # Wait until tile 1 has already failed with MODEL_AUTH, then fail tile 0 render.
            assert t1_failed.wait(timeout=5)
            raise AdapterFailure("IMAGE_RENDER_ERROR")

    def post(body: bytes) -> dict:
        idx = _tile_index_from_body(body)
        if idx == 1:
            raise AdapterFailure("MODEL_AUTH", http_status=401)
        return reply(f"text {idx}")

    monkeypatch.setattr(adapter, "_next_failure_seq", tracked_next_seq)
    monkeypatch.setattr(adapter, "_render_tile", _fake_render_fn(plan, on_tile=on_tile))
    monkeypatch.setattr(adapter, "_post", post)

    with pytest.raises(AdapterFailure) as caught:
        adapter.extract(
            source, page_id="p1", page_number=1, action="transcribe_text", prompt="Read."
        )
    # Tile 1 failed first with MODEL_AUTH; it must NOT be masked by tile 0's later render error.
    assert caught.value.code == "MODEL_AUTH"
    assert caught.value.http_status == 401
