#!/usr/bin/env python3
"""Compare the literal OCR readings of one source in two PageLedger jobs.

    python3 scripts/colab/ocr_parity.py JOB_A JOB_B [--pages 20]

For each page and each literal stage (local_ocr, second_ocr), the script compares
the raw reading files byte for byte and, where they differ, gives a character
similarity. A pilot runs it on the same pages read on the Mac mini and on Colab:
the OCR rungs must read identically before Colab output stands in for local
output. It prints one JSON summary.
"""

from __future__ import annotations

import argparse
import difflib
import json
from pathlib import Path

STAGES = ("local_ocr", "second_ocr")


def readings(job: Path) -> dict[tuple[str, int], Path]:
    out = {}
    for page in json.loads((job / "document.json").read_text())["pages"]:
        for attempt in page["attempts"]:
            if attempt["stage"] in STAGES and attempt["outcome"] == "completed":
                out[(attempt["stage"], page["page_number"])] = job / attempt["raw_artifact"]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("job_a", type=Path)
    parser.add_argument("job_b", type=Path)
    parser.add_argument("--pages", type=int, default=20, help="the first N pages")
    args = parser.parse_args()
    a, b = readings(args.job_a), readings(args.job_b)
    summary: dict = {}
    for stage in STAGES:
        rows = []
        for number in range(1, args.pages + 1):
            pa, pb = a.get((stage, number)), b.get((stage, number))
            if pa is None or pb is None:
                rows.append(
                    {"page": number, "missing": [n for n, p in (("a", pa), ("b", pb)) if p is None]}
                )
                continue
            ta, tb = pa.read_text(), pb.read_text()
            row = {"page": number, "identical": ta == tb}
            if ta != tb:
                row["similarity"] = round(
                    difflib.SequenceMatcher(None, ta, tb, autojunk=False).ratio(), 4
                )
            rows.append(row)
        compared = [r for r in rows if "identical" in r]
        summary[stage] = {
            "compared": len(compared),
            "identical": sum(r["identical"] for r in compared),
            "missing": [r["page"] for r in rows if "missing" in r],
            "differing": [r for r in compared if not r["identical"]],
        }
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
