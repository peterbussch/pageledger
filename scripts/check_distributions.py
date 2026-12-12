#!/usr/bin/env python3
"""Check the wheel schemas and source-distribution documentation before release."""

from __future__ import annotations

import argparse
from pathlib import Path
from tarfile import open as open_tar
from zipfile import ZipFile

REQUIRED_SDIST_FILES = (
    "docs/document-first-run.md",
    "docs/first-run.md",
    "docs/maintainers/reader-trial.md",
    "docs/maintainers/performance.md",
    "docs/maintainers/releasing.md",
    "examples/run_document_recovery.py",
    "examples/run_first_run.py",
    "scripts/check_distributions.py",
    "scripts/check_release.py",
    "docs/validation/0.5.1/README.md",
    "docs/validation/0.5.1/summary.json",
    "docs/validation/0.5.1/page-results.csv",
    "docs/validation/0.5.1/observations.json",
    "docs/validation/0.5.1/nara.yml",
    "docs/validation/0.5.1/cyrillic.yml",
    "docs/validation/0.5.1/vlm-results.json",
    "docs/validation/0.5.1/vlm.yml",
)

# Everything MANIFEST.in prunes or excludes, listed again on purpose: dropping a line
# there must not let the material through here. Also repository-only tooling.
LOCAL_ONLY = (
    "_session_research.md",
    "PILOT-REPORT.md",
    "PAGELEDGER-NEEDS.md",
    "docs/autoresearch.md",
    "prompts",
    "assets",
    "brand",
    "docs/superpowers",
    "docs/proposals",
    "docs/reports",
    ".planning",
    ".superpowers",
    ".stress",
    ".hermes",
    "reports",
    "runs",
    ".venv",
    "tests",
    "scripts/colab",
    "scripts/pageledger_bench",
    "scripts/corpus",
    "scripts/stress_pdf_ocr.py",
    "scripts/git-hooks",
)


def check_distributions(root: Path, dist: Path) -> None:
    (wheel,) = dist.glob("pageledger-*.whl")
    (sdist,) = dist.glob("pageledger-*.tar.gz")
    schemas = sorted(path.name for path in (root / "schemas").glob("*.schema.json"))
    if not schemas:
        raise ValueError("No source schemas found")
    with ZipFile(wheel) as archive:
        wheel_names = archive.namelist()
    for schema in schemas:
        if not any(
            name.endswith(".data/data/share/pageledger/schemas/" + schema) for name in wheel_names
        ):
            raise ValueError(f"Wheel is missing schema: {schema}")

    with open_tar(sdist, "r:gz") as archive:
        sdist_names = archive.getnames()
    prefix = sdist.name.removesuffix(".tar.gz") + "/"
    for path in REQUIRED_SDIST_FILES:
        if prefix + path not in sdist_names:
            raise ValueError(f"Source distribution is missing: {path}")
    for name in sdist_names:
        path = name.removeprefix(prefix)
        if any(path == denied or path.startswith(denied + "/") for denied in LOCAL_ONLY):
            raise ValueError(f"Source distribution contains local-only material: {name}")
    print("wheel schema and sdist documentation inventories verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path, help="directory containing exactly one wheel and sdist")
    args = parser.parse_args()
    check_distributions(Path(__file__).resolve().parents[1], args.dist)
