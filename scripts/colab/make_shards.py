#!/usr/bin/env python3
"""Write bulk shards for vm_runner.py from the campaign's holdings manifest.

    python3 scripts/colab/make_shards.py --prefix census-w1 --per-shard 8 --out DIR
        [--category census_volume] [--manifest FILE] [--exclude SHA256 ...] [--skip TEXT ...]

A volume goes into a shard only when it is a PDF or page image (PageLedger reads
scans; tables and web pages are born-digital text, staged by the swarm), a copy
of it is on Drive (the Foundry or Muse store) whose SHA-256 or MD5 matches the
holding, and its licence status is cleared. --skip leaves out volumes whose
Drive path contains TEXT. A holding without a licence status stays off Colab (campaign rule:
no uncleared text goes to Colab); it is listed in PREFIX-uncleared.jsonl.
Volumes are spread over the shards by page count, so the shards finish at about
the same time, and each shard reads its volumes in census-year order.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

DRIVE_STORES = {"gdrive-foundry-2026-12", "gdrive-muse-acquisitions"}
CLEARED = {
    "public-domain",
    "open-statistical-tables",
    "gov-public-record",
    "open-access-publisher",
    "open-access-archive",
}
SCANS = (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff")
MANIFEST = Path.home() / "Archives/foundry-2026-12/manifests/census-holdings.jsonl"


def drive_copy(holding: dict) -> dict | None:
    for location in holding["locations"]:
        if location["store"] not in DRIVE_STORES:
            continue
        if location.get("sha256") == holding["sha256"] or (
            location.get("md5") and location.get("md5") == holding["md5"]
        ):
            return location
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--per-shard", type=int, default=9)
    parser.add_argument("--category", default="census_volume")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--exclude", nargs="*", default=[])
    parser.add_argument("--skip", nargs="*", default=[])
    args = parser.parse_args()

    volumes, uncleared = [], []
    for line in args.manifest.read_text().splitlines():
        holding = json.loads(line)
        if holding["category"] != args.category or holding["sha256"] in args.exclude:
            continue
        location = drive_copy(holding)
        if location is None:
            continue
        path = location["path_or_id"].removeprefix("gdrive:")
        if not path.lower().endswith(SCANS) or any(text in path for text in args.skip):
            continue
        item = {
            "sha256": holding["sha256"],
            "drive_path": path,
            "title": holding["title_original"],
            "kind": f"census-{holding['census_year']}",
            "holding_id": holding["holding_id"],
            "license_status": holding.get("license_status"),
            "pages": location.get("pages") or holding.get("pages") or 0,
            "year": holding["census_year"] or 9999,
        }
        (volumes if item["license_status"] in CLEARED else uncleared).append(item)

    count = max(1, -(-len(volumes) // args.per_shard))
    shards: list[list[dict]] = [[] for _ in range(count)]
    for item in sorted(volumes, key=lambda v: -v["pages"]):
        min(shards, key=lambda s: sum(v["pages"] for v in s)).append(item)
    args.out.mkdir(parents=True, exist_ok=True)
    for number, shard in enumerate(shards, 1):
        shard.sort(key=lambda v: (v["year"], v["title"]))
        lines = [
            json.dumps(
                {k: v for k, v in item.items() if k not in ("pages", "year")}, ensure_ascii=False
            )
            for item in shard
        ]
        (args.out / f"{args.prefix}-{number:02d}.jsonl").write_text("\n".join(lines) + "\n")
        print(
            f"{args.prefix}-{number:02d}: {len(shard)} volumes, "
            f"{sum(v['pages'] for v in shard)} pages"
        )
    (args.out / f"{args.prefix}-uncleared.jsonl").write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in uncleared)
    )
    print(f"{len(volumes)} volumes in {count} shards; {len(uncleared)} uncleared, kept off Colab")


if __name__ == "__main__":
    main()
