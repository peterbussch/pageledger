"""Artifact builders for filesystem-native PageLedger runs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from ._version import __version__
from .grading import format_grade

ARTIFACT_PATHS = {
    "config_snapshot": "config-snapshot.yml",
    "route_map": "route-map.yml",
    "raw_dir": "raw/",
    "normalized_dir": "normalized/",
    "audit": "audit.json",
    "audit_md": "audit.md",
    "provenance": "provenance.jsonl",
    "quality": "quality.jsonl",
    "cost": "cost.json",
    "run_log": "run.log",
    "rerun_manifest": "rerun-manifest.yml",
}


def _safe_resolve(path: Path) -> Path | None:
    """Resolve safely across Python versions, retaining only missing tail parts."""
    unresolved: list[str] = []
    candidate = path
    while True:
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            try:
                if candidate.is_symlink():
                    return None
            except (OSError, ValueError):
                return None
            parent = candidate.parent
            if parent == candidate:
                return None
            unresolved.append(candidate.name)
            candidate = parent
        except (OSError, RuntimeError, ValueError):
            return None
        else:
            return resolved.joinpath(*reversed(unresolved))


def write_text_atomic(path: Path, text: str) -> None:
    """Write text in full or not at all.

    The text goes to a hidden sibling file that then replaces path, so a
    failed write (a full disk, say) never leaves a truncated artifact. Keep
    to pathlib calls: the benchmark's mutation trace follows only those.
    """
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.partial")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def json_text(data: Any) -> str:
    """The exact text PageLedger writes for a JSON artifact; verify compares against it."""
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def jsonl_text(entries: list[Any]) -> str:
    """The exact text PageLedger writes for a JSONL artifact: one line per entry."""
    return "".join(json.dumps(e, sort_keys=True, allow_nan=False) + "\n" for e in entries)


def write_json(path: Path, data: dict[str, Any]) -> None:
    write_text_atomic(path, json_text(data))


def write_jsonl(path: Path, entries: list[dict[str, Any]]) -> None:
    """Write a list of dicts as JSONL (one JSON object per line)."""
    write_text_atomic(path, jsonl_text(entries))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read JSONL objects, ignoring blank lines."""
    if not path.is_file():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _can_use_c_safe_dumper(data: dict[str, Any]) -> bool:
    """Return whether libyaml preserves SafeDumper bytes for this JSON-like tree."""
    seen_containers: set[int] = set()
    pending: list[Any] = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            if any(
                ord(character) > 0xFFFF or not character.isprintable() or character.isspace()
                for character in value
            ):
                return False
        elif value is None or type(value) in {bool, int, float}:
            continue
        elif isinstance(value, dict):
            identity = id(value)
            if identity in seen_containers:
                return False
            seen_containers.add(identity)
            for key, nested_value in value.items():
                if not (
                    isinstance(key, str)
                    and 0 < len(key) <= 64
                    and key.isascii()
                    and (key[0].isalpha() or key[0] == "_")
                    and all(character.isalnum() or character in "_-" for character in key[1:])
                ):
                    return False
                pending.append(nested_value)
        elif isinstance(value, list):
            identity = id(value)
            if identity in seen_containers:
                return False
            seen_containers.add(identity)
            pending.extend(value)
        else:
            return False
    return True


def yaml_text(data: dict[str, Any]) -> str:
    """The exact text PageLedger writes for a YAML artifact; verify compares against it."""
    dumper = yaml.SafeDumper
    c_safe_dumper = getattr(yaml, "CSafeDumper", None)
    if c_safe_dumper is not None and _can_use_c_safe_dumper(data):
        dumper = c_safe_dumper
    return yaml.dump(data, Dumper=dumper, allow_unicode=True, sort_keys=False)


def write_yaml(path: Path, data: dict[str, Any]) -> None:
    write_text_atomic(path, yaml_text(data))


# Declared artifacts that are directories: each file in them is bound elsewhere.
ARTIFACT_DIRECTORIES = frozenset({"raw_dir", "normalized_dir"})


def artifact_digests(paths: dict[str, Path]) -> dict[str, str]:
    """SHA-256 of each declared file artifact, as the manifest records them.

    ``paths`` maps an artifact key to the file whose bytes the run publishes under
    it. The config snapshot is left out: ``config.sha256`` already binds it.
    """
    return {
        key: hashlib.sha256(path.read_bytes()).hexdigest()
        for key, path in sorted(paths.items())
        if key not in ARTIFACT_DIRECTORIES and key != "config_snapshot"
    }


def build_route_map(
    *,
    schema_version: str,
    run_id: str,
    generated_at: str,
    documents: list[dict[str, Any]],
    classifier: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "pageledger_version": __version__,
        "run_id": run_id,
        "generated_at": generated_at,
        "classifier": classifier
        or {
            "adapter": None,
            "model": None,
            "prompt_hash": None,
        },
        "documents": documents,
    }


def build_manifest(
    *,
    schema_version: str,
    run_id: str,
    execution_mode: str,
    started_at: str,
    completed_at: str,
    inputs: list[dict[str, Any]],
    config_sha256: str,
    config_source_paths: list[str],
    dataset_citation: dict[str, str] | None,
    pages_total: int,
    parent_run_id: str | None = None,
    run_depth: int = 0,
    pages_extracted: int = 0,
    pages_failed: int = 0,
    pages_not_attempted: int = 0,
    pages_skipped: int = 0,
    pages_routed_review: int = 0,
    pages_quarantined: int = 0,
    records_normalized: int = 0,
    estimated_cost_usd: float = 0.0,
    quality_warning_pages: int = 0,
    status: str = "partial",
    extractors: list[dict[str, Any]] | None = None,
    routing: dict[str, Any] | None = None,
    escalation: dict[str, Any] | None = None,
    skipped_inputs: list[str] | None = None,
) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "schema_version": schema_version,
        "pageledger_version": __version__,
        "run_id": run_id,
        "parent_run_id": parent_run_id,
        "run_depth": run_depth,
        "execution_mode": execution_mode,
        "started_at": started_at,
        "completed_at": completed_at,
        "status": status,
        "inputs": inputs,
        "config": {
            "path": ARTIFACT_PATHS["config_snapshot"],
            "sha256": config_sha256,
            "source_paths": config_source_paths,
        },
        "extractors": extractors or [],
        "dataset_citation": dataset_citation,
        "artifacts": ARTIFACT_PATHS,
        "summary": {
            "pages_total": pages_total,
            "pages_extracted": pages_extracted,
            "pages_skipped": pages_skipped,
            "pages_routed_review": pages_routed_review,
            "pages_quarantined": pages_quarantined,
            "records_normalized": records_normalized,
            "estimated_cost_usd": estimated_cost_usd,
            "quality_warning_pages": quality_warning_pages,
        },
    }
    if skipped_inputs:
        manifest["skipped_inputs"] = skipped_inputs
    if pages_failed:
        manifest["summary"]["pages_failed"] = pages_failed
    if pages_not_attempted:
        manifest["summary"]["pages_not_attempted"] = pages_not_attempted
    if routing is not None:
        manifest["routing"] = routing
    if escalation is not None:
        manifest["escalation"] = escalation
    return manifest


def build_audit(
    *,
    schema_version: str,
    run_id: str,
    review_queue: list[dict[str, Any]],
    quarantine_queue: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "run_id": run_id,
        "review_queue": review_queue,
        "quarantine_queue": quarantine_queue,
    }


def reads_spread_cuts(inputs: Any) -> bool:
    """Whether a run's inputs include cut pages of a spread job (``inputs[].spread_split``)."""
    return isinstance(inputs, list) and any(
        isinstance(entry, dict) and "spread_split" in entry for entry in inputs
    )


def build_rerun_manifest(
    *,
    schema_version: str,
    run_id: str,
    parent_run_id: str,
    created_at: str,
    max_rerun_depth: int,
    reason: str,
    audit: dict[str, Any],
    route_map: dict[str, Any],
    quarantined_page_ids: set[str] | None = None,
    run_depth: int = 0,
    grades: dict[str, str] | None = None,
    escalation: dict[str, Any] | None = None,
    spread_stage: bool = False,
) -> dict[str, Any]:
    """Generate a rerun manifest consumable by ``pageledger rerun``.

    The manifest lists pages from ``audit.review_queue`` that are candidates
    for re-extraction. ``rerun_depth`` records the depth of the generating
    run (0 for an original run, N for its Nth rerun generation). When the
    next generation would exceed ``max_rerun_depth``, items are omitted and
    the status is ``no_further_generations``.

    ``rerun_status`` is one of:

    - ``executable`` — items present and a further generation is allowed;
      ``pageledger rerun`` will consume this manifest.
    - ``empty_queue`` — nothing needed review, so there is nothing to rerun.
    - ``chain_exhausted`` — candidates remain, but no later adapter is
      configured; the review queue remains the terminal human state.
    - ``no_further_generations`` — the configured depth cap forbids another
      generation.
    - ``spread_stage`` — candidates remain, but the run read cut pages of a
      spread job (``spread_stage`` is true). A rerun cannot make those cuts;
      the job reads the pages again.
    """
    sources_by_page = {
        page["page_id"]: document["source"]
        for document in route_map["documents"]
        for page in document["pages"]
    }
    quarantined = set(quarantined_page_ids or ())
    quarantined.update(item["page_id"] for item in audit.get("quarantine_queue", []))
    # A page can sit in the review queue once per reason (e.g. both
    # quality_warning and grade_below_threshold); candidate construction is
    # independent of the depth/chain gates so exhaustion remains observable.
    by_page: dict[str, dict[str, Any]] = {}
    for page in audit["review_queue"]:
        page_id = page["page_id"]
        if page_id in quarantined:
            continue
        existing = by_page.get(page_id)
        if existing is not None:
            if page["reason"] not in existing["reason"].split("+"):
                existing["reason"] += f"+{page['reason']}"
            continue
        by_page[page_id] = {
            "page_id": page_id,
            "page_number": page["page_number"],
            "source": sources_by_page[page_id],
            "action": page["action"],
            "reason": page["reason"],
            "previous_grade": (grades or {}).get(page_id),
        }
    candidates = list(by_page.values())
    if run_depth >= max_rerun_depth:
        rerun_status = "no_further_generations"
    elif not candidates:
        rerun_status = "empty_queue"
    elif spread_stage:
        rerun_status = "spread_stage"
    elif escalation is not None and escalation.get("next_adapter") is None:
        rerun_status = "chain_exhausted"
    else:
        rerun_status = "executable"
    items = candidates if rerun_status == "executable" else []
    manifest = {
        "schema_version": schema_version,
        "run_id": f"{run_id}-rerun",
        "parent_run_id": parent_run_id,
        "parent_manifest": "manifest.json",
        "rerun_depth": run_depth,
        "max_rerun_depth": max_rerun_depth,
        "created_at": created_at,
        "reason": reason,
        "rerun_executable": rerun_status == "executable",
        "rerun_status": rerun_status,
        "items": items,
    }
    if escalation is not None:
        manifest["escalation"] = escalation
    return manifest


def render_audit_markdown(audit: dict[str, Any]) -> str:
    review_queue = audit.get("review_queue", [])
    quarantine_queue = audit.get("quarantine_queue", [])
    lines = [
        "# PageLedger Audit",
        "",
        f"Run `{audit['run_id']}`",
        "",
        f"- Review queue: {len(review_queue)}",
        f"- Quarantine queue: {len(quarantine_queue)}",
    ]
    lines.extend(_render_queue("Review Queue", review_queue))
    lines.extend(_render_queue("Quarantine Queue", quarantine_queue))
    return "\n".join(lines) + "\n"


def _render_queue(title: str, queue: list[dict[str, Any]]) -> list[str]:
    if not queue:
        return ["", f"## {title}", "", "None."]
    lines = [
        "",
        f"## {title}",
        "",
        "| page_id | page_number | type | action | reason | grade |",
        "|---|---:|---|---|---|---|",
    ]
    for item in queue:
        lines.append(
            f"| {_cell(item.get('page_id', ''))} | {item.get('page_number', '')}"
            f" | {_cell(item.get('type', ''))} | {_cell(item.get('action', ''))}"
            f" | {_cell(item.get('reason', ''))}"
            f" | {format_grade(item.get('grade'), item.get('grade_basis'))} |"
        )
    return lines


def _cell(value: Any) -> str:
    """A table cell that a `|` or a line break in a user-named type cannot split."""
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
