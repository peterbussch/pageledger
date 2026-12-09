#!/usr/bin/env python3
"""Measure what the ladder did on finished PageLedger jobs, for the pilot report.

    python3 scripts/colab/pilot_metrics.py JOB [JOB ...] [--out FILE.json]

For each job, from its document.json:

- the pages each rung read, finished and failed (by failure code);
- pages per minute per rung, from the start times in the rung's run IDs. The local
  rungs read one page per run; the span from the first to the last start, over
  the pages read, is the rung's rate in that job (it includes the queue);
- which rung's text each page selected, and the pages left for a person;
- the most common hold causes;
- old letters (ѣ і ѳ ѵ) per 1,000 Cyrillic letters in each rung's readings, as a
  measure of how much pre-reform spelling a rung keeps.

It prints one JSON document; --out writes it as well.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import re
from pathlib import Path

OLD = set("ѣіѳѵѢІѲѴ")
CYRILLIC = re.compile(r"[Ѐ-ӿ]")
RUN = re.compile(r"run-(\d{8}T\d{6})")


def started(run_id: str | None) -> datetime.datetime | None:
    found = RUN.search(run_id or "")
    return datetime.datetime.strptime(found.group(1), "%Y%m%dT%H%M%S") if found else None


def measure(job: Path) -> dict:
    record = json.loads((job / "document.json").read_text())
    pages = record["pages"]
    read = collections.Counter()
    done = collections.Counter()
    failed = collections.defaultdict(collections.Counter)
    starts = collections.defaultdict(list)
    letters = collections.defaultdict(lambda: [0, 0])
    for page in pages:
        for attempt in page["attempts"]:
            stage = attempt["stage"]
            read[stage] += 1
            if attempt["outcome"] == "completed":
                done[stage] += 1
                raw = attempt.get("raw_artifact")
                if raw and (job / raw).exists():
                    text = (job / raw).read_text(errors="replace")
                    letters[stage][0] += sum(ch in OLD for ch in text)
                    letters[stage][1] += len(CYRILLIC.findall(text))
            else:
                failed[stage][(attempt.get("failure") or {}).get("code") or attempt["outcome"]] += 1
            when = started(attempt.get("run_id"))
            if when:
                starts[stage].append(when)
    rates = {}
    for stage, times in starts.items():
        span = (max(times) - min(times)).total_seconds() / 60
        if len(times) > 1 and span > 0:
            rates[stage] = round((len(times) - 1) / span, 2)
    selected = collections.Counter(
        (page.get("selected_attempt") or "none").split(":")[0].split("-")[0] for page in pages
    )
    causes = collections.Counter(
        cause.get("cause") or cause.get("hold")
        for page in pages
        for cause in page.get("hold_causes") or []
    )
    person = sum(page.get("next_action") == "review" for page in pages)
    return {
        "job": str(job),
        "source": record["source"].get("path") if isinstance(record.get("source"), dict) else None,
        "status": record["status"],
        "pages": len(pages),
        "rung_pages": dict(read),
        "rung_completed": dict(done),
        "rung_failed": {k: dict(v) for k, v in failed.items()},
        "rung_share": {k: round(v / len(pages), 3) for k, v in read.items()},
        "pages_per_minute": rates,
        "selected_rung": dict(selected),
        "left_for_a_person": person,
        "left_for_a_person_share": round(person / len(pages), 3),
        "dispositions": dict(collections.Counter(page["disposition"] for page in pages)),
        "hold_causes_top": dict(causes.most_common(12)),
        "old_letters_per_1000": {
            k: round(1000 * old / max(total, 1), 2) for k, (old, total) in letters.items()
        },
        "usage": record.get("usage"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("jobs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = [measure(job) for job in args.jobs]
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
