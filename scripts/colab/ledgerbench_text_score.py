#!/usr/bin/env python3
"""Score PageLedger transcripts of LedgerBench-v1 pages, as text.

    python3 scripts/colab/ledgerbench_text_score.py --bench DIR --export FILE.jsonl
        --split dev [--out FILE.json]

LedgerBench's own composite (score_page) needs a reader that returns tables,
cells and entities. PageLedger returns a transcript per page, so this scorer
uses the benchmark's functions on what a transcript can show:

- number F1: printed numbers in the gold cells (or entities) against the numbers
  in the transcript, as multisets of normalized strings;
- word F1: the gold cells' words against the transcript's words;
- orthography (stratum a only): orthography_fidelity against the gold cells
  joined in reading order;
- sum-check evidence: the share of gold sum checks whose printed total and every
  addend appear among the transcript's numbers. It is evidence that the numbers
  were read, not a check that they sit in the right cells.

A page's score is the mean of its parts. It is comparable between two runs of the
same pages; it is not LedgerBench's composite. --bench is a folder with
ledgerbench_eval.py, splits.json and gold/. The export lists the split's pages in
file-name order, as PageLedger reads a folder of images.
"""

from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import re
import statistics
from pathlib import Path

NUMBER = re.compile(r"\d[\d\s.,]*\d|\d")


def load_eval(bench: Path):
    spec = importlib.util.spec_from_file_location("ledgerbench_eval", bench / "ledgerbench_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gold_strings(record: dict, ev) -> list[str]:
    if record.get("stratum") == "c":
        out = []
        for entity in record.get("entities", []):
            out += [str(entity.get(k) or "") for k in ("surname", "given", "post", "affiliation")]
            out += [str(n) for n in entity.get("numbers", [])]
        return [s for s in out if s]
    out = []
    for table in record.get("tables", []):
        out += [str(s) for s in ev._flatten_table(table)]
    return [s for s in out if s and s != ev.UNREADABLE]


def numbers_in(text: str) -> list[str]:
    return [re.sub(r"[\s.,]", "", m) for m in NUMBER.findall(text)]


def gold_numbers(strings: list[str], ev) -> list[str]:
    return [
        re.sub(r"[\s.,]", "", s)
        for s in strings
        if ev.parse_number(s) is not None and re.search(r"\d", s)
    ]


def sum_evidence(record: dict, found: collections.Counter, ev) -> float | None:
    checks = 0
    seen = 0
    for table in record.get("tables", []):
        stubs, rows = ev._table_matrix(table)
        for check in table.get("sum_checks", []):
            values = [check.get("printed_total")]
            for index in check.get("addend_indices", []):
                try:
                    if check.get("axis") == "row":
                        values.append(rows[check["index"]][index])
                    else:
                        values.append(rows[index][check["index"]])
                except (IndexError, KeyError, TypeError):
                    values.append(None)
            wanted = [re.sub(r"[\s.,]", "", str(v)) for v in values if v not in (None, "")]
            wanted = [w for w in wanted if w.isdigit()]
            if not wanted:
                continue
            checks += 1
            need = collections.Counter(wanted)
            seen += all(found[k] >= n for k, n in need.items())
    return seen / checks if checks else None


def score(record: dict, text: str, ev) -> dict:
    strings = gold_strings(record, ev)
    found = collections.Counter(numbers_in(text))
    parts = {
        "number_f1": ev._f1(list(found.elements()), gold_numbers(strings, ev)),
        "word_f1": ev._f1(
            [ev._norm_cell(w) for w in text.split()],
            [ev._norm_cell(w) for s in strings for w in s.split()],
        ),
    }
    if record.get("stratum") == "a":
        parts["orthography"] = ev.orthography_fidelity(text, " ".join(strings))
    evidence = sum_evidence(record, found, ev)
    if evidence is not None:
        parts["sum_evidence"] = evidence
    if not strings:
        parts = {"empty_page": 1.0 if not text.strip() else 0.0}
    return {**parts, "score": statistics.fmean(parts.values())}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bench", type=Path, required=True)
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--split", default="dev")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    ev = load_eval(args.bench)
    gold = {}
    for path in sorted((args.bench / "gold").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            if line.strip():
                record = json.loads(line)
                gold[record["page_id"]] = record
    pages = json.loads((args.bench / "splits.json").read_text())["pages"]
    wanted = sorted((p for p in pages if p["split"] == args.split), key=lambda p: p["image"])
    exported = [json.loads(line) for line in args.export.read_text().splitlines() if line.strip()]
    exported.sort(key=lambda r: r["page_number"])
    if len(exported) != len(wanted):
        raise SystemExit(f"export has {len(exported)} pages, the {args.split} split {len(wanted)}")
    rows = []
    for page, record in zip(wanted, exported, strict=True):
        result = score(gold[page["page_id"]], record.get("text") or "", ev)
        attempt = record.get("attempt") or {}
        rows.append(
            {
                "page_id": page["page_id"],
                "stratum": page["stratum"],
                "stage": attempt.get("stage"),
                "disposition": record.get("disposition"),
                **result,
            }
        )
    by = collections.defaultdict(list)
    for row in rows:
        by[row["stratum"]].append(row["score"])
    summary = {
        "split": args.split,
        "pages": len(rows),
        "score": round(statistics.fmean(r["score"] for r in rows), 4),
        "by_stratum": {k: round(statistics.fmean(v), 4) for k, v in sorted(by.items())},
        "by_stage": dict(collections.Counter(r["stage"] for r in rows)),
        "number_f1": round(statistics.fmean(r.get("number_f1", 0) for r in rows), 4),
        "sum_evidence": round(
            statistics.fmean([r["sum_evidence"] for r in rows if "sum_evidence" in r] or [0]), 4
        ),
        "orthography_a": round(
            statistics.fmean([r["orthography"] for r in rows if "orthography" in r] or [0]), 4
        ),
    }
    out = {"summary": summary, "pages": rows}
    if args.out:
        args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
