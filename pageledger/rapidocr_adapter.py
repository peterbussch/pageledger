"""The built-in ``rapidocr`` adapter: RapidOCR 3 with a PP-OCRv5 recognizer you supply.

Install with ``pip install 'pageledger[rapidocr]'`` and point ``rec_model_dir`` at a
recognizer directory containing ``inference.onnx`` and either ``keys.txt`` or
``inference.yml`` with ``PostProcess.character_dict``. The Cyrillic model keeps
ѣ where RapidOCR's generic Russian model does not.
Without ``det_model_dir``, RapidOCR may download its default detection model on
first use.
"""

from __future__ import annotations

import atexit
import gc
import hashlib
import importlib
import importlib.metadata
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from statistics import mean
from typing import Any, ClassVar

import yaml

from .adapters import (
    ExtractionResult,
    _find_pdftoppm,
    _png_size,
    ocr_pdf_page_count,
    render_warnings,
)
from .layout import UNITS, grid_box

_LIVE_ADAPTERS_LOCK = threading.Lock()
_LIVE_ADAPTERS: dict[int, weakref.ReferenceType[RapidOCRAdapter]] = {}


def _clear_engine_sessions(engine: Any) -> None:
    """Drop nested ONNX Runtime sessions before C++ static PosixEnv teardown."""
    seen: set[int] = set()
    stack: list[Any] = [engine]
    while stack:
        obj = stack.pop()
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        obj_dict = getattr(obj, "__dict__", None)
        if not isinstance(obj_dict, dict):
            continue
        for key, value in list(obj_dict.items()):
            if key in {"session", "infer", "text_det", "text_cls", "text_rec"} or (
                getattr(value, "__dict__", None) is not None
                and "onnx" in (type(value).__module__ or "")
            ):
                stack.append(value)
                obj_dict[key] = None
        obj_dict.clear()


def _release_engines() -> None:
    """Release live RapidOCR engines at interpreter shutdown before PosixEnv destroys its mutex."""
    with _LIVE_ADAPTERS_LOCK:
        live = list(_LIVE_ADAPTERS.values())
        _LIVE_ADAPTERS.clear()
    released = False
    try:
        for ref in live:
            adapter = ref()
            if adapter is None:
                continue
            released = True
            try:
                adapter.close()
            except Exception:
                pass
    finally:
        if released:
            gc.collect()


atexit.register(_release_engines)


@dataclass(frozen=True)
class RapidOCRAdapter:
    rec_model_dir: str
    max_side: int = 3200
    det_model_dir: str | None = None
    reading_order: str = "rows"
    render_timeout_seconds: int = 120
    name: ClassVar[str] = "rapidocr"
    version: ClassVar[str] = "0.2"
    deterministic: ClassVar[bool] = True
    input_types: ClassVar[tuple[str, ...]] = ("pdf",)
    output_types: ClassVar[tuple[str, ...]] = ("text",)
    capabilities: ClassVar[tuple[str, ...]] = ("ocr", "page_image", "layout", "local")

    def __post_init__(self) -> None:
        model_dir = Path(self.rec_model_dir).expanduser()
        if (
            not model_dir.is_dir()
            or not (model_dir / "inference.onnx").is_file()
            or not ((model_dir / "keys.txt").is_file() or (model_dir / "inference.yml").is_file())
        ):
            raise ValueError(
                "rapidocr rec_model_dir must contain inference.onnx and either keys.txt or "
                "inference.yml with PostProcess.character_dict from a PP-OCRv5 recognizer"
            )
        if type(self.max_side) is not int or not 256 <= self.max_side <= 10000:
            raise ValueError(
                "run.adapter_options.max_side must be an integer between 256 and 10000"
            )
        if (
            type(self.render_timeout_seconds) is not int
            or not 10 <= self.render_timeout_seconds <= 3600
        ):
            raise ValueError(
                "run.adapter_options.render_timeout_seconds must be an integer between 10 and 3600"
            )
        if (
            self.det_model_dir is not None
            and not (Path(self.det_model_dir).expanduser() / "inference.onnx").is_file()
        ):
            raise ValueError("det_model_dir must contain inference.onnx for the detection model")
        if self.reading_order not in READING_ORDERS:
            raise ValueError("rapidocr reading_order must be rows or columns")
        self._rapidocr_module()

    @cached_property
    def _engine(self) -> Any:
        rapidocr = self._rapidocr_module()
        params: dict[str, Any] = {
            "Global.use_cls": False,
            "Global.max_side_len": self.max_side,
            "Global.log_level": "warning",
            "Rec.model_path": str(Path(self.rec_model_dir).expanduser() / "inference.onnx"),
            "Rec.rec_keys_path": str(self._recognizer_keys_path),
            "Rec.ocr_version": rapidocr.OCRVersion.PPOCRV5,
        }
        if self.det_model_dir is not None:
            params["Det.model_path"] = str(Path(self.det_model_dir).expanduser() / "inference.onnx")
        engine = rapidocr.RapidOCR(params=params)
        key = id(self)

        def _drop_ref(_ref: weakref.ReferenceType[RapidOCRAdapter], key: int = key) -> None:
            with _LIVE_ADAPTERS_LOCK:
                _LIVE_ADAPTERS.pop(key, None)

        with _LIVE_ADAPTERS_LOCK:
            _LIVE_ADAPTERS[key] = weakref.ref(self, _drop_ref)
        return engine

    def close(self) -> None:
        """Release cached ONNX Runtime sessions and any temporary key directory."""
        with _LIVE_ADAPTERS_LOCK:
            _LIVE_ADAPTERS.pop(id(self), None)
        engine = self.__dict__.pop("_engine", None)
        if engine is not None:
            _clear_engine_sessions(engine)
        self.__dict__.pop("_recognizer_keys_path", None)
        self.__dict__.pop("_recognizer_keys_sha256", None)
        keys_dir = self.__dict__.pop("_keys_directory", None)
        if keys_dir is not None:
            keys_dir.cleanup()

    @cached_property
    def _recognizer_sha256(self) -> str:
        model = Path(self.rec_model_dir).expanduser() / "inference.onnx"
        return hashlib.sha256(model.read_bytes()).hexdigest()[:12]

    @cached_property
    def _recognizer_keys_path(self) -> Path:
        model_dir = Path(self.rec_model_dir).expanduser()
        keys = model_dir / "keys.txt"
        if keys.is_file():
            return keys
        dictionary = _character_dictionary(model_dir / "inference.yml")
        directory = tempfile.TemporaryDirectory(prefix="pageledger-rapidocr-keys-")
        path = Path(directory.name) / "keys.txt"
        path.write_text("\n".join(dictionary) + "\n", encoding="utf-8")
        self.__dict__["_keys_directory"] = directory
        return path

    @cached_property
    def _recognizer_keys_sha256(self) -> str:
        return hashlib.sha256(self._recognizer_keys_path.read_bytes()).hexdigest()

    @staticmethod
    def _rapidocr_module() -> Any:
        try:
            return importlib.import_module("rapidocr")
        except ImportError as exc:
            raise ValueError(
                "RapidOCR is missing; install it with pip install 'pageledger[rapidocr]'"
            ) from exc

    def supports(self, action: str) -> bool:
        return action == "transcribe_text"

    def preflight(self, sources: list[Path]) -> None:
        _ = sources
        if _find_pdftoppm(shutil.which) is None:
            raise ValueError("pdftoppm is required; install Poppler")
        self._rapidocr_module()

    def page_count(self, source: Path) -> int:
        return ocr_pdf_page_count(source)

    def extract(
        self,
        source: Path,
        *,
        page_id: str,
        page_number: int,
        action: str,
        prompt: str | None = None,
    ) -> ExtractionResult:
        if not self.supports(action):
            raise ValueError(f"{self.name} does not support action: {action}")
        _ = page_id, prompt
        engine = self._engine
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="pageledger-rapidocr-") as tmp:
            prefix = Path(tmp) / "page"
            pdftoppm = _find_pdftoppm(shutil.which) or "pdftoppm"
            subprocess.run(
                [
                    pdftoppm,
                    "-f",
                    str(page_number),
                    "-l",
                    str(page_number),
                    "-singlefile",
                    "-scale-to",
                    str(self.max_side),
                    "-png",
                    str(source),
                    str(prefix),
                ],
                check=True,
                capture_output=True,
                timeout=self.render_timeout_seconds,
            )
            image = Path(tmp) / "page.png"
            if not image.is_file():
                raise RuntimeError(f"pdftoppm produced no image for page {page_number}")
            warnings = render_warnings(source, page_number, pixels=(self.max_side, self.max_side))
            size = _png_size(image)
            result = engine(str(image))
        lines = []
        boxes = result.boxes if result.boxes is not None else []
        for box, text, score in zip(boxes, result.txts or [], result.scores or [], strict=False):
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            lines.append(
                {
                    "text": text,
                    "score": float(score),
                    "cx": sum(xs) / 4,
                    "cy": sum(ys) / 4,
                    "h": max(ys) - min(ys),
                    "x0": min(xs),
                    "x1": max(xs),
                    "y0": min(ys),
                    "y1": max(ys),
                }
            )
        content, right_to_left_rows = _assemble(lines, self.reading_order)
        layout = None if size is None else _layout(lines, *size)
        if self.reading_order == "rows" and _multi_column_rows(lines):
            warnings = [*warnings, "multi_column_rows"]
        scores = [line["score"] * 100 for line in lines]
        detail = (
            None
            if not scores
            else {
                "word_count": len(scores),
                "mean": round(mean(scores), 2),
                "min": round(min(scores), 2),
                "below_60_count": sum(score < 60 for score in scores),
                "below_60_ratio": round(sum(score < 60 for score in scores) / len(scores), 4),
            }
        )
        return ExtractionResult(
            content=content,
            format="text",
            confidence=None if not scores else round(mean(line["score"] for line in lines), 4),
            model=(
                f"rapidocr {importlib.metadata.version('rapidocr')}; rec PP-OCRv5 "
                f"sha256:{self._recognizer_sha256}; keys-sha256:{self._recognizer_keys_sha256}; "
                f"scale-to={self.max_side}"
                + ("; reading-order=columns" if self.reading_order == "columns" else "")
                + (f"; right-to-left-rows={right_to_left_rows}" if right_to_left_rows else "")
            ),
            warnings=warnings,
            usage={
                "pages": 1,
                "tokens": None,
                "compute_seconds": round(time.perf_counter() - started, 3),
                "cost_usd": None,
            },
            confidence_detail=detail,
            layout=layout,
        )


def _layout(lines: list[dict[str, Any]], width: int, height: int) -> dict[str, Any]:
    """The detected lines on the layout grid; a box that rounds to nothing is left out."""
    items = []
    for line in lines:
        box = grid_box(line["x0"], line["y0"], line["x1"], line["y1"], width, height)
        if box[0] < box[2] and box[1] < box[3]:
            items.append({"box": box, "text": line["text"]})
    return {"units": UNITS, "level": "line", "items": items, "source": {}}


READING_ORDERS = ("rows", "columns")


def assemble(lines: list[dict[str, Any]], reading_order: str = "rows") -> str:
    """Join OCR lines in reading order.

    ``rows`` clusters lines into rows across the whole page, which keeps the
    cells of a table together. ``columns`` first cuts the page at whitespace
    (recursive XY-cut), so the columns of a journal page are read one after
    the other instead of line by line across the gutter.
    """
    return _assemble(lines, reading_order)[0]


def _assemble(lines: list[dict[str, Any]], reading_order: str) -> tuple[str, int]:
    """The text, and how many rows were written right to left."""
    if not lines:
        return "", 0
    if reading_order == "columns":
        heights = sorted(line["h"] for line in lines)
        gap = max(heights[len(heights) // 2], 1.0)
        blocks = [_rows(block) for block in _xy_cut(lines, gap)]
        return "\n".join(text for text, _ in blocks), sum(count for _, count in blocks)
    return _rows(lines)


def right_to_left(items: Sequence[tuple[str, float]]) -> bool:
    """Whether a row's ``(text, centre x)`` items, in the engine's or the file's order, read
    right to left.

    Engines give a line's text in reading order but place lines and words by their
    boxes, so such a row is written from its right-hand end. A row without Hebrew
    or Arabic-script letters reads left to right. One with them reads right to left
    when its items, in order, run leftward across the page (ALTO lists words in
    reading order, so this holds even when the line opens with a Latin word).
    Otherwise, as in the Unicode bidirectional algorithm, the first letter with a
    strong direction decides; digits and punctuation have no say. RapidOCR's order
    is its detection order, not the reading order, so a right-to-left row whose
    first detected line opens with a Latin letter is still read left to right.
    """
    kinds = [[unicodedata.bidirectional(character) for character in text] for text, _ in items]
    if not any(kind in ("R", "AL") for text in kinds for kind in text):
        return False
    if len(items) > 1 and items[0][1] > items[-1][1]:
        return True
    for text in kinds:
        for kind in text:
            if kind in ("R", "AL"):
                return True
            if kind == "L":
                return False
    return False


def _gaps(spans: list[tuple[float, float]], minimum: float) -> list[float]:
    """Cut positions inside whitespace wider than ``minimum`` along one axis."""
    cuts, end = [], None
    for start, stop in sorted(spans):
        if end is not None and start - end > minimum:
            cuts.append((end + start) / 2)
        end = stop if end is None else max(end, stop)
    return cuts


# Fractions of the median line height: whitespace that separates bands of text,
# and the narrowest gutter between columns. Lines wider than _WIDE of their block
# (running heads, footers, headings across the page) are not allowed to hide a
# gutter; they are read in place, between the column segments they divide.
_BAND, _GUTTER, _WIDE = 0.5, 0.25, 0.6


def _bands(lines: list[dict[str, Any]], gap: float) -> list[list[dict[str, Any]]]:
    edges = [float("-inf"), *_gaps([(line["y0"], line["y1"]) for line in lines], _BAND * gap)]
    edges.append(float("inf"))
    parts = [
        [line for line in lines if edges[i] < line["cy"] <= edges[i + 1]]
        for i in range(len(edges) - 1)
    ]
    return [part for part in parts if part]


def _gutters(lines: list[dict[str, Any]], gap: float) -> list[float]:
    cuts = _gaps([(line["x0"], line["x1"]) for line in lines], _GUTTER * gap)
    if cuts:
        return cuts
    width = max(line["x1"] for line in lines) - min(line["x0"] for line in lines)
    narrow = [line for line in lines if line["x1"] - line["x0"] < _WIDE * width]
    cuts = _gaps([(line["x0"], line["x1"]) for line in narrow], _GUTTER * gap)
    return cuts or _column_starts(narrow, gap)


def _column_starts(lines: list[dict[str, Any]], gap: float) -> list[float]:
    """Gutters a detector's padded boxes hide: where many lines begin again to the right.

    Justified columns start their lines at one x position. A second cluster of
    starts, holding at least a fifth of the lines, marks another column, but only
    if nearly all the lines that start to its left also end at it. Indented
    dialogue or verse in a single column starts further right too, yet the lines
    beside it run on past that point, so it is not taken for a column.
    """
    if len(lines) < 10:
        return []
    starts = sorted(line["x0"] for line in lines)
    clusters: list[list[float]] = [[starts[0]]]
    for x in starts[1:]:
        if x - clusters[-1][-1] <= gap:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    columns = [c for c in clusters if len(c) >= max(3, len(lines) // 5)]
    cuts = []
    for column in columns[1:]:
        start = column[0]
        left = [line for line in lines if line["x0"] < start - gap / 2]
        if left and sum(line["x1"] <= start + gap for line in left) >= 0.8 * len(left):
            cuts.append(start - gap / 2)
    return cuts


def _columns(
    lines: list[dict[str, Any]], cuts: list[float], gap: float
) -> list[list[dict[str, Any]]]:
    """Read column by column, with lines that cross a gutter kept in place by height."""
    edges = [float("-inf"), *cuts, float("inf")]
    wide = sorted(
        (
            line
            for line in lines
            if any(line["x0"] < cut - 2 * gap and line["x1"] > cut + 2 * gap for cut in cuts)
        ),
        key=lambda line: line["cy"],
    )
    rest = [line for line in lines if all(line is not other for other in wide)]
    blocks: list[list[dict[str, Any]]] = []
    for limit in [*(line["cy"] for line in wide), float("inf")]:
        segment = [line for line in rest if line["cy"] < limit]
        rest = [line for line in rest if line["cy"] >= limit]
        for i in range(len(edges) - 1):
            column = [line for line in segment if edges[i] < line["cx"] <= edges[i + 1]]
            if len(column) == len(lines):  # no progress: read these lines as one block
                blocks.append(column)
            elif column:
                blocks.extend(_xy_cut(column, gap))
        if wide and limit == wide[0]["cy"]:
            blocks.append([wide.pop(0)])
    return blocks


def _xy_cut(lines: list[dict[str, Any]], gap: float) -> list[list[dict[str, Any]]]:
    """Split at horizontal whitespace bands, then at vertical gutters.

    Consecutive bands with the same gutter are rejoined first, so a paragraph
    break that happens to fall at the same height in both columns does not
    make the page read left-top, right-top, left-bottom, right-bottom.
    """
    merged: list[list[dict[str, Any]]] = []
    for band in _bands(lines, gap):
        if merged:
            above, here = _gutters(merged[-1], gap), _gutters(band, gap)
            if above and here and all(any(abs(a - b) <= 2 * gap for b in above) for a in here):
                merged[-1] = merged[-1] + band
                continue
        merged.append(band)
    if len(merged) > 1:
        return [block for band in merged for block in _xy_cut(band, gap)]
    cuts = _gutters(lines, gap)
    return _columns(lines, cuts, gap) if cuts else [lines]


def _row_groups(lines: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Cluster OCR lines into visual rows by their vertical centres."""
    heights = sorted(line["h"] for line in lines)
    tolerance = heights[len(heights) // 2] * 0.55
    rows: list[list[dict[str, Any]]] = []
    for line in sorted(lines, key=lambda item: item["cy"]):
        if rows and abs(rows[-1][0]["cy"] - line["cy"]) <= tolerance:
            rows[-1].append(line)
        else:
            rows.append([line])
    return rows


def _rows(lines: list[dict[str, Any]]) -> tuple[str, int]:
    """Write each visual row in its reading direction, its lines joined by " | ".

    A row that reads right to left (``right_to_left``, over its lines in the
    engine's detection order) is written from its right-hand end, and counted.
    """
    position = {id(line): index for index, line in enumerate(lines)}
    texts, count = [], 0
    for row in _row_groups(lines):
        found = sorted(row, key=lambda item: position[id(item)])
        backwards = right_to_left([(item["text"], item["cx"]) for item in found])
        count += backwards
        ordered = sorted(row, key=lambda item: item["cx"], reverse=backwards)
        texts.append(" | ".join(item["text"] for item in ordered))
    return "\n".join(texts), count


def _multi_column_rows(lines: list[dict[str, Any]]) -> bool:
    """Whether most rows join four or more lines: columns read side by side."""
    if not lines:
        return False
    rows = _row_groups(lines)
    return sum(len(row) >= 4 for row in rows) * 2 > len(rows)


def _character_dictionary(path: Path) -> list[str]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        dictionary = data["PostProcess"]["character_dict"]
    except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError) as exc:
        raise ValueError(
            "rapidocr recognizer needs keys.txt or inference.yml with PostProcess.character_dict"
        ) from exc
    if (
        not isinstance(dictionary, list)
        or not dictionary
        or not all(isinstance(item, str) for item in dictionary)
    ):
        raise ValueError(
            "rapidocr recognizer inference.yml must contain a nonempty "
            "PostProcess.character_dict list"
        )
    return dictionary
