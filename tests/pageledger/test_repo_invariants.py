"""Executable repository invariants promoted from agent and design prose."""

from __future__ import annotations

import ast
import io
import json
import re
import sys
from contextlib import redirect_stdout
from html.parser import HTMLParser
from pathlib import Path

import pytest

from pageledger import review_html
from pageledger.cli import main as cli_main
from pageledger.processing import process
from pageledger.reports import inspect_run
from pageledger.runner import run as run_extraction

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = ROOT / "pageledger"

_FORBIDDEN_CORE_PACKAGES = frozenset(
    {
        "anthropic",
        "azure",
        "boto3",
        "docling",
        "easyocr",
        "google",
        "httpx",
        "indra",
        "indra_ocr",
        "litellm",
        "onnxruntime",
        "openai",
        "paddleocr",
        "pytesseract",
        "rapidocr",
        "requests",
        "surya",
    }
)

# Module-level @lru_cache/@cache functions proven to be pure or keyed by file stat
# identity (not environment/subprocess state). Any new cache fails closed unless
# cleared in tests/pageledger/conftest.py or explicitly audited here.
_PURE_CACHES_ALLOWLIST = frozenset(
    {
        "adapters.py:_pdf_scans",
        "comparison.py:_marked_token",
        "contest.py:_marked_token",
        "quality.py:_lookalike_script",
    }
)


def _parse_pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _requirement_name(spec: str) -> str:
    match = re.match(r"^\s*([A-Za-z0-9_.-]+)", spec)
    assert match is not None, f"Unparseable dependency spec: {spec!r}"
    return match.group(1).lower().replace("-", "_")


def test_core_dependencies_are_pyyaml_only() -> None:
    """Core runtime dependencies stay PyYAML-only; pypdf stays behind [pdf]."""
    pyproject = _parse_pyproject()
    deps = pyproject["project"]["dependencies"]
    dep_names = [_requirement_name(spec) for spec in deps]
    assert dep_names == ["pyyaml"], f"Core dependencies drifted from PyYAML-only: {deps!r}"

    pdf_deps = pyproject["project"]["optional-dependencies"]["pdf"]
    assert any(spec.lower().startswith("pypdf[crypto]") for spec in pdf_deps), (
        f"Expected pypdf[crypto] under [pdf] extra, got {pdf_deps!r}"
    )

    for extra_name, specs in pyproject["project"]["optional-dependencies"].items():
        if extra_name in {"indra", "rapidocr"}:
            continue
        for spec in specs:
            assert _requirement_name(spec) not in _FORBIDDEN_CORE_PACKAGES, (
                f"Forbidden provider/engine package {spec!r} in optional extra {extra_name!r}"
            )


def _top_level_unconditional_imports(source: str) -> set[str]:
    """Return non-relative top-level imported root module names outside guards.

    Imports inside functions, ``if TYPE_CHECKING:``, or ``try ... except ImportError:``
    blocks are intentionally permitted as lazy/optional imports.
    """
    tree = ast.parse(source)
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def test_core_modules_have_no_unconditional_third_party_imports() -> None:
    """Every module under pageledger/ imports only stdlib, yaml, or pageledger unconditionally."""
    allowed = set(sys.stdlib_module_names) | {"yaml", "pageledger"}
    violations: list[str] = []
    for module_path in sorted(PACKAGE_DIR.rglob("*.py")):
        imports = _top_level_unconditional_imports(module_path.read_text(encoding="utf-8"))
        disallowed = sorted(imports - allowed)
        if disallowed:
            rel = module_path.relative_to(PACKAGE_DIR).as_posix()
            violations.append(f"{rel}: {disallowed}")
    assert violations == [], (
        "Optional or third-party imports must stay lazy/guarded inside functions: "
        + ", ".join(violations)
    )


def _is_lru_cache_decorator(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(target, ast.Name):
        return target.id in {"lru_cache", "cache"}
    if isinstance(target, ast.Attribute):
        return target.attr in {"lru_cache", "cache"}
    return False


def test_module_lru_caches_are_cleared_in_conftest_or_allowlisted() -> None:
    """Every module-level @lru_cache/@cache in pageledger/ is cleared in conftest or allowlisted."""
    conftest_text = (ROOT / "tests" / "pageledger" / "conftest.py").read_text(encoding="utf-8")
    cleared = set(re.findall(r"(\w+)\.cache_clear\(\)", conftest_text))

    discovered: set[str] = set()
    missing: list[str] = []
    for module_path in sorted(PACKAGE_DIR.rglob("*.py")):
        rel = module_path.relative_to(PACKAGE_DIR).as_posix()
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(_is_lru_cache_decorator(dec) for dec in node.decorator_list):
                continue
            key = f"{rel}:{node.name}"
            discovered.add(key)
            if node.name not in cleared and key not in _PURE_CACHES_ALLOWLIST:
                missing.append(key)

    assert discovered, "Expected to discover adapter identity caches under pageledger/"
    assert missing == [], (
        "Every module-level @lru_cache/@cache must be cleared in tests/pageledger/conftest.py "
        f"(or explicitly audited as pure in _PURE_CACHES_ALLOWLIST): {missing}"
    )


def _normalize_hex(raw_value: str) -> str:
    value = raw_value.strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value.lower()
    if re.fullmatch(r"#[0-9a-fA-F]{3}", value):
        return "#" + "".join(ch * 2 for ch in value[1:]).lower()
    raise AssertionError(
        f"Unparseable CSS color token {raw_value!r}: expected 3- or 6-digit hex for WCAG contrast verification"
    )


def _srgb_luminance(hex_color: str) -> float:
    raw = _normalize_hex(hex_color).lstrip("#")
    channels = [int(raw[index : index + 2], 16) / 255.0 for index in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    lum_fg, lum_bg = _srgb_luminance(fg), _srgb_luminance(bg)
    lighter, darker = max(lum_fg, lum_bg), min(lum_fg, lum_bg)
    return (lighter + 0.05) / (darker + 0.05)


def _parse_root_vars(block: str, mode: str) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for name, value in re.findall(r"(--[a-z-]+)\s*:\s*([^;]+);", block):
        tokens[name] = _normalize_hex(value)
    assert len(tokens) >= 8, f"Expected >= 8 color tokens in {mode} :root, got {tokens!r}"
    return tokens


def _extract_css_tokens(css: str) -> tuple[dict[str, str], dict[str, str]]:
    """Parse light and dark :root custom properties and .problem color from review_html._CSS."""
    light_root = re.search(r"(?:^|\n):root\s*\{([^}]*)\}", css, re.S)
    dark_root = re.search(
        r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^}]*)\}",
        css,
        re.S,
    )
    assert light_root is not None, "Missing light :root token block in review_html._CSS"
    assert dark_root is not None, "Missing dark :root token block in review_html._CSS"

    light = _parse_root_vars(light_root.group(1), "light")
    dark = _parse_root_vars(dark_root.group(1), "dark")

    light_problem = re.search(r"(?:^|\n)\.problem\s*\{\s*color:\s*([^;]+);", css)
    dark_problem = re.search(
        r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*\.problem\s*\{\s*color:\s*([^;]+);",
        css,
    )
    assert light_problem is not None, "Missing light .problem color in review_html._CSS"
    assert dark_problem is not None, "Missing dark .problem color in review_html._CSS"
    light["problem"] = _normalize_hex(light_problem.group(1))
    dark["problem"] = _normalize_hex(dark_problem.group(1))
    return light, dark


def test_review_html_tokens_meet_wcag_aa_contrast() -> None:
    """Light and dark review-sheet tokens meet WCAG AA (>= 4.5:1) contrast."""
    light, dark = _extract_css_tokens(review_html._CSS)
    required_pairs = (
        ("--ink", "--paper"),
        ("--muted", "--paper"),
        ("--accent", "--paper"),
        ("--paper", "--accent"),
        ("problem", "--paper"),
        ("--ink", "--mark"),
        ("--ink", "--del"),
        ("--ink", "--ins"),
    )
    failures: list[str] = []
    for mode, palette in (("light", light), ("dark", dark)):
        for fg, bg in required_pairs:
            assert fg in palette and bg in palette, f"Missing {fg} or {bg} in {mode} tokens"
            ratio = _contrast_ratio(palette[fg], palette[bg])
            if ratio < 4.5:
                failures.append(
                    f"{mode} {fg} ({palette[fg]}) on {bg} ({palette[bg]}) = {ratio:.2f}"
                )
    assert failures == [], "WCAG AA contrast failure (< 4.5:1): " + "; ".join(failures)


def _strip_js_comments(source: str) -> str:
    without_block = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", without_block)


def test_review_html_css_and_js_guardrails() -> None:
    """Review HTML keeps offline purity, focus outlines, skip link, underline diffs, and readable sizes."""
    css = review_html._CSS
    assert ".skip:focus" in css
    assert re.search(r":focus-visible\s*\{[^}]*outline:\s*[2-9]px\s+solid", css)
    assert re.search(r"ins\s*\{[^}]*text-decoration:\s*underline", css)
    assert not re.search(r"@import|@font-face|url\(\s*['\"]?https?:", css, re.I)

    base_font = re.search(r"body\s*\{[^}]*font:\s*(\d+)px/", css)
    assert base_font is not None and int(base_font.group(1)) >= 16

    px_sizes = [float(value) for value in re.findall(r"font-size:\s*(\d*\.?\d+)px", css)]
    assert all(size >= 14.0 for size in px_sizes), f"Found sub-14px font size: {px_sizes}"

    rem_sizes = [float(value) for value in re.findall(r"font-size:\s*(\d*\.?\d+)rem", css)]
    assert rem_sizes, "Expected explicit rem font sizes in review_html._CSS"
    assert all(size >= 0.875 for size in rem_sizes), (
        f"Found sub-14px rem font size (< 0.875rem at 16px base): {rem_sizes}"
    )

    # Pure helper constants only (the outer IIFE in _SCRIPT legitimately touches the DOM).
    for label, js_source in (
        ("CSV_JS", review_html.CSV_JS),
        ("DECISIONS_JS", review_html.DECISIONS_JS),
    ):
        code = _strip_js_comments(js_source)
        for forbidden in ("window", "document", "localStorage", "fetch", "XMLHttpRequest"):
            assert not re.search(rf"\b{forbidden}\b", code), (
                f"{label} must remain pure (found {forbidden!r})"
            )


class _ReviewA11yParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.label_fors: set[str] = set()
        self.skip_targets: list[str] = []
        self.details_count = 0
        self.color_scheme_meta = False
        self._label_depth = 0
        self.controls: list[tuple[str, dict[str, str], bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key: value or "" for key, value in attrs}
        if attr_map.get("id"):
            self.ids.add(attr_map["id"])
        if tag == "meta" and attr_map.get("name") == "color-scheme":
            if "light" in attr_map.get("content", "") and "dark" in attr_map.get("content", ""):
                self.color_scheme_meta = True
        if tag == "a" and "skip" in attr_map.get("class", "").split():
            href = attr_map.get("href", "")
            if href.startswith("#"):
                self.skip_targets.append(href[1:])
        if tag == "details":
            self.details_count += 1
        if tag == "label":
            self._label_depth += 1
            if attr_map.get("for"):
                self.label_fors.add(attr_map["for"])
        if tag in {"select", "textarea"} or (
            tag == "input"
            and attr_map.get("type", "text").lower() not in {"hidden", "submit", "button", "reset"}
        ):
            self.controls.append((tag, attr_map, self._label_depth > 0))

    def handle_endtag(self, tag: str) -> None:
        if tag == "label" and self._label_depth > 0:
            self._label_depth -= 1


def test_review_html_accessibility_structure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generated review HTML keeps color-scheme meta, valid skip link, <details>, and labeled controls."""
    source = tmp_path / "sample.txt"
    source.write_text(
        "Clean first page text.\fSecond page with \ufffd replacement.\n", encoding="utf-8"
    )
    config = tmp_path / "config.yml"
    config.write_text(
        'schema_version: "0.1"\nprocessing:\n  local_text:\n    adapter: text\n  local_ocr: null\n',
        encoding="utf-8",
    )
    job_dir = tmp_path / "job"
    monkeypatch.delenv("PAGELEDGER_REVIEWER", raising=False)
    process(source=source, config_path=config, out_dir=job_dir)

    view_dir = tmp_path / "view"
    review_html.write_review_html(job_dir, view_dir, images="none")
    document = (view_dir / "index.html").read_text(encoding="utf-8")

    parser = _ReviewA11yParser()
    parser.feed(document)

    assert parser.color_scheme_meta, "Missing <meta name='color-scheme' content='light dark'>"
    assert parser.skip_targets, "Missing skip link (<a class='skip' href='#...'>)"
    for target in parser.skip_targets:
        assert target in parser.ids, f"Skip link target #{target} does not exist in rendered HTML"
    assert parser.details_count >= 1, "Expected native <details> disclosure elements in review HTML"
    assert parser.controls, "Expected interactive form controls in review HTML"

    unlabeled = [
        (tag, attrs)
        for tag, attrs, inside_label in parser.controls
        if not inside_label
        and attrs.get("id") not in parser.label_fors
        and not attrs.get("aria-label")
    ]
    assert unlabeled == [], f"Every <select>/<textarea>/<input> must be labeled: {unlabeled}"


def test_reports_record_uncertainty_for_missing_optional_artifacts(tmp_path: Path) -> None:
    """inspect_run() records unknown cost and missing artifacts rather than silently fabricating data."""
    source = tmp_path / "sample.txt"
    source.write_text("Clean archival text.\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\n'
        "taxonomy:\n"
        "  page_types:\n"
        "    prose:\n"
        "      default_action: transcribe_text\n"
        "run:\n"
        "  adapter: text\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_extraction(inputs=[source], config_path=config, out_dir=run_dir, dry_run=False)
    (run_dir / "cost.json").unlink()
    (run_dir / "audit.json").unlink()
    report = inspect_run(run_dir)
    assert report["cost_known"] is False
    assert report["estimated_cost_usd"] is None
    assert "cost.json" in report["artifacts_missing"]
    assert "audit.json" in report["artifacts_missing"]


def test_cli_inspect_and_verify_alias_json_parity(tmp_path: Path) -> None:
    """Primary CLI commands and their 0.8 aliases emit identical --json payloads."""
    source = tmp_path / "sample.txt"
    source.write_text("Clean archival text.\f\ufffd\ufffd\ufffd\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\n'
        "taxonomy:\n"
        "  page_types:\n"
        "    prose:\n"
        "      default_action: transcribe_text\n"
        "run:\n"
        "  adapter: text\n"
        "  quarantine_if:\n"
        "    - grade_below: C\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_extraction(inputs=[source], config_path=config, out_dir=run_dir, dry_run=False)

    for primary, alias in (("inspect", "inspect-run"), ("verify", "verify-run")):
        out_primary, out_alias = io.StringIO(), io.StringIO()
        with redirect_stdout(out_primary):
            rc_primary = cli_main([primary, str(run_dir), "--json"])
        with redirect_stdout(out_alias):
            rc_alias = cli_main([alias, str(run_dir), "--json"])
        assert rc_primary == rc_alias == 0
        assert json.loads(out_primary.getvalue()) == json.loads(out_alias.getvalue())
