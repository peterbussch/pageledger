#!/usr/bin/env python3
"""Stage a finished PageLedger job's text for the vault, with its provenance.

    python3 scripts/colab/stage_text.py SHA12 [SHA12 ...] [--namespace NAME]

For each volume: copy its job from DRIVE_ROOT/pageledger-jobs/SHA12/job to a
scratch folder, run pageledger verify (the release that wrote the job), export
Markdown, and write STAGED/SHA12.md with YAML frontmatter naming the source on
Drive, its SHA-256, the job on Drive, the job ID, the PageLedger commit and how
many pages still need a person, plus STAGED/SHA12.receipt.json. The scratch copy
is then deleted, so no scan or job stays on the Mac mini. A job that does not
verify is not staged.

Staged text is a machine reading. Promotion to the vault inbox is a separate
step (in batches of 25 or fewer), and the frontmatter says what was not checked.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

# These helpers were in image_rung.py, which was retired with OmniRoute on 2026-12-13
# (git history keeps it).
MIRROR = Path(os.environ.get("PL_MIRROR", Path.home() / "Archives/foundry-2026-12/pl-work"))
DRIVE_ROOT = os.environ.get("PL_DRIVE_ROOT", "gdrive:Foundry-2026-12")


def rclone(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["rclone", *args], text=True, capture_output=True, check=check)


def venv_for(commit12: str) -> Path:
    """The PageLedger release that wrote a job; a job resumes only under the same code."""
    venv = MIRROR / "venvs" / commit12
    if (venv / "bin/pageledger").exists():
        return venv
    source = MIRROR / "venvs" / f"{commit12}-src"
    shutil.rmtree(source, ignore_errors=True)
    source.mkdir(parents=True)
    with tarfile.open(MIRROR / "runtime" / f"pageledger-{commit12}.tar") as archive:
        archive.extractall(source, filter="data")
    extras = ["--extra", "pdf", "--extra", "rapidocr", "--extra", "ru"]
    subprocess.run(
        ["uv", "sync", "-q", "--frozen", "--no-dev", "--no-editable", *extras],
        cwd=source,
        env=dict(os.environ, UV_PROJECT_ENVIRONMENT=str(venv)),
        check=True,
    )
    return venv


STAGED = MIRROR.parent / "staged-text" / "pageledger"
MANIFEST = MIRROR.parent / "manifests" / "census-holdings.jsonl"


def holding(sha256: str) -> dict:
    for line in MANIFEST.read_text().splitlines():
        record = json.loads(line)
        if sha256 in {record.get("sha256"), *(loc.get("sha256") for loc in record["locations"])}:
            return record
    return {}


def frontmatter(fields: dict) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if isinstance(value, dict):
            lines.append(f"{key}:")
            lines += [f"  {k}: {json.dumps(v, ensure_ascii=False)}" for k, v in value.items()]
        elif isinstance(value, list):
            lines.append(f"{key}:")
            lines += [f"  - {json.dumps(v, ensure_ascii=False)}" for v in value]
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines + ["---", ""])


def stage(sha12: str, namespace: str) -> dict:
    prefix = f"{namespace}/" if namespace else ""
    remote = f"{DRIVE_ROOT}/{prefix}pageledger-jobs/{sha12}"
    volume = json.loads(rclone("cat", f"{remote}/volume.json").stdout)
    work = MIRROR / "stage-scratch" / sha12
    shutil.rmtree(work, ignore_errors=True)
    rclone("copy", "--checkers", "8", "--create-empty-src-dirs", f"{remote}/job", str(work / "job"))
    try:
        tool = venv_for(volume["setup"]["commit"][:12]) / "bin" / "pageledger"
        verified = subprocess.run(
            [str(tool), "verify", str(work / "job"), "--json"], capture_output=True, text=True
        )
        report = json.loads(verified.stdout or "{}")
        if verified.returncode != 0 or report.get("status") != "pass":
            return {
                "sha12": sha12,
                "staged": False,
                "verify": report.get("status") or verified.stderr[-300:],
            }
        out = work / "export.md"
        subprocess.run(
            [str(tool), "export", str(work / "job"), "--format", "md", "--out", str(out)],
            check=True,
            capture_output=True,
        )
        document = json.loads((work / "job" / "document.json").read_text())
        pages = document["pages"]
        person = sum(page.get("next_action") == "review" for page in pages)
        record = holding(volume["sha256"])
        fields = {
            "type": "source-text",
            "title": record.get("title_original") or volume.get("title"),
            "tags": ["census", "pageledger", "machine-reading"],
            "status": "unreviewed",
            "source": f"{DRIVE_ROOT.split(':')[0]}:{volume['drive_path']}",
            "provenance": {
                "sha256": volume["sha256"],
                "drive_path": f"{DRIVE_ROOT.split(':')[0]}:{volume['drive_path']}",
                "job_drive_path": f"{remote}/job",
                "job_id": document["job_id"],
                "pageledger_commit": volume["setup"]["commit"],
                "holding_id": record.get("holding_id"),
                "census_year": record.get("census_year"),
                "pages": len(pages),
                "pages_left_for_a_person": person,
                "job_status": document["status"],
                "verify": "pass: the record is intact; the text is not checked",
                "exported_utc": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "language": "ru",
        }
        STAGED.mkdir(parents=True, exist_ok=True)
        target = STAGED / f"{sha12}.md"
        target.write_text(frontmatter(fields) + out.read_text())
        receipt = {
            "sha12": sha12,
            "staged_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            **fields["provenance"],
        }
        (STAGED / f"{sha12}.receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        return {
            "sha12": sha12,
            "staged": True,
            "path": str(target),
            "pages": len(pages),
            "left_for_a_person": person,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("volumes", nargs="+")
    parser.add_argument("--namespace", default="")
    args = parser.parse_args()
    print(json.dumps([stage(sha12, args.namespace) for sha12 in args.volumes], indent=1))


if __name__ == "__main__":
    main()
