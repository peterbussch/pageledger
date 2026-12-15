"""Relational integrity verification for PageLedger run directories.

This checks agreement between artifacts. It deliberately does not claim to
validate extraction accuracy or replace the JSON Schemas in ``schemas/``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, cast

import yaml

from .aligner import ALIGNABLE_FORMATS, align_page, load_schema_spec
from .artifacts import (
    ARTIFACT_DIRECTORIES,
    ARTIFACT_PATHS,
    _safe_resolve,
    build_rerun_manifest,
    json_text,
    jsonl_text,
    reads_spread_cuts,
    render_audit_markdown,
    yaml_text,
)
from .budget import _build_cost_report, _new_budget_alerts, _round_cost
from .config import PageLedgerConfig
from .grading import grade_page
from .image_evidence import (
    evidence_artifacts,
    jpeg_dimensions,
    read_image_artifact,
    unaccounted_evidence,
)
from .image_source import (
    KIND,
    carrier_sha256,
    manifest_changes,
    manifest_sha256,
    read_image_source,
    read_sha256,
    snapshot_warnings,
)
from .policy import generative_page_ids, rebuild_policy_queues
from .quality import (
    _PROSE_ONLY_WARNINGS,
    _REPEATED_TEXT_MIN_PAGES,
    _alphabetic_tokens,
    _content_coverage_metrics,
    _declared_language_warnings,
    _has_low_confidence_tail,
    _misread_warnings,
    _model_remarks,
    _output_integrity,
    _quality_text,
    _repetition_evidence,
    _text_quality_metrics,
    _text_quality_warnings,
    repeated_text_key,
)
from .replay import ReplayError, _validate_reproducibility_profile
from .source_index import find_indexed
from .spread_split import valid_stage_input

REQUIRED_ARTIFACTS = set(ARTIFACT_PATHS)
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_FILE_HASHES: ContextVar[dict[str, str] | None] = ContextVar(
    "pageledger_verify_hashes", default=None
)


def _sha256(path: Path) -> str:
    """Return the hash of the file's bytes as this verification read them from disk.

    Inside ``_use_file_hashes`` the answer comes from the map that
    ``_parallel_file_hashes`` filled in this same call. Outside it the file is read here.
    Neither path uses the processing session's cache, which outlives one call.
    """
    hashes = _FILE_HASHES.get()
    key = str(path)
    if hashes is not None and key in hashes:
        return hashes[key]
    return _sha256_disk(path)


def _sha256_disk(path: Path) -> str:
    """Read every byte of a file and hash it without the processing session cache."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


@contextmanager
def _use_file_hashes(hashes: dict[str, str]) -> Iterator[None]:
    token = _FILE_HASHES.set(hashes)
    try:
        yield
    finally:
        _FILE_HASHES.reset(token)


def _parallel_file_hashes(paths: list[Path]) -> dict[str, str]:
    """Hash independent files from disk once, using a bounded pool and sorted failures."""
    ordered = sorted(set(paths), key=str)
    if not ordered:
        return {}
    workers = min(4, len(ordered))
    batches = [ordered[index::workers] for index in range(workers)]

    def hash_batch(items: list[Path]) -> list[tuple[str, str | Exception]]:
        outcomes: list[tuple[str, str | Exception]] = []
        for path in items:
            try:
                outcomes.append((str(path), _sha256_disk(path)))
            except Exception as exc:
                outcomes.append((str(path), exc))
        return outcomes

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pageledger-hash") as pool:
        outcomes = [outcome for batch in pool.map(hash_batch, batches) for outcome in batch]
    failures = {key: value for key, value in outcomes if isinstance(value, Exception)}
    for path in ordered:
        if str(path) in failures:
            raise failures[str(path)]
    return {key: value for key, value in outcomes if isinstance(value, str)}


def _parallel_image_metadata(
    paths: list[tuple[Path, str]],
) -> dict[str, tuple[int, str, tuple[int, int]]]:
    """Read and check independent retained JPEGs from disk with a bounded pool."""
    ordered = sorted(set(paths), key=lambda item: (str(item[0]), item[1]))
    if not ordered:
        return {}
    workers = min(4, len(ordered))
    batches = [ordered[index::workers] for index in range(workers)]

    def check_batch(
        items: list[tuple[Path, str]],
    ) -> list[tuple[str, tuple[int, str, tuple[int, int]] | None]]:
        outcomes: list[tuple[str, tuple[int, str, tuple[int, int]] | None]] = []
        for root, artifact in items:
            try:
                data = read_image_artifact(root, artifact)
                checked = (len(data), hashlib.sha256(data).hexdigest(), jpeg_dimensions(data))
                outcomes.append((str(root / artifact), checked))
            except (OSError, TypeError, ValueError):
                outcomes.append((str(root / artifact), None))
        return outcomes

    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="pageledger-image-hash"
    ) as pool:
        outcomes = [outcome for batch in pool.map(check_batch, batches) for outcome in batch]
    return {key: value for key, value in outcomes if value is not None}


# The first PageLedger whose rules this verifier shares, for each kind of evidence
# a run derives from its readings. A run written by that version or a later one
# must match what verify derives; an older run that differs gets a warning, since
# its rules may have differed. Raise a version here when its rules change.
_NORMALIZED_RULES_SINCE = (0, 9, 0)  # numbers are read only where separators group thousands
_GRADE_RULES_SINCE = (0, 3, 0)
_QUEUE_RULES_SINCE = (0, 6, 0)  # model readings join the review queue
_COST_RULES_SINCE = (0, 5, 0)
_QUALITY_METRICS_SINCE = (0, 9, 1)  # spacing caron is not a foreign script letter
_QUALITY_INTEGRITY_SINCE = (0, 5, 0)
# The first PageLedger that records the hash of every artifact in its manifest.
_ARTIFACT_HASHES_SINCE = (0, 10, 1)
_RUN_LOG_STATUSES = frozenset(
    {
        "dry_run_complete",
        "run_complete",
        "extracted",
        "budget_exceeded",
        "failed",
        "invalid_result",
        "retry",
        "aligned",
    }
)
_SUMMARY_LOG_STATUSES = frozenset({"dry_run_complete", "run_complete"})
_PAGE_LOG_STATUSES = frozenset(
    {"extracted", "budget_exceeded", "failed", "invalid_result", "retry"}
)
_ALIGNED_LOG_KEYS = frozenset({"schema_version", "timestamp", "level", "run_id", "status"})
# Quality warnings whose rules have been invariant across all schema-0.1 releases.
_CORE_QUALITY_WARNINGS = frozenset(
    {
        "empty_text",
        "short_text",
        "replacement_characters",
        "control_characters",
        "instruction_echo",
        "output_inflation",
        "low_confidence",
        "suspicious_embedded_text_delta",
    }
)
# Heuristic warnings whose thresholds were narrowed in 0.9.x to cut false positives.
_LEGACY_HEURISTIC_WARNINGS = frozenset(
    {
        "split_words",
        "labels_without_values",
        "foreign_script_characters",
        "suspicious_symbol_density",
    }
)
# What grading adds to a quality line after the page's recovery record holds it.
_GRADE_FIELDS = frozenset({"grade", "grade_basis", "grade_detail"})
# The exact text PageLedger writes for each parsed artifact; see artifacts.py.
_WRITTEN_FORMS = {
    "audit": json_text,
    "cost": json_text,
    "replay": json_text,
    "provenance": jsonl_text,
    "quality": jsonl_text,
    "run_log": jsonl_text,
    "route_map": yaml_text,
    "rerun_manifest": yaml_text,
}
# Errors from deriving evidence out of a run's own files, which may be hostile.
_DERIVATION_ERRORS = (
    ArithmeticError,
    AttributeError,
    KeyError,
    RecursionError,
    TypeError,
    UnicodeError,
    ValueError,
    yaml.YAMLError,
)


def verify_run(
    run_dir: Path,
    *,
    check_external_sources: bool = True,
    check_rerun_manifest: bool = True,
) -> dict[str, Any]:
    """Return a structured coherence report for a run directory.

    Portable transported baselines can disable checks that would dereference
    historical external sources or treat a copied rerun plan as executable
    evidence. Ordinary verification keeps both checks enabled by default.
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    counts = {
        "routed_pages": 0,
        "extracted_pages": 0,
        "quality_pages": 0,
        "raw_artifacts": 0,
        "normalized_pages": 0,
        "normalized_records": 0,
        "quality_warning_pages": 0,
        "audit_references": 0,
        "rerun_references": 0,
    }
    try:
        declared_root = run_dir.expanduser()
    except (OSError, RuntimeError, ValueError):
        declared_root = run_dir
    root = _safe_resolve(declared_root)
    if root is None:
        _add(
            errors,
            "run_path_invalid",
            "Run directory cannot be resolved safely",
            artifact=str(declared_root),
        )
        return _report(declared_root.absolute(), errors, warnings, counts)
    declared_manifest_path = root / "manifest.json"
    manifest_path = _safe_resolve(declared_manifest_path)
    if declared_manifest_path.is_symlink() or manifest_path is None or manifest_path.parent != root:
        _add(
            errors,
            "manifest_path_invalid",
            "manifest.json must be a regular file contained in the run directory",
            artifact="manifest.json",
        )
        return _report(root, errors, warnings, counts)
    if not manifest_path.is_file():
        if (root / "checkpoint.json").exists():
            from .checkpoint import Checkpoint

            try:
                checkpoint = Checkpoint(root)
                from .checkpoint import read_record

                checkpoint.job = read_record(root / "checkpoint.json")
                checkpoint.validate(sources=False)
                if check_external_sources:
                    # As for a finished run, a missing or changed source is a warning here.
                    try:
                        checkpoint.check_sources()
                    except (OSError, RuntimeError, ValueError) as exc:
                        _add(warnings, "source_missing", str(exc), artifact="checkpoint.json")
                states = [record["state"] for record in checkpoint.records.values()]
                counts["routed_pages"] = len(states)
                counts["extracted_pages"] = states.count("completed")
                _add(
                    errors,
                    "run_incomplete",
                    "Recovery records verify, but manifest is not committed",
                    artifact="checkpoint.json",
                )
            except (OSError, ValueError) as exc:
                _add(errors, "checkpoint_invalid", str(exc), artifact="checkpoint.json")
            except (TypeError, KeyError, AttributeError, RecursionError) as exc:
                _add(
                    errors,
                    "checkpoint_invalid",
                    "checkpoint.json is not a recovery record PageLedger wrote "
                    f"({type(exc).__name__}: {exc})",
                    artifact="checkpoint.json",
                )
        else:
            _add(errors, "manifest_missing", "No manifest.json found", artifact="manifest.json")
        return _report(root, errors, warnings, counts)
    try:
        manifest_text = manifest_path.read_bytes().decode("utf-8")
        manifest = json.loads(manifest_text)
        if not isinstance(manifest, dict):
            raise ValueError("top level must be a mapping")
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        _add(
            errors,
            "manifest_malformed",
            f"manifest.json cannot be parsed: {exc}",
            artifact="manifest.json",
        )
        return _report(root, errors, warnings, counts)
    _check_written_form("manifest.json", manifest_text, manifest, json_text, errors)

    run_id = manifest.get("run_id")
    schema_version = manifest.get("schema_version")
    if not isinstance(run_id, str) or not run_id:
        _add(errors, "manifest_identity_missing", "Manifest run_id is missing or invalid")
    if not isinstance(schema_version, str) or not schema_version:
        _add(
            errors,
            "manifest_identity_missing",
            "Manifest schema_version is missing or invalid",
        )
    if not isinstance(manifest.get("pageledger_version"), str):
        _add(
            warnings,
            "legacy_evidence_incomplete",
            "Manifest predates PageLedger generator-version recording",
            artifact="manifest.json",
        )

    manifest_identities = (
        _manifest_extractor_identities(manifest, errors)
        if manifest.get("execution_mode") != "dry_run"
        else []
    )

    declarations = manifest.get("artifacts")
    if not isinstance(declarations, dict):
        _add(errors, "artifact_declarations_missing", "Manifest artifacts must be a mapping")
        return _report(root, errors, warnings, counts)
    for key in sorted(REQUIRED_ARTIFACTS - declarations.keys()):
        _add(
            errors,
            "artifact_declaration_missing",
            f"Manifest does not declare {key}",
            artifact=key,
        )

    loaded: dict[str, Any] = {}
    paths: dict[str, Path] = {}
    absent: set[str] = set()
    for key, relative in declarations.items():
        if not isinstance(relative, str) or not relative:
            _add(
                errors,
                "artifact_path_invalid",
                f"Artifact path for {key} is not a non-empty string",
                artifact=key,
            )
            continue
        declared_path = Path(relative)
        if (
            not declared_path.is_absolute()
            and ".." not in declared_path.parts
            and _has_symlink_component(root, relative)
        ):
            _add(
                errors,
                "artifact_path_invalid",
                f"Artifact path must not be a symbolic link: {relative}",
                artifact=relative,
            )
            continue
        path = _safe_resolve(root / relative)
        if path is None:
            _add(
                errors,
                "artifact_path_invalid",
                f"Artifact path cannot be resolved safely: {relative}",
                artifact=relative,
            )
            continue
        if path != root and root not in path.parents:
            _add(
                errors,
                "artifact_path_invalid",
                f"Artifact path escapes the run directory: {relative}",
                artifact=relative,
            )
            continue
        if declared_path.is_absolute() or ".." in declared_path.parts:
            _add(
                errors,
                "artifact_path_invalid",
                f"Artifact path must be a relative path without parent traversal: {relative}",
                artifact=relative,
            )
            continue
        paths[key] = path
        expects_directory = key in {"raw_dir", "normalized_dir"}
        if expects_directory and not path.exists() and not path.is_symlink():
            # Git and some archive tools drop empty directories. Every raw file is named
            # by provenance; normalized files are not, so they are checked after the loop.
            absent.add(key)
            continue
        exists = path.is_dir() if expects_directory else path.is_file()
        if not exists:
            _add(
                errors,
                "replay_artifact_missing" if key == "replay" else "artifact_missing",
                (
                    f"Manifest-declared replay artifact is missing: {relative}"
                    if key == "replay"
                    else f"Manifest-declared artifact is missing: {relative}"
                ),
                artifact=relative,
            )
            continue
        if key == "rerun_manifest" and not check_rerun_manifest:
            continue
        try:
            loaded[key] = _load_artifact(key, path)
            if key in _WRITTEN_FORMS:
                _check_written_form(
                    relative,
                    path.read_bytes().decode("utf-8"),
                    loaded[key],
                    _WRITTEN_FORMS[key],
                    errors,
                )
        except (OSError, UnicodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
            _add(
                errors,
                "replay_artifact_malformed" if key == "replay" else "artifact_malformed",
                (
                    f"Replay artifact cannot be parsed: {exc}"
                    if key == "replay"
                    else f"Artifact cannot be parsed: {exc}"
                ),
                artifact=relative,
            )
        except Exception as exc:
            if key != "replay":
                raise
            _add(
                errors,
                "replay_artifact_malformed",
                f"Replay artifact cannot be loaded: {exc}",
                artifact=relative,
            )

    _check_artifact_hashes(manifest, loaded.get("route_map"), declarations, paths, errors)

    snapshot = loaded.get("config_snapshot")
    if "normalized_dir" in absent and (
        not isinstance(snapshot, dict)
        or snapshot.get("schema") is not None
        or manifest.get("alignment") is not None
    ):
        # Only a run with no schema can never have written a normalized page.
        _add(
            errors,
            "artifact_missing",
            f"Manifest-declared artifact is missing: {declarations['normalized_dir']}",
            artifact=declarations["normalized_dir"],
        )
    manifest_config = manifest.get("config")
    if not isinstance(manifest_config, dict):
        manifest_config = {}
        _add(errors, "manifest_structure_invalid", "Manifest config must be a mapping")
    manifest_inputs = manifest.get("inputs")
    if not isinstance(manifest_inputs, list):
        manifest_inputs = []
        _add(errors, "manifest_structure_invalid", "Manifest inputs must be a list")
    for entry in manifest_inputs:
        if isinstance(entry, dict) and "kind" in entry:
            _check_image_input(entry, errors)
        if isinstance(entry, dict):
            _check_spread_input(entry, errors)
    summary = manifest.get("summary")
    if not isinstance(summary, dict):
        summary = {}
        _add(errors, "manifest_structure_invalid", "Manifest summary must be a mapping")

    config = loaded.get("config_snapshot")
    config_path = paths.get("config_snapshot")
    if config_path is not None and config_path.is_file():
        expected_hash = manifest_config.get("sha256")
        actual_hash = _sha256(config_path)
        if not isinstance(expected_hash, str) or expected_hash != actual_hash:
            _add(
                errors,
                "config_hash_mismatch",
                "Config snapshot SHA-256 does not match the manifest",
                artifact=config_path.name,
                expected=expected_hash,
                actual=actual_hash,
            )
    if isinstance(config, dict) and config.get("schema_version") not in {
        None,
        schema_version,
    }:
        _add(
            errors,
            "schema_version_mismatch",
            "Config snapshot schema_version does not match the manifest",
            artifact=paths["config_snapshot"].name,
        )

    alignment = manifest.get("alignment")
    if alignment is not None:
        if not isinstance(alignment, dict):
            _add(
                errors,
                "manifest_structure_invalid",
                "Manifest alignment must be a mapping",
                artifact="manifest.json",
            )
        else:
            schema_source = alignment.get("schema_source")
            expected_schema_hash = alignment.get("schema_sha256")
            required_alignment_fields = (
                "aligned_at",
                "schema_source",
                "schema_sha256",
                "pageledger_version",
            )
            if any(
                not isinstance(alignment.get(field), str) or not alignment.get(field)
                for field in required_alignment_fields
            ):
                _add(
                    errors,
                    "manifest_structure_invalid",
                    "Manifest alignment fields must be non-empty strings",
                    artifact="manifest.json",
                )
            else:
                assert isinstance(schema_source, str)
                assert isinstance(expected_schema_hash, str)
                if schema_source == "config_snapshot":
                    if config_path is not None and config_path.is_file():
                        actual_schema_hash = _sha256(config_path)
                        if actual_schema_hash != expected_schema_hash:
                            _add(
                                errors,
                                "alignment_schema_hash_mismatch",
                                "Alignment schema hash differs from config-snapshot.yml",
                                artifact=config_path.name,
                                expected=expected_schema_hash,
                                actual=actual_schema_hash,
                            )
                else:
                    declared_snapshot = root / "align-schema-snapshot.yml"
                    alignment_snapshot = _safe_resolve(declared_snapshot)
                    if declared_snapshot.is_symlink():
                        _add(
                            errors,
                            "alignment_schema_snapshot_invalid",
                            "External alignment schema snapshot must not be a symbolic link",
                            artifact=declared_snapshot.name,
                        )
                    elif alignment_snapshot is None:
                        _add(
                            errors,
                            "alignment_schema_snapshot_invalid",
                            "External alignment schema snapshot cannot be resolved safely",
                            artifact=declared_snapshot.name,
                        )
                    elif alignment_snapshot != root and root not in alignment_snapshot.parents:
                        _add(
                            errors,
                            "alignment_schema_snapshot_invalid",
                            "External alignment schema snapshot resolves outside the run directory",
                            artifact=declared_snapshot.name,
                        )
                    elif not alignment_snapshot.is_file():
                        _add(
                            errors,
                            "alignment_schema_snapshot_missing",
                            "External alignment schema snapshot is missing",
                            artifact=declared_snapshot.name,
                        )
                    else:
                        actual_schema_hash = _sha256(alignment_snapshot)
                        if actual_schema_hash != expected_schema_hash:
                            _add(
                                errors,
                                "alignment_schema_hash_mismatch",
                                "Alignment schema hash differs from align-schema-snapshot.yml",
                                artifact=declared_snapshot.name,
                                expected=expected_schema_hash,
                                actual=actual_schema_hash,
                            )

    route = loaded.get("route_map")
    route_pages: dict[str, dict[str, Any]] = {}
    route_sources: list[Any] = []
    if isinstance(route, dict):
        _check_identity(route, run_id, schema_version, errors, paths["route_map"].name)
        if manifest.get("pageledger_version") != route.get("pageledger_version"):
            _add(
                errors,
                "version_mismatch",
                "manifest.json and route-map.yml record different PageLedger versions",
                artifact="manifest.json",
                manifest=manifest.get("pageledger_version"),
                route_map=route.get("pageledger_version"),
            )
        documents = route.get("documents")
        if not isinstance(documents, list):
            _add(errors, "artifact_structure_invalid", "Route documents must be a list")
        else:
            for document_index, document in enumerate(documents):
                route_sources.append(document.get("source") if isinstance(document, dict) else None)
                if not isinstance(document, dict) or not isinstance(document.get("pages"), list):
                    _add(errors, "artifact_structure_invalid", "Route document is malformed")
                    continue
                source = document.get("source")
                manifest_input = (
                    manifest_inputs[document_index]
                    if document_index < len(manifest_inputs)
                    else None
                )
                source_sha256 = (
                    manifest_input.get("sha256") if isinstance(manifest_input, dict) else None
                )
                if (
                    document.get("source_sha256") is not None
                    and document.get("source_sha256") != source_sha256
                ):
                    _add(
                        errors,
                        "source_identity_mismatch",
                        "Route document source hash differs from the manifest input",
                        artifact=paths["route_map"].name,
                    )
                if (
                    document.get("page_count") is not None
                    and isinstance(manifest_input, dict)
                    and document.get("page_count") != manifest_input.get("page_count")
                ):
                    _add(
                        errors,
                        "route_page_count_mismatch",
                        "Route document page_count differs from the manifest input",
                        artifact=paths["route_map"].name,
                    )
                for page in document["pages"]:
                    counts["routed_pages"] += 1
                    if (
                        not isinstance(page, dict)
                        or not isinstance(page.get("page_id"), str)
                        or not isinstance(page.get("action"), str)
                    ):
                        _add(errors, "artifact_structure_invalid", "Route page is malformed")
                        continue
                    page_id = page["page_id"]
                    if page_id in route_pages:
                        _add(
                            errors,
                            "duplicate_route_page_id",
                            f"Route page_id appears more than once: {page_id}",
                            page_id=page_id,
                        )
                        continue
                    route_pages[page_id] = {
                        "page_number": page.get("page_number"),
                        "source": source,
                        "source_sha256": source_sha256,
                        "input": manifest_input if isinstance(manifest_input, dict) else None,
                        "type": page.get("type"),
                        "action": page.get("action"),
                        "confidence": page.get("confidence"),
                    }
                _check_spread_route(manifest_input, document["pages"], errors)
            if len(documents) != len(manifest_inputs):
                _add(
                    errors,
                    "source_identity_mismatch",
                    f"manifest.json lists {len(manifest_inputs)} inputs, but route-map.yml "
                    f"routes {len(documents)} documents",
                    artifact="manifest.json",
                )
    if summary.get("pages_total") != counts["routed_pages"]:
        _add(
            errors,
            "route_page_count_mismatch",
            "Route page count does not match manifest.summary.pages_total",
            expected=summary.get("pages_total"),
            actual=counts["routed_pages"],
        )

    routed_review_count = sum(page.get("action") == "review" for page in route_pages.values())
    skipped_page_count = sum(page.get("action") == "skip" for page in route_pages.values())
    if "pages_routed_review" not in summary:
        _add(
            warnings,
            "legacy_evidence_incomplete",
            "Manifest predates pages_routed_review accounting",
        )
    elif summary.get("pages_routed_review") != routed_review_count:
        _add(
            errors,
            "routed_review_count_mismatch",
            "Review-route count does not match manifest.summary.pages_routed_review",
            expected=summary.get("pages_routed_review"),
            actual=routed_review_count,
        )
    if summary.get("pages_skipped") != skipped_page_count:
        _add(
            errors,
            "skipped_page_count_mismatch",
            "Skip-route count does not match manifest.summary.pages_skipped",
            expected=summary.get("pages_skipped"),
            actual=skipped_page_count,
        )
    if "pages_routed_review" in summary:
        accounting_values = {
            "pages_total": summary.get("pages_total"),
            "pages_extracted": summary.get("pages_extracted"),
            "pages_failed": summary.get("pages_failed", 0),
            "pages_not_attempted": summary.get("pages_not_attempted", 0),
            "pages_skipped": summary.get("pages_skipped"),
            "pages_routed_review": summary.get("pages_routed_review"),
        }
        if all(
            isinstance(value, int) and not isinstance(value, bool)
            for value in accounting_values.values()
        ):
            accounted = sum(
                value for key, value in accounting_values.items() if key != "pages_total"
            )
            if accounting_values["pages_total"] != accounted:
                _add(
                    errors,
                    "page_accounting_mismatch",
                    "Manifest page buckets do not sum to pages_total",
                    expected=accounting_values["pages_total"],
                    actual=accounted,
                )
        if routed_review_count and manifest.get("status") == "completed":
            _add(
                errors,
                "run_status_mismatch",
                "A run with review-only routes cannot have completed status",
                expected="partial",
                actual="completed",
            )

    if check_external_sources:
        _check_external_sources(manifest_inputs, route_sources, warnings)

    provenance_entries = loaded.get("provenance")
    quality_entries = loaded.get("quality")
    provenance = _index_pages(provenance_entries, "provenance.jsonl", errors)
    quality = _index_pages(quality_entries, "quality.jsonl", errors)
    _check_provenance_extractor_membership(provenance, manifest_identities, errors)
    counts["extracted_pages"] = len(provenance)
    counts["quality_pages"] = len(quality)
    if set(provenance) != set(quality):
        _add(
            errors,
            "page_identity_mismatch",
            "Provenance and quality page identities differ",
            provenance_only=sorted(set(provenance) - set(quality)),
            quality_only=sorted(set(quality) - set(provenance)),
        )
    _check_recovery_records(root, manifest, route_pages, provenance, quality, errors)

    # Every run that records its PageLedger version records each page's source and route.
    versioned = isinstance(manifest.get("pageledger_version"), str)
    raw_references: set[Path] = set()
    verified_raw: dict[str, Path] = {}
    for page_id, entry in provenance.items():
        _check_identity(entry, run_id, schema_version, errors, "provenance.jsonl", page_id)
        route_page = route_pages.get(page_id)
        if route_page is None:
            _add(
                errors,
                "unknown_page_reference",
                f"Provenance references unrouted page {page_id}",
                page_id=page_id,
            )
        elif route_page.get("action") in {"review", "skip"}:
            _add(
                errors,
                "route_evidence_mismatch",
                f"Provenance exists for non-extraction route {page_id}",
                page_id=page_id,
            )
        source = entry.get("source")
        if not isinstance(source, dict) or not isinstance(source.get("sha256"), str):
            _add(
                errors if versioned else warnings,
                "source_identity_missing" if versioned else "legacy_evidence_incomplete",
                f"provenance.jsonl lacks the source identity of {page_id}",
                artifact="provenance.jsonl",
                page_id=page_id,
            )
            if isinstance(source, dict) and route_page is not None and "page_number" in source:
                _check_page_number(
                    page_id,
                    source.get("page_number"),
                    route_page["page_number"],
                    errors,
                    "provenance.jsonl",
                )
        else:
            expected_source_hash = (
                route_page.get("source_sha256") if route_page is not None else None
            )
            route_input = route_page.get("input") if route_page is not None else None
            if (
                isinstance(route_input, dict)
                and isinstance(route_input.get("spread_split"), dict)
                and isinstance(route_input.get("carrier"), dict)
            ):
                expected_source_hash = route_input["carrier"].get("sha256")
            if isinstance(expected_source_hash, str) and source["sha256"] != expected_source_hash:
                _add(
                    errors,
                    "source_identity_mismatch",
                    f"Provenance source hash differs from the routed source for {page_id}",
                    page_id=page_id,
                )
            if route_page is not None:
                _check_page_number(
                    page_id,
                    source.get("page_number"),
                    route_page["page_number"],
                    errors,
                    "provenance.jsonl",
                )
                _check_page_image(page_id, source, route_page.get("input"), errors)
                _check_page_spread(page_id, source, route_page.get("input"), errors)
        evidence = entry.get("input_evidence")
        if evidence is not None:
            from .image_evidence import validate_input_evidence

            try:
                validate_input_evidence(
                    evidence,
                    root=root,
                    source_sha256=_read_hash(source, route_page),
                    page_number=source.get("page_number") if isinstance(source, dict) else None,
                    prompt_sha256=entry.get("extractor", {}).get("prompt_hash"),
                )
                if evidence["model"] != entry.get("extractor", {}).get("model"):
                    raise ValueError("Image evidence model differs from provenance")
            except (ValueError, TypeError, AttributeError) as exc:
                _add(errors, "input_evidence_invalid", str(exc), page_id=page_id)
        result = entry.get("result")
        recorded_route = entry.get("route")
        if versioned and not isinstance(recorded_route, dict):
            _add(
                errors,
                "route_evidence_mismatch",
                f"provenance.jsonl lacks the route of {page_id}",
                artifact="provenance.jsonl",
                page_id=page_id,
            )
        if isinstance(recorded_route, dict) and route_page is not None:
            expected_route = {
                "type": route_page["type"],
                "action": route_page["action"],
                "route_confidence": route_page["confidence"],
            }
            if recorded_route != expected_route:
                _add(
                    errors,
                    "route_evidence_mismatch",
                    f"Provenance route differs from route-map.yml for {page_id}",
                    page_id=page_id,
                )
        raw_name = result.get("raw_artifact") if isinstance(result, dict) else None
        if not isinstance(raw_name, str):
            _add(
                errors,
                "raw_artifact_reference_missing",
                f"Provenance lacks a raw artifact reference for {page_id}",
                page_id=page_id,
            )
            continue
        assert isinstance(result, dict)
        raw_path = _safe_resolve(root / raw_name)
        if raw_path is None:
            _add(
                errors,
                "raw_artifact_path_invalid",
                f"Raw artifact path cannot be resolved safely for {page_id}",
                page_id=page_id,
                artifact=raw_name,
            )
            continue
        if raw_path.stem != page_id:
            _add(
                errors,
                "page_identity_mismatch",
                f"Raw artifact filename does not match page_id {page_id}",
                page_id=page_id,
                artifact=raw_name,
            )
        raw_dir = paths.get("raw_dir")
        if raw_dir is None or not raw_dir.is_dir() or raw_path.parent != raw_dir:
            _add(
                errors,
                "raw_artifact_path_invalid",
                f"Raw artifact lacks a valid contained raw directory for {page_id}",
                page_id=page_id,
                artifact=raw_name,
            )
            continue
        raw_references.add(raw_path)
        if not raw_path.is_file():
            _add(
                errors,
                "raw_artifact_missing",
                f"Referenced raw artifact is missing for {page_id}",
                page_id=page_id,
                artifact=raw_name,
            )
        else:
            expected_raw_hash = result.get("raw_sha256")
            actual_raw_hash = _sha256(raw_path)
            if expected_raw_hash == actual_raw_hash:
                verified_raw[page_id] = raw_path
            if expected_raw_hash is None:
                _add(
                    errors,
                    "raw_artifact_hash_missing",
                    f"Provenance lacks a raw artifact hash for {page_id}",
                    page_id=page_id,
                )
            elif not isinstance(expected_raw_hash, str) or actual_raw_hash != expected_raw_hash:
                _add(
                    errors,
                    "raw_artifact_hash_mismatch",
                    f"Raw artifact SHA-256 differs from provenance for {page_id}",
                    page_id=page_id,
                    artifact=raw_name,
                )
            elif isinstance(evidence, dict) and evidence.get("kind") == "page_tiles":
                from .image_evidence import validate_tile_text

                try:
                    validate_tile_text(evidence, raw_path.read_text(encoding="utf-8"))
                except (ValueError, KeyError, TypeError, UnicodeError) as exc:
                    _add(errors, "input_evidence_invalid", str(exc), page_id=page_id)

    for page_id, entry in quality.items():
        _check_schema(entry, schema_version, errors, "quality.jsonl", page_id)
        route_page = route_pages.get(page_id)
        if route_page is None:
            _add(
                errors,
                "unknown_page_reference",
                f"Quality references unrouted page {page_id}",
                page_id=page_id,
            )
        else:
            _check_page_number(
                page_id,
                entry.get("page_number"),
                route_page["page_number"],
                errors,
                "quality.jsonl",
            )
        prov = provenance.get(page_id)
        extractor = prov.get("extractor") if isinstance(prov, dict) else None
        prov_adapter = extractor.get("adapter") if isinstance(extractor, dict) else None
        if prov is not None and entry.get("adapter") != prov_adapter:
            _add(
                errors,
                "adapter_identity_mismatch",
                f"Quality and provenance adapters differ for {page_id}",
                page_id=page_id,
            )
    counts["quality_warning_pages"] = sum(1 for entry in quality.values() if entry.get("warnings"))
    if summary.get("quality_warning_pages") != counts["quality_warning_pages"]:
        _add(
            errors,
            "quality_warning_count_mismatch",
            "Quality warning page count does not match the manifest",
            expected=summary.get("quality_warning_pages"),
            actual=counts["quality_warning_pages"],
        )

    raw_dir = paths.get("raw_dir")
    if raw_dir is not None and raw_dir.is_dir():
        raw_files: set[Path] = set()
        for candidate in raw_dir.rglob("*"):
            if candidate.is_symlink():
                _add(
                    errors,
                    "raw_artifact_path_invalid",
                    "Raw artifact inventory contains a symbolic link",
                    artifact=str(candidate.relative_to(root)),
                )
                continue
            if not candidate.is_file():
                continue
            if _stray(candidate, raw_dir, root, warnings):
                continue
            resolved = _safe_resolve(candidate)
            if resolved is None:
                _add(
                    errors,
                    "raw_artifact_path_invalid",
                    "Raw artifact inventory path cannot be resolved safely",
                    artifact=str(candidate.relative_to(root)),
                )
                continue
            if resolved != raw_dir and raw_dir not in resolved.parents:
                _add(
                    errors,
                    "raw_artifact_path_invalid",
                    "Raw artifact inventory resolves outside the declared raw directory",
                    artifact=str(candidate.relative_to(root)),
                )
                continue
            raw_files.add(resolved)
        counts["raw_artifacts"] = len(raw_files)
        for extra in sorted(raw_files - raw_references):
            _add(
                errors,
                "raw_artifact_unreferenced",
                f"Raw artifact has no provenance entry: {extra.name}",
                artifact=str(extra.relative_to(root)),
            )

    normalized = _check_normalized(
        paths.get("normalized_dir"),
        root,
        run_id,
        schema_version,
        summary,
        route_pages,
        provenance,
        errors,
        warnings,
        counts,
    )

    audit = loaded.get("audit")
    if isinstance(audit, dict):
        _check_identity(audit, run_id, schema_version, errors, paths["audit"].name)
        for queue_name in ("review_queue", "quarantine_queue"):
            queue = audit.get(queue_name)
            if not isinstance(queue, list):
                _add(errors, "artifact_structure_invalid", f"Audit {queue_name} must be a list")
                continue
            counts["audit_references"] += len(queue)
            _check_references(queue, route_pages, errors, f"audit.json:{queue_name}")
        quarantine_queue = audit.get("quarantine_queue")
        if isinstance(quarantine_queue, list):
            quarantined = {
                item.get("page_id")
                for item in quarantine_queue
                if isinstance(item, dict) and isinstance(item.get("page_id"), str)
            }
            if summary.get("pages_quarantined") != len(quarantined):
                _add(
                    errors,
                    "quarantine_count_mismatch",
                    "Manifest quarantine count differs from audit.json",
                    expected=summary.get("pages_quarantined"),
                    actual=len(quarantined),
                )
        audit_markdown = loaded.get("audit_md")
        if isinstance(audit_markdown, str):
            try:
                expected_audit_markdown = render_audit_markdown(audit)
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                _add(
                    errors,
                    "artifact_structure_invalid",
                    f"audit.json cannot be rendered safely: {exc}",
                    artifact=paths["audit"].name,
                )
            else:
                if audit_markdown != expected_audit_markdown:
                    _add(
                        errors,
                        "audit_render_mismatch",
                        "audit.md is not the current rendering of audit.json",
                        artifact=paths["audit_md"].name,
                    )

    if isinstance(config, dict) and isinstance(route, dict):
        _check_derived(
            root,
            manifest,
            config,
            route,
            audit if isinstance(audit, dict) else None,
            route_pages,
            provenance,
            quality,
            verified_raw,
            normalized,
            errors,
            warnings,
        )

    rerun = loaded.get("rerun_manifest")
    if isinstance(rerun, dict):
        _check_schema(rerun, schema_version, errors, paths["rerun_manifest"].name)
        if rerun.get("parent_run_id") != run_id:
            _add(
                errors,
                "run_id_mismatch",
                "Rerun manifest parent_run_id does not match the run manifest",
                artifact=paths["rerun_manifest"].name,
            )
        items = rerun.get("items")
        if not isinstance(items, list):
            _add(errors, "artifact_structure_invalid", "Rerun items must be a list")
        else:
            counts["rerun_references"] = len(items)
            _check_references(items, route_pages, errors, paths["rerun_manifest"].name)
        if isinstance(config, dict) and isinstance(route, dict) and isinstance(audit, dict):
            _check_rerun_plan(
                rerun,
                manifest,
                config,
                route,
                audit,
                quality,
                errors,
                warnings,
            )

    cost = loaded.get("cost")
    if isinstance(cost, dict):
        _check_identity(cost, run_id, schema_version, errors, paths["cost"].name)
        if isinstance(config, dict):
            _check_cost_derived(manifest, config, provenance, cost, errors, warnings)
        extracted = sum(
            entry.get("usage", {}).get("pages", 0)
            for entry in provenance.values()
            if isinstance(entry.get("usage"), dict) and isinstance(entry["usage"].get("pages"), int)
        )
        expected_pages = summary.get("pages_extracted")
        cost_pages = cost.get("pages_extracted")
        usage = cost.get("usage")
        usage_pages = usage.get("pages") if isinstance(usage, dict) else None
        if (
            expected_pages != extracted
            or cost_pages != extracted
            or (usage_pages is not None and usage_pages != extracted)
        ):
            _add(
                errors,
                "cost_page_count_mismatch",
                "Cost, provenance, and manifest extraction page totals differ",
                manifest=expected_pages,
                provenance=extracted,
                cost=cost_pages,
                usage=usage_pages,
            )

    log_entries = loaded.get("run_log")
    if isinstance(log_entries, list):
        _check_run_log(
            log_entries,
            manifest,
            config if isinstance(config, dict) else None,
            summary,
            route_pages,
            provenance,
            paths["run_log"].name,
            errors,
        )
        failed_page_ids = {
            entry.get("page_id")
            for entry in log_entries
            if isinstance(entry.get("status"), str)
            and entry["status"] in {"failed", "invalid_result"}
            and isinstance(entry.get("page_id"), str)
        }
        if "pages_failed" in summary and summary["pages_failed"] != len(failed_page_ids):
            _add(
                errors,
                "failed_page_count_mismatch",
                "Manifest failed-page count differs from run.log",
                expected=summary["pages_failed"],
                actual=len(failed_page_ids),
            )
        extraction_routes = {
            page_id
            for page_id, page in route_pages.items()
            if page.get("action") not in {"review", "skip"}
        }
        not_attempted = extraction_routes - set(provenance) - failed_page_ids
        if (
            manifest.get("execution_mode") != "dry_run"
            and "pages_not_attempted" in summary
            and summary["pages_not_attempted"] != len(not_attempted)
        ):
            _add(
                errors,
                "not_attempted_count_mismatch",
                "Manifest not-attempted count differs from route and log evidence",
                expected=summary["pages_not_attempted"],
                actual=len(not_attempted),
            )
    _check_evidence_inventory(
        root,
        provenance,
        log_entries if isinstance(log_entries, list) else [],
        errors,
        warnings,
    )
    _check_replay_linkage(manifest, declarations, loaded, provenance, manifest_identities, errors)

    return _report(root, errors, warnings, counts)


def _check_derived(
    root: Path,
    manifest: dict[str, Any],
    config: dict[str, Any],
    route: dict[str, Any],
    audit: dict[str, Any] | None,
    route_pages: dict[str, dict[str, Any]],
    provenance: dict[str, dict[str, Any]],
    quality: dict[str, dict[str, Any]],
    verified_raw: dict[str, Path],
    normalized: dict[str, dict[str, Any]],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Derive normalized pages, grades and audit queues again, as the run did, and compare.

    Each is derived from evidence bound elsewhere: a raw reading whose hash provenance
    records, the schema and policy in the hashed config snapshot, and the route map.
    """
    alignment = manifest.get("alignment")
    writer = (
        alignment.get("pageledger_version")
        if isinstance(alignment, dict)
        else manifest.get("pageledger_version")
    )
    written = _version(writer)

    def differs(since: tuple[int, ...], code: str, message: str, **details: Any) -> None:
        _differs(writer, since, errors, warnings, code, message, **details)

    try:
        configuration = PageLedgerConfig(
            schema_version=str(manifest.get("schema_version")), data=config
        )
        thresholds = configuration.grading_thresholds
        if isinstance(alignment, dict) and alignment.get("schema_source") != "config_snapshot":
            snapshot = _safe_resolve(root / "align-schema-snapshot.yml")
            if snapshot is None or snapshot.parent != root or not snapshot.is_file():
                return  # reported with the alignment schema hash check
            loaded = yaml.load(
                snapshot.read_text(encoding="utf-8"),
                Loader=_YAML_LOADER,
            )
            spec = load_schema_spec({"schema": loaded.get("schema", loaded)})
        else:
            spec = load_schema_spec(config)
    except (*_DERIVATION_ERRORS, OSError) as exc:
        _add(
            errors,
            "config_snapshot_invalid",
            f"The schema or grading in the run's config cannot be read: {exc}",
            artifact="config-snapshot.yml",
        )
        return

    normalized_name = "normalized"
    derived: dict[str, dict[str, Any]] = {}
    for page_id, raw_path in verified_raw.items():
        result = provenance[page_id].get("result")
        route_page = route_pages.get(page_id)
        if (
            spec is None
            or route_page is None
            or not isinstance(result, dict)
            or not isinstance(result.get("format"), str)
            or result["format"] not in ALIGNABLE_FORMATS
        ):
            continue
        raw_name = str(raw_path.relative_to(root))
        target = f"{normalized_name}/{page_id}.json"
        try:
            page = align_page(
                raw_path.read_text(encoding="utf-8"),
                result["format"],
                spec,
                page={"page_id": page_id, "page_number": route_page["page_number"]},
                run_id=cast(str, manifest.get("run_id")),
                schema_version=cast(str, manifest.get("schema_version")),
                raw_artifact=result["raw_artifact"],
            )
        except (*_DERIVATION_ERRORS, OSError) as exc:
            differs(
                _NORMALIZED_RULES_SINCE,
                "normalized_evidence_mismatch",
                f"{raw_name} cannot be aligned to the run's schema: {exc}",
                artifact=raw_name,
                page_id=page_id,
            )
            continue
        if page is None:
            continue
        derived[page_id] = page
        if page_id not in normalized:
            differs(
                _NORMALIZED_RULES_SINCE,
                "normalized_artifact_missing",
                f"{target} is missing; aligning {raw_name} to the run's schema gives it",
                artifact=target,
                page_id=page_id,
            )
        elif not _same_json(normalized[page_id], page):
            differs(
                _NORMALIZED_RULES_SINCE,
                "normalized_evidence_mismatch",
                f"{target} is not what aligning {raw_name} to the run's schema gives",
                artifact=target,
                page_id=page_id,
            )
    for page_id in sorted(normalized.keys() - derived.keys()):
        if page_id in verified_raw:
            differs(
                _NORMALIZED_RULES_SINCE,
                "normalized_evidence_mismatch",
                f"{normalized_name}/{page_id}.json exists, but the run's schema does not "
                f"align that page's reading",
                artifact=f"{normalized_name}/{page_id}.json",
                page_id=page_id,
            )
    # Grades and queues follow the normalized pages the run's own rules give.
    strict_alignment = written is None or written >= _NORMALIZED_RULES_SINCE
    alignments = derived if strict_alignment else {**derived, **normalized}

    repeated_keys_raw: dict[str, str] = {}
    repeated_keys_structured: dict[str, str] = {}
    for page_id, raw_file in verified_raw.items():
        prov_entry = provenance.get(page_id)
        prov_result = prov_entry.get("result") if isinstance(prov_entry, dict) else None
        raw_format = prov_result.get("format") if isinstance(prov_result, dict) else None
        try:
            raw_text = raw_file.read_bytes().decode("utf-8")
        except (OSError, UnicodeError):
            continue
        candidates = _quality_candidates(raw_text, raw_format)
        raw_key = repeated_text_key(candidates[0])
        if raw_key is not None:
            repeated_keys_raw[page_id] = raw_key
        structured_key = repeated_text_key(candidates[-1])
        if structured_key is not None:
            repeated_keys_structured[page_id] = structured_key
    raw_key_counts = Counter(repeated_keys_raw.values())
    structured_key_counts = Counter(repeated_keys_structured.values())
    repeated_pages_raw = {
        page_id
        for page_id, key in repeated_keys_raw.items()
        if raw_key_counts[key] >= _REPEATED_TEXT_MIN_PAGES
    }
    repeated_pages_structured = {
        page_id
        for page_id, key in repeated_keys_structured.items()
        if structured_key_counts[key] >= _REPEATED_TEXT_MIN_PAGES
    }

    run_writer = manifest.get("pageledger_version")
    for page_id, entry in quality.items():
        prov = provenance.get(page_id)
        result = prov.get("result") if isinstance(prov, dict) else None
        if isinstance(result, dict):
            adapter_warnings = result.get("warnings")
            recorded_warnings = entry.get("warnings")
            if not _same_json(entry.get("confidence"), result.get("confidence")) or not (
                isinstance(adapter_warnings, list)
                and isinstance(recorded_warnings, list)
                and all(warning in recorded_warnings for warning in adapter_warnings)
            ):
                differs(
                    _GRADE_RULES_SINCE,
                    "quality_evidence_mismatch",
                    f"quality.jsonl gives {page_id} a confidence or warnings other than "
                    f"its engine reported in provenance.jsonl",
                    artifact="quality.jsonl",
                    page_id=page_id,
                )
        verified_path = verified_raw.get(page_id)
        if verified_path is not None:
            _check_quality_from_raw(
                page_id,
                entry,
                prov if isinstance(prov, dict) else None,
                verified_path,
                manifest,
                configuration,
                page_id in repeated_pages_raw,
                page_id in repeated_pages_structured,
                run_writer,
                errors,
                warnings,
            )
        if "grade" not in entry:
            continue
        try:
            expected = grade_page(
                entry,
                alignments.get(page_id),
                thresholds,
                quality_floors=spec.quality if spec is not None else None,
            )
        except _DERIVATION_ERRORS as exc:
            differs(
                _GRADE_RULES_SINCE,
                "grade_evidence_mismatch",
                f"The grade of {page_id} in quality.jsonl cannot be derived: {exc}",
                artifact="quality.jsonl",
                page_id=page_id,
            )
            continue
        if any(not _same_json(entry.get(key), value) for key, value in expected.items()):
            differs(
                _GRADE_RULES_SINCE,
                "grade_evidence_mismatch",
                f"quality.jsonl grades {page_id} {entry.get('grade')}, but its signals "
                f"give {expected['grade']}",
                artifact="quality.jsonl",
                page_id=page_id,
                expected=expected["grade"],
                actual=entry.get("grade"),
            )

    if audit is None or not all(
        isinstance(audit.get(name), list) for name in ("review_queue", "quarantine_queue")
    ):
        return
    if any("grade" not in entry for entry in quality.values()):
        return
    routes = {
        page["page_id"]: page
        for document in route.get("documents") or []
        if isinstance(document, dict) and isinstance(document.get("pages"), list)
        for page in document["pages"]
        if isinstance(page, dict) and isinstance(page.get("page_id"), str)
    }
    try:
        review, quarantine = rebuild_policy_queues(
            config=configuration,
            quality_entries=list(quality.values()),
            alignments=alignments,
            routes=routes,
            review_queue=audit["review_queue"],
            quarantine_queue=audit["quarantine_queue"],
            generative_pages=generative_page_ids(list(provenance.values())),
        )
    except _DERIVATION_ERRORS as exc:
        differs(
            _QUEUE_RULES_SINCE,
            "audit_queue_mismatch",
            f"audit.json's queues cannot be derived: {exc}",
            artifact="audit.json",
        )
        return
    for name, queue in (("review_queue", review), ("quarantine_queue", quarantine)):
        if not _same_json(audit[name], queue):
            differs(
                _QUEUE_RULES_SINCE,
                "audit_queue_mismatch",
                f"audit.json's {name} is not the one the route map, the grades in "
                f"quality.jsonl and the config give",
                artifact="audit.json",
            )


def _same_json(left: Any, right: Any) -> bool:
    """Compare two JSON-compatible values by canonical JSON encoding.

    Unlike Python ``==``, this distinguishes ``True``/``1``/``1.0`` and
    ``False``/``0``/``0.0``/``-0.0``.
    """
    try:
        return json_text(left) == json_text(right)
    except (TypeError, ValueError, RecursionError):
        return False


def _has_symlink_component(root: Path, relative: str) -> bool:
    """True when ``relative`` (contained under ``root``) traverses or names a symlink."""
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        return False
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _check_run_log(
    log_entries: list[Any],
    manifest: dict[str, Any],
    config: dict[str, Any] | None,
    summary: dict[str, Any],
    route_pages: dict[str, dict[str, Any]],
    provenance: dict[str, dict[str, Any]],
    artifact: str,
    errors: list[dict[str, Any]],
) -> None:
    """Check run.log entry identities, statuses, ordering, uniqueness and summary coherence."""
    run_id = manifest.get("run_id")
    schema_version = manifest.get("schema_version")
    execution_mode = manifest.get("execution_mode")
    expected_summary_status = "dry_run_complete" if execution_mode == "dry_run" else "run_complete"
    max_retries = 0
    if isinstance(config, dict):
        try:
            max_retries = PageLedgerConfig(
                schema_version=str(schema_version), data=config
            ).max_retries
        except _DERIVATION_ERRORS:
            max_retries = 0

    summary_lines: list[tuple[int, dict[str, Any]]] = []
    aligned_lines: list[tuple[int, dict[str, Any]]] = []
    page_entries_seen = False
    aligned_seen = False
    extracted_pages: set[str] = set()
    failed_pages: set[str] = set()
    retry_attempts: dict[str, int] = {}
    budget_exceeded_count = 0

    for line_number, entry in enumerate(log_entries, start=1):
        _check_identity(
            entry,
            run_id,
            schema_version,
            errors,
            artifact,
            line_number=line_number,
        )
        status = entry.get("status")
        if not isinstance(status, str) or status not in _RUN_LOG_STATUSES:
            _add(
                errors,
                "artifact_structure_invalid",
                "Run log status must be a known PageLedger status string",
                artifact=artifact,
                line_number=line_number,
            )
            continue
        if aligned_seen and status != "aligned":
            _add(
                errors,
                "run_log_mismatch",
                f"Run log contains {status!r} after an aligned entry",
                artifact=artifact,
                line_number=line_number,
            )
        if status in _SUMMARY_LOG_STATUSES:
            summary_lines.append((line_number, entry))
            if status != expected_summary_status or entry.get("execution_mode") != execution_mode:
                _add(
                    errors,
                    "run_log_mismatch",
                    f"Run log summary status {status!r} does not match execution_mode "
                    f"{execution_mode!r}",
                    artifact=artifact,
                    line_number=line_number,
                )
            required_counts = ["pages_total", "pages_extracted", "pages_skipped"]
            if "pages_routed_review" in summary:
                required_counts.append("pages_routed_review")
            for field in required_counts:
                if field not in entry or not _same_json(entry[field], summary.get(field)):
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log summary {field} is missing or differs from manifest.summary",
                        artifact=artifact,
                        line_number=line_number,
                        expected=summary.get(field),
                        actual=entry.get(field),
                    )
        elif status == "aligned":
            aligned_seen = True
            aligned_lines.append((line_number, entry))
            alignment = manifest.get("alignment")
            if not isinstance(alignment, dict):
                _add(
                    errors,
                    "run_log_mismatch",
                    "Run log records alignment, but manifest.json has no alignment metadata",
                    artifact=artifact,
                    line_number=line_number,
                )
            elif (
                set(entry) != _ALIGNED_LOG_KEYS
                or entry.get("level") != "INFO"
                or not isinstance(entry.get("timestamp"), str)
                or not entry["timestamp"]
            ):
                _add(
                    errors,
                    "run_log_mismatch",
                    "Run log aligned entry is malformed",
                    artifact=artifact,
                    line_number=line_number,
                )
        elif status in _PAGE_LOG_STATUSES:
            page_entries_seen = True
            page_id = entry.get("page_id")
            if not isinstance(page_id, str) or page_id not in route_pages:
                _add(
                    errors,
                    "unknown_page_reference",
                    f"Run log {status} entry references unknown page {page_id!r}",
                    artifact=artifact,
                    line_number=line_number,
                )
                continue
            if budget_exceeded_count > 0:
                _add(
                    errors,
                    "run_log_duplicate" if status == "budget_exceeded" else "run_log_mismatch",
                    f"Run log records {status!r} after budget_exceeded",
                    artifact=artifact,
                    line_number=line_number,
                    page_id=page_id,
                )
                if status == "budget_exceeded":
                    budget_exceeded_count += 1
                continue
            if status == "retry":
                attempt = entry.get("attempt")
                entry_max_retries = entry.get("max_retries")
                prev_attempt = retry_attempts.get(page_id, 0)
                if page_id in extracted_pages or page_id in failed_pages:
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log records retry after terminal outcome for {page_id}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                elif (
                    type(attempt) is not int
                    or not 1 <= attempt <= max_retries
                    or attempt <= prev_attempt
                ):
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log retry attempt {attempt!r} for {page_id} is invalid for "
                        f"max_retries={max_retries}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                elif entry_max_retries is not None and (
                    type(entry_max_retries) is not int or entry_max_retries != max_retries
                ):
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log retry max_retries differs from config for {page_id}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                else:
                    retry_attempts[page_id] = attempt
            elif status == "extracted":
                if page_id in extracted_pages:
                    _add(
                        errors,
                        "run_log_duplicate",
                        f"Run log records extracted more than once for {page_id}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                elif page_id not in provenance:
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log records extracted for {page_id}, which has no provenance entry",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                elif (
                    page_id in retry_attempts
                    and "attempt" in entry
                    and (
                        type(entry["attempt"]) is not int
                        or entry["attempt"] <= retry_attempts[page_id]
                    )
                ):
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log extracted attempt does not advance past retries for {page_id}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                extracted_pages.add(page_id)
            elif status in {"failed", "invalid_result"}:
                if page_id in failed_pages:
                    _add(
                        errors,
                        "run_log_duplicate",
                        f"Run log records failure more than once for {page_id}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                elif page_id in provenance:
                    _add(
                        errors,
                        "run_log_mismatch",
                        f"Run log records failure for extracted page {page_id}",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )
                failed_pages.add(page_id)
            elif status == "budget_exceeded":
                budget_exceeded_count += 1
                if budget_exceeded_count > 1:
                    _add(
                        errors,
                        "run_log_duplicate",
                        "Run log records more than one budget_exceeded entry",
                        artifact=artifact,
                        line_number=line_number,
                        page_id=page_id,
                    )

    if len(summary_lines) > 1:
        for line_number, _ in summary_lines[1:]:
            _add(
                errors,
                "run_log_duplicate",
                "Run log contains more than one run summary entry",
                artifact=artifact,
                line_number=line_number,
            )
    if summary_lines and (page_entries_seen or provenance):
        for line_number, _ in summary_lines:
            _add(
                errors,
                "run_log_mismatch",
                "Run log contains a summary entry alongside extracted pages or per-page entries",
                artifact=artifact,
                line_number=line_number,
            )
    if aligned_lines:
        alignment = manifest.get("alignment")
        if manifest.get("artifact_sha256") is None and len(aligned_lines) > 1:
            for line_number, _ in aligned_lines[1:]:
                _add(
                    errors,
                    "run_log_duplicate",
                    "Run log contains duplicate aligned entries",
                    artifact=artifact,
                    line_number=line_number,
                )
        if isinstance(alignment, dict):
            expected_at = alignment.get("aligned_at")
            last_line, last_entry = aligned_lines[-1]
            if isinstance(expected_at, str) and last_entry.get("timestamp") != expected_at:
                _add(
                    errors,
                    "run_log_mismatch",
                    "Last aligned entry in run.log does not match manifest.alignment.aligned_at",
                    artifact=artifact,
                    line_number=last_line,
                )


def _quality_candidates(raw_text: str, raw_format: Any) -> list[str]:
    """Candidate quality texts runner.py could have measured for ``raw_text``.

    A ``format="json"`` adapter may return either a string (written and measured
    verbatim) or a structured dict/list (written via ``json.dumps(...,
    ensure_ascii=False, allow_nan=False)`` and measured with ``sort_keys=True``).
    """
    candidates = [raw_text]
    if raw_format == "json":
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            return candidates
        if not isinstance(parsed, str):
            try:
                written = json.dumps(parsed, ensure_ascii=False, allow_nan=False)
                sorted_text = _quality_text(parsed)
            except (TypeError, ValueError):
                return candidates
            if raw_text == written and sorted_text != raw_text:
                candidates.append(sorted_text)
    return candidates


def _check_quality_from_raw(
    page_id: str,
    entry: dict[str, Any],
    prov: dict[str, Any] | None,
    raw_path: Path,
    manifest: dict[str, Any],
    configuration: PageLedgerConfig,
    is_repeated_raw: bool,
    is_repeated_structured: bool,
    run_writer: Any,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Derive text-bound quality metrics and warnings from the verified raw reading."""
    result = prov.get("result") if isinstance(prov, dict) else None
    extractor = prov.get("extractor") if isinstance(prov, dict) else None
    run_written = _version(run_writer)

    # Required quality-line schema fields must be present with expected container types.
    if (
        "text_quality" not in entry
        or not isinstance(entry["text_quality"], dict)
        or "embedded_text_comparison" not in entry
        or (
            entry["embedded_text_comparison"] is not None
            and not isinstance(entry["embedded_text_comparison"], dict)
        )
        or not isinstance(entry.get("warnings"), list)
        or not all(isinstance(item, str) for item in entry["warnings"])
    ):
        _add(
            errors,
            "quality_evidence_mismatch",
            f"quality.jsonl for {page_id} is missing required schema fields or has wrong types",
            artifact="quality.jsonl",
            page_id=page_id,
        )
        return
    if (run_written is None or run_written >= _QUALITY_INTEGRITY_SINCE) and (
        "output_integrity" not in entry or not isinstance(entry["output_integrity"], dict)
    ):
        _add(
            errors,
            "quality_evidence_mismatch",
            f"quality.jsonl for {page_id} is missing output_integrity",
            artifact="quality.jsonl",
            page_id=page_id,
        )
        return

    try:
        raw_text = raw_path.read_bytes().decode("utf-8")
        raw_format = result.get("format") if isinstance(result, dict) else None
        candidates = _quality_candidates(raw_text, raw_format)
        is_runner_json_object = False
        if raw_format == "json":
            try:
                parsed_json = json.loads(raw_text)
                is_runner_json_object = not isinstance(parsed_json, str) and (
                    raw_text == json.dumps(parsed_json, ensure_ascii=False, allow_nan=False)
                )
            except (TypeError, ValueError):
                is_runner_json_object = False
        candidate_pairs: list[tuple[str, bool]] = [(candidates[0], is_repeated_raw)]
        if len(candidates) > 1:
            candidate_pairs.append((candidates[1], is_repeated_structured))
        elif is_runner_json_object and is_repeated_structured != is_repeated_raw:
            candidate_pairs.append((candidates[0], is_repeated_structured))
    except (*_DERIVATION_ERRORS, OSError) as exc:
        _add(
            errors,
            "quality_evidence_mismatch",
            f"Quality metrics for {page_id} cannot be derived from its raw reading: {exc}",
            artifact="quality.jsonl",
            page_id=page_id,
        )
        return

    adapter_warnings = (
        list(result["warnings"])
        if isinstance(result, dict) and isinstance(result.get("warnings"), list)
        else []
    )
    raw_capabilities = extractor.get("capabilities") if isinstance(extractor, dict) else None
    capabilities: list[Any] = raw_capabilities if isinstance(raw_capabilities, list) else []
    is_rerun = manifest.get("parent_run_id") is not None
    recorded_tq = entry["text_quality"]
    recorded_oi = entry.get("output_integrity")
    embedded = entry["embedded_text_comparison"]
    recorded_warnings = entry["warnings"]

    best_issues: list[tuple[bool, tuple[int, ...], str, dict[str, Any]]] | None = None
    for text, is_repeated in candidate_pairs:
        issues: list[tuple[bool, tuple[int, ...], str, dict[str, Any]]] = []
        try:
            character_count = len(text)
            tokens = _alphabetic_tokens(text)
            token_lengths = [len(token) for token in tokens]
            word_count = len(token_lengths)
            expected_tq = _text_quality_metrics(
                text,
                character_count=character_count,
                token_lengths=token_lengths,
            )
            expected_tq.update(_content_coverage_metrics(text, tokens))
            repetition_metrics, repetition_warnings = _repetition_evidence(text)
            expected_tq.update(repetition_metrics)

            parent_quality = None
            if is_rerun and isinstance(recorded_oi, dict):
                parent_cc = recorded_oi.get("parent_character_count")
                if (
                    isinstance(parent_cc, int)
                    and not isinstance(parent_cc, bool)
                    and parent_cc >= 0
                ):
                    parent_quality = {"character_count": parent_cc}
            expected_oi, integrity_warnings = _output_integrity(text, parent_quality)

            expected_warnings: list[str] = list(adapter_warnings)
            if not any(character.isalnum() for character in text):
                expected_warnings.append("empty_text")
            elif character_count < 10:
                expected_warnings.append("short_text")
            shape_warnings = _text_quality_warnings(expected_tq, text) + _misread_warnings(text)
            if raw_format in ALIGNABLE_FORMATS:
                shape_warnings = [w for w in shape_warnings if w not in _PROSE_ONLY_WARNINGS]
            expected_warnings.extend(shape_warnings)
            expected_warnings.extend(repetition_warnings)
            if configuration.language:
                expected_warnings.extend(_declared_language_warnings(text, configuration.language))
            if "generative" in capabilities:
                expected_warnings.extend(_model_remarks(text))
            expected_warnings.extend(integrity_warnings)
            if _has_low_confidence_tail(entry.get("confidence_detail")):
                expected_warnings.append("low_confidence")
            if isinstance(embedded, dict):
                embedded_chars = embedded.get("embedded_character_count")
                if isinstance(embedded_chars, int) and not isinstance(embedded_chars, bool):
                    ratio = (
                        None if embedded_chars == 0 else round(character_count / embedded_chars, 4)
                    )
                    if embedded_chars > 0 and ratio is not None and (ratio < 0.5 or ratio > 1.8):
                        expected_warnings.append("suspicious_embedded_text_delta")
            expected_warnings = list(dict.fromkeys(expected_warnings))
            if is_repeated and "repeated_page_text" not in expected_warnings:
                expected_warnings.append("repeated_page_text")
        except _DERIVATION_ERRORS as exc:
            issues.append(
                (
                    True,
                    (0,),
                    f"Quality metrics for {page_id} cannot be derived from its raw reading: {exc}",
                    {},
                )
            )
            if best_issues is None or len(issues) < len(best_issues):
                best_issues = issues
            continue

        if not _same_json(entry.get("character_count"), character_count):
            issues.append(
                (
                    True,
                    (0,),
                    f"quality.jsonl gives {page_id} character_count "
                    f"{entry.get('character_count')}, but its raw reading has {character_count}",
                    {"expected": character_count, "actual": entry.get("character_count")},
                )
            )
        if not _same_json(entry.get("word_count"), word_count):
            issues.append(
                (
                    False,
                    _GRADE_RULES_SINCE,
                    f"quality.jsonl gives {page_id} word_count {entry.get('word_count')}, "
                    f"but its raw reading has {word_count}",
                    {"expected": word_count, "actual": entry.get("word_count")},
                )
            )
        if run_written is None or run_written >= _QUALITY_METRICS_SINCE:
            tq_differs = not _same_json(recorded_tq, expected_tq)
        else:
            tq_differs = any(
                not _same_json(recorded_tq[key], expected_tq[key])
                for key in recorded_tq
                if key in expected_tq
            )
        if tq_differs:
            issues.append(
                (
                    False,
                    _QUALITY_METRICS_SINCE,
                    f"quality.jsonl text_quality for {page_id} does not match its raw reading",
                    {},
                )
            )
        if isinstance(recorded_oi, dict) and not _same_json(recorded_oi, expected_oi):
            issues.append(
                (
                    False,
                    _QUALITY_INTEGRITY_SINCE,
                    f"quality.jsonl output_integrity for {page_id} does not match its raw reading",
                    {},
                )
            )
        if isinstance(embedded, dict):
            embedded_chars = embedded.get("embedded_character_count")
            if isinstance(embedded_chars, int) and not isinstance(embedded_chars, bool):
                expected_delta = character_count - embedded_chars
                expected_ratio = (
                    None if embedded_chars == 0 else round(character_count / embedded_chars, 4)
                )
                if not _same_json(
                    embedded.get("character_delta"), expected_delta
                ) or not _same_json(embedded.get("character_ratio"), expected_ratio):
                    issues.append(
                        (
                            True,
                            (0,),
                            f"quality.jsonl embedded_text_comparison for {page_id} is "
                            "inconsistent with character_count",
                            {},
                        )
                    )
        if not _same_json(recorded_warnings, expected_warnings):
            if run_written is None or run_written >= _QUALITY_METRICS_SINCE:
                issues.append(
                    (
                        True,
                        (0,),
                        f"quality.jsonl warnings for {page_id} do not match its raw reading",
                        {"expected": expected_warnings, "actual": recorded_warnings},
                    )
                )
            else:
                expected_set = set(expected_warnings)
                recorded_set = set(recorded_warnings)
                core_diff = (expected_set ^ recorded_set) & _CORE_QUALITY_WARNINGS
                forged = recorded_set - expected_set - _LEGACY_HEURISTIC_WARNINGS
                if core_diff or forged or len(recorded_warnings) != len(recorded_set):
                    issues.append(
                        (
                            True,
                            (0,),
                            f"quality.jsonl warnings for {page_id} do not match its raw reading",
                            {"expected": expected_warnings, "actual": recorded_warnings},
                        )
                    )
                else:
                    issues.append(
                        (
                            False,
                            _QUALITY_METRICS_SINCE,
                            f"quality.jsonl warnings for {page_id} differ from current heuristics",
                            {"expected": expected_warnings, "actual": recorded_warnings},
                        )
                    )
        if not issues:
            return
        if best_issues is None or len(issues) < len(best_issues):
            best_issues = issues

    for unconditional, since, message, details in best_issues or []:
        if unconditional:
            _add(
                errors,
                "quality_evidence_mismatch",
                message,
                artifact="quality.jsonl",
                page_id=page_id,
                **details,
            )
        else:
            _differs(
                run_writer,
                since,
                errors,
                warnings,
                "quality_evidence_mismatch",
                message,
                artifact="quality.jsonl",
                page_id=page_id,
                **details,
            )


def _differs(
    writer: Any,
    since: tuple[int, ...],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    code: str,
    message: str,
    **details: Any,
) -> None:
    """Report evidence that differs from what verify derives: an error when the writer
    shares this verifier's rules or omitted its version, a warning for an explicitly
    older version."""
    written = _version(writer)
    if written is None or written >= since:
        _add(errors, code, message, **details)
        return
    written_by = f"PageLedger {writer}"
    _add(
        warnings,
        "derived_evidence_differs",
        f"{message}; the run was written by {written_by}, whose rules may differ",
        **details,
    )


def _check_written_form(
    artifact: str,
    text: str,
    value: Any,
    encode: Any,
    errors: list[dict[str, Any]],
) -> None:
    """A ledger file holds exactly the bytes PageLedger writes for the values in it.

    Every writer is deterministic, so whitespace, comments, a second document or
    anything else added around or between the values is found here, in runs of
    every version, while a changed value is left to the hash and relation checks.
    """
    try:
        expected = encode(value)
    except (TypeError, ValueError, RecursionError, yaml.YAMLError):
        expected = None
    if text != expected:
        _add(
            errors,
            "artifact_bytes_invalid",
            f"{artifact} is not byte for byte what PageLedger writes for the values it "
            "holds: bytes were added, removed or changed around them",
            artifact=artifact,
        )


def _check_artifact_hashes(
    manifest: dict[str, Any],
    route: Any,
    declarations: dict[str, Any],
    paths: dict[str, Path],
    errors: list[dict[str, Any]],
) -> None:
    """Compare each declared file artifact with the SHA-256 its manifest records.

    Runs written before 0.10.1 record none; their files are held by the byte-form,
    relation and derivation checks instead.
    """
    recorded = manifest.get("artifact_sha256")
    if recorded is None:
        writers = [manifest.get("pageledger_version")]
        if isinstance(route, dict):
            writers.append(route.get("pageledger_version"))
        alignment = manifest.get("alignment")
        if isinstance(alignment, dict):
            writers.append(alignment.get("pageledger_version"))
        if any((_version(writer) or (0,)) >= _ARTIFACT_HASHES_SINCE for writer in writers):
            _add(
                errors,
                "artifact_hash_missing",
                "manifest.json records no artifact_sha256, which every run written by "
                "PageLedger 0.10.1 or later has",
                artifact="manifest.json",
            )
        return
    if not isinstance(recorded, dict):
        _add(
            errors,
            "manifest_structure_invalid",
            "Manifest artifact_sha256 must be a mapping",
            artifact="manifest.json",
        )
        return
    hashed = {
        key for key in declarations if key not in ARTIFACT_DIRECTORIES and key != "config_snapshot"
    }
    for key in sorted(hashed | set(recorded)):
        relative = declarations.get(key)
        artifact = relative if isinstance(relative, str) else str(key)
        if key not in hashed:
            _add(
                errors,
                "artifact_hash_mismatch",
                f"manifest.json records a hash for {key}, which is not a declared file artifact",
                artifact="manifest.json",
            )
            continue
        path = paths.get(key)
        if path is None or not path.is_file():
            continue  # reported as an invalid or missing artifact
        expected = recorded.get(key)
        actual = _sha256(path)
        if expected != actual:
            _add(
                errors,
                "artifact_hash_mismatch",
                f"{artifact} differs from the SHA-256 manifest.json records for it",
                artifact=artifact,
                expected=expected,
                actual=actual,
            )


def _check_recovery_records(
    root: Path,
    manifest: dict[str, Any],
    route_pages: dict[str, dict[str, Any]],
    provenance: dict[str, dict[str, Any]],
    quality: dict[str, dict[str, Any]],
    errors: list[dict[str, Any]],
) -> None:
    """In a resumable run, bind checkpoint.json and each page's recovery record.

    Each completed page's recovery record holds, under its own SHA-256 envelope, the
    provenance and quality lines the run wrote for it. Grading later adds the grade
    fields, and a text found on many pages its warning; the grades are derived again
    in ``_check_derived``. So any other change to either line is found, in runs of
    every version that wrote recovery records.
    """
    from .checkpoint import read_record

    cp_file = root / "checkpoint.json"
    cp_dir = root / ".checkpoint"
    pages_dir = cp_dir / "pages"
    if not (
        cp_file.exists()
        or cp_file.is_symlink()
        or cp_dir.exists()
        or cp_dir.is_symlink()
        or pages_dir.exists()
        or pages_dir.is_symlink()
    ):
        return
    records: dict[str, dict[str, Any]] = {}
    try:
        if cp_file.is_symlink() or cp_dir.is_symlink() or pages_dir.is_symlink():
            raise ValueError("Recovery records must not be symbolic links")
        cp_job = read_record(cp_file)
        if not isinstance(cp_job, dict):
            raise ValueError("checkpoint.json payload must be a mapping")
        run_id = manifest.get("run_id")
        config_sha = (
            manifest["config"].get("sha256") if isinstance(manifest.get("config"), dict) else None
        )
        cp_docs = cp_job.get("documents")
        if not isinstance(cp_docs, list):
            raise ValueError("checkpoint.json documents must be a list")
        cp_pages: dict[str, dict[str, Any]] = {}
        for doc in cp_docs:
            if not isinstance(doc, dict) or not isinstance(doc.get("pages"), list):
                raise ValueError("checkpoint.json contains a malformed document entry")
            for page in doc["pages"]:
                if (
                    not isinstance(page, dict)
                    or not isinstance(page.get("page_id"), str)
                    or not page["page_id"]
                ):
                    raise ValueError("checkpoint.json contains a malformed page entry")
                pid = page["page_id"]
                if pid in cp_pages:
                    raise ValueError(f"checkpoint.json contains duplicate page_id {pid}")
                cp_pages[pid] = page
        if (
            cp_job.get("run_id") != run_id
            or cp_job.get("config_sha256") != config_sha
            or set(cp_pages) != set(route_pages)
        ):
            raise ValueError("checkpoint.json disagrees with manifest.json or route-map.yml")
        for pid, cp_page in cp_pages.items():
            route_page = route_pages[pid]
            if (
                not _same_json(cp_page.get("page_number"), route_page.get("page_number"))
                or cp_page.get("action") != route_page.get("action")
                or cp_page.get("type") != route_page.get("type")
            ):
                raise ValueError(
                    f"checkpoint.json page metadata disagrees with route-map.yml for {pid}"
                )
        if not cp_dir.is_dir() or not pages_dir.is_dir():
            raise ValueError("Recovery page records are missing or unsafe")
        for cp_entry in sorted(cp_dir.iterdir()):
            if cp_entry.is_symlink() or cp_entry.name != "pages":
                raise ValueError(f"Unexpected entry in .checkpoint/: {cp_entry.name}")
        expected_names = {f"{page_id}.json" for page_id in route_pages}
        actual_names: set[str] = set()
        for path in sorted(pages_dir.iterdir()):
            if path.is_symlink() or path.is_dir():
                raise ValueError(f"Unsafe entry in .checkpoint/pages/: {path.name}")
            if path.name.startswith(".") and path.is_file():
                continue
            actual_names.add(path.name)
            if path.suffix != ".json":
                raise ValueError(f"Unexpected non-JSON file in .checkpoint/pages/: {path.name}")
            record = read_record(path)
            if (
                not isinstance(record, dict)
                or record.get("run_id") != run_id
                or record.get("page_id") != path.stem
            ):
                raise ValueError(f"Recovery page record {path.name} has mismatched identity")
            records[path.stem] = record
        if actual_names != expected_names:
            raise ValueError("Recovery page inventory disagrees with route-map.yml")
    except (OSError, ValueError) as exc:
        _add(errors, "checkpoint_invalid", str(exc), artifact="checkpoint.json")
        return
    for page_id, record in records.items():
        if page_id not in provenance and record.get("state") == "completed":
            _add(
                errors,
                "recovery_record_mismatch",
                f"{page_id} has a completed recovery record but no provenance entry",
                artifact=".checkpoint/pages",
                page_id=page_id,
            )
    for page_id, entry in provenance.items():
        page_record = records.get(page_id)
        completion = page_record.get("completion") if isinstance(page_record, dict) else None
        if (
            not isinstance(page_record, dict)
            or page_record.get("state") != "completed"
            or not isinstance(completion, dict)
            or not isinstance(completion.get("quality"), dict)
        ):
            _add(
                errors,
                "recovery_record_mismatch",
                f"{page_id} has provenance but no completed recovery record",
                artifact=".checkpoint/pages",
                page_id=page_id,
            )
            continue
        if not _same_json(completion.get("provenance"), entry):
            _add(
                errors,
                "recovery_record_mismatch",
                f"provenance.jsonl differs from the recovery record of {page_id}",
                artifact="provenance.jsonl",
                page_id=page_id,
            )
        line = quality.get(page_id)
        if line is None:
            continue
        written = completion["quality"]
        ungraded = {key: value for key, value in line.items() if key not in _GRADE_FIELDS}
        kept = written.get("warnings")
        if isinstance(kept, list) and _same_json(
            ungraded.get("warnings"), [*kept, "repeated_page_text"]
        ):
            ungraded["warnings"] = kept
        if not _same_json(ungraded, written):
            _add(
                errors,
                "recovery_record_mismatch",
                f"quality.jsonl differs from the recovery record of {page_id}",
                artifact="quality.jsonl",
                page_id=page_id,
            )


def _check_cost_derived(
    manifest: dict[str, Any],
    config: dict[str, Any],
    provenance: dict[str, dict[str, Any]],
    cost: dict[str, Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Build cost.json again from the run's provenance and config, as the run did.

    Every total and budget alert in it is derived from provenance lines in order,
    priced and thresholded by the config snapshot.
    """
    entries = list(provenance.values())
    try:
        configuration = PageLedgerConfig(
            schema_version=str(manifest.get("schema_version")), data=config
        )
        usage_entries = [entry["usage"] for entry in entries]
        seconds = [
            entry["extraction_seconds"]
            for entry in entries
            if entry.get("extraction_seconds") is not None
        ]
        running_pages, running_tokens, estimated, partial, bases = 0, 0, 0.0, False, set()
        alerted_units: set[str] = set()
        derived_alerts: list[dict[str, Any]] = []
        for entry in entries:
            usage = entry["usage"]
            running_pages += int(usage["pages"])
            if isinstance(usage.get("tokens"), int) and not isinstance(usage.get("tokens"), bool):
                running_tokens += usage["tokens"]
            page_cost = entry["cost"]["usd"]
            if page_cost is None:
                partial = True
            else:
                bases.add(entry["cost"]["basis"])
                estimated = _round_cost(estimated + page_cost)
            new_alerts = _new_budget_alerts(
                config=configuration,
                page_id=entry["page_id"],
                timestamp=entry["timestamp"],
                pages_total=running_pages,
                tokens_total=running_tokens,
                estimated_cost_usd=estimated,
                alerted_units=alerted_units,
            )
            derived_alerts.extend(new_alerts)
            alerted_units.update(str(alert["unit"]) for alert in new_alerts)
        expected = _build_cost_report(
            schema_version=str(manifest.get("schema_version")),
            run_id=str(manifest.get("run_id")),
            execution_mode=str(manifest.get("execution_mode")),
            config=configuration,
            pages_extracted=running_pages,
            tokens_total=running_tokens,
            usage_entries=usage_entries,
            estimated_cost_usd=estimated,
            cost_is_partial=partial,
            cost_bases=bases,
            extraction_seconds_values=seconds,
            provenance_entries=entries,
            budget_alerts=derived_alerts or None,
        )
    except _DERIVATION_ERRORS as exc:
        _differs(
            manifest.get("pageledger_version"),
            _COST_RULES_SINCE,
            errors,
            warnings,
            "cost_evidence_mismatch",
            f"cost.json cannot be derived from provenance.jsonl and the config: {exc}",
            artifact="cost.json",
        )
        return
    absent = object()  # a key that is missing differs from one recorded as null
    differing = sorted(
        key
        for key in expected.keys() | cost.keys()
        if (key not in expected)
        or (key not in cost)
        or not _same_json(expected.get(key, absent), cost.get(key, absent))
    )
    if differing:
        if any(key in cost for key in differing):
            _add(
                errors,
                "cost_evidence_mismatch",
                "cost.json is not the report that provenance.jsonl and the config give",
                artifact="cost.json",
                differing_fields=differing,
            )
        else:
            _differs(
                manifest.get("pageledger_version"),
                _COST_RULES_SINCE,
                errors,
                warnings,
                "cost_evidence_mismatch",
                "cost.json is not the report that provenance.jsonl and the config give",
                artifact="cost.json",
                differing_fields=differing,
            )


def _check_evidence_inventory(
    root: Path,
    provenance: dict[str, dict[str, Any]],
    log_entries: list[Any],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Every file under evidence/ is an image some page's record accounts for.

    Provenance names the images of each read page. A run that keeps no recovery
    records keeps no descriptor for a failed request, so the image sent for a page
    its log records as failed is accounted for by its name alone.
    """
    named = {
        artifact
        for entry in provenance.values()
        for artifact in evidence_artifacts(entry.get("input_evidence"))
    }
    failed = {
        entry["page_id"]
        for entry in log_entries
        if isinstance(entry, dict)
        and isinstance(entry.get("status"), str)
        and entry["status"] in {"failed", "invalid_result"}
        and isinstance(entry.get("page_id"), str)
    }
    try:
        found = unaccounted_evidence(root, named, failed)
    except OSError as exc:
        _add(
            errors,
            "evidence_path_invalid",
            f"evidence/ cannot be read: {exc.strerror or exc}",
            artifact="evidence",
        )
        return
    for relative, why in found:
        if why == "hidden":
            _add(
                warnings,
                "stray_file",
                f"{relative} is a hidden file PageLedger did not write; it is ignored",
                artifact=relative,
            )
        elif why == "symlink":
            _add(
                errors,
                "evidence_path_invalid",
                f"{relative} is a symbolic link; retained evidence must be regular files",
                artifact=relative,
            )
        else:
            _add(
                errors,
                "evidence_artifact_unreferenced",
                f"{relative} is in evidence/, but no record of this run names it",
                artifact=relative,
            )


def _version(value: Any) -> tuple[int, ...] | None:
    """A recorded PageLedger version as numbers; one that cannot be read counts as new."""
    if not isinstance(value, str):
        return None
    match = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", value)
    if match is None:
        return (10**6,)
    return tuple(int(part or 0) for part in match.groups())


def _check_rerun_plan(
    rerun: dict[str, Any],
    manifest: dict[str, Any],
    config: dict[str, Any],
    route: dict[str, Any],
    audit: dict[str, Any],
    quality: dict[str, dict[str, Any]],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Re-derive the executable queue from parent evidence and compare it."""
    schema_version = manifest.get("schema_version")
    run_id = manifest.get("run_id")
    if not isinstance(schema_version, str) or not isinstance(run_id, str):
        return
    raw_depth = manifest.get("run_depth")
    if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) and raw_depth >= 0:
        run_depth = raw_depth
    elif manifest.get("parent_run_id") is None:
        run_depth = 0
        _add(
            warnings,
            "legacy_evidence_incomplete",
            "Manifest predates durable run_depth recording; inferred generation 0",
            artifact="manifest.json",
        )
    else:
        raw_rerun_depth = rerun.get("rerun_depth")
        if not isinstance(raw_rerun_depth, int) or isinstance(raw_rerun_depth, bool):
            return
        run_depth = raw_rerun_depth
        _add(
            warnings,
            "legacy_evidence_incomplete",
            "Rerun lineage predates durable manifest run_depth recording",
            artifact="manifest.json",
        )

    configuration = PageLedgerConfig(schema_version=schema_version, data=config)
    try:
        max_rerun_depth = configuration.max_rerun_depth
    except ValueError as exc:
        _add(
            errors,
            "config_rerun_depth_invalid",
            f"Config snapshot rerun depth is invalid: {exc}",
            artifact="config-snapshot.yml",
        )
        return

    try:
        configured_order = configuration.adapter_order
    except ValueError as exc:
        _add(
            errors,
            "config_adapter_order_invalid",
            f"Config snapshot adapter chain is invalid: {exc}",
            artifact="config-snapshot.yml",
        )
        return

    adapter_order = (
        [str(entry["adapter"]) for entry in configured_order]
        if configured_order is not None
        else None
    )
    expected_manifest_escalation = (
        {"adapter_order": adapter_order, "step": run_depth} if adapter_order is not None else None
    )
    if manifest.get("escalation") != expected_manifest_escalation:
        _add(
            errors,
            "manifest_escalation_mismatch",
            "Manifest adapter escalation does not match config-snapshot.yml",
            artifact="manifest.json",
            expected=expected_manifest_escalation,
            actual=manifest.get("escalation"),
        )

    rerun_escalation: dict[str, Any] | None = None
    if adapter_order is not None:
        rerun_escalation = {
            "adapter_order": adapter_order,
            "step": run_depth,
            "next_adapter": (
                adapter_order[run_depth + 1] if run_depth + 1 < len(adapter_order) else None
            ),
        }

    try:
        expected = build_rerun_manifest(
            schema_version=schema_version,
            run_id=run_id,
            parent_run_id=run_id,
            created_at=str(rerun.get("created_at", "")),
            max_rerun_depth=max_rerun_depth,
            reason=("dry_run" if manifest.get("execution_mode") == "dry_run" else "audit_policy"),
            audit=audit,
            route_map=route,
            run_depth=run_depth,
            grades={
                page_id: entry["grade"]
                for page_id, entry in quality.items()
                if isinstance(entry.get("grade"), str)
            },
            escalation=rerun_escalation,
            spread_stage=reads_spread_cuts(manifest.get("inputs")),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        # Malformed audit/route evidence is already reported by the structural
        # and reference checks; re-derivation must not turn it into a crash.
        return
    fields = (
        "schema_version",
        "run_id",
        "parent_run_id",
        "parent_manifest",
        "rerun_depth",
        "max_rerun_depth",
        "reason",
        "rerun_executable",
        "rerun_status",
        "items",
        "escalation",
    )
    differing = [field for field in fields if not _same_json(rerun.get(field), expected.get(field))]
    if differing:
        _add(
            errors,
            "rerun_plan_mismatch",
            "Rerun manifest is not the queue derived from audit, route, config, and grade evidence",
            artifact="rerun-manifest.yml",
            differing_fields=differing,
        )


def render_verification(report: dict[str, Any]) -> str:
    """Render a compact verifier result for the CLI."""
    lines = [
        f"Run verification: {report['status'].upper()}",
        f"Run directory: {report['run_dir']}",
        f"Errors: {len(report['errors'])}  Warnings: {len(report['warnings'])}",
    ]
    for heading, key in (("Errors", "errors"), ("Warnings", "warnings")):
        if report[key]:
            lines.extend(["", f"{heading}:"])
            lines.extend(f"- [{issue['code']}] {issue['message']}" for issue in report[key])
    return "\n".join(lines) + "\n"


def _load_artifact(key: str, path: Path) -> Any:
    if key in {"raw_dir", "normalized_dir"}:
        return path
    if key == "audit_md":
        return path.read_text(encoding="utf-8")
    text = path.read_text(encoding="utf-8")
    if key in {"config_snapshot", "route_map", "rerun_manifest"}:
        value = yaml.load(text, Loader=_YAML_LOADER)
        if not isinstance(value, dict):
            raise ValueError("top level must be a mapping")
        return value
    if key in {"provenance", "quality", "run_log"}:
        entries = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError(f"line {line_number} must be a mapping")
            entries.append(entry)
        return entries
    if key in {"audit", "cost", "replay"}:
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError("top level must be a mapping")
        return value
    return text


def _check_replay_linkage(
    manifest: dict[str, Any],
    declarations: dict[str, Any],
    loaded: dict[str, Any],
    provenance: dict[str, dict[str, Any]],
    manifest_identities: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> None:
    """Check optional replay evidence and its additive manifest linkage."""
    linkage_keys = {
        "replay_schema_version",
        "baseline_run_id",
        "bundle_manifest_sha256",
        "outcome",
    }
    has_linkage = any(key in manifest for key in linkage_keys)
    has_artifact = "replay" in declarations
    if not has_linkage and not has_artifact:
        return
    present_linkage = linkage_keys & manifest.keys()
    if has_linkage and present_linkage != linkage_keys:
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay linkage must declare all replay metadata fields",
            artifact="manifest.json",
        )
        return
    if not has_artifact:
        _add(
            errors,
            "replay_artifact_missing",
            "Replay linkage exists but manifest does not declare replay.json",
            artifact="manifest.json",
        )
        return
    if not has_linkage:
        _add(
            errors,
            "replay_artifact_missing",
            "Manifest declares replay.json without replay linkage",
            artifact="manifest.json",
        )
        return
    replay = loaded.get("replay")
    if not isinstance(replay, dict):
        # The loader reports malformed/missing replay artifacts. Keep this
        # helper fail-closed when called with an incomplete loaded mapping.
        if "replay" not in loaded:
            return
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay artifact must be a mapping",
            artifact="replay.json",
        )
        return

    required = {
        "replay_schema_version",
        "bundle_manifest_sha256",
        "baseline_run_id",
        "replay_run_id",
        "baseline_extractor",
        "local_extractor",
        "profile_match",
        "outcome",
        "raw",
        "comparison",
    }
    if not required <= replay.keys():
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay artifact is missing required fields",
            artifact="replay.json",
        )
        return

    if replay.get("replay_schema_version") != "0.1":
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay schema version must be 0.1",
            artifact="replay.json",
        )
    if not isinstance(replay.get("baseline_run_id"), str) or not replay["baseline_run_id"]:
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay baseline_run_id is invalid",
            artifact="replay.json",
        )
    if not isinstance(replay.get("replay_run_id"), str) or not replay["replay_run_id"]:
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay replay_run_id is invalid",
            artifact="replay.json",
        )
    if not _is_sha256(replay.get("bundle_manifest_sha256")):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay bundle manifest hash is invalid",
            artifact="replay.json",
        )
    if not isinstance(replay.get("outcome"), str) or replay["outcome"] not in {
        "exact",
        "evidence_compared",
        "deterministic_mismatch",
    }:
        _add(
            errors, "replay_artifact_malformed", "Replay outcome is invalid", artifact="replay.json"
        )
    if replay.get("profile_match") is not None and not isinstance(
        replay.get("profile_match"), bool
    ):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay profile_match is invalid",
            artifact="replay.json",
        )

    if (
        replay.get("replay_schema_version") != manifest.get("replay_schema_version")
        or replay.get("baseline_run_id") != manifest.get("baseline_run_id")
        or replay.get("bundle_manifest_sha256") != manifest.get("bundle_manifest_sha256")
        or replay.get("outcome") != manifest.get("outcome")
        or replay.get("replay_run_id") != manifest.get("run_id")
    ):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay artifact does not agree with manifest replay linkage",
            artifact="replay.json",
        )

    raw = replay.get("raw")
    comparison = replay.get("comparison")
    baseline_extractor = replay.get("baseline_extractor")
    local_extractor = replay.get("local_extractor")
    if not isinstance(raw, dict) or not isinstance(comparison, dict):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay raw/comparison evidence is malformed",
            artifact="replay.json",
        )
        return
    if not isinstance(baseline_extractor, dict) or not isinstance(local_extractor, dict):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay extractor evidence is malformed",
            artifact="replay.json",
        )
        return
    baseline_identity = _validate_replay_extractor_identity(
        baseline_extractor, "baseline_extractor", errors
    )
    local_identity = _validate_replay_extractor_identity(local_extractor, "local_extractor", errors)
    if not manifest_identities:
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay evidence has no matching manifest extractor identity",
            artifact="manifest.json",
        )
    expected_local = _manifest_replay_extractor_identity(manifest_identities, errors)
    extractor_evidence_valid = baseline_identity is not None and local_identity is not None
    if baseline_identity is not None and local_identity is not None:
        base_keys = (
            "adapter",
            "version",
            "deterministic",
            "input_types",
            "output_types",
            "capabilities",
            "options",
        )
        if any(baseline_identity[key] != local_identity[key] for key in base_keys):
            _add(
                errors,
                "replay_linkage_mismatch",
                "Replay baseline and local extractor identities differ",
                artifact="replay.json",
            )
        if expected_local is not None and local_identity != expected_local:
            _add(
                errors,
                "replay_linkage_mismatch",
                "Replay local extractor does not match the run manifest",
                artifact="replay.json",
            )

    counts: dict[str, int] = {}
    for name in ("equal", "different", "missing"):
        value = raw.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            _add(
                errors,
                "replay_artifact_malformed",
                f"Replay raw.{name} must be a nonnegative integer",
                artifact="replay.json",
            )
        else:
            counts[name] = value
    page_lists: dict[str, list[str]] = {}
    for name in ("different_page_ids", "missing_page_ids"):
        values = raw.get(name)
        if (
            not isinstance(values, list)
            or any(not isinstance(value, str) or not value for value in values)
            or len(values) != len(set(values))
        ):
            _add(
                errors,
                "replay_artifact_malformed",
                f"Replay raw.{name} must be unique page-id strings",
                artifact="replay.json",
            )
        else:
            page_lists[name] = values
            count_name = "different" if name.startswith("different") else "missing"
            if count_name in counts and len(values) != counts[count_name]:
                _add(
                    errors,
                    "replay_linkage_mismatch",
                    f"Replay raw.{name} length does not match its count",
                    artifact="replay.json",
                )

    run_a = comparison.get("run_a")
    run_b = comparison.get("run_b")
    if not isinstance(run_a, dict) or not isinstance(run_b, dict):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay comparison run summaries are malformed",
            artifact="replay.json",
        )
        return
    baseline_id = replay.get("baseline_run_id")
    replay_id = replay.get("replay_run_id")
    if run_a.get("run_id") != baseline_id or run_b.get("run_id") != replay_id:
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay comparison run IDs do not match replay IDs",
            artifact="replay.json",
        )

    pages_only_a = comparison.get("pages_only_in_a", [])
    pages_only_b = comparison.get("pages_only_in_b", [])
    if (
        not isinstance(pages_only_a, list)
        or not isinstance(pages_only_b, list)
        or any(not isinstance(value, str) or not value for value in pages_only_a + pages_only_b)
        or len(pages_only_a) != len(set(pages_only_a))
        or len(pages_only_b) != len(set(pages_only_b))
    ):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay comparison page sets are malformed",
            artifact="replay.json",
        )
        pages_only_a = []
        pages_only_b = []
    pages = comparison.get("pages", [])
    if not isinstance(pages, list):
        _add(
            errors,
            "replay_artifact_malformed",
            "Replay comparison pages must be a list",
            artifact="replay.json",
        )
        pages = []
    comparison_different: list[str] = []
    comparison_missing: list[str] = list(pages_only_a) + list(pages_only_b)
    comparison_equal = 0
    for page in pages:
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("page_id"), str)
            or not page["page_id"]
        ):
            _add(
                errors,
                "replay_artifact_malformed",
                "Replay comparison page is malformed",
                artifact="replay.json",
            )
            continue
        page_id = page["page_id"]
        raw_a = page.get("raw_sha256_a")
        raw_b = page.get("raw_sha256_b")
        raw_a_valid = raw_a is None or _is_sha256(raw_a)
        raw_b_valid = raw_b is None or _is_sha256(raw_b)
        if not raw_a_valid:
            _add(
                errors,
                "replay_artifact_malformed",
                "Replay comparison raw_sha256_a must be a SHA-256 string or null",
                artifact="replay.json",
            )
        if not raw_b_valid:
            _add(
                errors,
                "replay_artifact_malformed",
                "Replay comparison raw_sha256_b must be a SHA-256 string or null",
                artifact="replay.json",
            )
        expected_raw_equal = raw_a == raw_b if _is_sha256(raw_a) and _is_sha256(raw_b) else None
        raw_equal = page.get("raw_equal")
        if raw_equal is not expected_raw_equal:
            _add(
                errors,
                "replay_linkage_mismatch",
                "Replay comparison raw_equal contradicts raw SHA-256 evidence",
                artifact="replay.json",
                page_id=page_id,
            )
        current_entry = provenance.get(page_id)
        current_result = current_entry.get("result") if isinstance(current_entry, dict) else None
        current_raw = current_result.get("raw_sha256") if isinstance(current_result, dict) else None
        if raw_b != current_raw:
            _add(
                errors,
                "replay_linkage_mismatch",
                "Replay raw_sha256_b differs from current provenance",
                artifact="replay.json",
                page_id=page_id,
            )
        if raw_equal is True:
            comparison_equal += 1
        elif raw_equal is False:
            comparison_different.append(page_id)
        elif raw_equal is None:
            comparison_missing.append(page_id)
        else:
            _add(
                errors,
                "replay_artifact_malformed",
                "Replay comparison raw_equal is invalid",
                artifact="replay.json",
            )
    common_page_ids = [
        page["page_id"]
        for page in pages
        if isinstance(page, dict) and isinstance(page.get("page_id"), str) and page["page_id"]
    ]
    common_page_set = set(common_page_ids)
    if common_page_set | set(pages_only_b) != set(provenance):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay comparison current-page inventory differs from provenance",
            artifact="replay.json",
        )
    if len(common_page_ids) != len(common_page_set):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay comparison contains duplicate common page IDs",
            artifact="replay.json",
        )
    if set(pages_only_a) & set(pages_only_b) or (
        common_page_set & (set(pages_only_a) | set(pages_only_b))
    ):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay comparison page identity sets overlap",
            artifact="replay.json",
        )
    expected_missing = sorted(set(comparison_missing))
    if (
        counts.get("equal") != comparison_equal
        or counts.get("different") != len(comparison_different)
        or counts.get("missing") != len(expected_missing)
        or set(page_lists.get("different_page_ids", [])) != set(comparison_different)
        or set(page_lists.get("missing_page_ids", [])) != set(expected_missing)
    ):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Replay raw evidence does not match comparison evidence",
            artifact="replay.json",
        )

    if not extractor_evidence_valid:
        return
    assert baseline_identity is not None
    deterministic = baseline_identity["deterministic"]
    capabilities = cast(list[str], baseline_identity["capabilities"])
    cloud = any(value.casefold() == "cloud" for value in capabilities)
    # A deterministic local run recorded without a profile replays as compared evidence.
    exact_possible = (
        deterministic
        and not cloud
        and baseline_identity["reproducibility_profile_sha256"] is not None
    )
    if exact_possible:
        if (
            local_identity is None
            or local_identity["reproducibility_profile_sha256"] is None
            or baseline_identity["reproducibility_profile_sha256"]
            != local_identity["reproducibility_profile_sha256"]
            or replay.get("profile_match") is not True
        ):
            _add(
                errors,
                "replay_linkage_mismatch",
                "Deterministic replay profile evidence does not agree",
                artifact="replay.json",
            )
    elif replay.get("profile_match") is not None:
        _add(
            errors,
            "replay_linkage_mismatch",
            "Nondeterministic or cloud replay must not claim a profile match",
            artifact="replay.json",
        )
    outcome = replay.get("outcome")
    if outcome == "exact" and (
        not exact_possible
        or replay.get("profile_match") is not True
        or counts.get("different") != 0
        or counts.get("missing") != 0
        or pages_only_a
        or pages_only_b
    ):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Exact replay invariants are not satisfied",
            artifact="replay.json",
        )
    elif outcome == "evidence_compared" and exact_possible:
        _add(
            errors,
            "replay_linkage_mismatch",
            "Evidence-compared outcome requires a nondeterministic or cloud extractor, "
            "or one recorded without a reproducibility profile",
            artifact="replay.json",
        )
    elif outcome == "deterministic_mismatch" and (
        not exact_possible
        or (
            counts.get("different", 0) == 0
            and counts.get("missing", 0) == 0
            and not pages_only_a
            and not pages_only_b
        )
    ):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Deterministic mismatch outcome has no differing or missing pages",
            artifact="replay.json",
        )


def _validate_replay_extractor_identity(
    identity: dict[str, Any], label: str, errors: list[dict[str, Any]]
) -> dict[str, Any] | None:
    expected = {
        "adapter",
        "version",
        "deterministic",
        "input_types",
        "output_types",
        "capabilities",
        "options",
        "reproducibility_profile_sha256",
    }
    if set(identity) != expected:
        _add(
            errors,
            "replay_artifact_malformed",
            f"Replay {label} has invalid fields",
            artifact="replay.json",
        )
        return None
    if (
        not isinstance(identity["adapter"], str)
        or not identity["adapter"]
        or not isinstance(identity["version"], str)
        or not identity["version"]
        or not isinstance(identity["deterministic"], bool)
    ):
        _add(
            errors,
            "replay_artifact_malformed",
            f"Replay {label} has invalid scalar identity fields",
            artifact="replay.json",
        )
        return None
    for field in ("input_types", "output_types", "capabilities"):
        values = identity[field]
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            _add(
                errors,
                "replay_artifact_malformed",
                f"Replay {label}.{field} must be a list of strings",
                artifact="replay.json",
            )
            return None
        if values != sorted(set(values)):
            _add(
                errors,
                "replay_artifact_malformed",
                f"Replay {label}.{field} must be sorted and unique",
                artifact="replay.json",
            )
            return None
    options = identity["options"]
    if not isinstance(options, dict) or any(not isinstance(key, str) for key in options):
        _add(
            errors,
            "replay_artifact_malformed",
            f"Replay {label}.options must be a mapping",
            artifact="replay.json",
        )
        return None
    try:
        json.dumps(options, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        _add(
            errors,
            "replay_artifact_malformed",
            f"Replay {label}.options must contain finite JSON: {exc}",
            artifact="replay.json",
        )
        return None
    profile_hash = identity["reproducibility_profile_sha256"]
    if profile_hash is not None and not _is_sha256(profile_hash):
        _add(
            errors,
            "replay_artifact_malformed",
            f"Replay {label} profile hash is invalid",
            artifact="replay.json",
        )
        return None
    return identity


def _manifest_extractor_identities(
    manifest: dict[str, Any], errors: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    entries = manifest.get("extractors")
    if not isinstance(entries, list):
        _add(errors, "extractor_identity_mismatch", "Run manifest has no extractor entries")
        return []
    if not entries:
        return []
    identities: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            _add(errors, "extractor_identity_mismatch", "Run manifest extractor is malformed")
            continue
        if (
            not isinstance(entry.get("adapter"), str)
            or not entry["adapter"]
            or not isinstance(entry.get("version"), str)
            or not entry["version"]
        ):
            _add(
                errors,
                "extractor_identity_mismatch",
                "Run manifest extractor adapter and version are invalid",
                artifact="manifest.json",
            )
            continue
        profile = entry.get("reproducibility_profile")
        profile_hash: str | None = None
        if profile is not None:
            try:
                validated_profile = _validate_reproducibility_profile(profile, entry)
            except ReplayError as exc:
                _add(errors, exc.code, str(exc), artifact="manifest.json")
                continue
            profile_hash = validated_profile["profile_sha256"]
        candidate = {
            "adapter": entry.get("adapter"),
            "version": entry.get("version"),
            "deterministic": entry.get("deterministic"),
            "input_types": entry.get("input_types"),
            "output_types": entry.get("output_types"),
            "capabilities": entry.get("capabilities"),
            "options": entry.get("options", {}),
            "reproducibility_profile_sha256": profile_hash,
        }
        for field in ("input_types", "output_types", "capabilities"):
            values = candidate[field]
            if isinstance(values, list) and all(isinstance(value, str) for value in values):
                if len(values) == len(set(values)):
                    candidate[field] = sorted(values)
        validated = _validate_replay_extractor_identity(candidate, "manifest extractor", errors)
        if validated is not None:
            identities.append(validated)
    return identities


def _manifest_replay_extractor_identity(
    identities: list[dict[str, Any]], errors: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if not identities:
        return None
    first = identities[0]
    if any(identity != first for identity in identities[1:]):
        _add(
            errors,
            "replay_linkage_mismatch",
            "Run manifest extractor entries disagree",
            artifact="manifest.json",
        )
    return first


def _canonical_extractor_core(extractor: object, *, provenance: bool) -> tuple | None:
    if not isinstance(extractor, dict):
        return None
    version_key = "adapter_version" if provenance else "version"
    adapter = extractor.get("adapter")
    version = extractor.get(version_key)
    deterministic = extractor.get("deterministic")
    if (
        not isinstance(adapter, str)
        or not adapter
        or not isinstance(version, str)
        or not version
        or not isinstance(deterministic, bool)
    ):
        return None
    lists: list[tuple] = []
    for field in ("input_types", "output_types", "capabilities"):
        values = extractor.get(field)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            return None
        lists.append(tuple(sorted(values)))
    return (adapter, version, deterministic, *lists)


def _check_provenance_extractor_membership(
    provenance: dict[str, dict[str, Any]],
    manifest_identities: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> None:
    manifest_cores = {
        _canonical_extractor_core(identity, provenance=False) for identity in manifest_identities
    }
    for page_id, entry in provenance.items():
        extractor = entry.get("extractor")
        core = _canonical_extractor_core(extractor, provenance=True)
        if core is None or core not in manifest_cores:
            _add(
                errors,
                "extractor_identity_mismatch",
                f"Provenance extractor is not declared by the manifest for {page_id}",
                artifact="provenance.jsonl",
                page_id=page_id,
            )


def _index_pages(
    entries: Any, artifact: str, errors: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    if not isinstance(entries, list):
        return indexed
    for entry in entries:
        page_id = entry.get("page_id") if isinstance(entry, dict) else None
        if not isinstance(page_id, str) or not page_id:
            _add(errors, "page_identity_missing", f"{artifact} entry lacks page_id")
        elif page_id in indexed:
            _add(
                errors,
                "duplicate_page_id",
                f"{artifact} contains duplicate page_id {page_id}",
                artifact=artifact,
                page_id=page_id,
            )
        else:
            indexed[page_id] = entry
    return indexed


def _check_normalized(
    normalized_dir: Path | None,
    root: Path,
    run_id: Any,
    schema_version: Any,
    summary: dict[str, Any],
    route_pages: dict[str, dict[str, Any]],
    provenance: dict[str, dict[str, Any]],
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    counts: dict[str, int],
) -> dict[str, dict[str, Any]]:
    """Check each normalized page's identity; return the pages by page_id."""
    pages: dict[str, dict[str, Any]] = {}
    if normalized_dir is None:
        return pages
    for declared_path in sorted(normalized_dir.rglob("*") if normalized_dir.is_dir() else ()):
        if declared_path.is_symlink():
            _add(
                errors,
                "normalized_artifact_path_invalid",
                "Normalized artifact must not be a symbolic link",
                artifact=str(declared_path.relative_to(root)),
            )
            continue
        if not declared_path.is_file():
            continue
        if _stray(declared_path, normalized_dir, root, warnings):
            continue
        path = _safe_resolve(declared_path)
        if path is None or (path != normalized_dir and normalized_dir not in path.parents):
            _add(
                errors,
                "normalized_artifact_path_invalid",
                "Normalized artifact resolves outside the declared directory",
                artifact=str(declared_path.relative_to(root)),
            )
            continue
        counts["normalized_pages"] += 1
        try:
            text = path.read_bytes().decode("utf-8")
            entry = json.loads(text)
            if not isinstance(entry, dict):
                raise ValueError("top level must be a mapping")
        except (OSError, UnicodeError, ValueError, RecursionError) as exc:
            _add(
                errors,
                "artifact_malformed",
                f"Normalized artifact cannot be parsed: {exc}",
                artifact=str(path.relative_to(root)),
            )
            continue
        _check_written_form(str(path.relative_to(root)), text, entry, json_text, errors)
        page_id = entry.get("page_id")
        if not isinstance(page_id, str) or not page_id:
            _add(
                errors,
                "artifact_structure_invalid",
                "Normalized page_id must be a non-empty string",
                artifact=str(path.relative_to(root)),
            )
            continue
        _check_identity(
            entry,
            run_id,
            schema_version,
            errors,
            str(path.relative_to(root)),
            page_id,
        )
        if page_id not in route_pages or page_id not in provenance:
            _add(
                errors,
                "unknown_page_reference",
                f"Normalized artifact references unknown page {page_id}",
                page_id=page_id,
            )
        if path.stem != page_id or path.parent != normalized_dir:
            _add(
                errors,
                "page_identity_mismatch",
                f"{path.relative_to(root)} is not where the normalized page {page_id} belongs",
                page_id=page_id,
                artifact=str(path.relative_to(root)),
            )
        else:
            pages[page_id] = entry
        records = entry.get("records")
        if not isinstance(records, list):
            _add(
                errors,
                "artifact_structure_invalid",
                f"Normalized records must be a list for {page_id}",
                page_id=page_id,
            )
        else:
            counts["normalized_records"] += len(records)
        prov = provenance.get(page_id)
        result = prov.get("result") if isinstance(prov, dict) else None
        raw_artifact = result.get("raw_artifact") if isinstance(result, dict) else None
        if prov is not None and entry.get("raw_artifact") != raw_artifact:
            _add(
                errors,
                "raw_artifact_reference_mismatch",
                f"Normalized and provenance raw artifacts differ for {page_id}",
                page_id=page_id,
            )
    if summary.get("records_normalized") != counts["normalized_records"]:
        _add(
            errors,
            "normalized_record_count_mismatch",
            "Normalized record total does not match the manifest",
            expected=summary.get("records_normalized"),
            actual=counts["normalized_records"],
        )
    return pages


def _stray(path: Path, directory: Path, root: Path, warnings: list[dict[str, Any]]) -> bool:
    """A hidden file PageLedger never writes, such as .DS_Store or an AppleDouble ._ file.

    Finder and copies to exFAT or network volumes leave these beside a run's files.
    They are named, and otherwise ignored like hidden inputs.
    """
    if not any(part.startswith(".") for part in path.relative_to(directory).parts):
        return False
    _add(
        warnings,
        "stray_file",
        f"{path.relative_to(root)} is a hidden file PageLedger did not write; it is ignored",
        artifact=str(path.relative_to(root)),
    )
    return True


def _check_references(
    entries: list[Any],
    route_pages: dict[str, dict[str, Any]],
    errors: list[dict[str, Any]],
    artifact: str,
) -> None:
    for entry in entries:
        if not isinstance(entry, dict):
            _add(
                errors,
                "artifact_structure_invalid",
                f"{artifact} queue item must be a mapping",
                artifact=artifact,
            )
            continue
        page_id = entry.get("page_id")
        route_page = route_pages.get(page_id) if isinstance(page_id, str) else None
        if route_page is None:
            _add(
                errors,
                "unknown_page_reference",
                f"{artifact} references unrouted page {page_id}",
                artifact=artifact,
                page_id=page_id,
            )
            continue
        _check_page_number(
            page_id,
            entry.get("page_number"),
            route_page["page_number"],
            errors,
            artifact,
        )
        if "source" in entry and entry.get("source") != route_page["source"]:
            _add(
                errors,
                "source_identity_mismatch",
                f"{artifact} source differs from the route for {page_id}",
                artifact=artifact,
                page_id=page_id,
            )


def _check_page_number(
    page_id: Any,
    actual: Any,
    expected: Any,
    errors: list[dict[str, Any]],
    artifact: str,
) -> None:
    if actual != expected:
        _add(
            errors,
            "page_number_mismatch",
            f"{artifact} page number differs from the route for {page_id}",
            artifact=artifact,
            page_id=page_id,
            expected=expected,
            actual=actual,
        )


def _check_identity(
    entry: Any,
    run_id: Any,
    schema_version: Any,
    errors: list[dict[str, Any]],
    artifact: str,
    page_id: Any = None,
    **details: Any,
) -> None:
    if not isinstance(entry, dict):
        _add(errors, "artifact_structure_invalid", f"{artifact} entry must be a mapping")
        return
    _check_schema(entry, schema_version, errors, artifact, page_id)
    if entry.get("run_id") != run_id:
        _add(
            errors,
            "run_id_mismatch",
            f"{artifact} run_id does not match the manifest",
            artifact=artifact,
            page_id=page_id,
            **details,
        )


def _check_schema(
    entry: dict[str, Any],
    schema_version: Any,
    errors: list[dict[str, Any]],
    artifact: str,
    page_id: Any = None,
) -> None:
    if entry.get("schema_version") != schema_version:
        _add(
            errors,
            "schema_version_mismatch",
            f"{artifact} schema_version does not match the manifest",
            artifact=artifact,
            page_id=page_id,
        )


def _check_image_input(entry: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    images, carrier = entry.get("images"), entry.get("carrier")
    try:
        valid = (
            entry["kind"] == KIND
            and isinstance(images, list)
            and len(images) == entry.get("page_count")
            and manifest_sha256(images) == entry.get("sha256")
            and (
                carrier is None
                or (
                    _is_sha256(carrier.get("sha256"))
                    and all(
                        type(n) is int and 1 <= n <= len(images) for n in carrier.get("pages", [])
                    )
                )
            )
        )
    except (AttributeError, TypeError, ValueError):
        valid = False
    if not valid:
        _add(
            errors,
            "source_identity_mismatch",
            f"Manifest page-image list does not match its source identity: {entry.get('path')}",
            source=entry.get("path"),
        )


def _check_page_image(
    page_id: str, source: dict[str, Any], manifest_input: Any, errors: list[dict[str, Any]]
) -> None:
    """A page of page images names the image the manifest lists at its place."""
    if not isinstance(manifest_input, dict) or manifest_input.get("kind") != KIND:
        return
    images = manifest_input.get("images")
    number = source.get("page_number")
    image = source.get("image")
    expected = (
        images[number - 1]
        if isinstance(images, list) and type(number) is int and 1 <= number <= len(images)
        else None
    )
    if (
        not isinstance(expected, dict)
        or not isinstance(image, dict)
        or {key: image.get(key) for key in expected} != expected
    ):
        _add(
            errors,
            "source_identity_mismatch",
            f"Provenance page image differs from the manifest's page {number} for {page_id}",
            page_id=page_id,
        )


def _check_spread_input(entry: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    """A spread input holds a well-formed record of this run's cuts, and its carrier
    names only pages among them."""
    if "spread_split" in entry and not valid_stage_input(entry):
        _add(
            errors,
            "source_identity_mismatch",
            f"Manifest spread map does not match its input identity: {entry.get('path')}",
            source=entry.get("path"),
        )


def _check_spread_route(
    manifest_input: Any, pages: list[Any], errors: list[dict[str, Any]]
) -> None:
    """A spread run's rows are the pages it routed, and its carrier holds every page it
    routed to an engine, or none of them when the engine was a text reader."""
    if not isinstance(manifest_input, dict) or not isinstance(
        manifest_input.get("spread_split"), dict
    ):
        return
    routed = [page for page in pages if isinstance(page, dict)]
    numbers = [page.get("page_number") for page in routed]
    read = sorted(
        page["page_number"]
        for page in routed
        if type(page.get("page_number")) is int and page.get("action") not in {"review", "skip"}
    )
    rows = manifest_input["spread_split"].get("pages")
    carrier = manifest_input.get("carrier")
    if (
        not isinstance(rows, list)
        or [row.get("output_page") if isinstance(row, dict) else None for row in rows] != numbers
        or (isinstance(carrier, dict) and carrier.get("pages") not in ([], read))
    ):
        _add(
            errors,
            "source_identity_mismatch",
            "Manifest spread rows or carrier pages are not the pages this run routed: "
            f"{manifest_input.get('path')}",
            source=manifest_input.get("path"),
        )


def _check_page_spread(
    page_id: str, source: dict[str, Any], manifest_input: Any, errors: list[dict[str, Any]]
) -> None:
    """Bind a provenance cut to the matching row in the stage input."""
    if not isinstance(manifest_input, dict) or not isinstance(
        manifest_input.get("spread_split"), dict
    ):
        return
    split = manifest_input["spread_split"]
    rows = split.get("pages")
    number = source.get("page_number")
    row = (
        next(
            (item for item in rows if isinstance(item, dict) and item.get("output_page") == number),
            None,
        )
        if isinstance(rows, list)
        else None
    )
    actual = source.get("spread")
    expected = (
        {
            "source_pdf_page": row.get("source_pdf_page"),
            "half": row.get("half"),
            "crop_box": row.get("crop_box"),
        }
        if isinstance(row, dict)
        else None
    )
    valid = (
        isinstance(actual, dict)
        and expected is not None
        and all(actual.get(key) == value for key, value in expected.items())
    )
    image = actual.get("image") if isinstance(actual, dict) else None
    carrier = manifest_input.get("carrier")
    carried = isinstance(carrier, dict) and number in (carrier.get("pages") or [])
    # The run records a cut's image exactly when it rendered that cut into its carrier.
    valid = valid and (image is not None) == carried
    if image is not None:
        valid = valid and (
            isinstance(image, dict)
            and set(image) == {"sha256", "bytes", "width", "height", "dpi"}
            and _is_sha256(image.get("sha256"))
            and type(image.get("bytes")) is int
            and image["bytes"] > 0
            and type(image.get("width")) is int
            and image["width"] > 0
            and type(image.get("height")) is int
            and image["height"] > 0
            and type(image.get("dpi")) in {int, float}
            and image["dpi"] > 0
        )
    if not valid:
        _add(
            errors,
            "source_identity_mismatch",
            f"Provenance spread differs from the manifest input for {page_id}",
            page_id=page_id,
        )


def _read_hash(source: Any, route_page: dict[str, Any] | None) -> str | None:
    """The hash of the file the engine read: a carrier, page image, or source."""
    if not isinstance(source, dict):
        return None
    manifest_input = route_page.get("input") if route_page is not None else None
    if isinstance(manifest_input, dict) and (
        manifest_input.get("kind") == KIND or isinstance(manifest_input.get("carrier"), dict)
    ):
        try:
            return read_sha256(manifest_input, source["page_number"])
        except (KeyError, IndexError, TypeError):
            return None
    return source.get("sha256")


def _check_external_sources(
    inputs: Any,
    route_sources: list[Any],
    warnings: list[dict[str, Any]],
) -> None:
    if not isinstance(inputs, list):
        return
    for index, entry in enumerate(inputs):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            _add(
                warnings,
                "legacy_evidence_incomplete",
                "Manifest input lacks a source path",
            )
            continue
        route_source = route_sources[index] if index < len(route_sources) else None
        source_path = route_source if isinstance(route_source, str) else entry["path"]
        try:
            path = Path(source_path).expanduser()
        except (RuntimeError, ValueError):
            path = Path(source_path)
        expected = entry.get("sha256")
        kind = entry.get("kind")
        if kind == KIND:
            located = _check_external_images(path, entry, warnings)
            warnings.extend(snapshot_warnings(entry, located))
            continue
        try:
            present = path.is_file()
            matches = present and isinstance(expected, str) and _sha256(path) == expected
        except OSError as exc:
            _add(
                warnings,
                "source_unreadable",
                f"External source file cannot be read: {path} ({exc.strerror or exc})",
                source=str(path),
            )
            continue
        if present and not isinstance(expected, str):
            _add(
                warnings,
                "legacy_evidence_incomplete",
                f"Manifest input lacks a source hash: {path}",
                source=str(path),
            )
            continue
        if matches:
            continue
        relocated = (
            find_indexed(expected) if isinstance(expected, str) and _is_sha256(expected) else None
        )
        if relocated is not None:
            _add(
                warnings,
                "source_relocated",
                f"External source found through the source index: {path} -> {relocated}",
                source=str(path),
                located=str(relocated),
            )
        elif not present:
            _add(
                warnings,
                "source_missing",
                f"External source file is missing: {path}",
                source=str(path),
            )
        else:
            _add(
                warnings,
                "source_changed",
                f"External source file no longer matches the manifest: {path}",
                source=str(path),
            )


def _check_external_images(
    path: Path, entry: dict[str, Any], warnings: list[dict[str, Any]]
) -> Path | None:
    """Name each image that changed, went missing, was added or moved; rebuild the carrier.

    Returns where the recorded images are, if anywhere.
    """
    expected = entry.get("sha256")
    if not path.exists():
        relocated = find_indexed(expected, KIND) if isinstance(expected, str) else None
        if relocated is not None:
            _add(
                warnings,
                "source_relocated",
                f"External source found through the source index: {path} -> {relocated}",
                source=str(path),
                located=str(relocated),
            )
            return relocated
        _add(warnings, "source_missing", f"External source is missing: {path}", source=str(path))
        return None
    try:
        current = read_image_source(path)
    except (OSError, ValueError, RuntimeError) as exc:
        _add(
            warnings,
            "source_changed",
            f"External page images no longer match the manifest: {path}: {exc}",
            source=str(path),
        )
        return None
    if current.sha256 != expected:
        relocated = find_indexed(expected, KIND) if isinstance(expected, str) else None
        if relocated is not None:
            _add(
                warnings,
                "source_relocated",
                f"External source found through the source index: {path} -> {relocated}",
                source=str(path),
                located=str(relocated),
            )
            return relocated
        try:
            changes = manifest_changes(entry.get("images") or [], current.manifest())
        except (AttributeError, KeyError, TypeError) as exc:
            changes = [f"the recorded image list cannot be read ({type(exc).__name__})"]
        _add(
            warnings,
            "source_changed",
            f"External page images no longer match the manifest: {path} ({'; '.join(changes)})",
            source=str(path),
            changes=changes,
        )
        return None
    recorded = entry.get("carrier")
    if (
        isinstance(recorded, dict)
        and isinstance(recorded.get("pages"), list)
        and carrier_sha256(current, recorded["pages"]) != recorded.get("sha256")
    ):
        _add(
            warnings,
            "carrier_not_reproduced",
            f"The page-image carrier rebuilt from {path} differs from the recorded one; "
            "the images match, so the PageLedger version that wrote it differs",
            source=str(path),
        )
    return path


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _add(issues: list[dict[str, Any]], code: str, message: str, **details: Any) -> None:
    issue = {"code": code, "message": message}
    issue.update({key: value for key, value in details.items() if value is not None})
    issues.append(issue)


def _report(
    root: Path,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    counts: dict[str, int],
) -> dict[str, Any]:
    return {
        "status": "fail" if errors else "pass",
        "run_dir": str(root),
        "errors": errors,
        "warnings": warnings,
        "counts": counts,
    }
