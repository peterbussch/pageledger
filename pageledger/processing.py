"""Document-level processing policy over durable, generation-zero extraction runs."""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar, copy_context
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from . import adjudication, corrections, processing_policy, runner
from ._session_cache import (
    artifact_cache_bypassed,
    current_session_cache,
    session_cache,
    without_artifact_cache,
    without_session_cache,
)
from .adapters import (
    PageLedgerDiagnostic,
    check_recorded_names,
    named_by_record,
    trusted_endpoints,
)
from .artifacts import ARTIFACT_DIRECTORIES, ARTIFACT_PATHS, json_text
from .budget import BudgetExceededError
from .checkpoint import (
    Checkpoint,
    atomic_bytes,
    digest,
    file_digest,
    read_record,
    write_record,
    writer_lock,
)
from .classifier import classify_signals, merge_classify_thresholds, structural_signals
from .comparison import compare_texts
from .config import load_config
from .contest import contest as contest_spans
from .image_evidence import _use_image_metadata, validate_tile_text
from .image_source import (
    KIND,
    manifest_changes,
    read_image_source,
    snapshot_growth,
    snapshot_warnings,
)
from .layout import layout_sha256
from .lexicon import load_lexicon, roughness
from .processing_config import LAYOUT_STAGES, ladder, processing_config
from .processing_policy import (
    HOLD_POLICIES,
    HOLD_POLICY,
    warning_holds,
)
from .processing_source import PDF, TEXT, inspect_source, require_pdf_support, source_kind
from .replay import _package_code_sha256
from .review_sheet import _corrected as review_sheet_corrected
from .review_sheet import read_review_decisions, read_review_sheet, write_review_sheet
from .source_index import SourceUnavailable, resolve_source
from .spread_split import CutError
from .tiling import centres_inside, check_edges, plan_sha256, plan_tiles, project_witness
from .verify import (
    _parallel_file_hashes,
    _parallel_image_metadata,
    _use_file_hashes,
    verify_run,
)

# Where a running job reports its progress and notices, if anyone listens:
# set by process() and resume_job() for the calls they make on this thread.
Progress = Callable[[dict], None]
_progress: ContextVar[Progress | None] = ContextVar("pageledger_progress", default=None)
_incremental_stages: ContextVar[list[dict] | None] = ContextVar(
    "pageledger_incremental_stages", default=None
)


def _tell(event: dict) -> None:
    """Report progress; a listener that fails (a closed pipe) is dropped, never the job."""
    listener = _progress.get()
    if listener is not None:
        try:
            listener(event)
        except Exception:
            _progress.set(None)


def _starting(job: dict, stage: dict) -> None:
    """Tell the listener a stage starts, with the pages settled and held so far."""
    configured = {name for name in ladder(job["policy"]) if job["policy"][name] is not None}
    settled = [page for page in job["pages"] if page["next_action"] not in configured]
    held = [
        page
        for page in settled
        if page.get("review") is None
        and (page["review_reasons"] or page.get("selected_attempt") is None)
    ]
    _tell(
        {
            "stage": stage["stage"],
            "pages": list(stage["pages"]),
            "selected": len(job["pages"]),
            "done": len(settled),
            "held": len(held),
            "page_images": job["source"].get("kind") == KIND,
        }
    )


def _page_id(number: int) -> str:
    return f"doc_0001_page_{number:04d}"


def _new_page(job: dict, number: int) -> dict:
    """Make the initial record for one selected source page."""
    images = job["source"].get("images")
    return {
        "page_id": _page_id(number),
        "page_number": number,
        "source_sha256": job["source"]["sha256"],
        **({"source_image_sha256": images[number - 1]["sha256"]} if images else {}),
        "attempts": [],
        "selected_attempt": None,
        "disposition": "pending",
        "review_reasons": [],
        "review": None,
        "review_history": [],
        "next_action": job["policy"].get("start_stage", "local_text"),
    }


def _selection_anchor(job: dict, selected: list[int], stage_count: int) -> str:
    """Digest the readings held when a job had this selection and these stages."""
    stages = job["stages"][:stage_count]
    ids = {stage["stage_id"] for stage in stages}
    attempts = sorted(
        (attempt["attempt_id"], attempt["outcome"], attempt["raw_sha256"])
        for page in job["pages"]
        for attempt in page["attempts"]
        if attempt["attempt_id"].split(":", 1)[0] in ids
    )
    return digest(
        {
            "job_id": job["job_id"],
            "source_sha256": job["source"]["sha256"],
            "selected_pages": selected,
            "stages": [
                [stage["stage_id"], stage["stage"], stage["pages"], stage["config_sha256"]]
                for stage in stages
            ],
            "attempts": [list(item) for item in attempts],
        }
    )


_SELECTION_HASH = re.compile(r"[0-9a-f]{64}\Z")
_STAGE_TEXT_KEYS = ("stage_id", "stage", "run_path", "config_path", "config_sha256", "status")


def _check_selection_history(job: dict) -> None:
    """Check the append-only selection history against the current page and stage plan."""
    if "selection_history" not in job:
        return
    history = job["selection_history"]
    selected = job.get("selected_pages")
    stages = job.get("stages")
    if (
        not isinstance(history, list)
        or not history
        or not isinstance(selected, list)
        or not isinstance(stages, list)
    ):
        raise ValueError("Document job selection history is invalid")
    added_all: set[int] = set()
    previous_stage_count = 0
    for index, entry in enumerate(history):
        if (
            not isinstance(entry, dict)
            or set(entry) != {"at", "added", "before", "previous_sha256"}
            or not isinstance(entry["at"], str)
            or not entry["at"]
            or not isinstance(entry["added"], list)
            or not isinstance(entry["before"], dict)
            or set(entry["before"])
            != {"selected_pages", "stages", "evidence_sha256", "document_sha256"}
        ):
            raise ValueError("Document job selection history is invalid")
        added = entry["added"]
        before = entry["before"]
        if (
            not added
            or any(type(number) is not int or number < 1 for number in added)
            or added != sorted(set(added))
            or not set(added).issubset(selected)
            or added_all.intersection(added)
            or type(before["selected_pages"]) is not int
            or before["selected_pages"] < 1
            or type(before["stages"]) is not int
            or before["stages"] < previous_stage_count
            or before["stages"] > len(stages)
            or not isinstance(before["evidence_sha256"], str)
            or _SELECTION_HASH.fullmatch(before["evidence_sha256"]) is None
            or not isinstance(before["document_sha256"], str)
            or _SELECTION_HASH.fullmatch(before["document_sha256"]) is None
            or entry["previous_sha256"] != (digest(history[index - 1]) if index else None)
            or (
                entry["previous_sha256"] is not None
                and (
                    not isinstance(entry["previous_sha256"], str)
                    or _SELECTION_HASH.fullmatch(entry["previous_sha256"]) is None
                )
            )
        ):
            raise ValueError("Document job selection history is invalid")
        added_all.update(added)
        previous_stage_count = before["stages"]
    for index, entry in enumerate(history):
        before_i = sorted(
            set(selected) - {number for later in history[index:] for number in later["added"]}
        )
        if len(before_i) != entry["before"]["selected_pages"]:
            raise ValueError("Document job selection history is invalid")
        if any(
            not set(stage["pages"]).issubset(before_i)
            for stage in stages[: entry["before"]["stages"]]
        ):
            raise ValueError("Document job attempt plan changed")


def _save(job: dict, root: Path) -> None:
    pages = [
        {
            **page,
            "attempts": [
                {k: v for k, v in attempt.items() if k != "text"} if "text" in attempt else attempt
                for attempt in page["attempts"]
            ],
        }
        for page in job["pages"]
    ]
    write_record(root / "job.json", {**job, "pages": pages})


def _publish(job: dict, root: Path, *, check_source: bool = True) -> dict:
    from .document_report import write_document_report

    if check_source:
        _check_source(job)
    _save(job, root)
    write_document_report(job, root)
    return {
        "job_id": job["job_id"],
        "out_dir": str(root),
        "status": job["status"],
        "report": str(root / "report.md"),
        "next_action": job["next_action"],
    }


def _check_source(job: dict) -> Path:
    """Return where the recorded source bytes are now; job.json keeps the recorded path.

    A spread job's source is read into the session once, here, and Poppler's page sizes
    are compared with the recorded map. Later checks in the session only stat the file.
    """
    source = job["source"]
    cache = current_session_cache() if "spread_split" in source else None
    located: Path | None = None
    unreadable: OSError | None = None
    recorded = Path(source["path"]).expanduser()
    if cache is not None:
        # The recorded path first: the source index is asked only when the file moved.
        try:
            cache.source_bytes(recorded, source["sha256"])
            located = recorded
        except FileNotFoundError:
            pass
        except OSError as exc:
            unreadable = exc
        except ValueError:
            pass
    if located is None:
        try:
            located = resolve_source(source["path"], source["sha256"], source.get("kind"))
        except SourceUnavailable as exc:
            if unreadable is not None:
                raise _unreadable_source(unreadable, recorded) from unreadable
            raise ValueError("Document job source changed or is missing" + _changes(job)) from exc
    if cache is not None:
        from .spread_split import verify_page_sizes

        try:
            data, source_sha = cache.source_bytes(located, source["sha256"])
        except OSError as exc:
            raise _unreadable_source(exc, located) from exc
        verify_page_sizes(data, source["spread_split"], source_sha256=source_sha, cache=cache)
    return located


def _unreadable_source(error: OSError, path: Path) -> ValueError:
    """The file is there and the read failed, as when a drive drops out.

    That is not a changed source, so the message gives the system's own reason.
    """
    return ValueError(f"Document job source could not be read: {error.strerror or error} ({path})")


def _changes(job: dict) -> str:
    """Which page images differ from the recorded ones, when the folder is still there."""
    source = job["source"]
    if source.get("kind") != KIND or not Path(source["path"]).exists():
        return ""
    try:
        current = read_image_source(Path(source["path"])).manifest()
    except (OSError, ValueError, RuntimeError) as exc:
        return f": {exc}"
    return ": " + "; ".join(manifest_changes(source["images"], current))


def _pdf_like(source: dict) -> bool:
    """Page images are read through a PDF carrier, so they take the PDF stage defaults."""
    return source.get("kind") == KIND or Path(source["path"]).suffix.lower() == ".pdf"


def _build_comparisons(attempts: list[dict], *, marks: bool) -> list[dict]:
    readable = [
        item for item in attempts if item["outcome"] == "completed" and item["text"].strip()
    ]
    return [
        {
            "left_attempt": left["attempt_id"],
            "right_attempt": right["attempt_id"],
            **compare_texts(left["text"], right["text"], marks=marks),
        }
        for index, left in enumerate(readable)
        for right in readable[index + 1 :]
    ]


def _safe(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("Unsafe document job artifact path")
    full = root / path
    if any(item.is_symlink() for item in [full, *full.parents] if item != root.parent):
        raise ValueError("Unsafe document job symlink")
    if not full.resolve().is_relative_to(root):
        raise ValueError("Document job artifact escapes its root")
    return full


def _regular_file_without_following_symlinks(path: Path) -> bool:
    """Whether a hash input is a regular file without following an untrusted symlink."""
    try:
        return stat.S_ISREG(path.stat(follow_symlinks=False).st_mode)
    except OSError:
        return False


def _regular_directory_without_following_symlinks(path: Path) -> bool:
    """Whether a scan root is a directory without following an untrusted symlink."""
    try:
        return stat.S_ISDIR(path.stat(follow_symlinks=False).st_mode)
    except OSError:
        return False


def _evidence_files_without_following_symlinks(root: Path) -> Iterator[Path]:
    """Walk retained image evidence without enumerating entries below symlinked folders."""
    pending = [root / "evidence"]
    while pending:
        directory = pending.pop()
        if not _regular_directory_without_following_symlinks(directory):
            continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.is_file(follow_symlinks=False) and path.suffix.lower() in {
                        ".jpg",
                        ".jpeg",
                    }:
                        yield path
        except OSError:
            continue


# A stage run's files that verification hashes: its config snapshot and every file
# artifact its manifest binds. Hashed once, in parallel, before its run is verified.
_HASHED_RUN_FILES = tuple(
    relative for key, relative in ARTIFACT_PATHS.items() if key not in ARTIFACT_DIRECTORIES
)

# Commands that may change a job outside the directory it was written in, as recorded,
# and as a person types them now.
RELOCATED_WRITERS = ("review-job", "adjudicate")
_WRITER_COMMANDS = {"review-job": "review --apply", "adjudicate": "adjudicate"}


def _load(root: Path) -> dict:
    """Read and check a job wherever it is now; ``root`` in job.json is where it was written."""
    job = read_record(root / "job.json")
    if job.get("schema_version") != "0.1" or not isinstance(job.get("root"), str):
        raise ValueError("Document job identity changed")
    relocations = job.get("relocations", [])
    if not isinstance(relocations, list) or any(
        not isinstance(item, dict)
        or set(item) != {"root", "command", "at"}
        or not all(isinstance(value, str) for value in item.values())
        or item["command"] not in RELOCATED_WRITERS
        for item in relocations
    ):
        raise ValueError("Document job relocations are invalid")
    if "retry_failed" in job:
        request = job["retry_failed"]
        if (
            not isinstance(request, dict)
            or set(request) != RETRY_REQUEST_KEYS
            or request["status"] not in {"completed", "halted", "paused_budget"}
            or not isinstance(request["next_action"], str)
            or not isinstance(request["halt_reason"], (str, type(None)))
            or (request["status"] == "halted")
            != str(request["halt_reason"]).startswith("attempt_stopped:")
            or not isinstance(request["attempts"], list)
            or not request["attempts"]
            or any(not isinstance(item, str) or not item for item in request["attempts"])
            or len(set(request["attempts"])) != len(request["attempts"])
        ):
            raise ValueError("Document job retry request is invalid")
    if job.get("config_sha256") != digest(job.get("config")):
        raise ValueError("Document job configuration changed")
    config = job["config"]
    expected_policy = processing_config(config, pdf=_pdf_like(job["source"]))
    if job.get("policy") != expected_policy or job.get("limits") != _effective_limits(
        expected_policy["limits"], job.get("limits_history", [])
    ):
        raise ValueError("Document processing policy changed")
    spread = job["source"].get("spread_split")
    spread_settings = job["policy"].get("spread_split")
    invalid_spread_container = (
        job["source"].get("page_count") is None
        and job.get("status") == "halted"
        and str(job.get("halt_reason", "")).startswith("source_container_invalid:")
    )
    if (spread is None) != (spread_settings is None) and not invalid_spread_container:
        raise ValueError("Document job page inventory changed")
    if spread is not None:
        from .spread_split import check_record

        if not check_record(spread, spread_settings) or job["source"].get("page_count") != len(
            spread["pages"]
        ):
            raise ValueError("Document job page inventory changed")
    selected = job.get("selected_pages")
    count = job["source"]["page_count"]
    images = job["source"].get("images")
    if (
        not isinstance(selected, list)
        or selected != sorted(set(selected))
        or any(type(n) is not int or count is None or not 1 <= n <= count for n in selected)
        or [p["page_number"] for p in job["pages"]] != selected
        or any(
            p["page_id"] != _page_id(p["page_number"])
            or p["source_sha256"] != job["source"]["sha256"]
            or p.get("source_image_sha256")
            != (images[p["page_number"] - 1]["sha256"] if images else None)
            for p in job["pages"]
        )
    ):
        raise ValueError("Document job page inventory changed")
    stages = job.get("stages")
    if not isinstance(stages, list) or any(
        not isinstance(stage, dict)
        or not all(isinstance(stage.get(key), str) for key in _STAGE_TEXT_KEYS)
        or not isinstance(stage.get("pages"), list)
        or any(type(number) is not int for number in stage["pages"])
        for stage in stages
    ):
        # Every later check reads these fields; a stage without them is no stage.
        raise ValueError("Document job attempt plan changed")
    _check_selection_history(job)
    identifiers = set()
    from .processing_policy import validate_review

    for page in job["pages"]:
        history = page.get("review_history", [])
        if not isinstance(history, list) or (history and page["review"] != history[-1]):
            raise ValueError("Active review differs from retained review history")
        for receipt in history:
            validate_review(receipt, page)
        _check_corrections(root, page)
        if not isinstance(page.get("adjudications", []), list):
            raise ValueError("Document job adjudications are invalid")
        for receipt in page.get("adjudications", []):
            adjudication.validate_receipt(receipt, page)
    for stage in job["stages"]:
        if (
            stage["stage"] not in ladder(job["policy"])
            or stage["stage_id"] in identifiers
            or stage["pages"] != sorted(set(stage["pages"]))
            or not stage["pages"]
            or not set(stage["pages"]).issubset(selected)
            or stage["run_path"] != f"attempts/{stage['stage_id']}"
        ):
            raise ValueError("Document job attempt plan changed")
        identifiers.add(stage["stage_id"])
        path = _safe(root, stage["config_path"])
        if file_digest(path) != stage["config_sha256"]:
            raise ValueError("Document job attempt configuration changed")
        _safe(root, stage["run_path"])
    return job


def _check_corrections(root: Path, page: dict, pending: frozenset[str] = frozenset()) -> None:
    """Refuse a corrected text that changed, is missing, or starts from nothing recorded.

    ``pending`` are the hashes of corrections checked before they are written.
    """
    # The texts a correction can start from, by hash: readings, the edition, corrections.
    starts = {a["raw_sha256"]: a["raw_artifact"] for a in page["attempts"] if a["raw_artifact"]}
    if page.get("edition"):
        starts[page["edition"]["sha256"]] = page["edition"]["artifact"]
    for _, correction in corrections.chain(page.get("review_history", []), page["page_id"]):
        path = _safe(root, correction["artifact"])
        if correction["sha256"] in pending and not path.exists():
            continue
        if not path.is_file() or file_digest(path) != correction["sha256"]:
            raise ValueError(f"Corrected text changed or is missing: {correction['artifact']}")
        start = starts.get(correction["from_sha256"])
        if start is not None:
            corrections.check_words(
                correction,
                _safe(root, start).read_bytes().decode("utf-8", errors="replace"),
                path.read_bytes().decode("utf-8", errors="replace"),
            )
        starts[correction["sha256"]] = correction["artifact"]


def _relocated(job: dict, root: Path) -> bool:
    return job["root"] != str(root)


def _note_relocation(job: dict, root: Path, command: str) -> None:
    """Record a change made to a job somewhere other than where it was written."""
    if _relocated(job, root):
        job.setdefault("relocations", []).append(
            {"root": str(root), "command": command, "at": runner._utc_now()}
        )


def _refuse_relocated_resume(job: dict, root: Path) -> None:
    # Each stage run is bound to the directory the job was written in, and a planned image
    # stage writes its evidence there; a second copy resuming would also pay for its pages.
    if _relocated(job, root):
        raise ValueError(
            f"This job was written in {job['root']} and is now in {root}. It resumes only "
            f"where it was written: move it back to {job['root']} to resume it. verify, "
            "review, adjudicate and export work where it is now."
        )


def _location_warnings(job: dict, root: Path) -> list[dict]:
    """What verification reports about where the job and its source are now."""
    warnings = []
    if _relocated(job, root):
        warnings.append(
            {
                "code": "job_relocated",
                "message": f"Job was written in {job['root']} and is now in {root}",
                "recorded_root": job["root"],
                "root": str(root),
            }
        )
    for item in job.get("relocations", []):
        warnings.append(
            {
                "code": "job_changed_elsewhere",
                "message": (
                    f"{_WRITER_COMMANDS[item['command']]} changed this job in {item['root']} "
                    f"on {item['at']}, not where it was written"
                ),
                **item,
            }
        )
    recorded = job["source"]["path"]
    located: Path | None = None
    try:
        located = _check_source(job)
    except ValueError:
        grown = snapshot_growth(job["source"])
        if grown is not None:
            return warnings + grown
        if Path(recorded).expanduser().exists():
            raise
        warnings.append(
            {
                "code": "source_missing",
                "message": f"Source file is missing: {recorded}",
                "source": recorded,
            }
        )
    else:
        if located != Path(recorded).expanduser():
            warnings.append(
                {
                    "code": "source_relocated",
                    "message": f"Source found through the source index: {recorded} -> {located}",
                    "source": recorded,
                    "located": str(located),
                }
            )
    return warnings + snapshot_warnings(job["source"], located)


def _source_warnings(job: dict, root: Path) -> list[dict]:
    """For a command that records decisions, which reads none of the source's bytes: a
    missing source is a warning, as in verify, and only other bytes at its path an error."""
    return [
        item
        for item in _location_warnings(job, root)
        if item["code"] not in {"job_relocated", "job_changed_elsewhere"}
    ]


def _stage_checkpoint(job: dict, root: Path, stage: dict) -> Checkpoint:
    """A stage run's checkpoint, bound to where the job recorded it, wherever the job is now."""
    return Checkpoint(
        _safe(root, stage["run_path"]),
        existing=True,
        verify_sources=False,
        recorded_root=Path(job["root"]) / stage["run_path"],
    )


def _read_review_file(path: Path) -> Any:
    """A JSON review file, or a plain sentence when it is missing or is not JSON."""
    try:
        text = path.expanduser().read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(f"Review file not found: {path}") from None
    except UnicodeDecodeError:
        raise ValueError(f"Review file {path} is not UTF-8 text") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Review file {path} is not valid JSON: {exc}") from None


def _check_pages_within(expression: str, count: int) -> None:
    """Name the first page past the end before a long --pages range is expanded."""
    past = []
    for part in expression.split(","):
        found = re.fullmatch(r"\s*(\d+)(?:-(\d+))?\s*", part)
        if found is None:
            continue  # The parser names what is wrong with it.
        start = int(found.group(1))
        end = int(found.group(2) or start)
        if end > count and start <= end:
            past.append(max(start, count + 1))
    if past:
        raise ValueError(f"Page {min(past)} is past the end: the source has {count} pages.")


def _review_decisions(job: dict, review: dict) -> None:
    from .processing_policy import validate_review

    fields = {"schema_version", "source_sha256", "decisions"}
    receipt = "a review receipt has exactly schema_version, source_sha256 and decisions"
    if not isinstance(review, dict):
        raise ValueError(f"This review file is not a JSON object: {receipt}.")
    if set(review) != fields:
        unknown, missing = sorted(set(review) - fields), sorted(fields - set(review))
        listed = "; ".join(
            f"{label} {', '.join(names)}"
            for label, names in (("it has", unknown), ("it lacks", missing))
            if names
        )
        raise ValueError(f"This review file is not a review receipt ({listed}): {receipt}.")
    if review["schema_version"] != "0.1":
        raise ValueError(
            f"This review file's schema_version is {review['schema_version']!r}; "
            'this version of PageLedger reads "0.1".'
        )
    if review["source_sha256"] != job["source"]["sha256"]:
        raise ValueError(
            "This review file was made for another document: its source_sha256 is "
            f"{str(review['source_sha256'])[:12]}…, this job's source is "
            f"{job['source']['sha256'][:12]}…. Use the review file made for this job."
        )
    if not isinstance(review["decisions"], list):
        raise ValueError("This review file's decisions must be a list, one entry per page.")
    by_id = {p["page_id"]: p for p in job["pages"]}
    seen = set()
    for decision in review["decisions"]:
        if (
            not isinstance(decision, dict)
            or not isinstance(decision.get("page_id"), str)
            or decision["page_id"] not in by_id
            or decision["page_id"] in seen
        ):
            raise ValueError("Review has duplicate or unselected pages")
        seen.add(decision["page_id"])
        bound = {**review, "decisions": [decision]}
        page = by_id[decision["page_id"]]
        validate_review(bound, page)
    for decision in review["decisions"]:
        page = by_id[decision["page_id"]]
        bound = {**review, "decisions": [decision]}
        history = page.setdefault("review_history", [])
        if not history or history[-1] != bound:
            history.append(bound)
        page["review"] = bound


_PROCESS_RUN_GUIDANCE = {
    "budget": (
        "set processing.limits (max_attempt_pages, max_image_pages, max_tokens, max_cost_usd)"
    ),
    "pricing": "document jobs record adapter-reported cost; configured rates are not applied",
    "grading": "document jobs hold pages by review reasons, not grades",
    "rerun_if": "document jobs escalate through processing stages",
    "quarantine_if": "document jobs record source defects through review receipts",
    "adapter_options": "set options on a stage, e.g. processing.local_ocr.adapter_options",
    "max_rerun_depth": "document jobs do not rerun",
    "max_consecutive_failures": "document jobs stop at the first provider failure",
}


def _process_run_settings(data: dict) -> list[str]:
    """Reject run settings a document job would ignore; warn about harmless ones."""
    run_section = data.get("run") or {}
    for key, guidance in _PROCESS_RUN_GUIDANCE.items():
        if key in run_section:
            raise ValueError(f"process does not use run.{key}; {guidance}")
    warnings = []
    if "adapter" in run_section:
        warnings.append(
            "run.adapter is ignored by process; stages choose adapters "
            "(processing.local_text.adapter)"
        )
    if "taxonomy" in data:
        warnings.append("taxonomy is ignored by process; document jobs route pages by stage")
    return warnings


def process(
    *,
    source: Path,
    config_path: Path,
    out_dir: Path,
    pages: str | None = None,
    adapter_path: Path | None = None,
    review_path: Path | None = None,
    progress: Progress | None = None,
) -> dict:
    """Read a document into a new job. `progress`, if given, is called with a dict when
    each stage starts ({"stage", "pages", "selected", "done", "held", "page_images"}) and with
    {"notice": text} for anything worth saying before the job runs."""
    warnings = _process_run_settings(load_config(config_path, validate_adapter=False).data)
    token = _progress.set(progress)
    try:
        with session_cache():
            result = _process(
                source=source,
                config_path=config_path,
                out_dir=out_dir,
                pages=pages,
                adapter_path=adapter_path,
                review_path=review_path,
            )
    finally:
        _progress.reset(token)
    if warnings:
        result["config_warnings"] = warnings
    return result


def _process(
    *,
    source: Path,
    config_path: Path,
    out_dir: Path,
    pages: str | None = None,
    adapter_path: Path | None = None,
    review_path: Path | None = None,
) -> dict:
    source = source.expanduser().resolve()
    if out_dir.expanduser().exists():
        raise ValueError(
            f"A job or another file is already at {out_dir.expanduser()}. "
            f"Use `pageledger inspect {out_dir}`, `pageledger resume {out_dir}`, "
            "or choose another --out directory."
        )
    config = load_config(config_path, validate_adapter=False)
    if config.adapter_order is not None:
        raise ValueError(
            "process uses processing stages; run.adapter_order remains for rerun generations"
        )
    if config.max_retries or config.on_page_error != "stop":
        raise ValueError("process requires zero retries and on_page_error: stop")
    kind = source_kind(source)
    if kind == PDF:
        require_pdf_support()
    images = read_image_source(source) if kind == KIND else None
    policy = processing_config(config.data, pdf=kind != TEXT)
    spread_settings = policy.get("spread_split")
    if spread_settings is not None:
        if kind != PDF:
            raise ValueError(f"processing.spread_split cuts the pages of a PDF; {source} is {kind}")
        if shutil.which("pdfinfo") is None or shutil.which("pdftoppm") is None:
            raise ValueError("processing.spread_split needs Poppler (pdfinfo and pdftoppm)")
    job_config = copy.deepcopy(config.data)
    processing_settings = job_config.get("processing")
    if (
        isinstance(processing_settings, dict)
        and processing_settings.get("start_stage") == "local_text"
    ):
        processing_settings.pop("start_stage")
    if images is not None and any(
        policy[name] is not None and policy[name]["adapter"] == "text" for name in ladder(policy)
    ):
        raise ValueError(
            "The text adapter cannot read page images; use pdf_text for processing.local_text "
            "and an OCR adapter for processing.local_ocr."
        )
    # Build every stage's adapter now, so a bad option fails before the job exists
    # rather than when the first page reaches that stage. Constructors make no requests.
    runner._apply_adapter_path(adapter_path)
    adapters = {}
    for name in ladder(policy):
        if policy[name] is not None:
            try:
                adapter = adapters[name] = runner.load_adapter(
                    policy[name]["adapter"], policy[name]["adapter_options"]
                )
                # alto's {stem} names files after page images, which only they have,
                # and its {page} must not pair page images with another page's file.
                if spread_settings is not None and getattr(adapter, "uses_stem", None) is True:
                    adapter.preflight([source])
                elif spread_settings is None and getattr(adapter, "uses_stem", None) == (
                    images is None
                ):
                    adapter.preflight([source])
            except ValueError as exc:
                raise ValueError(f"processing.{name}: {exc}") from exc
    if policy.get("tiling"):
        _check_tiling_adapters(policy["tiling"], adapters)
    if spread_settings is not None:
        for name, adapter in adapters.items():
            input_types = getattr(adapter, "input_types", ())
            if "image" in input_types and "pdf" not in input_types:
                raise ValueError(
                    f"processing.{name}: the {getattr(adapter, 'name', name)} adapter reads "
                    "image files, and the pages of a spread job are not files; use an adapter "
                    "that reads PDFs"
                )
    # A missing or unreadable word list fails here, before the job exists.
    lexicon = load_lexicon(policy["lexicon"]).identity if policy.get("lexicon") else None
    spread_data = None
    spread_record = None
    if spread_settings is not None:
        from .spread_split import (
            MAX_SOURCE_BYTES,
            byte_size,
            make_record,
            page_sizes,
            read_verified,
        )

        source_bytes_count = source.stat().st_size
        if source_bytes_count > MAX_SOURCE_BYTES:
            raise ValueError(
                f"{source} is {byte_size(source_bytes_count)}; a spread job reads its source "
                f"into memory and takes at most {byte_size(MAX_SOURCE_BYTES)}"
            )
        cache = current_session_cache()
        spread_data, source_sha = (
            cache.source_bytes(source, None) if cache is not None else read_verified(source, None)
        )
    else:
        source_sha = images.sha256 if images else file_digest(source)
    container_error = None
    container_action = "Obtain a valid source container and start a new job."
    try:
        pdf_count, annotations = (
            (len(images.pages), {"status": "none", "count": 0})
            if images
            else inspect_source(source, data=spread_data)
        )
        count = pdf_count
    except PageLedgerDiagnostic as exc:
        count, annotations = None, {"status": "unknown", "count": None}
        container_error = f"source_container_invalid:{exc.code}"
        container_action = f"{exc.message} Then start a new job."
    except Exception as exc:
        count, annotations = None, {"status": "unknown", "count": None}
        container_error = f"source_container_invalid:{type(exc).__name__}"
    if spread_settings is not None and count is not None:
        page_count = count
        if cache is not None:
            sizes = cache.spread_page_sizes(
                source_sha,
                page_count,
                lambda: page_sizes(spread_data or b"", page_count),
            )
        else:
            sizes = page_sizes(spread_data or b"", page_count)
        spread_record = make_record(sizes, spread_settings)
        count = len(spread_record["pages"])
    if pages is not None and count is not None:
        _check_pages_within(pages, count)
    selected = (
        runner._parse_pages_expression(pages)
        if pages is not None
        else list(range(1, count + 1))
        if count is not None
        else []
    )
    if count is not None and (not selected or max(selected) > count):
        if selected and max(selected) > count:
            first = min(page for page in selected if page > count)
            raise ValueError(f"Page {first} is past the end: the source has {count} pages.")
        raise ValueError("No pages were selected.")
    if container_error:
        selected = []
    attempt_limit = policy["limits"].get("max_attempt_pages")
    configured_stages = [name for name in ladder(policy) if policy.get(name) is not None]
    projected_attempts = len(selected) * len(configured_stages)
    if selected and attempt_limit is not None and projected_attempts > attempt_limit:
        _tell(
            {
                "notice": f"Notice: up to {projected_attempts} attempts are possible for "
                f"{len(selected)} selected pages across {len(configured_stages)} configured "
                f"stages; max_attempt_pages is {attempt_limit}."
            }
        )
    root = out_dir.expanduser().resolve()
    job = {
        "schema_version": "0.1",
        "job_id": f"job_{uuid4().hex}",
        "created_at": runner._utc_now(),
        "root": str(root),
        "source": {
            "path": str(source),
            "sha256": source_sha,
            "page_count": count,
            "annotations": annotations,
            **({"kind": KIND, "images": images.manifest()} if images else {}),
            **({"iiif": images.fetch} if images and images.fetch else {}),
            **({"spread_split": spread_record} if spread_record is not None else {}),
        },
        "config": job_config,
        "config_sha256": digest(job_config),
        "policy": policy,
        "hold_policy": HOLD_POLICY,
        **({"lexicon": lexicon} if lexicon else {}),
        "package_sha256": _package_code_sha256(),
        "selected_pages": selected,
        "pages": [],
        "stages": [],
        "status": "processing",
        "halt_reason": None,
        "limits": policy["limits"],
        "links": policy["links"],
        "usage": {},
        "next_action": "Process selected source pages.",
        "source_retention": {
            "capture": "present",
            "preservation": "unverified",
            "removal_eligibility": "not_assessed",
            "removed": False,
        },
    }
    job["pages"] = [_new_page(job, number) for number in selected]
    if review_path is not None:
        # A review file that does not fit the job is refused before the job's folder exists.
        _review_decisions(job, _read_review_file(review_path))
    from .checkpoint import _sync_directory

    ancestors = []
    ancestor = root
    while not ancestor.exists():
        ancestors.append(ancestor)
        ancestor = ancestor.parent
    root.mkdir(parents=True, exist_ok=False)
    for directory in reversed(ancestors):
        _sync_directory(directory.parent)
    (root / ".job").mkdir()
    (root / "attempts").mkdir()
    with writer_lock(root):
        if container_error:
            job["status"] = "halted"
            job["halt_reason"] = container_error
            job["next_action"] = container_action
            _refresh(job, root)
            return _publish(job, root)
        _refresh(job, root)
        _save(job, root)
        return _continue(job, root, adapter_path)


def _escalation(job: dict) -> tuple[tuple[str, ...], Any, float | None]:
    """The job's triggers, and its lexicon's judgement when the rough trigger is on."""
    policy = job["policy"]
    lexicon_config = policy.get("lexicon")
    if not lexicon_config:
        return tuple(policy.get("escalate_on", ("hold",))), None, None
    lexicon = _job_lexicon(job)
    if lexicon.identity != job.get("lexicon"):
        raise ValueError(
            f"This job judged words with {_lexicon_name(job.get('lexicon'))}; the installed "
            f"lexicon is {_lexicon_name(lexicon.identity)}. Install the recorded version, or "
            "restore the recorded word list, to verify or resume it."
        )
    return (
        tuple(policy.get("escalate_on", ("hold",))),
        # Selection, triggers and their history judge the same readings repeatedly.
        functools.lru_cache(maxsize=None)(lambda text: roughness(text, lexicon)),
        lexicon_config.get("rough_below"),
    )


def _lexicon_name(identity: Any) -> str:
    """A recorded lexicon in words: the list and its checksum, or the dictionary's versions."""
    if not isinstance(identity, dict):
        return "no lexicon"
    if identity.get("provider") == "wordlist":
        return f"the word list {identity.get('path')} (SHA-256 {str(identity.get('sha256'))[:12]}…)"
    return (
        f"{identity.get('provider')} {identity.get('version')} with dictionary "
        f"{identity.get('dictionary')}"
    )


def _job_lexicon(job: dict) -> Any:
    """The lexicon a job judged words with; a word list is read from where the job found it."""
    config = job["policy"]["lexicon"]
    if config["provider"] == "wordlist" and job.get("lexicon"):
        config = {**config, "path": job["lexicon"]["path"]}
    recorded = job.get("lexicon") or {}
    if recorded.get("provider") == "pymorphy3" and "tokens" not in recorded:
        # Recorded before tokens 0.2: its words are found again as they were then.
        return load_lexicon(config, tokens=None)
    return load_lexicon(config)


def _contester(job: dict, root: Path) -> Any:
    """Compare a page's reader with its literal witness, when the job contests readings.

    A reading in tiles follows its tiles' order, so the witness is its own layout
    regrouped tile by tile (``tiling.project_witness``), kept as an artifact.
    """
    settings = job["policy"].get("contest")
    if not settings:
        return None
    lexicon = _job_lexicon(job) if job["policy"].get("lexicon") else None
    receipts = {page["page_id"]: page.get("adjudications", []) for page in job["pages"]}
    stages = {stage["stage_id"]: stage for stage in job["stages"]}

    def witness_text(base: dict, witness: dict) -> tuple[str, dict | None]:
        evidence = base.get("input_evidence") or {}
        stage = stages[base["attempt_id"].split(":")[0]]
        if evidence.get("kind") != "page_tiles" or "tiles" not in stage:
            return witness["text"], None
        if not witness.get("layout_sha256"):
            return witness["text"], None
        text, outside = project_witness(_attempt_layout(root, witness), _stage_plan(root, stage))
        return text, {
            "plan_sha256": evidence["plan_sha256"],
            "artifact": f"witnesses/{base['page_id']}.txt",
            "outside_items": outside,
        }

    @functools.cache
    def spans(base: str, witness: str, engine: str) -> list[dict]:
        return contest_spans(
            base,
            witness,
            rules=settings["rules"],
            engine=engine,
            known=lexicon.known if lexicon else None,
        )

    def contest(base: dict, witness: dict) -> dict:
        engine = job["policy"][witness["stage"]]["adapter"]
        text, projection = witness_text(base, witness)
        record = {
            "schema_version": "0.1",
            "page_id": base["page_id"],
            "rules": settings["rules"],
            "base": {"attempt": base["attempt_id"], "text_sha256": _text_sha256(base["text"])},
            "witness": {
                "attempt": witness["attempt_id"],
                "text_sha256": _text_sha256(text),
                "adapter": engine,
                **({"projection": projection} if projection else {}),
            },
            "spans": copy.deepcopy(spans(base["text"], text, engine)),
        }
        sha256 = hashlib.sha256(adjudication.encode(record)).hexdigest()
        still_open, decided = adjudication.settle(record, sha256, receipts[base["page_id"]])
        return {
            "record": record,
            "sha256": sha256,
            "open": len(still_open),
            "decided": decided,
            "edition": adjudication.edition(base["text"], record, decided)
            if not still_open
            else None,
            "witness_text": text if projection else None,
        }

    return contest


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _retain(root: Path, relative: str, encoded: bytes, materialize: bool, what: str) -> str:
    """Write a derived artifact, or when verifying, refuse one that differs; return its hash."""
    target = _safe(root, relative)
    if not target.exists() or target.read_bytes() != encoded:
        if not materialize:
            raise ValueError(f"{what} differ from the retained readings and receipts")
        target.parent.mkdir(exist_ok=True)
        atomic_bytes(target, encoded)
    return file_digest(target)


def _retain_contested(
    root: Path, page: dict, result: dict, materialize: bool, before: dict | None
) -> None:
    """Keep a page's spans and any edition as artifacts; the page keeps hashes and counts.

    Spans change when a new reading becomes the base or the witness. Different spans
    from the same two readings mean the contest procedure changed, which would orphan
    every receipt that answers them, so that is refused.
    """
    record = result["record"]
    if (
        before is not None
        and before["base_attempt"] == record["base"]["attempt"]
        and before["witness_attempt"] == record["witness"]["attempt"]
        and before["sha256"] != result["sha256"]
    ):
        raise ValueError(
            f"Contest of {page['page_id']} gives different spans from the same readings: "
            f"this job was contested under {record['rules']} by another PageLedger version. "
            "Install that version to continue or verify it."
        )
    relative = f"contested/{page['page_id']}.json"
    _retain(root, relative, adjudication.encode(record), materialize, "Contested spans")
    spans = record["spans"]
    page["contested"] = {
        "artifact": relative,
        "sha256": result["sha256"],
        "base_attempt": record["base"]["attempt"],
        "witness_attempt": record["witness"]["attempt"],
        "kinds": dict(sorted(Counter(span["kind"] for span in spans).items())),
        "open": result["open"],
        "by_rule": sum(span["status"] == "settled" for span in spans),
        "by_review": len(result["decided"]),
        "superseded": [
            {"reason": reason, "attempt": attempt} for reason, attempt in result["superseded"]
        ],
    }
    projection = record["witness"].get("projection")
    if projection is not None:
        sha256 = _retain(
            root,
            projection["artifact"],
            result["witness_text"].encode("utf-8"),
            materialize,
            "Witness projections",
        )
        page["contested"]["witness_projection"] = {**projection, "sha256": sha256}
    if result["edition"] is not None:
        relative = f"editions/{page['page_id']}.txt"
        sha256 = _retain(root, relative, result["edition"].encode(), materialize, "Edition texts")
        page["edition"] = {
            "artifact": relative,
            "sha256": sha256,
            "base_attempt": record["base"]["attempt"],
        }


def _bind_child_manifest(stage: dict, child: Path, *, record: bool) -> None:
    """A stage run's manifest.json is its commit, and the job binds it by hash.

    The runner writes the manifest last and returns only after it, so a completed
    stage has one; a stage that stopped part-way may not. Once the job records the
    manifest's SHA-256 (from 0.10.1, when ``record`` is set), the manifest must stay
    exactly those bytes, so a manifest deleted or changed later is found.
    """
    manifest = child / "manifest.json"
    where = f"{stage['run_path']}/manifest.json"
    if not _regular_file_without_following_symlinks(manifest):
        if manifest.exists() or manifest.is_symlink():
            raise ValueError(f"Stage {stage['stage_id']}: {where} is not a regular file")
        if stage["status"] == "completed" or "manifest_sha256" in stage:
            raise ValueError(f"Stage {stage['stage_id']} finished its run, but {where} is missing")
        return
    sha256 = file_digest(manifest)
    if stage.get("manifest_sha256", sha256) != sha256:
        raise ValueError(
            f"Stage {stage['stage_id']}: {where} differs from the SHA-256 job.json records"
        )
    if record:
        stage["manifest_sha256"] = sha256


def _load_stage_attempts(
    job: dict,
    root: Path,
    stage: dict,
    pages: dict[str, dict],
    *,
    materialize: bool,
    verified_hashes: dict[str, str],
    verified_image_metadata: dict[str, tuple[int, str, tuple[int, int]]],
    cache: Any,
) -> tuple[list[dict[str, Any]], bool] | None:
    child = _safe(root, stage["run_path"])
    if stage["status"] == "not_started":
        # It stopped before its page plan was durable, so it read and sent nothing.
        if (child / "checkpoint.json").exists():
            raise ValueError(f"Stage {stage['stage_id']} is recorded as never started")
        return None
    if not child.exists():
        if stage["status"] not in {"planned", "running"}:
            raise ValueError("Completed child run is missing")
        return None
    _bind_child_manifest(stage, child, record=materialize)
    if cache is not None and stage["status"] == "completed":
        cached_attempts = cache.get_verified_stage(stage["stage_id"], child, stage["config_sha256"])
        if cached_attempts is not None:
            return cached_attempts, True
    if not (child / "checkpoint.json").exists():
        if stage["status"] == "completed":
            raise ValueError("Completed child recovery plan is missing")
        stage["status"] = "halted"
        # A child that raised before its plan was durable keeps the reason recorded
        # then, so verification rebuilds the report the job published.
        if not str(job.get("halt_reason")).startswith(f"attempt_stopped:{stage['stage_id']}:"):
            job.update(
                status="halted",
                halt_reason="initialization_incomplete",
                next_action="Inspect the retained incomplete initialization before starting a new job; no calls were scheduled without a durable plan.",
            )
        return None
    # The shared source is checked once (above, or by verify_job when only reading);
    # bind each child's claims to it without rereading the input for every attempt.
    with _use_image_metadata(verified_image_metadata):
        checkpoint = _stage_checkpoint(job, root, stage)
    identity = checkpoint.job
    assert identity is not None
    if identity["config_sha256"] != stage["config_sha256"]:
        raise ValueError("Child run configuration disagrees with document job")
    sources = identity["inputs"]
    # Content is the identity: a child started after the original moved
    # records the path it actually read, found through the source index.
    if (
        len(sources) != 1
        or sources[0]["sha256"] != job["source"]["sha256"]
        or sources[0]["page_count"] != job["source"]["page_count"]
        or set(checkpoint.records) != {_page_id(n) for n in stage["pages"]}
    ):
        raise ValueError("Child run source/page identity disagrees with document job")
    spread = job["source"].get("spread_split")
    spread_input = sources[0].get("spread_split")
    if spread is not None:
        expected_rows = [spread["pages"][number - 1] for number in stage["pages"]]
        if (
            not isinstance(spread_input, dict)
            or spread_input.get("sha256") != spread["sha256"]
            or spread_input.get("pages") != expected_rows
        ):
            raise ValueError("Child run spread map disagrees with document job")
    elif "spread_split" in sources[0]:
        raise ValueError("Child run has an unexpected spread map")
    if (child / "manifest.json").exists():
        with _use_file_hashes(verified_hashes), _use_image_metadata(verified_image_metadata):
            verification = verify_run(child, check_external_sources=False)
        if verification["status"] != "pass":
            raise ValueError("Child run verification failed")
        if spread is not None:
            # The manifest is the stage's portable record of the same rows; a stage
            # run verified alone cannot know which map they belong to.
            declared = json.loads((child / "manifest.json").read_bytes()).get("inputs")
            entry = declared[0] if isinstance(declared, list) and len(declared) == 1 else {}
            if not isinstance(entry, dict) or entry.get("spread_split") != spread_input:
                raise ValueError("Child run spread map disagrees with document job")
    stage_attempts: list[dict[str, Any]] = []
    stage_clean = True
    for page_id, record in checkpoint.records.items():
        state = record["state"]
        if state == "pending":
            continue
        outcome = "outcome_unknown" if state == "started" else state
        result = record.get("result", record.get("partial_result", {}))
        content = result.get("content", "")
        text = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False, allow_nan=False)
        )
        completion = record.get("completion", {})
        provenance = completion.get("provenance", {})
        raw = provenance.get("result", {})
        artifact = f"{stage['run_path']}/{raw['raw_artifact']}" if raw else None
        raw_sha = raw.get("raw_sha256")
        if state == "failed" and result:
            partial = f"partials/{stage['stage_id']}-{page_id}.txt"
            target = _safe(root, partial)
            encoded = text.encode("utf-8")
            if not target.exists():
                if not materialize:
                    raise ValueError("Retained partial text is missing")
                target.parent.mkdir(exist_ok=True)
                atomic_bytes(target, encoded)
            elif target.read_bytes() != encoded:
                raise ValueError("Retained partial text changed")
            artifact, raw_sha = partial, file_digest(target)
        signals = structural_signals(
            text,
            result_format=result.get("format"),
            confidence_detail=result.get("confidence_detail"),
        )
        classification = asdict(
            classify_signals(
                signals,
                merge_classify_thresholds(None),
                pdf_embedded_text_probe=stage["stage"] == "local_text" and _pdf_like(job["source"]),
            )
        )
        attempt = {
            "attempt_id": f"{stage['stage_id']}:{page_id}",
            "stage": stage["stage"],
            "run_path": stage["run_path"],
            "run_id": identity["run_id"],
            "page_id": page_id,
            "page_number": pages[page_id]["page_number"],
            "source_sha256": job["source"]["sha256"],
            "outcome": outcome,
            "raw_artifact": artifact,
            "raw_sha256": raw_sha,
            "format": result.get("format"),
            "text": text,
            "warnings": completion.get("quality", {}).get("warnings", result.get("warnings", [])),
            "classification": classification,
            "alignment": completion.get("alignment"),
            "usage": result.get("usage", {}),
            "failure": record.get("error"),
            "input_evidence": result.get("input_evidence"),
        }
        if job.get("hold_policy") in HOLD_POLICIES:
            attempt["adapter_capabilities"] = provenance.get("extractor", {}).get(
                "capabilities", []
            )
        # A layout counts once its run has bound it: a completed page's provenance hashes it.
        if state == "completed" and result.get("layout") is not None:
            attempt["layout_sha256"] = provenance["layout_sha256"]
        if (
            stage["stage"] in IMAGE_STAGES
            and state == "completed"
            and result.get("input_evidence") is None
        ):
            attempt["outcome"] = "failed"
            attempt["failure"] = {
                "type": "EvidenceError",
                "code": "IMAGE_EVIDENCE_REQUIRED",
                "http_status": None,
                "cost_usd": result.get("usage", {}).get("cost_usd"),
            }
            stage_clean = False
            job.update(
                status="halted",
                halt_reason="image_evidence_missing",
                next_action="Inspect the image adapter: completed image calls require bound input evidence.",
            )
        if state != "completed":
            stage_clean = False
        stage_attempts.append(attempt)
    if cache is not None and stage["status"] == "completed" and stage_clean:
        cache.put_verified_stage(stage["stage_id"], child, stage["config_sha256"], stage_attempts)
    return stage_attempts, stage_clean


def _assess_pages(
    job: dict,
    root: Path,
    target_pages: Iterable[dict],
    *,
    materialize: bool,
    contested_before: dict[str, dict | None],
) -> None:
    from .processing_policy import assess_page

    holds = warning_holds(job)
    escalate_on, roughness_of, rough_below = _escalation(job)
    contest = _contester(job, root)
    ladder_policy = job.get("hold_policy") in processing_policy.LADDER_POLICIES
    for page in target_pages:
        if job.get("hold_policy") in HOLD_POLICIES:
            page["comparisons"] = _build_comparisons(
                page["attempts"],
                marks=job.get("hold_policy") in processing_policy.MARKED_WORD_POLICIES,
            )
        else:
            page.pop("comparisons", None)
        page.update(
            assess_page(
                page,
                page["review"],
                holds_for=holds,
                # Only jobs written under the current policy clear a blank hold this way.
                text_refutes_blank=job.get("hold_policy")
                in processing_policy.BLANK_REFUTING_POLICIES,
                layer_outvoted=ladder_policy,
                reader_coverage=ladder_policy,
                ocr_layer_climbs=ladder_policy,
                corroborate=ladder_policy,
                witnesses=job.get("hold_policy") in processing_policy.WITNESS_POLICIES,
                configured=tuple(n for n in ladder(job["policy"]) if job["policy"][n] is not None),
                escalate_on=escalate_on,
                roughness=roughness_of,
                rough_below=rough_below,
                contest=contest,
                stages=ladder(job["policy"]),
            )
        )
        result = page.pop("contested", None)
        if result is not None:
            _retain_contested(root, page, result, materialize, contested_before[page["page_id"]])


def _recompute_usage(job: dict) -> dict[str, Any]:
    attempts = [attempt for page in job["pages"] for attempt in page["attempts"]]
    paid = [
        a
        for a in attempts
        if a["stage"] in {"image", "second_opinion"}
        and not (
            a["outcome"] == "failed"
            and (a.get("failure") or {}).get("code") == "MODEL_AUTH"
            and _nothing_read(a)
        )
    ]
    token_values = [a["usage"].get("tokens") for a in attempts]
    cost_values = [a["usage"].get("cost_usd") for a in attempts]
    paid_costs = [a["usage"].get("cost_usd") for a in paid]
    paid_tokens = [a["usage"].get("tokens") for a in paid]
    known_cost = round(sum(c for c in cost_values if c is not None), 12)
    return {
        "attempt_pages": len(attempts),
        "image_calls": len(paid),
        # Present only in jobs with a local reader, which keeps its own budget.
        **(
            {"local_image_calls": sum(a["stage"] == "local_image" for a in attempts)}
            if "local_image" in job["policy"]
            else {}
        ),
        # Present only in jobs that read pages in tiles: one request per tile sent.
        **({"image_requests": sum(map(_requests, paid))} if job["policy"].get("tiling") else {}),
        "tokens": sum(t for t in token_values if t is not None),
        "tokens_known": all(t is not None for t in token_values),
        "cost_usd": known_cost if all(c is not None for c in cost_values) else None,
        "known_cost_usd": known_cost,
        "cost_known": all(c is not None for c in cost_values),
        "paid_cost_known": all(c is not None for c in paid_costs),
        "paid_tokens_known": all(t is not None for t in paid_tokens),
    }


def _refresh_incremental(job: dict, root: Path, done_stages: list[dict]) -> None:
    """Update only pages touched by newly completed stages; fall back to full _refresh on anomalies."""
    cache = current_session_cache()
    if cache is None or not done_stages or any(s["status"] != "completed" for s in done_stages):
        _refresh(job, root)
        return
    _check_source(job)
    pages = {p["page_id"]: p for p in job["pages"]}
    stages_by_id = {stage["stage_id"]: stage for stage in job["stages"]}
    touched_ids: set[str] = set()
    new_attempts: list[dict[str, Any]] = []
    for stage in done_stages:
        loaded = _load_stage_attempts(
            job,
            root,
            stage,
            pages,
            materialize=True,
            verified_hashes={},
            verified_image_metadata={},
            cache=cache,
        )
        if loaded is None:
            _refresh(job, root)
            return
        stage_attempts, stage_clean = loaded
        if not stage_clean or job["status"] == "halted":
            _refresh(job, root)
            return
        for attempt in stage_attempts:
            pid = attempt["page_id"]
            page = pages[pid]
            page["attempts"] = [
                existing
                for existing in page["attempts"]
                if existing["attempt_id"] != attempt["attempt_id"]
            ]
            page["attempts"].append(attempt)
            touched_ids.add(pid)
            new_attempts.append(attempt)
    if job["policy"].get("tiling"):
        for attempt in new_attempts:
            stage = stages_by_id[attempt["attempt_id"].split(":")[0]]
            if "tiles" in stage:
                _check_tiled_attempt(job, root, pages[attempt["page_id"]], attempt, stage)
    touched_pages = [pages[pid] for pid in sorted(touched_ids)]
    contested_before: dict[str, dict | None] = {}
    for page in touched_pages:
        page["review_reasons"] = []
        contested_before[page["page_id"]] = page.pop("contested", None)
        page.pop("edition", None)
    _assess_pages(job, root, touched_pages, materialize=True, contested_before=contested_before)
    job["usage"] = _recompute_usage(job)


def _refresh(
    job: dict,
    root: Path,
    *,
    materialize: bool = True,
    check_source: bool = True,
    use_cache: bool = True,
) -> None:
    """Rebuild the job index from validated durable child evidence before scheduling."""
    inc_stages = _incremental_stages.get()
    if inc_stages is not None:
        _incremental_stages.set(None)
    if not use_cache:
        with without_artifact_cache():
            _refresh(
                job,
                root,
                materialize=materialize,
                check_source=check_source,
                use_cache=True,
            )
        return
    if (
        inc_stages is not None
        and materialize
        and check_source
        and current_session_cache() is not None
        and not artifact_cache_bypassed()
    ):
        _refresh_incremental(job, root, inc_stages)
        return
    if materialize and check_source:
        _check_source(job)
    pages = {p["page_id"]: p for p in job["pages"]}
    contested_before = {}
    for page in pages.values():
        page["attempts"] = []
        page["review_reasons"] = []
        contested_before[page["page_id"]] = page.pop("contested", None)
        page.pop("edition", None)
    cache = current_session_cache() if materialize else None
    verified_hashes: dict[str, str] = {}
    verified_image_metadata: dict[str, tuple[int, str, tuple[int, int]]] = {}
    if not materialize:
        children = []
        image_paths: list[tuple[Path, str]] = []
        for stage in job["stages"]:
            if stage["status"] == "not_started":
                continue
            child = _safe(root, stage["run_path"])
            if child.exists() and (child / "manifest.json").is_file():
                children.append((stage["stage_id"], child))
        if children:
            hash_paths = []
            for _stage_id, child in children:
                for name in (*_HASHED_RUN_FILES, "align-schema-snapshot.yml"):
                    path = child / name
                    if _regular_file_without_following_symlinks(path):
                        hash_paths.append(path)
                raw_dir = child / "raw"
                if _regular_directory_without_following_symlinks(raw_dir):
                    hash_paths.extend(
                        path
                        for path in raw_dir.iterdir()
                        if _regular_file_without_following_symlinks(path)
                    )
                image_paths.extend(
                    (child, path.relative_to(child).as_posix())
                    for path in _evidence_files_without_following_symlinks(child)
                )
            verified_hashes = _parallel_file_hashes(hash_paths)
            verified_image_metadata = _parallel_image_metadata(image_paths)
    for stage in job["stages"]:
        loaded = _load_stage_attempts(
            job,
            root,
            stage,
            pages,
            materialize=materialize,
            verified_hashes=verified_hashes,
            verified_image_metadata=verified_image_metadata,
            cache=cache,
        )
        if loaded is None:
            continue
        stage_attempts, _stage_clean = loaded
        for attempt in stage_attempts:
            pages[attempt["page_id"]]["attempts"].append(attempt)
    if job["policy"].get("tiling"):
        stages = {stage["stage_id"]: stage for stage in job["stages"]}
        for page in pages.values():
            for attempt in page["attempts"]:
                stage = stages[attempt["attempt_id"].split(":")[0]]
                if "tiles" in stage:
                    _check_tiled_attempt(job, root, page, attempt, stage)
    _assess_pages(
        job, root, pages.values(), materialize=materialize, contested_before=contested_before
    )
    job["usage"] = _recompute_usage(job)
    for index, entry in enumerate(job.get("selection_history", [])):
        before = sorted(
            set(job["selected_pages"])
            - {number for later in job["selection_history"][index:] for number in later["added"]}
        )
        stage_count = entry["before"]["stages"]
        if _selection_anchor(job, before, stage_count) != entry["before"]["evidence_sha256"]:
            raise ValueError(
                f"Pages were added to this job on {entry['at']}, after {stage_count} stages. "
                "The readings it held then have changed."
            )


def _budget_reason(job: dict, stage: str, count: int, requests: int | None = None) -> str | None:
    """Why ``count`` more pages of ``stage`` (``requests`` image requests, when they are
    planned tiles) would pass a limit, if they would."""
    limits, usage = job["limits"], job["usage"]
    if (
        limits["max_attempt_pages"] is not None
        and usage["attempt_pages"] + count > limits["max_attempt_pages"]
    ):
        return "max_attempt_pages"
    if limits["max_tokens"] is not None and usage["tokens"] >= limits["max_tokens"]:
        return "max_tokens"
    if limits["max_cost_usd"] is not None and usage["known_cost_usd"] >= limits["max_cost_usd"]:
        return "max_cost_usd"
    if (
        stage == "local_image"
        and usage["local_image_calls"] + count > limits["max_local_image_pages"]
    ):
        return "max_local_image_pages"
    if stage in {"image", "second_opinion"}:
        if usage["image_calls"] + count > limits["max_image_pages"]:
            return "max_image_pages"
        if (
            limits.get("max_image_requests") is not None
            and usage["image_requests"] + (count if requests is None else requests)
            > limits["max_image_requests"]
        ):
            return "max_image_requests"
        if limits["max_tokens"] is not None and not usage["paid_tokens_known"]:
            return "unknown_token_usage"
        if limits["max_cost_usd"] is not None and not usage["paid_cost_known"]:
            return "unknown_paid_cost"
    return None


# Limits a paused job can raise on resume. Unknown paid usage still halts:
# no higher limit makes an unmeasured spend measurable.
_RAISABLE_LIMITS = (
    "max_attempt_pages",
    "max_image_pages",
    "max_local_image_pages",
    "max_tokens",
    "max_cost_usd",
    "max_image_requests",
)
# Stages that send a page image to a model and keep the exact image as evidence.
IMAGE_STAGES = ("local_image", "image", "second_opinion")
# Remote readers wait on a provider, not the machine: processing.batch runs their pages at once.
CONCURRENT_STAGES = ("image", "second_opinion")
# A remote reader's failure that a second request may not repeat. Each page gets one retry.
TRANSIENT_FAILURES = frozenset(
    {
        "MODEL_EMPTY_RESPONSE",
        "MODEL_HTTP_ERROR",
        "MODEL_NETWORK_ERROR",
        "MODEL_RATE_LIMIT",
        "MODEL_TIMEOUT",
        "MODEL_UNAVAILABLE",
    }
)
# A reader that declines a page, or runs past max_tokens on it: asking again with the same
# settings buys the same answer, or the same toss of a coin. The page is held and the job
# goes on, so one such page does not leave the rest of a document unread.
NOT_ASKED_AGAIN = frozenset(
    {"MODEL_CONTENT_FILTERED", "MODEL_RECITATION", "MODEL_OUTPUT_TRUNCATED"}
)
# What `resume --retry-failed` asks again: a failure a new request can end differently,
# once the provider answers, the quota is restored or the credential is repaired.
RETRY_FAILED_CODES = TRANSIENT_FAILURES | {"MODEL_AUTH", "MODEL_QUOTA"}
# The standing a job had when a retry was asked for, and the failed attempt IDs
# eligible at that moment, kept in job.json while the retry is owed.
RETRY_STANDING_KEYS = {"status", "halt_reason", "next_action"}
RETRY_REQUEST_KEYS = RETRY_STANDING_KEYS | {"attempts"}


def _attempt_allowance(job: dict) -> int:
    limit = job["limits"]["max_attempt_pages"]
    return len(job["pages"]) if limit is None else limit - job["usage"]["attempt_pages"]


def _stop_for_budget(job: dict, reason: str) -> None:
    if reason in _RAISABLE_LIMITS:
        job.update(
            status="paused_budget",
            halt_reason=f"budget:{reason}",
            next_action=(
                f"Reached {reason} ({job['limits'][reason]}). Review the retained results, "
                f"or continue with: pageledger resume JOB_DIR --raise-limit {reason}=N"
            ),
        )
    else:
        job.update(
            status="halted",
            halt_reason=f"budget:{reason}",
            next_action=f"Review retained results and the {reason} budget before starting new work.",
        )


def _is_raise(value: object, current: object) -> bool:
    return (
        isinstance(current, (int, float))
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > current
        and (isinstance(value, int) or not isinstance(current, int))
    )


def _effective_limits(limits: dict, history: list) -> dict:
    """The configured limits with every recorded raise applied, in order."""
    effective = dict(limits)
    if not isinstance(history, list):
        raise ValueError("Document job limit history is invalid")
    for entry in history:
        key = entry.get("limit") if isinstance(entry, dict) else None
        if (
            key not in _RAISABLE_LIMITS
            or entry.get("previous") != effective[key]
            or not _is_raise(entry.get("value"), effective[key])
            or not isinstance(entry.get("at"), str)
        ):
            raise ValueError("Document job limit history is invalid")
        effective[key] = entry["value"]
    return effective


def _raise_limits(
    job: dict,
    raised: dict[str, int | float],
    *,
    retrying: bool = False,
    reopening: bool = False,
    repeating: bool = False,
) -> None:
    """Record higher limits. A paused job goes on; with ``retrying``, a job that
    `resume --retry-failed` is about to read pages of keeps its standing; with
    ``reopening``, a completed job is about to read added pages.

    ``repeating`` is the command that added the job's latest pages, typed again after
    it was interrupted. The pages and the raise were recorded in one write, so a raise
    the job already records is not made twice, and a higher one is recorded as usual.
    """
    if (
        job["status"] != "paused_budget"
        and not retrying
        and not repeating
        and not (reopening and job["status"] == "completed")
    ):
        raise ValueError(
            "Limits can be raised only on a job paused by a budget limit, together with "
            "--add-pages on a finished job, or together with --retry-failed when a page "
            "is eligible to retry"
        )
    recorded = (
        {(entry["limit"], entry["value"]) for entry in job.get("limits_history", [])}
        if repeating
        else set()
    )
    owed: dict[str, int | float] = {}
    for key, value in raised.items():
        if key not in _RAISABLE_LIMITS:
            raise ValueError(
                f"{key} is not a processing limit; use one of {', '.join(_RAISABLE_LIMITS)}"
            )
        current = job["limits"].get(key)
        if current is None:
            raise ValueError(f"{key} is not limited in this job")
        if not isinstance(value, bool) and value == current and (key, value) in recorded:
            continue
        if not _is_raise(value, current):
            raise ValueError(f"{key} must be raised above {current}")
        owed[key] = value
    history = list(job.get("limits_history", []))
    for key, value in owed.items():
        history.append(
            {"at": runner._utc_now(), "limit": key, "previous": job["limits"][key], "value": value}
        )
        job["limits"][key] = value
    if owed:
        job["limits_history"] = history
    if job["status"] == "paused_budget":
        job.update(
            status="processing", halt_reason=None, next_action="Process selected source pages."
        )


def _plan_added_pages(job: dict, expression: str) -> tuple[list[int], list[int]]:
    """Parse an expansion and refuse every condition that would leave it unread."""
    count = job["source"].get("page_count")
    if count is None:
        raise ValueError("This job's source could not be read, so it has no pages to add.")
    if not expression.isascii():
        # An added range is recorded for good, so it is written in ASCII digits only.
        raise ValueError(
            f"--add-pages: cannot parse '{expression}'; use forms like '1-8,81,100-110'"
        )
    _check_pages_within(expression, count)
    requested = runner._parse_pages_expression(expression, count, option="--add-pages")
    selected = set(job["selected_pages"])
    added = sorted(set(requested) - selected)
    already = sorted(set(requested) & selected)
    if not added:
        return added, already
    if job["status"] == "processing":
        raise ValueError(
            "This job did not finish. Run pageledger resume JOB_DIR first, then add pages."
        )
    if job["status"] in {"halted", "failed"}:
        raise ValueError(
            f"This job stopped ({job.get('halt_reason')}). Settle that first "
            "(pageledger resume, or --retry-failed), then add pages."
        )
    if job["status"] not in {"completed", "paused_budget"}:
        raise ValueError(f"Cannot add pages to a job in state {job['status']}.")
    if job["package_sha256"] != _package_code_sha256():
        # Checked before the expansion is recorded: a job must not record pages that
        # the build at hand would then refuse to read.
        raise ValueError(
            "This job was written by another PageLedger build. Pages can be added only by "
            "the build that wrote it; install that build, or start a new job for the pages."
        )
    return added, already


def _add_pages(job: dict, root: Path, added: list[int]) -> None:
    """Record an append-only selection expansion in one job.json write."""
    history = list(job.get("selection_history", []))
    before = list(job["selected_pages"])
    entry = {
        "at": runner._utc_now(),
        "added": added,
        "before": {
            "selected_pages": len(before),
            "stages": len(job["stages"]),
            "evidence_sha256": _selection_anchor(job, before, len(job["stages"])),
            "document_sha256": file_digest(root / "document.json"),
        },
        "previous_sha256": digest(history[-1]) if history else None,
    }
    job["selected_pages"] = sorted([*before, *added])
    records = {page["page_number"]: page for page in job["pages"]}
    records.update({number: _new_page(job, number) for number in added})
    job["pages"] = [records[number] for number in job["selected_pages"]]
    job["selection_history"] = [*history, entry]
    job.update(status="processing", halt_reason=None, next_action="Process selected source pages.")
    _refresh(job, root)
    _save(job, root)


def _plan_stage(
    job: dict,
    root: Path,
    stage: str,
    numbers: list[int],
    *,
    retry: bool = False,
    tiles: dict | None = None,
    initial_status: str = "planned",
) -> dict:
    # A job's first text batch keeps the plain name; a batch resumed after a
    # budget pause is named by its first page, like the per-page stages.
    first_text_batch = stage == "local_text" and all(
        item["stage"] != "local_text" for item in job["stages"]
    )
    stage_id = stage if first_text_batch else f"{stage}-{numbers[0]:04d}"
    existing = {item["stage_id"]: item for item in job["stages"]}
    if retry:
        # A page's retries count up: -retry-1, -retry-2. One that never started keeps
        # its number, and is restarted under it.
        count = 1
        while any(
            item["status"] != "not_started"
            and (
                name == f"{stage_id}-retry-{count}" or name.startswith(f"{stage_id}-retry-{count}-")
            )
            for name, item in existing.items()
        ):
            count += 1
        stage_id += f"-retry-{count}"
    if stage_id in existing:
        original = stage_id
        # A stage that never started is not retried: its pages start afresh.
        again = "restart" if existing[original]["status"] == "not_started" else "retry"
        suffix = 1
        while stage_id in existing:
            stage_id = f"{original}-{again}-{suffix}"
            suffix += 1
    profile = job["policy"][stage]
    options = dict(profile["adapter_options"])
    path = f"attempts/{stage_id}"
    if stage in IMAGE_STAGES:
        options["evidence_dir"] = str(root / path / "evidence")
    if tiles is not None:
        if len(numbers) != 1:
            raise ValueError("A tiled stage reads one page")
        options["tiles"] = tiles
    config = {k: v for k, v in job["config"].items() if k != "processing"}
    if job["policy"].get("spread_split") is not None:
        config["processing"] = {"spread_split": job["policy"]["spread_split"]}
    config["taxonomy"] = {
        "page_types": {"prose": {"default_action": "transcribe_text", "prompt": profile["prompt"]}}
    }
    config["run"] = {
        "adapter": profile["adapter"],
        "adapter_options": options,
        "on_page_error": "stop",
        "retry": {"max_retries": 0},
    }
    budget: dict[str, Any] = {"max_pages": len(numbers)}
    for key, unit in (("max_tokens", "tokens"), ("max_cost_usd", "known_cost_usd")):
        if job["limits"][key] is not None:
            child_key = "max_usd" if key == "max_cost_usd" else key
            budget[child_key] = max(0, job["limits"][key] - job["usage"][unit])
            # The job itself decides what unknown usage stops (only paid stages).
            budget["unknown_usage"] = "continue"
    config["run"]["budget"] = budget
    config_path = f".job/{stage_id}.yml"
    encoded = yaml.safe_dump(config, sort_keys=True, allow_unicode=True).encode("utf-8")
    atomic_bytes(root / config_path, encoded)
    item: dict[str, Any] = {
        "stage_id": stage_id,
        "stage": stage,
        "pages": numbers,
        "run_path": path,
        "config_path": config_path,
        "config_sha256": hashlib.sha256(encoded).hexdigest(),
        "status": initial_status,
    }
    if tiles is not None:
        item["tiles"] = {
            "plan_sha256": plan_sha256(tiles),
            "count": len(tiles["tiles"]),
            "layout_attempt": (tiles["layout"] or {}).get("attempt"),
        }
    job["stages"].append(item)
    _save(job, root)
    return item


# Reading a dense page in tiles (processing.tiling). The plan for a page is made from
# the layout of a literal reading, kept in the stage's hashed configuration, and made
# again from the retained layout whenever the job is rebuilt.


def _check_tiling_adapters(tiling: dict, adapters: dict) -> None:
    import shutil

    if shutil.which("pdfinfo") is None:
        raise ValueError("processing.tiling needs pdfinfo for each page's size; install Poppler")
    layout = adapters[tiling["layout"]]
    if "layout" not in getattr(layout, "capabilities", ()):
        raise ValueError(
            f"processing.tiling.layout: the {tiling['layout']} adapter reports no layout "
            "(capability layout); use rapidocr or alto"
        )
    for name in tiling["stages"]:
        adapter = adapters[name]
        if "page_tiles" not in getattr(adapter, "capabilities", ()):
            raise ValueError(
                f"processing.tiling.stages: the {name} adapter cannot read tiles "
                "(capability page_tiles); use vision"
            )
        if type(getattr(adapter, "max_image_side", None)) is not int:
            raise ValueError(f"processing.tiling.stages: the {name} adapter has no max_image_side")


def _tiler(job: dict, root: Path, stage: str, adapter_path: Path | None) -> Any:
    """A function planning one page's tiles for ``stage``, or None when it is not tiled."""
    tiling = job["policy"].get("tiling")
    if not tiling or stage not in tiling["stages"]:
        return None
    from .adapters import native_page_pixels
    from .alto_adapter import rendered_page_size

    runner._apply_adapter_path(adapter_path)
    profile = job["policy"][stage]
    side = runner.load_adapter(profile["adapter"], profile["adapter_options"]).max_image_side
    source = _check_source(job)
    pages = {page["page_number"]: page for page in job["pages"]}

    def plan(number: int) -> dict:
        size = rendered_page_size(source, number)
        if size is None:
            raise ValueError(f"pdfinfo cannot say the size of page {number}; tiles need it")
        native = native_page_pixels(source, number)
        attempt, _ = _layout_attempt(job, root, pages[number])
        return plan_tiles(
            None if attempt is None else _attempt_layout(root, attempt),
            page_width=size[0],
            page_height=size[1],
            min_line_pixels=tiling["min_line_pixels"],
            max_tiles=tiling["max_tiles"],
            max_image_side=side,
            max_dpi=None if native is None else max(native[0], native[1]) / native[2],
            layout_attempt=None if attempt is None else attempt["attempt_id"],
        )

    return plan


def _layout_attempt(job: dict, root: Path, page: dict) -> tuple[dict | None, dict | None]:
    """The literal reading whose layout a page is cut along, and the one set aside.

    The configured stage's latest completed reading with a layout. When that is not
    the job's own OCR (an ALTO file, say) and fewer than nine in ten of its item
    centres fall inside the OCR's boxes, its boxes point elsewhere on the page: the
    OCR layout is used instead, and the other is returned as rejected.
    """

    def latest(stage: str) -> dict | None:
        found = [
            attempt
            for attempt in page["attempts"]
            if attempt["stage"] == stage
            and attempt["outcome"] == "completed"
            and attempt.get("layout_sha256")
        ]
        return found[-1] if found else None

    stage = job["policy"]["tiling"]["layout"]
    chosen, ocr = latest(stage), latest("local_ocr")
    if chosen is None or ocr is None or stage == "local_ocr":
        return chosen, None
    inside, total = centres_inside(_attempt_layout(root, chosen), _attempt_layout(root, ocr))
    if total and 10 * inside < 9 * total:
        return ocr, chosen
    return chosen, None


def _attempt_layout(root: Path, attempt: dict) -> dict:
    """An attempt's layout from its stage's recovery record, checked against its hash."""
    path = _safe(root, attempt["run_path"]) / ".checkpoint" / "pages" / f"{attempt['page_id']}.json"
    layout = read_record(path).get("result", {}).get("layout")
    if layout is None or layout_sha256(layout) != attempt.get("layout_sha256"):
        raise ValueError(f"The layout of {attempt['attempt_id']} changed or is missing")
    return layout


def _stage_plan(root: Path, stage: dict) -> dict:
    """A tiled stage's plan, from its hashed configuration."""
    config = yaml.load(
        _safe(root, stage["config_path"]).read_text(encoding="utf-8"),
        Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
    )
    plan = config["run"]["adapter_options"].get("tiles")
    if plan is None or plan_sha256(plan) != stage["tiles"]["plan_sha256"]:
        raise ValueError(f"The tile plan of {stage['stage_id']} changed")
    return plan


def _requests(attempt: dict) -> int:
    """Image requests a paid attempt made: one per tile sent, or one for the page."""
    evidence = attempt.get("input_evidence") or {}
    return len(evidence["tiles"]) if evidence.get("kind") == "page_tiles" else 1


def _check_tiled_attempt(job: dict, root: Path, page: dict, attempt: dict, stage: dict) -> None:
    """Bind a tiled reading to its plan, the plan to its layout, and record what the tiles
    found: failed tiles, cuts through text, text too small, a missing or rejected layout."""
    plan = _stage_plan(root, stage)
    tiling = job["policy"]["tiling"]
    if (
        plan["settings"]["min_line_pixels"] != tiling["min_line_pixels"]
        or plan["settings"]["max_tiles"] != tiling["max_tiles"]
    ):
        raise ValueError(f"The tile plan of {stage['stage_id']} differs from the job's tiling")
    by_id = {item["attempt_id"]: item for item in page["attempts"]}
    source = plan["layout"]["attempt"] if plan["layout"] else None
    if plan["layout"] is not None and (
        source not in by_id or by_id[source].get("layout_sha256") != plan["layout"]["sha256"]
    ):
        raise ValueError(f"The layout the tiles of {stage['stage_id']} were cut along is missing")
    again = plan_tiles(
        None if source is None else _attempt_layout(root, by_id[source]),
        page_width=plan["page_box"]["width"],
        page_height=plan["page_box"]["height"],
        max_dpi=plan["tiles"][0]["max_dpi"],
        layout_attempt=source,
        **plan["settings"],
    )
    if plan_sha256(again) != stage["tiles"]["plan_sha256"]:
        raise ValueError(
            f"The tiles of {stage['stage_id']} cannot be planned again from the retained "
            "layout: this job was planned by another PageLedger version"
        )
    evidence = attempt.get("input_evidence")
    if evidence is None:
        return
    if evidence.get("kind") != "page_tiles" or evidence["plan_sha256"] != plan_sha256(plan):
        raise ValueError(f"{attempt['attempt_id']} was not read from its tile plan")
    planned = {tile["tile_id"]: tile for tile in plan["tiles"]}
    for tile in evidence["tiles"]:
        box, crop = planned.get(tile["tile_id"]), tile["crop"]
        if box is None or crop.get("kind") != "box":
            raise ValueError(f"{attempt['attempt_id']} sent a tile its plan does not have")
        pixel = crop["width"] / tile["width"] + 0.001
        if any(
            abs(crop[start] - box[start]) > pixel
            or abs(crop[start] + crop[size] - box[start] - box[size]) > pixel
            for start, size in (("x", "width"), ("y", "height"))
        ):
            raise ValueError(
                f"{attempt['attempt_id']} tile {tile['tile_id']} is not its planned box"
            )
    validate_tile_text(evidence, attempt["text"])
    chosen = by_id.get(source) if source else None
    rejected = chosen is not None and chosen["stage"] != tiling["layout"]
    # Boxes set aside as pointing elsewhere on the page say nothing about the cuts.
    literal = [
        _attempt_layout(root, item)
        for item in page["attempts"]
        if item["stage"] in LAYOUT_STAGES
        and not (rejected and item["stage"] == tiling["layout"])
        and item["outcome"] == "completed"
        and item.get("layout_sha256")
    ]
    failed = [tile["tile_id"] for tile in evidence["tiles"] if tile["outcome"] == "failed"]
    edge_cut = check_edges(plan, literal)
    codes = {
        "tile_failed": bool(failed),
        "tile_edge_cut": bool(edge_cut),
        "tile_text_small": any(tile["small_text"] for tile in plan["tiles"]),
        "tile_layout_missing": plan["layout"] is None,
        "alto_layout_rejected": rejected,
    }
    attempt["warnings"] = [
        *attempt["warnings"],
        *(code for code, found in codes.items() if found and code not in attempt["warnings"]),
    ]
    attempt["tiling"] = {
        "plan_sha256": stage["tiles"]["plan_sha256"],
        "layout_attempt": source,
        "tiles": len(plan["tiles"]),
        "sent": len(evidence["tiles"]),
        "failed": failed,
        "edge_cut": edge_cut,
    }


def _retry_local(job: dict, root: Path, stage: dict, adapter_path: Path | None) -> bool:
    """Retain an uncertain local attempt and retry only its unfinished pages once."""
    if (
        stage["stage"] not in {"local_text", "local_ocr", "second_ocr"}
        or job["policy"][stage["stage"]]["adapter"]
        not in {"text", "pdf_text", "pdf_ocr", "rapidocr", "indra", "alto"}
        or "-retry-" in stage["stage_id"]
        or job["package_sha256"] != _package_code_sha256()
    ):
        return False
    child = _safe(root, stage["run_path"])
    if not (child / "checkpoint.json").exists():
        return False
    checkpoint = _stage_checkpoint(job, root, stage)
    states = {record["state"] for record in checkpoint.records.values()}
    if not states.intersection({"started", "outcome_unknown"}) or "failed" in states:
        return False
    numbers = [
        number
        for number in stage["pages"]
        if checkpoint.records[_page_id(number)]["state"]
        in {"started", "outcome_unknown", "pending"}
    ]
    reason = _budget_reason(job, stage["stage"], len(numbers))
    if reason:
        _stop_for_budget(job, reason)
        return False
    stage["status"] = "halted"
    job.update(status="processing", halt_reason=None)
    retry = _plan_stage(job, root, stage["stage"], numbers, retry=True)
    return _execute(job, root, retry, adapter_path)


def _launch(
    job: dict, root: Path, source: Path, stage: dict, adapter_path: Path | None
) -> Exception | None:
    """Run one planned child, or continue one that was interrupted.

    Called from worker threads. Of the job it reads only the source record, which no
    stage changes; everything else it needs is in the stage.
    """
    child = _safe(root, stage["run_path"])
    try:
        if child.exists():
            runner.resume(
                child, adapter_path=adapter_path, _spread_split=job["source"].get("spread_split")
            )
        else:
            runner.run(
                inputs=[source],
                config_path=root / stage["config_path"],
                out_dir=child,
                dry_run=False,
                pages=",".join(map(str, stage["pages"])),
                adapter_path=adapter_path,
                resumable=True,
                _spread_split=job["source"].get("spread_split"),
                _spread_source_sha256=job["source"]["sha256"],
            )
    except (RuntimeError, ValueError, OSError) as exc:
        return exc
    return None


def _failure_action(job: dict, root: Path, stage: dict) -> str:
    """After a refresh: whether a stopped child halts the job, continues past it, or retries it."""
    # Initialization may fail before a durable page plan exists; it made no
    # verified request, and the directory remains evidence rather than reusable output.
    if not (_safe(root, stage["run_path"]) / "checkpoint.json").exists():
        return "halt"
    failures = [
        attempt
        for page in job["pages"]
        for attempt in page["attempts"]
        if attempt["run_path"] == stage["run_path"] and attempt["outcome"] != "completed"
    ]
    if failures and all(attempt["outcome"] == "failed" for attempt in failures):
        transient = all(
            (attempt.get("failure") or {}).get("code") in TRANSIENT_FAILURES for attempt in failures
        )
        unread = all(map(_nothing_read, failures))
        if (
            stage["stage"] in CONCURRENT_STAGES
            and transient
            and unread
            and "-retry-" not in stage["stage_id"]
        ):
            return "retry"
        # A rejected optional witness remains a provider_failure hold on its page,
        # and a local reader that failed costs nothing: its page climbs past it,
        # even when it kept a partial reading (a loop cut off at max_tokens).
        # An image page that fails transiently twice is held the same way, and so
        # is a page read in tiles that stopped after some tiles were paid for:
        # reading it again would buy those tiles again.
        refused = all(
            (attempt.get("failure") or {}).get("code") in NOT_ASKED_AGAIN for attempt in failures
        )
        if stage["stage"] in {"second_opinion", "local_image"} or (
            stage["stage"] == "image" and (refused or (transient and (unread or "tiles" in stage)))
        ):
            return "continue"
    return "retry_local"


def _read_past_limit(job: dict, root: Path, stage: dict, error: Exception) -> bool:
    """A child that read one or more pages, left any remaining pages pending, and
    stopped on the job's token or cost limit.

    Those limits are thresholds checked between calls, so each completed response is
    kept, any unstarted pages remain pending for a later stage after a limit raise,
    and the limit then stops the next page if there is one.
    """
    if not isinstance(error, BudgetExceededError):
        return False
    if not (_safe(root, stage["run_path"]) / "checkpoint.json").exists():
        return False
    outcomes = [
        attempt["outcome"]
        for page in job["pages"]
        for attempt in page["attempts"]
        if attempt["run_path"] == stage["run_path"]
    ]
    if not outcomes or set(outcomes) != {"completed"}:
        return False
    checkpoint = _stage_checkpoint(job, root, stage)
    states = {checkpoint.records[_page_id(number)]["state"] for number in stage["pages"]}
    return states <= {"completed", "pending"}


def _nothing_read(attempt: dict) -> bool:
    """A failed request kept no reading: no partial output, or only the image it sent.

    The built-in vision adapter keeps an empty partial reading with its evidence on
    every failed request; a page read in tiles has read nothing until a tile completes.
    """
    if not attempt.get("raw_artifact"):
        return True
    evidence = attempt.get("input_evidence") or {}
    if evidence.get("kind") == "page_tiles":
        return not any(tile["outcome"] == "completed" for tile in evidence["tiles"])
    return not attempt["text"].strip()


def _run_concurrently(
    job: dict,
    root: Path,
    source: Path,
    stages: Iterator[dict],
    adapter_path: Path | None,
    concurrent: int,
    done: list,
) -> None:
    with ThreadPoolExecutor(max_workers=concurrent) as pool:
        running: dict = {}

        def start() -> bool:
            stage = next(stages, None)
            if stage is None:
                return False
            if stage["status"] != "running":
                stage["status"] = "running"
                _save(job, root)
            _starting(job, stage)
            ctx = copy_context()
            running[pool.submit(ctx.run, _launch, job, root, source, stage, adapter_path)] = stage
            return True

        while len(running) < concurrent and start():
            pass
        while running:
            finished, _ = wait(tuple(running), return_when=FIRST_COMPLETED)
            for future in finished:
                stage = running.pop(future)
                error = future.result()
                stage["status"] = "halted" if error else "completed"
                done.append((stage, error))
            while not any(error for _, error in done) and len(running) < concurrent and start():
                pass


def _execute(job: dict, root: Path, stage: dict, adapter_path: Path | None) -> bool:
    return _execute_stages(job, root, iter([stage]), adapter_path)


def _execute_stages(
    job: dict,
    root: Path,
    stages: Iterator[dict],
    adapter_path: Path | None,
    concurrent: int = 1,
    *,
    publish: bool = True,
    incremental: bool = False,
) -> bool:
    """Run planned stages, up to `concurrent` at a time, then refresh and optionally publish.

    `stages` plans lazily on this thread, so each child is durable in job.json before it starts;
    after the first failure nothing new is started and the running children finish.
    """
    source = _check_source(job)
    done: list[tuple[dict, Exception | None]] = []
    if concurrent == 1:
        for stage in stages:
            if stage["status"] != "running":
                stage["status"] = "running"
                _save(job, root)
            _starting(job, stage)
            error = _launch(job, root, source, stage, adapter_path)
            stage["status"] = "halted" if error else "completed"
            done.append((stage, error))
            if error:
                break
    else:
        _run_concurrently(job, root, source, stages, adapter_path, concurrent, done)
        done.sort(key=lambda item: job["stages"].index(item[0]))
    failed = [(stage, error) for stage, error in done if error]
    if not failed:
        if incremental:
            token = _incremental_stages.set([stage for stage, _ in done])
            try:
                _refresh(job, root)
            finally:
                _incremental_stages.reset(token)
        else:
            _refresh(job, root)
        if publish and job["status"] != "halted":
            _publish(job, root)
        return job["status"] != "halted"

    def halt(stage: dict, error: Exception) -> None:
        job["status"] = "halted"
        job["halt_reason"] = f"attempt_stopped:{stage['stage_id']}:{type(error).__name__}"
        job["next_action"] = (
            "Inspect the retained failure or uncertain request; reconcile it before starting new work."
        )

    halt(*failed[0])
    for stage, error in failed:
        if not (_safe(root, stage["run_path"]) / "checkpoint.json").exists():
            stage["status"] = "not_started"
        elif isinstance(error, CutError):
            # An interrupted stage whose pages could not be cut again called no engine:
            # it is still interrupted, exactly as it was, and resume continues it.
            stage["status"] = "running"
    stage, error = failed[0]
    if stage["status"] in {"not_started", "running"}:
        # An OS error says what went wrong without its errno; the path is the job's own.
        said = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
        could_not, nothing = (
            ("start", "Nothing") if stage["status"] == "not_started" else ("go on", "Nothing more")
        )
        job["next_action"] = (
            f"The {stage['stage']} stage could not {could_not}: {said.rstrip('.')}. {nothing} "
            "was read or sent for its pages. Put that right, then run: "
            "pageledger resume JOB_DIR"
        )
        # Stages that finished before it are recorded; caller verifies uncached before publishing.
        _refresh(job, root)
        return False
    _refresh(job, root)
    actions = [
        (
            stage,
            error,
            "continue"
            if _read_past_limit(job, root, stage, error)
            else _failure_action(job, root, stage),
        )
        for stage, error in failed
    ]
    stuck = [item for item in actions if item[2] in {"halt", "retry_local"}]
    if stuck:
        stage, error, action = stuck[0]
        halt(stage, error)
        if _is_resumable_auth_stage(job, stage):
            job["next_action"] = (
                "Fix the image reader's credential or route, then run: pageledger resume JOB_DIR"
            )
            return False
        if action == "retry_local" and len(failed) == 1:
            return _retry_local(job, root, stage, adapter_path)
        return False
    retries = [stage for stage, _, action in actions if action == "retry"]
    if retries:
        return _retry(job, root, retries, adapter_path, concurrent)
    job.update(status="processing", halt_reason=None)
    _publish(job, root)
    return True


def _retry(
    job: dict, root: Path, stages: list[dict], adapter_path: Path | None, concurrent: int
) -> bool:
    """Request the pages of failed stages once more, within the budget.

    The caller decides what the job's standing is afterwards: this clears it only
    for the time the retries run.
    """
    # A tiled page is read again whole: every tile of its plan is requested again.
    requests = sum(stage.get("tiles", {}).get("count", 1) for stage in stages)
    reason = _budget_reason(job, stages[0]["stage"], len(stages), requests)
    if reason:
        # Nothing is planned: resume finds the retry still owed (_owed_retries, or the
        # request `resume --retry-failed` left in job.json).
        _stop_for_budget(job, reason)
        return False
    job.update(status="processing", halt_reason=None)
    planned = (
        _plan_stage(
            job,
            root,
            stage["stage"],
            stage["pages"],
            retry=True,
            tiles=_stage_plan(root, stage) if "tiles" in stage else None,
        )
        for stage in stages
    )
    return _execute_stages(job, root, planned, adapter_path, concurrent)


def _is_resumable_auth_stage(job: dict, stage: dict) -> bool:
    """An image stage whose only recorded failure was an unread MODEL_AUTH refusal."""
    if stage["stage"] != "image":
        return False
    attempts = [
        attempt
        for page in job["pages"]
        for attempt in page["attempts"]
        if attempt["run_path"] == stage["run_path"]
    ]
    return bool(attempts) and all(
        attempt["outcome"] == "failed"
        and (attempt.get("failure") or {}).get("code") == "MODEL_AUTH"
        and _nothing_read(attempt)
        for attempt in attempts
    )


def _halted_auth_stages(job: dict) -> list[dict]:
    """Latest halted MODEL_AUTH image stages with nothing read, eligible to retry on resume."""
    reviewed = {page["page_number"] for page in job["pages"] if page.get("review")}
    stages = job["stages"]
    result: list[dict] = []
    for index, stage in enumerate(stages):
        if stage["status"] != "halted" or not _is_resumable_auth_stage(job, stage):
            continue
        if reviewed.intersection(stage["pages"]):
            continue
        key = (stage["stage"], tuple(stage["pages"]))
        has_later = any(
            (other["stage"], tuple(other["pages"])) == key and other["status"] != "not_started"
            for other in stages[index + 1 :]
        )
        if not has_later:
            result.append(stage)
    return result


def _refuse_changed_package(job: dict) -> None:
    """A job is continued only by the PageLedger code that wrote it. Called before any
    request is planned, so a job another build wrote is left exactly as it was."""
    if job["package_sha256"] != _package_code_sha256():
        raise ValueError("Document processing implementation changed; refusing pending work")


def _superseded(job: dict, stage: dict, number: int) -> bool:
    """Whether a later stage that started reads this page again at the same rung."""
    later = job["stages"][job["stages"].index(stage) + 1 :]
    return any(
        other["stage"] == stage["stage"]
        and number in other["pages"]
        and other["status"] != "not_started"
        for other in later
    )


def _retry_failed_items(
    job: dict, allowed_attempts: set[str] | None = None
) -> list[tuple[dict, str]]:
    """The reads `resume --retry-failed` requests again, with their failed attempt IDs.

    A page is eligible when no person has reviewed it and its latest attempt failed
    with nothing read, in a way a new request can end differently: a code in
    RETRY_FAILED_CODES, or an adapter's subprocess that timed out. That leaves out a
    refusal or a cut-off reading (NOT_ASKED_AGAIN), a page read in tiles some of which
    were paid for, and a request whose outcome is unknown. When `allowed_attempts` is
    given, only those recorded failed attempt IDs remain owed so an interrupted retry
    cannot automatically trigger another retry on plain resume.
    """
    stages = {stage["stage_id"]: stage for stage in job["stages"]}
    result: list[tuple[dict, str]] = []
    for page in job["pages"]:
        if page.get("review") or not page["attempts"]:
            continue
        attempt = page["attempts"][-1]
        if allowed_attempts is not None and attempt["attempt_id"] not in allowed_attempts:
            continue
        failure = attempt.get("failure") or {}
        stage = stages[attempt["attempt_id"].split(":")[0]]
        if (
            attempt["outcome"] == "failed"
            and (
                failure.get("code") in RETRY_FAILED_CODES or failure.get("type") == "TimeoutExpired"
            )
            and _nothing_read(attempt)
            and not _superseded(job, stage, page["page_number"])
        ):
            result.append(({**stage, "pages": [page["page_number"]]}, attempt["attempt_id"]))
    return result


def _retry_failed_stages(job: dict, allowed_attempts: set[str] | None = None) -> list[dict]:
    """The reads `resume --retry-failed` requests again, one page each."""
    return [stage for stage, _ in _retry_failed_items(job, allowed_attempts)]


def _stops(job: dict, root: Path) -> list[dict]:
    """Halted stages that still stop the job.

    A stage stops the job while a page's latest attempt at its rung is the one it
    made, and that attempt is uncertain or failed in a way the job does not go on
    past. A stage that kept no plan stops it too.
    """
    pages = {page["page_number"]: page for page in job["pages"]}
    result: list[dict] = []
    for stage in job["stages"]:
        if stage["status"] != "halted":
            continue
        if not (_safe(root, stage["run_path"]) / "checkpoint.json").exists():
            result.append(stage)
            continue
        unread = [
            attempt
            for number in stage["pages"]
            if not _superseded(job, stage, number)
            for attempt in pages[number]["attempts"]
            if attempt["run_path"] == stage["run_path"] and attempt["outcome"] != "completed"
        ]
        if any(attempt["outcome"] != "failed" for attempt in unread) or (
            unread and _failure_action(job, root, stage) in {"halt", "retry_local"}
        ):
            result.append(stage)
    return result


def _halt_resolved(job: dict, root: Path, halt_reason: str) -> bool:
    """Whether retries resolved the stop a job was halted for.

    Every page the stopped stage did not read has since been read at that rung, and
    no stage still stops the job. A halt that names no stage is never resolved here.
    """
    stopped_id = halt_reason.split(":")[1] if halt_reason.startswith("attempt_stopped:") else None
    stopped = next((stage for stage in job["stages"] if stage["stage_id"] == stopped_id), None)
    if stopped is None:
        return False
    unread = [
        page
        for page in job["pages"]
        if any(
            attempt["run_path"] == stopped["run_path"] and attempt["outcome"] != "completed"
            for attempt in page["attempts"]
        )
    ]
    read_since = all(
        [attempt for attempt in page["attempts"] if attempt["stage"] == stopped["stage"]][-1][
            "outcome"
        ]
        == "completed"
        for page in unread
    )
    return bool(unread) and read_since and not _stops(job, root)


def _retry_request_refusal(job: dict) -> str | None:
    """Why `resume --retry-failed` does not apply to a job as it stands, if it does not."""
    if job["status"] == "processing":
        return "this job was interrupted, and resume continues it first"
    if any(stage["status"] in {"planned", "running"} for stage in job["stages"]):
        return "a stage of this job was interrupted and is not settled"
    reason = str(job.get("halt_reason"))
    if job["status"] == "halted" and not reason.startswith("attempt_stopped:"):
        return f"this job is halted for a reason a retry cannot resolve ({reason})"
    if job["status"] == "halted" and any(
        stage["status"] == "not_started"
        and reason.startswith(f"attempt_stopped:{stage['stage_id']}:")
        for stage in job["stages"]
    ):
        return "a stage of this job could not start, and resume starts it again first"
    return None


def _restore_standing(job: dict, request: dict) -> None:
    job.update({key: request[key] for key in sorted(RETRY_STANDING_KEYS)})


def _retry_requested(job: dict, root: Path, adapter_path: Path | None) -> bool:
    """Make the requests a `resume --retry-failed` still owes. False when the job stops here.

    The request stays in job.json while a raisable limit or a stage that could not
    start holds it back, so the next resume makes it. Only the failed attempt IDs
    recorded in `job["retry_failed"]["attempts"]` are owed, so an interruption after a
    retry stage publishes cannot automatically request a second retry on plain resume.
    Otherwise it ends here: a job that was halted stays halted, for the reason it had,
    unless its stop is resolved.
    """
    allowed = set(job["retry_failed"]["attempts"])
    groups: dict[str, list[dict]] = {}
    for stage in _retry_failed_stages(job, allowed):
        groups.setdefault(stage["stage"], []).append(stage)
    for name, stages in groups.items():
        if not _retry(job, root, stages, adapter_path, _batching(job, name)[1]):
            return _retry_stopped(job)
    request = job.pop("retry_failed")
    if request["status"] == "halted" and not _halt_resolved(job, root, request["halt_reason"]):
        _restore_standing(job, request)
        return False
    return True


def _retry_stopped(job: dict) -> bool:
    """Settle a retry request after a retry did not run, or stopped the job. Always False."""
    reason = str(job.get("halt_reason"))
    never_started = any(
        stage["status"] == "not_started"
        and reason.startswith(f"attempt_stopped:{stage['stage_id']}:")
        for stage in job["stages"]
    )
    if job["status"] == "paused_budget" or never_started:
        return False
    request = job.pop("retry_failed")
    # Unknown paid usage refused the request before it was made: nothing changed. A job
    # that was halted keeps the reason it had; any other job takes the new stop.
    if reason.startswith("budget:") or request["status"] == "halted":
        _restore_standing(job, request)
    return False


def _owed_retries(job: dict, root: Path) -> list[dict]:
    """Stages that failed transiently and whose one retry a budget pause stopped before
    it was planned. A page a person has reviewed since is settled, not owed a reading."""
    retried = {
        (stage["stage"], tuple(stage["pages"]))
        for stage in job["stages"]
        # A retry that could not start sent nothing: the retry is still owed.
        if "-retry-" in stage["stage_id"] and stage["status"] != "not_started"
    }
    reviewed = {page["page_number"] for page in job["pages"] if page.get("review")}
    return [
        stage
        for stage in job["stages"]
        if stage["status"] == "halted"
        and stage["stage"] in CONCURRENT_STAGES
        and "-retry-" not in stage["stage_id"]
        and (stage["stage"], tuple(stage["pages"])) not in retried
        and not reviewed.intersection(stage["pages"])
        and _failure_action(job, root, stage) == "retry"
    ]


def _verify_before_resting_exit(job: dict, root: Path) -> bool:
    """Run full uncached evidence verification before publishing any resting/terminal status.

    Verifies the source and every retained stage directly from disk with ``materialize=False``
    so tampered or deleted derived artifacts (partials, contested spans, editions) are refused
    rather than silently rewritten.
    """
    if job["stages"]:
        with without_artifact_cache():
            _check_source(job)
            _refresh(job, root, materialize=False, check_source=False, use_cache=False)
    return job["status"] != "halted"


def _continue(job: dict, root: Path, adapter_path: Path | None) -> dict:
    _refuse_changed_package(job)
    for stage in job["stages"]:
        if stage["status"] in {"planned", "running"}:
            if not _execute(job, root, stage, adapter_path):
                if "retry_failed" in job:
                    _retry_stopped(job)
                _verify_before_resting_exit(job, root)
                return _publish(job, root)
    _refresh(job, root)
    owed = _owed_retries(job, root)
    if owed:
        concurrent = _batching(job, owed[0]["stage"])[1]
        if not _retry(job, root, owed, adapter_path, concurrent):
            _verify_before_resting_exit(job, root)
            return _publish(job, root)
    if "retry_failed" in job and not _retry_requested(job, root, adapter_path):
        _verify_before_resting_exit(job, root)
        return _publish(job, root)
    for name in ladder(job["policy"]):
        if job["policy"][name] is None:
            continue
        eligible = [p["page_number"] for p in job["pages"] if p["next_action"] == name]
        benchmark = job["policy"].get("benchmark")
        if benchmark and benchmark["stage"] == name:
            eligible = sorted(
                set(eligible)
                | {
                    p["page_number"]
                    for p in job["pages"]
                    if p["page_number"] % benchmark["every_nth_page"] == 0
                    and not any(a["stage"] == name for a in p["attempts"])
                }
            )
        groups = [eligible] if name == "local_text" and eligible else [[n] for n in eligible]
        size, concurrent = _batching(job, name)
        publish_every = _publish_interval(job)
        since_publish = 0
        tiler = _tiler(job, root, name, adapter_path)
        plans: dict[int, dict] = {}
        while groups:
            batch: list[list[int]] = []
            stop: str | None = None
            for numbers in groups[:size]:
                count = sum(len(item) for item in batch)
                requests = None
                if tiler is not None:
                    plans[numbers[0]] = plans.get(numbers[0]) or tiler(numbers[0])
                    requests = sum(len(plans[item[0]]["tiles"]) for item in [*batch, numbers])
                reason = _budget_reason(job, name, count + len(numbers), requests)
                allowance = _attempt_allowance(job) - count
                if reason == "max_attempt_pages" and 0 < allowance < len(numbers):
                    # Process what the limit allows, then pause for the rest.
                    numbers = numbers[:allowance]
                    reason = _budget_reason(job, name, count + len(numbers))
                    if not reason:
                        batch.append(numbers)
                        reason = "max_attempt_pages"
                if reason:
                    stop = reason
                    break
                batch.append(numbers)
            groups = groups[len(batch) :]
            if batch:
                started: list[list[int]] = []
                planned = _planning(job, root, name, batch, plans, started)
                do_publish = (
                    True
                    if size > 1 or publish_every <= 1
                    else (since_publish + 1 >= publish_every or not groups)
                )
                if not _execute_stages(
                    job,
                    root,
                    planned,
                    adapter_path,
                    concurrent,
                    publish=do_publish,
                    incremental=True,
                ):
                    _verify_before_resting_exit(job, root)
                    return _publish(job, root)
                since_publish = 0 if do_publish else since_publish + 1
                # A failure or mid-stage budget stop that lets the job go on stops new
                # starts in its batch; any unstarted pages still go to this stage.
                remaining = [numbers for numbers in batch if numbers not in started]
                if name == "local_text":
                    started_pages = {n for item in started for n in item}
                    still_pending = [
                        p["page_number"]
                        for p in job["pages"]
                        if p["next_action"] == name and p["page_number"] in started_pages
                    ]
                    if still_pending:
                        remaining = [still_pending] + remaining
                groups = remaining + groups
            if stop:
                if not _verify_before_resting_exit(job, root):
                    return _publish(job, root)
                _stop_for_budget(job, stop)
                return _publish(job, root)
    if not _verify_before_resting_exit(job, root):
        return _publish(job, root)
    job["status"] = "completed"
    job["next_action"] = _review_next_action(job)
    return _publish(job, root)


def _planning(
    job: dict, root: Path, name: str, batch: list[list[int]], plans: dict, started: list
) -> Iterator[dict]:
    """Plan each group of a batch when it starts, noting it in `started`."""
    for numbers in batch:
        started.append(numbers)
        yield _plan_stage(
            job, root, name, numbers, tiles=plans.get(numbers[0]), initial_status="running"
        )


def _batching(job: dict, stage: str) -> tuple[int, int]:
    """Pages a stage runs between refreshes, and how many of them at once.

    A token or cost limit is checked against usage measured after each page, so it keeps
    pages one at a time.
    """
    batch = job["policy"].get("batch")
    if (
        batch is None
        or job["limits"]["max_tokens"] is not None
        or job["limits"]["max_cost_usd"] is not None
    ):
        return 1, 1
    return batch["pages"], batch["concurrent"] if stage in CONCURRENT_STAGES else 1


def _publish_interval(job: dict) -> int:
    """How many sequential pages run before republishing the job report."""
    batch = job["policy"].get("batch")
    if batch is None:
        return 1
    return int(batch["pages"])


def _review_next_action(job: dict) -> str:
    if any(p["disposition"] == "source_defect" for p in job["pages"]):
        return (
            "Obtain an alternate source for the damaged pages; do not reconstruct invisible text."
        )
    unresolved = [
        p for p in job["pages"] if p["disposition"] not in {"reviewed_text", "reviewed_blank"}
    ]
    return (
        "Check the pages against the source, those that need a person first, and record "
        "decisions with pageledger review."
        if unresolved
        else "Every page has a person's decision. PageLedger does not preserve or publish "
        "the source; keep it with this job."
    )


def resume_job(
    job_dir: Path,
    *,
    adapter_path: Path | None = None,
    raise_limits: dict[str, int | float] | None = None,
    retry_failed: bool = False,
    add_pages: str | None = None,
    progress: Progress | None = None,
    trust_endpoints: Iterable[str] = (),
) -> dict:
    """Continue a job where it stopped; `progress` is called as process() calls it."""
    token = _progress.set(progress)
    try:
        with session_cache():
            return _resume_job(
                job_dir,
                adapter_path,
                raise_limits,
                retry_failed,
                add_pages,
                trust_endpoints,
            )
    finally:
        _progress.reset(token)


def _resume_job(
    job_dir: Path,
    adapter_path: Path | None,
    raise_limits: dict[str, int | float] | None,
    retry_failed: bool,
    add_pages: str | None = None,
    trust_endpoints: Iterable[str] = (),
) -> dict:
    root = job_dir.expanduser().resolve()
    endpoints = trusted_endpoints(trust_endpoints)
    with writer_lock(root), named_by_record("job", root, adapter_path, endpoints):
        job = _load(root)
        _refuse_relocated_resume(job, root)
        # A job folder may come from anyone: code it names runs only from --adapter-path,
        # pages go off this machine only to a server the user named, and either is
        # refused before anything in the job changes.
        check_recorded_names(
            _named_adapters(job, root),
            [config.classify_hook for config in _job_configs(job, root) if config.classify_hook],
            "job",
            root,
            adapter_path,
            endpoints,
        )
        # Refuse changes in any retained attempt before starting a pending one.
        _refresh(job, root)
        added: list[int] = []
        already: list[int] = []
        if add_pages is not None:
            if retry_failed:
                raise ValueError("--add-pages cannot be combined with --retry-failed")
            added, already = _plan_added_pages(job, add_pages)
            if added and ("retry_failed" in job or _owed_retries(job, root)):
                raise ValueError(
                    "This job has a failed-page retry still owed. Resume it first, then add pages."
                )
        owed = "retry_failed" in job
        refusal = _retry_request_refusal(job) if retry_failed and not owed else None
        allowed = set(job["retry_failed"]["attempts"]) if owed else None
        eligible_items = _retry_failed_items(job, allowed) if retry_failed or owed else []
        eligible = [stage for stage, _ in eligible_items]
        known = {stage["stage_id"] for stage in job["stages"]}
        request = None
        if retry_failed and not owed and refusal is None and eligible_items:
            _refuse_changed_package(job)
            request = {
                **{key: job[key] for key in sorted(RETRY_STANDING_KEYS)},
                "attempts": [attempt_id for _, attempt_id in eligible_items],
            }
        if raise_limits:
            history = job.get("selection_history", [])
            _raise_limits(
                job,
                raise_limits,
                retrying=request is not None,
                reopening=bool(added),
                # The same --add-pages command again, after it recorded its pages and
                # was interrupted before it finished reading them (never during a retry).
                repeating=add_pages is not None
                and not added
                and _is_interrupted_add_pages(job, root, history, already),
            )
        if request is not None:
            # Kept in job.json from before the first call until it is settled, so an
            # interruption or a budget pause loses neither the request nor the halt.
            job["retry_failed"] = request
            job.update(status="processing", halt_reason=None)
        if added:
            _add_pages(job, root, added)
            result = _continue(job, root, adapter_path)
        else:
            result = _resume(job, root, adapter_path)
        if retry_failed:
            result["retry_failed"] = _retry_report(job, known, eligible, refusal)
        if add_pages is not None:
            result["added_pages"] = added
            result["already_selected"] = already
        return result


def _is_interrupted_add_pages(
    job: dict, root: Path, history: list[dict], already: list[int]
) -> bool:
    """Whether the job is mid-interruption from its latest --add-pages expansion."""
    if job["status"] != "processing" or not history:
        return False
    if "retry_failed" in job or _owed_retries(job, root):
        return False
    latest = history[-1]
    latest_added = set(latest["added"])
    if not latest_added.issubset(already):
        return False
    has_pending_added = any(
        page["page_number"] in latest_added and page["disposition"] == "pending"
        for page in job["pages"]
    )
    stage_offset = latest["before"]["stages"]
    has_unfinished_stage = any(
        stage["status"] != "completed" and bool(set(stage["pages"]) & latest_added)
        for stage in job["stages"][stage_offset:]
    )
    return has_pending_added or has_unfinished_stage


def _resume(job: dict, root: Path, adapter_path: Path | None) -> dict:
    """Continue a checked job from its standing: restart, retry what resume retries, go on."""
    if job["status"] == "halted" and str(job.get("halt_reason")).startswith("attempt_stopped:"):
        stopped_id = str(job["halt_reason"]).split(":")[1]
        if any(
            stage["stage_id"] == stopped_id and stage["status"] in {"not_started", "running"}
            for stage in job["stages"]
        ):
            # Nothing was sent. A stage that never started has its pages planned again
            # from where they stand; one that was interrupted and could not go on (its
            # spread pages could not be cut again) is continued.
            job.update(status="processing", halt_reason=None)
            return _continue(job, root, adapter_path)
        stopped = [stage for stage in job["stages"] if stage["status"] == "halted"]
        auth = _halted_auth_stages(job)
        if auth:
            _refuse_changed_package(job)
            standing = {key: job[key] for key in sorted(RETRY_STANDING_KEYS)}
            concurrent = _batching(job, auth[0]["stage"])[1]
            if not _retry(job, root, auth, adapter_path, concurrent):
                _verify_before_resting_exit(job, root)
                return _publish(job, root)
            if _stops(job, root):
                # Another stage still stops the job: its halt is not this retry's to clear.
                _restore_standing(job, standing)
                _verify_before_resting_exit(job, root)
                return _publish(job, root)
            return _continue(job, root, adapter_path)
        if stopped and _retry_local(job, root, stopped[-1], adapter_path):
            return _continue(job, root, adapter_path)
    if job["status"] != "processing":
        _verify_before_resting_exit(job, root)
        return _publish(job, root)
    return _continue(job, root, adapter_path)


def _retry_report(job: dict, known: set[str], eligible: list[dict], refusal: str | None) -> dict:
    """What `resume --retry-failed` did, for the command's result: it never passes in silence."""
    requested = sorted(
        number
        for item in eligible
        for number in item["pages"]
        if any(
            stage["stage_id"] not in known
            and stage["stage"] == item["stage"]
            and number in stage["pages"]
            and stage["status"] != "not_started"
            for stage in job["stages"]
        )
    )
    pages = sorted(number for item in eligible for number in item["pages"])
    if refusal:
        message = f"--retry-failed was not applied: {refusal}."
    elif not pages:
        message = (
            "No page was eligible to retry, so nothing was requested again. --retry-failed "
            "asks again for a page no person has reviewed whose latest attempt failed with "
            "nothing read: a timeout, an empty or rate-limited response, a network, HTTP or "
            "availability error, an exhausted quota or a refused credential."
        )
    else:
        message = f"Requested again: {len(requested)} of {len(pages)} eligible pages."
        if "retry_failed" in job:
            message += (
                " The rest are still owed: resume requests them first, once the job can go on."
            )
        elif len(requested) < len(pages):
            message += " The job stopped before the others."
    return {"eligible_pages": pages, "requested_pages": requested, "message": message}


def _job_configs(job: dict, root: Path) -> list[Any]:
    """Every run config this job's files hold: each stage's, and each child run's snapshot."""
    configs = []
    for stage in job["stages"]:
        paths = [_safe(root, stage["config_path"])]
        snapshot = _safe(root, stage["run_path"]) / "config-snapshot.yml"
        if snapshot.is_file():
            paths.append(snapshot)
        configs += [load_config(path, validate_adapter=False) for path in paths]
    return configs


def _named_code(job: dict, root: Path) -> list[str]:
    """The ``module:object`` adapters this job would import if resumed, as its files name them."""
    policy = job["policy"]
    names = [policy[name]["adapter"] for name in ladder(policy) if policy[name] is not None]
    for config in _job_configs(job, root):
        names += config.named_code
    return sorted({name for name in names if ":" in name})


def _named_adapters(job: dict, root: Path) -> list[tuple[str, dict]]:
    """Every adapter this job would build if resumed, with the options its files give it."""
    policy = job["policy"]
    pairs = [
        (policy[name]["adapter"], policy[name]["adapter_options"])
        for name in ladder(policy)
        if policy[name] is not None
    ]
    for config in _job_configs(job, root):
        pairs += config.named_adapters
    return pairs


def review_job(
    job_dir: Path, review_path: Path, *, reviewer: str | None = None, dry_run: bool = False
) -> dict:
    """Record human decisions from a filled-in review sheet (.csv), a decisions file
    (JSON with the sheet's bindings, which the review view downloads) or a JSON receipt.

    With dry_run, every decision is checked and counted but nothing is recorded.
    """
    root = job_dir.expanduser().resolve()
    if not review_path.expanduser().is_file():
        raise ValueError(f"Review file not found: {review_path}")
    with writer_lock(root):
        job = _load(root)
        located = _source_warnings(job, root)
        _refresh(job, root, check_source=False)
        corrected: list[dict] = []
        if review_path.suffix.lower() == ".csv":
            review, corrected = read_review_sheet(job, review_path, reviewer, root)
        else:
            review = _read_review_file(review_path)
            if isinstance(review, dict) and "bindings" in review:
                review, corrected = read_review_decisions(job, review_path, review, reviewer, root)
            elif reviewer:
                raise ValueError(
                    "--reviewer is for review sheets and decisions files; "
                    "a JSON receipt names its reviewers"
                )
            else:
                _keep_corrections(job, review)
        pending = frozenset(item["sha256"] for item in corrected)

        def record(target: dict) -> None:
            _review_decisions(target, review)
            for page in target["pages"]:
                _check_corrections(root, page, pending)

        record(copy.deepcopy(job))
        counts: dict[str, Any] = {"decisions": _decision_counts(review)}
        if corrected:
            counts["corrections"] = [
                {key: item[key] for key in ("page_number", "from", "words", "large")}
                for item in corrected
            ]
        if dry_run:
            return {
                "job_id": job["job_id"],
                "out_dir": str(root),
                "status": "checked",
                **counts,
                "warnings": located + _blank_over_text(job, review),
            }
        for item in corrected:
            target = _safe(root, corrections.artifact_path(item["page_id"], item["sha256"]))
            target.parent.mkdir(exist_ok=True)
            encoded = item["text"].encode("utf-8")
            if not target.exists():
                atomic_bytes(target, encoded)
            elif target.read_bytes() != encoded:
                raise ValueError(f"A different corrected text is already kept at {target}")
        record(job)
        warnings = located + _blank_over_text(job, review)
        _note_relocation(job, root, "review-job")
        _refresh(job, root, check_source=False)
        unfinished = {
            number
            for stage in job["stages"]
            if stage["status"] in {"planned", "running"}
            for number in stage["pages"]
        }
        decided = {
            page["page_number"]
            for page in job["pages"]
            if any(item["page_id"] == page["page_id"] for item in review["decisions"])
        }
        # An interrupted job goes on with resume unless a decision falls on a page
        # whose stage was cut off mid-way.
        if job["status"] == "processing" and unfinished & decided:
            job.update(
                status="halted",
                halt_reason="review_changed_plan",
                next_action="Review receipts changed an interrupted plan. Inspect the retained attempts before explicitly starting new work.",
            )
        elif job["status"] == "completed":
            job["next_action"] = _review_next_action(job)
        return {**_publish(job, root, check_source=False), **counts, "warnings": warnings}


def _keep_corrections(job: dict, review: Any) -> None:
    """A plain receipt carries no binding, so it may not replace a person's corrected text."""
    pages = {page["page_id"]: page for page in job["pages"]}
    decisions = review.get("decisions") if isinstance(review, dict) else None
    for decision in decisions if isinstance(decisions, list) else []:
        page_id = decision.get("page_id") if isinstance(decision, dict) else None
        page = pages.get(page_id) if isinstance(page_id, str) else None
        if page is None:
            # The receipt's own checks name what is wrong with this decision.
            continue
        active = review_sheet_corrected(page)
        if active is not None and decision.get("correction") != active["correction"]:
            raise ValueError(
                f"Page {page['page_number']} carries text corrected by {active['reviewer']}; "
                "a JSON receipt cannot replace it. Decide the page in a review sheet or "
                "the review view, which show the correction."
            )


# A page a person calls blank whose selected reading has this many words may be
# misfiled: the 2026-11 dogfood recorded blank on a page with 1,295 OCR words.
BLANK_WORDS_WARNING = 50


def _blank_over_text(job: dict, review: Any) -> list[dict]:
    """Warn on each page recorded as blank whose selected reading has many words."""
    pages = {page["page_id"]: page for page in job["pages"]}
    decisions = review.get("decisions") if isinstance(review, dict) else None
    warnings = []
    for decision in decisions if isinstance(decisions, list) else []:
        page = pages.get(decision.get("page_id")) if isinstance(decision, dict) else None
        if page is None or decision.get("disposition") != "reviewed_blank":
            continue
        chosen = decision.get("selected_attempt") or page.get("selected_attempt")
        attempt: dict = next((a for a in page["attempts"] if a["attempt_id"] == chosen), {})
        words = len((attempt.get("text") or "").split())
        if words >= BLANK_WORDS_WARNING:
            warnings.append(
                {
                    "code": "blank_with_text",
                    "message": f"Page {page['page_number']} is recorded as blank, but its "
                    f"selected reading has {words} words. Check the page before applying.",
                }
            )
    return warnings


def adjudication_packets(job_dir: Path, out: Path, terms: list[str] | None = None) -> dict:
    """Write a packet for each page with open contested spans, for an adjudicator to answer."""
    root = job_dir.expanduser().resolve()
    with writer_lock(root):
        job = _load(root)
        if not job["policy"].get("contest"):
            raise ValueError("This job does not contest readings; it has no spans to settle")
        _refresh(job, root, materialize=False)
        return {"status": "written", **adjudication.write_packets(job, root, out, terms)}


def adjudicate_job(job_dir: Path, decisions: Path, *, reviewer: str, dry_run: bool = False) -> dict:
    """Record answers from <page_id>.decisions.json files as receipts, then rebuild the job."""
    if not reviewer.strip():
        raise ValueError(
            "Name who settled the spans with --reviewer, e.g. agent:sol or person:NAME"
        )
    root = job_dir.expanduser().resolve()
    with writer_lock(root):
        job = _load(root)
        located = _source_warnings(job, root)
        _refresh(job, root, check_source=False)
        now = runner._utc_now()
        recorded = []
        for page in job["pages"]:
            path = decisions / f"{page['page_id']}.decisions.json"
            if not path.exists():
                continue
            contested = page.get("contested")
            if not contested:
                raise ValueError(f"{page['page_id']} has no contested spans to settle")
            if page.get("review") is not None:
                raise ValueError(f"{page['page_id']} was reviewed by a person; its text is settled")
            record = json.loads((root / contested["artifact"]).read_bytes())
            answer = json.loads(path.read_text(encoding="utf-8"))
            receipt = adjudication.receipt_for(
                page,
                answer,
                record=record,
                sha256=contested["sha256"],
                reviewer=reviewer,
                reviewed_at=now,
            )
            recorded.append((page, receipt))
        if not recorded:
            raise ValueError(f"No <page_id>.decisions.json files in {decisions}")
        settled = sum(
            d["confidence"] == "high" for _, receipt in recorded for d in receipt["decisions"]
        )
        counts = {"pages": len(recorded), "decisions_high": settled, "warnings": located}
        if dry_run:
            return {"job_id": job["job_id"], "out_dir": str(root), "status": "checked", **counts}
        for page, receipt in recorded:
            page.setdefault("adjudications", []).append(receipt)
        _note_relocation(job, root, "adjudicate")
        _refresh(job, root, check_source=False)
        if job["status"] == "completed":
            job["next_action"] = _review_next_action(job)
        return {**_publish(job, root, check_source=False), **counts}


def _decision_counts(review: dict) -> dict[str, int]:
    return dict(Counter(decision["disposition"] for decision in review["decisions"]))


def create_review_sheet(job_dir: Path, sheet: Path) -> dict:
    root = job_dir.expanduser().resolve()
    with writer_lock(root):
        job = _load(root)
        _refresh(job, root, materialize=False)
        return {"status": "written", **write_review_sheet(job, sheet, root)}


def _derived(page: dict) -> tuple:
    """What a page's record states that verification must rebuild identically."""
    return (
        page["selected_attempt"],
        page["disposition"],
        page["review_reasons"],
        page.get("triggers"),
        page.get("contested"),
        page.get("edition"),
    )


def _named_code_caution(job: dict, root: Path) -> str:
    named = _named_code(job, root)
    if not named:
        return ""
    return (
        f" It names its own adapter code ({', '.join(named)}), which resume runs only from "
        "a folder given with --adapter-path; give one only if you trust where this job "
        "came from."
    )


def verify_job(job_dir: Path) -> dict:
    with without_session_cache():
        return _verify_job(job_dir)


def _page_coverage(job: dict) -> dict[str, Any]:
    """Where each selected page stands, for a job whose evidence has just verified.

    Every page is in exactly one of three groups. It is pending while it waits for
    a stage. Otherwise it is failed when no person has decided it and its latest
    attempt did not complete, with a failure or an unknown outcome. Every other
    page is completed: read, or settled by a person, who may have called it blank.
    """
    configured = {name for name in ladder(job["policy"]) if job["policy"][name] is not None}
    pending, failed, image = [], [], []
    for page in job["pages"]:
        attempts = page["attempts"]
        if page["next_action"] in configured:
            pending.append(page["page_number"])
        elif not page.get("review") and attempts and attempts[-1]["outcome"] != "completed":
            failed.append(page["page_number"])
        if any(a["stage"] == "image" and a["outcome"] == "completed" for a in attempts):
            image.append(page["page_number"])
    return {
        "selected_pages": len(job["pages"]),
        "completed_image_pages": image,
        "completed_pages": len(job["pages"]) - len(pending) - len(failed),
        "failed_pages": failed,
        "pending_pages": pending,
    }


def _verify_job(job_dir: Path) -> dict:
    root = job_dir.expanduser().resolve()
    try:
        job = _load(root)
        if job["status"] == "processing":
            # Its record describes work in progress, which a finished job's checks would
            # read as evidence that disagrees with itself.
            return {
                "status": "fail",
                "reason": "unfinished",
                "job_id": job["job_id"],
                "out_dir": str(root),
                "error": "This job did not finish: it was interrupted, or it is still running. "
                f"Run `pageledger resume {shlex.quote(str(root))}` to finish it, then verify again."
                + _named_code_caution(job, root),
            }
        warnings = _location_warnings(job, root)
        before = [_derived(p) for p in job["pages"]]
        _refresh(job, root, materialize=False)
        if json_text(before) != json_text([_derived(p) for p in job["pages"]]):
            raise ValueError("Job selections disagree with retained evidence")
        from .document_report import _document_text, build_document_report, verify_document_report

        report = verify_document_report(root)
        # Reports written before 0.5.1 have no format marker and must be
        # rebuilt with their original renderer for byte/evidence comparison.
        report_format = report.get("report_format")
        expected_report = build_document_report(
            job,
            root,
            report_format=report_format,
            include_stage_accounting="stage_accounting" in report,
        )
        # 0.10.1+ jobs write document.json with canonical job key order, so exact byte
        # comparison holds. Earlier jobs keep their original nested key order while still
        # requiring exact canonical JSON values/types and top-level report key order.
        has_stage_hashes = any("manifest_sha256" in stage for stage in job["stages"])
        if has_stage_hashes:
            if (root / "document.json").read_bytes().decode("utf-8") != _document_text(
                expected_report
            ):
                raise ValueError("Document report differs from verified job evidence")
        elif json_text(report) != json_text(expected_report) or list(report.keys()) != list(
            expected_report.keys()
        ):
            raise ValueError("Document report differs from verified job evidence")
        result = {
            "status": "pass",
            "job_id": job["job_id"],
            "out_dir": str(root),
            "warnings": warnings,
            # Only a passing result has it: a job that fails may be rebuilt part-way.
            "page_coverage": _page_coverage(job),
        }
        if job.get("selection_history"):
            history = job["selection_history"]
            result["selection"] = {
                "initial_pages": history[0]["before"]["selected_pages"],
                "added_pages": sum(len(entry["added"]) for entry in history),
                "expansions": len(history),
            }
        if job["status"] in ("halted", "failed"):
            # An intact record of a job that stopped is still a pass; say that it stopped.
            result["job_status"] = job["status"]
            result["job_next_action"] = job.get("next_action")
        return result
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {"status": "fail", "out_dir": str(root), "error": str(exc)}
