"""Hash-bound geometry and in-memory cuts for two-page PDF spreads."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

METHOD = "midline"
DEFAULTS = {"aspect_threshold": 1.15, "order": "ltr", "dpi": 300, "max_side": 2048}
MAX_SOURCE_BYTES = 2 * 1024**3
_BOX = re.compile(r"Page\s+(\d+)\s+MediaBox:\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)")
_ROT = re.compile(r"Page\s+(\d+)\s+rot:\s+(-?\d+)")
_RENDER_LOCK = threading.Lock()


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def settings(value: Any) -> dict[str, Any]:
    """Validate and fill the optional processing.spread_split settings."""
    if not isinstance(value, dict) or set(value) - {*DEFAULTS, "keep_whole"}:
        raise ValueError(
            "processing.spread_split takes aspect_threshold, order, dpi, max_side and keep_whole"
        )
    result = {**DEFAULTS, **value}
    threshold = result["aspect_threshold"]
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not 1 <= threshold <= 4
    ):
        raise ValueError("processing.spread_split.aspect_threshold must be finite from 1 to 4")
    if not isinstance(result["order"], str) or result["order"] not in {"ltr", "rtl"}:
        raise ValueError("processing.spread_split.order must be ltr or rtl")
    if type(result["dpi"]) is not int or not 72 <= result["dpi"] <= 1200:
        raise ValueError("processing.spread_split.dpi must be an integer from 72 to 1200")
    if type(result["max_side"]) is not int or not 256 <= result["max_side"] <= 4096:
        raise ValueError("processing.spread_split.max_side must be an integer from 256 to 4096")
    if "keep_whole" in result:
        if not isinstance(result["keep_whole"], str) or not result["keep_whole"].strip():
            raise ValueError("processing.spread_split.keep_whole must be a page-range string")
        _page_ranges(result["keep_whole"])
    result["aspect_threshold"] = float(result["aspect_threshold"])
    return result


def _page_range(expression: str, page_count: int | None = None) -> list[int]:
    """Parse an ordered page-range expression without expanding beyond its declared end."""
    ranges = _page_ranges(expression, page_count)
    return sorted(number for start, end in ranges for number in range(start, end + 1))


def _page_ranges(expression: str, page_count: int | None = None) -> list[tuple[int, int]]:
    """Validate ranges without expanding them before the PDF inventory is known."""
    ranges: list[tuple[int, int]] = []
    for part in expression.split(","):
        match = re.fullmatch(r"\s*(\d+)(?:-(\d+))?\s*", part)
        if match is None:
            raise ValueError("processing.spread_split.keep_whole must be a page-range string")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start < 1 or end < start:
            raise ValueError("processing.spread_split.keep_whole must be a page-range string")
        if page_count is not None and end > page_count:
            raise ValueError(f"keep_whole page {max(start, page_count + 1)} is past the PDF end")
        ranges.append((start, end))
    ranges.sort()
    if any(
        current[0] <= previous[1] for previous, current in zip(ranges, ranges[1:], strict=False)
    ):
        raise ValueError("processing.spread_split.keep_whole cannot repeat a PDF page")
    return ranges


def is_spread(width_pt: float, height_pt: float, aspect_threshold: float) -> bool:
    """Whether one PDF page holds two book pages side by side."""
    return width_pt / height_pt > aspect_threshold


def plan(sizes: list[tuple[float, float]], settings_value: dict[str, Any]) -> list[dict[str, Any]]:
    """Map each PDF page to one page or two half pages in reading order."""
    config = settings(settings_value)
    whole = set(_page_range(config["keep_whole"], len(sizes))) if "keep_whole" in config else set()
    rows: list[dict[str, Any]] = []
    for source_page, (width, height) in enumerate(sizes, start=1):
        if not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
            raise ValueError(f"PDF page {source_page} has no usable media-box size")
        width, height = round(width, 4), round(height, 4)
        common = {"source_w_pt": width, "source_h_pt": height}
        if source_page in whole or not is_spread(width, height, config["aspect_threshold"]):
            emitted = [("single", 0.0, width)]
        else:
            middle = round(width / 2, 4)
            halves = [("left", 0.0, middle), ("right", middle, round(width - middle, 4))]
            emitted = halves if config["order"] == "ltr" else list(reversed(halves))
        for half, x, cut_width in emitted:
            rows.append(
                {
                    "output_page": len(rows) + 1,
                    "source_pdf_page": source_page,
                    "half": half,
                    **common,
                    "crop_box": {
                        "units": "pdf_points",
                        "x": x,
                        "y": 0.0,
                        "width": cut_width,
                        "height": height,
                    },
                }
            )
    return rows


def make_record(sizes: list[tuple[float, float]], settings_value: dict[str, Any]) -> dict[str, Any]:
    """Create the whole source-page map and its checksum."""
    config = settings(settings_value)
    record: dict[str, Any] = {
        "method": METHOD,
        "aspect_threshold": config["aspect_threshold"],
        "order": config["order"],
        "dpi": config["dpi"],
        "max_side": config["max_side"],
        "source_page_count": len(sizes),
        "pages": plan(sizes, config),
    }
    if "keep_whole" in config:
        record["keep_whole"] = _page_range(config["keep_whole"], len(sizes))
    record["sha256"] = _digest(record)
    return record


def check_record(record: Any, settings_value: dict[str, Any]) -> bool:
    """Check the map's checksum, settings, page inventory and pure geometry."""
    if not isinstance(record, dict):
        return False
    config = settings(settings_value)
    required = {
        "method",
        "aspect_threshold",
        "order",
        "dpi",
        "max_side",
        "source_page_count",
        "pages",
        "sha256",
    }
    allowed = required | {"keep_whole"}
    if set(record) - allowed or not required.issubset(record):
        return False
    expected_settings = {
        "aspect_threshold": config["aspect_threshold"],
        "order": config["order"],
        "dpi": config["dpi"],
        "max_side": config["max_side"],
    }
    if any(record[key] != value for key, value in expected_settings.items()):
        return False
    try:
        pages = record["pages"]
        source_count = record["source_page_count"]
        if type(source_count) is not int or source_count < 1 or not isinstance(pages, list):
            return False
        sizes: list[tuple[float, float] | None] = [None] * source_count
        for row in pages:
            source_page = row["source_pdf_page"]
            if type(source_page) is not int or not 1 <= source_page <= source_count:
                return False
            size = (row["source_w_pt"], row["source_h_pt"])
            if sizes[source_page - 1] not in (None, size):
                return False
            sizes[source_page - 1] = size
        if any(size is None for size in sizes):
            return False
        actual_sizes = [size for size in sizes if size is not None]
        expected_pages = plan(actual_sizes, config)
        if pages != expected_pages:
            return False
        expected_whole = (
            _page_range(config["keep_whole"], source_count) if "keep_whole" in config else None
        )
        if ("keep_whole" in record) != (expected_whole is not None) or record.get(
            "keep_whole"
        ) != expected_whole:
            return False
        body = {key: value for key, value in record.items() if key != "sha256"}
        return record["method"] == METHOD and record["sha256"] == _digest(body)
    except (KeyError, TypeError, ValueError):
        return False


def read_verified(
    path: Path, sha256: str | None, limit: int = MAX_SOURCE_BYTES
) -> tuple[bytes, str]:
    """Read one source in order and refuse size, short-read or hash mismatches."""
    source = Path(path)
    size = source.stat().st_size
    if size > limit:
        raise ValueError(f"{source} exceeds the 2 GiB spread source limit")
    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    with source.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise ValueError(f"{source} exceeds the 2 GiB spread source limit")
            chunks.append(chunk)
            hasher.update(chunk)
    if total != size:
        raise ValueError("Document job source changed or is missing")
    actual = hasher.hexdigest()
    if sha256 is not None and actual != sha256:
        raise ValueError("Document job source changed or is missing")
    return b"".join(chunks), actual


def page_sizes(
    data: bytes, page_count: int, *, require_total: bool = True
) -> list[tuple[float, float]]:
    """Read all rotated media-box sizes from the exact PDF bytes sent on stdin."""
    from .adapters import _require_binary

    pdfinfo = _require_binary("pdfinfo")
    try:
        result = subprocess.run(
            [pdfinfo, "-f", "1", "-l", str(page_count), "-box", "-"],
            input=data,
            capture_output=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"pdfinfo could not read the spread source: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            f"pdfinfo could not read the spread source{': ' + detail if detail else ''}"
        )
    text = result.stdout.decode("utf-8", errors="replace")
    boxes = {int(m.group(1)): m for m in _BOX.finditer(text)}
    rotations = {int(m.group(1)): int(m.group(2)) for m in _ROT.finditer(text)}
    reported = re.search(r"^Pages:\s+(\d+)\s*$", text, re.MULTILINE)
    if (
        reported is None
        or (
            int(reported.group(1)) != page_count
            if require_total
            else int(reported.group(1)) < page_count
        )
        or set(boxes) != set(range(1, page_count + 1))
    ):
        raise ValueError("pdfinfo did not report a size for every spread source page")
    sizes = []
    for page_number in range(1, page_count + 1):
        box = boxes[page_number]
        try:
            x0, y0, x1, y1 = (float(box.group(index)) for index in range(2, 6))
        except ValueError as exc:
            raise ValueError(f"pdfinfo reported an invalid size for page {page_number}") from exc
        width, height = abs(x1 - x0), abs(y1 - y0)
        if rotations.get(page_number, 0) % 180 == 90:
            width, height = height, width
        if width <= 0 or height <= 0:
            raise ValueError(f"pdfinfo reported an invalid size for page {page_number}")
        sizes.append((round(width, 4), round(height, 4)))
    return sizes


def verify_page_sizes(
    data: bytes,
    record: dict[str, Any],
    *,
    source_sha256: str,
    cache: Any | None = None,
) -> None:
    """Refuse a resume when this Poppler reports different rotated page sizes."""
    page_count = record.get("source_page_count") or max(
        row["source_pdf_page"] for row in record["pages"]
    )
    require_total = "source_page_count" in record

    def compute() -> list[tuple[float, float]]:
        return page_sizes(data, page_count, require_total=require_total)

    sizes = (
        cache.spread_page_sizes(source_sha256, page_count, compute)
        if cache is not None
        else compute()
    )
    checked: set[int] = set()
    for row in record["pages"]:
        source_page = row["source_pdf_page"]
        if source_page in checked:
            continue
        checked.add(source_page)
        actual = sizes[source_page - 1]
        expected = (row["source_w_pt"], row["source_h_pt"])
        if actual != expected:
            raise ValueError(
                f"This job's pages were cut with page sizes this Poppler does not report "
                f"(page {source_page}: {actual[0]} x {actual[1]}, recorded "
                f"{expected[0]} x {expected[1]}). Resume it with the Poppler that started it."
            )


def render_arguments(
    row: dict[str, Any],
    settings_value: dict[str, Any],
    *,
    executable: str = "pdftoppm",
    jpeg: bool = False,
) -> tuple[list[str], tuple[int, int], float]:
    """Return the exact Poppler crop arguments, expected pixels and effective DPI."""
    config = settings(settings_value)
    box = row["crop_box"]
    long_side = max(box["width"], box["height"])
    resolution = min(config["dpi"], (config["max_side"] - 2) * 72 / long_side)
    resolution = math.floor(resolution * 10**4) / 10**4
    x = math.floor(box["x"] * resolution / 72)
    y = 0
    width = math.ceil((box["x"] + box["width"]) * resolution / 72) - x
    height = math.ceil(box["height"] * resolution / 72)
    argv = [
        executable,
        "-f",
        str(row["source_pdf_page"]),
        "-l",
        str(row["source_pdf_page"]),
        "-r",
        f"{resolution:.4f}",
        "-x",
        str(x),
        "-y",
        str(y),
        "-W",
        str(width),
        "-H",
        str(height),
    ]
    argv += ["-jpeg", "-jpegopt", "quality=80"] if jpeg else ["-png"]
    argv.append("-")
    return argv, (width, height), resolution


def _png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("pdftoppm returned no valid PNG image")
    import struct

    return struct.unpack(">II", data[16:24])


def _jpeg_size(data: bytes) -> tuple[int, int]:
    index = 2
    while index + 4 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        index += 2
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if index + 2 > len(data):
            break
        length = int.from_bytes(data[index : index + 2], "big")
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            if length < 7 or index + 7 > len(data):
                break
            return int.from_bytes(data[index + 5 : index + 7], "big"), int.from_bytes(
                data[index + 3 : index + 5], "big"
            )
        index += length
    raise ValueError("pdftoppm returned no valid JPEG image")


def _render(
    data: bytes, row: dict[str, Any], config: dict[str, Any], *, jpeg: bool = False
) -> bytes:
    from .adapters import _require_binary

    executable = _require_binary("pdftoppm")
    argv, expected, _resolution = render_arguments(row, config, executable=executable, jpeg=jpeg)
    with _RENDER_LOCK:
        try:
            result = subprocess.run(argv, input=data, capture_output=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(
                f"pdftoppm failed cutting PDF page {row['source_pdf_page']}: {exc}"
            ) from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            f"pdftoppm failed cutting PDF page {row['source_pdf_page']}"
            f"{': ' + detail if detail else ''}"
        )
    output = result.stdout
    width, height = _jpeg_size(output) if jpeg else _png_size(output)
    if not expected[0] - 1 <= width <= expected[0] or not expected[1] - 1 <= height <= expected[1]:
        raise ValueError(
            f"pdftoppm returned the wrong cut size for PDF page {row['source_pdf_page']}"
        )
    return output


def render_png(data: bytes, row: dict[str, Any], settings_value: dict[str, Any]) -> bytes:
    """Render one checked crop to PNG from verified PDF bytes."""
    return _render(data, row, settings_value)


def render_jpeg(
    data: bytes, row: dict[str, Any], *, max_side: int = 1600, quality: int = 80
) -> bytes:
    """Render one crop for the offline review view."""
    config = {
        "aspect_threshold": 1.0,
        "order": "ltr",
        "dpi": 1200,
        "max_side": max_side,
    }
    if quality != 80:
        raise ValueError("spread review JPEG quality is fixed at 80")
    return _render(data, row, config, jpeg=True)


def image_source(
    pdf_path: Path, data: bytes, record: dict[str, Any], carried: set[int] | list[int]
) -> Any:
    """Build carrier pages, rendering only those the current stage reads."""
    from .image_source import ImagePage, ImageSource

    config = {
        "aspect_threshold": record["aspect_threshold"],
        "order": record["order"],
        "dpi": record["dpi"],
        "max_side": record["max_side"],
    }
    if "keep_whole" in record:
        keep_whole = record["keep_whole"]
        config["keep_whole"] = (
            ",".join(map(str, keep_whole)) if isinstance(keep_whole, list) else keep_whole
        )
    wanted = set(carried)
    pages = []
    row_by_output = {row["output_page"]: row for row in record["pages"]}
    page_count = record.get(
        "output_page_count", record.get("source_page_count", len(row_by_output))
    )
    for output_page in range(1, page_count + 1):
        row = row_by_output.get(output_page)
        if row is None:
            pages.append(
                ImagePage(
                    name=f"page-{output_page:04d}-empty.png",
                    path=Path(pdf_path),
                    sha256="",
                    bytes=0,
                    width=1,
                    height=1,
                    media_type="image/png",
                    ppi=(72.0, 72.0),
                    ppi_basis="spread_split",
                    rotation=0,
                    data=None,
                )
            )
            continue
        _argv, expected, resolution = render_arguments(row, config)
        image = render_png(data, row, config) if output_page in wanted else None
        width, height = _png_size(image) if image is not None else expected
        name = f"page-{output_page:04d}-{row['half']}.png"
        pages.append(
            ImagePage(
                name=name,
                path=Path(pdf_path),
                sha256=hashlib.sha256(image).hexdigest() if image is not None else "",
                bytes=len(image) if image is not None else 0,
                width=width,
                height=height,
                media_type="image/png",
                ppi=(resolution, resolution),
                ppi_basis="spread_split",
                rotation=0,
                data=image,
            )
        )
    return ImageSource(path=Path(pdf_path), pages=tuple(pages))


def renderer_version() -> str:
    """The Poppler build named by a stage run's cut record."""
    from .adapters import _pdftoppm_model_string

    return _pdftoppm_model_string()
