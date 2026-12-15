"""Filesystem-native runner for PageLedger."""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from shutil import copyfile
from typing import Any, cast

import yaml

from .adapters import (
    PDF_ADAPTER_NAMES,
    PDF_ONLY_ADAPTER_NAMES,
    AdapterFailure,
    PageLedgerDiagnostic,
    PdfTextAdapter,
    adapter_page_count,
    check_recorded_names,
    load_adapter,
    named_by_record,
    native_page_pixels,
    ocr_pdf_page_count,
    paginate,
    pdf_page_count,
    trusted_endpoints,
)
from .aligner import ALIGNABLE_FORMATS, align_page, load_schema_spec
from .artifacts import (
    build_audit,
    build_manifest,
    build_rerun_manifest,
    build_route_map,
    read_jsonl,
    reads_spread_cuts,
    render_audit_markdown,
    write_json,
    write_jsonl,
    write_text_atomic,
    write_yaml,
)
from .budget import (
    BudgetExceededError,
    _budget_caps,
    _budget_error,
    _budget_warning,
    _build_cost_report,
    _derive_cost,
    _new_budget_alerts,
    _preflight_budget_error,
    _round_cost,
)
from .config import load_config
from .grading import grade_page
from .image_source import (
    KIND,
    ImageSource,
    carrier,
    is_image_source,
    read_image_source,
    read_sha256,
    source_identity,
)
from .layout import layout_sha256
from .policy import generative_page_ids, rebuild_policy_queues
from .quality import _build_quality_entry, mark_repeated_page_text, repeated_text_key
from .replay import build_reproducibility_profile
from .reports import inspect_run as inspect_run
from .reports import run_pages_csv as run_pages_csv
from .routing import load_route_map

LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
ERROR_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
PhaseObserver = Callable[[str, int], None]


class _PhaseClock:
    """Observe exclusive runner phases without affecting normal runs."""

    def __init__(self, observer: PhaseObserver | None, initial: str) -> None:
        self._observer = observer
        self._phase = initial
        self._started_at = time.perf_counter_ns() if observer is not None else None

    def switch(self, next_phase: str) -> None:
        if self._observer is None:
            return
        assert self._started_at is not None
        finished_at = time.perf_counter_ns()
        self._observer(self._phase, finished_at - self._started_at)
        self._phase = next_phase
        self._started_at = time.perf_counter_ns()

    def finish(self) -> None:
        if self._observer is None:
            return
        assert self._started_at is not None
        self._observer(self._phase, time.perf_counter_ns() - self._started_at)
        self._started_at = None


class AdapterExecutionError(RuntimeError):
    """Serializable adapter failure envelope for callers and run logs."""

    def __init__(
        self,
        *,
        adapter: str,
        page_id: str,
        status: str,
        message: str,
        stdout: str | None = None,
        stderr: str | None = None,
        trusted: bool = False,
    ) -> None:
        # Only PageLedger-authored diagnostics from built-in adapters keep their
        # text; anything else an adapter says may hold secrets or source text.
        error_type = message.partition(":")[0].strip()
        if not ERROR_TYPE_NAME.fullmatch(error_type):
            error_type = "AdapterError"
        redacted_message = message if trusted else f"{error_type}: <redacted>"
        super().__init__(f"Adapter '{adapter}' {status} for {page_id}: {redacted_message}")
        self.adapter = adapter
        self.page_id = page_id
        self.status = status
        self.message = redacted_message
        self.stdout = "<redacted>" if stdout is not None else None
        self.stderr = "<redacted>" if stderr is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": self.adapter,
            "page_id": self.page_id,
            "status": self.status,
            "message": self.message,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


def _make_log_entry(
    *,
    schema_version: str,
    run_id: str,
    page_id: str,
    adapter_name: str,
    level: str,
    status: str,
    error: dict[str, Any],
    attempt: int,
    max_retries: int,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "timestamp": _utc_now(),
        "level": level,
        "run_id": run_id,
        "page_id": page_id,
        "adapter": adapter_name,
        "status": status,
        "error": error,
        "attempt": attempt,
        "max_retries": max_retries,
    }


def _check_evidence_in_context(
    result: Any,
    *,
    root: Path,
    source_sha256: str | None,
    readable: Path,
    page_number: int,
    prompt_sha256: str,
) -> None:
    """Image evidence must belong to this run, source page and prompt."""
    if getattr(result, "input_evidence", None) is not None:
        from .image_evidence import validate_input_evidence

        validate_input_evidence(
            result.input_evidence,
            root=root,
            source_sha256=source_sha256 or _sha256_path(readable),
            page_number=page_number,
            prompt_sha256=prompt_sha256,
        )


def _extract_adapter_page(
    *,
    adapter: Any,
    source: Path,
    page: dict[str, Any],
    prompt: str | None,
    config: Any,
    run_id: str,
    log_entries: list[dict[str, Any]],
    phase_clock: _PhaseClock,
    check_result: Callable[[Any], None] | None = None,
) -> tuple[Any | None, float | None, str, int, AdapterExecutionError | None]:
    """Extract and validate one page, preserving retry evidence. ``check_result`` adds
    checks that need the run's context, so their failure is this page's failure."""
    page_id = page["page_id"]
    extraction_started_at = _utc_now()
    attempt = 1
    result: Any | None = None
    extraction_seconds: float | None = None
    for attempt in range(1, config.max_retries + 2):
        extraction_started_at = _utc_now()
        attempt_started = time.perf_counter()
        try:
            result = adapter.extract(
                source,
                page_id=page_id,
                page_number=page["page_number"],
                action=page["action"],
                prompt=prompt,
            )
            extraction_seconds = round(time.perf_counter() - attempt_started, 3)
            break
        except Exception as exc:
            trusted = isinstance(exc, PageLedgerDiagnostic) and _is_built_in(adapter)
            message = str(exc) if trusted else f"{type(exc).__name__}: {exc}"
            if isinstance(exc, AdapterFailure):
                # Its code and HTTP status were checked against an allowlist, so they
                # are safe to show whichever adapter raised it.
                status_text = "" if exc.http_status is None else f" (HTTP {exc.http_status})"
                message, trusted = f"AdapterFailure: {exc.code}{status_text}", True
            final_attempt = (
                isinstance(exc, (AdapterFailure, PageLedgerDiagnostic))
                or attempt > config.max_retries
            )
            adapter_error = AdapterExecutionError(
                adapter=adapter.name,
                page_id=page_id,
                status="failed" if final_attempt else "retry",
                message=message,
                stdout=getattr(exc, "stdout", None),
                stderr=getattr(exc, "stderr", None),
                trusted=trusted,
            )
            log_entries.append(
                _make_log_entry(
                    schema_version=config.schema_version,
                    run_id=run_id,
                    page_id=page_id,
                    adapter_name=adapter.name,
                    level="ERROR" if final_attempt else "WARNING",
                    status="failed" if final_attempt else "retry",
                    error=adapter_error.to_dict(),
                    attempt=attempt,
                    max_retries=config.max_retries,
                )
            )
            if final_attempt:
                return None, None, extraction_started_at, attempt, adapter_error
            delay = _backoff_seconds(config.retry_backoff, attempt)
            if delay > 0:
                time.sleep(delay)

    phase_clock.switch("result_validation")
    try:
        _validate_extraction_result(adapter.name, result)
        if check_result is not None:
            check_result(result)
    except Exception as exc:
        adapter_error = AdapterExecutionError(
            adapter=adapter.name,
            page_id=page_id,
            status="invalid_result",
            message=f"{type(exc).__name__}: {exc}",
            stdout=getattr(exc, "stdout", None),
            stderr=getattr(exc, "stderr", None),
        )
        log_entries.append(
            _make_log_entry(
                schema_version=config.schema_version,
                run_id=run_id,
                page_id=page_id,
                adapter_name=adapter.name,
                level="ERROR",
                status="failed",
                error=adapter_error.to_dict(),
                attempt=attempt,
                max_retries=config.max_retries,
            )
        )
        return None, None, extraction_started_at, attempt, adapter_error

    return result, extraction_seconds, extraction_started_at, attempt, None


_PAGE_ID = re.compile(r"doc_\d{4,}_page_\d{4,}")


def run(
    *,
    inputs: list[Path],
    config_path: Path,
    out_dir: Path,
    dry_run: bool,
    log_level: str = "INFO",
    pages: str | None = None,
    page_selection: list[dict[str, Any]] | None = None,
    parent_run_id: str | None = None,
    parent_quality_by_page: dict[str, dict[str, Any]] | None = None,
    source_page_counts: dict[Path, int] | None = None,
    run_depth: int = 0,
    adapter_path: Path | None = None,
    routes_path: Path | None = None,
    _loaded_adapter: Any | None = None,
    _reproducibility_profile: dict[str, Any] | None = None,
    resumable: bool = False,
    _phase_observer: PhaseObserver | None = None,
    _spread_split: dict[str, Any] | None = None,
    _spread_source_sha256: str | None = None,
) -> dict[str, Any]:
    """Execute a run, optionally retaining durable generation-zero recovery records."""
    arguments = dict(locals())
    arguments.pop("resumable")
    if not resumable:
        return _run(**arguments)
    if dry_run or parent_run_id is not None or run_depth != 0 or page_selection is not None:
        raise ValueError("--resumable supports generation-zero execute runs only")
    if _loaded_adapter is not None:
        raise ValueError("--resumable does not support replay adapter injection")
    config = load_config(config_path, validate_adapter=False)
    if config.max_retries or config.on_page_error != "stop":
        raise ValueError("--resumable requires zero retries and on_page_error: stop")
    from .checkpoint import Checkpoint, _sync_directory, writer_lock

    root = out_dir.expanduser().resolve()
    _validate_out_dir(root)
    new_directories = []
    ancestor = root
    while not ancestor.exists():
        new_directories.append(ancestor)
        ancestor = ancestor.parent
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise ValueError("Resumable output directory already exists") from exc
    for directory in reversed(new_directories):
        _sync_directory(directory.parent)
    arguments["out_dir"] = root
    arguments["inputs"] = [path.expanduser().resolve() for path in inputs]
    with writer_lock(root):
        return _run(**arguments, _checkpoint=Checkpoint(root))


def resume(
    run_dir: Path,
    *,
    adapter_path: Path | None = None,
    trust_endpoints: Iterable[str] | None = None,
    _spread_split: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Continue verified pending work in place; never repeat an ambiguous request."""
    from .checkpoint import Checkpoint, read_record, writer_lock

    root = run_dir.expanduser().resolve()
    if not root.is_dir():
        raise ValueError("Recovery run directory is missing")
    with writer_lock(root):
        if (root / "manifest.json").exists():
            job = read_record(root / "checkpoint.json")
            historical = Checkpoint(root)
            historical.job = job
            historical.check_sources()
            from .verify import verify_run

            verification = verify_run(root)
            if verification["status"] != "pass":
                raise ValueError("Finalized run verification failed; refusing resume")
            manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            if (
                manifest["run_id"] != job.get("run_id")
                or job.get("root") != str(root)
                or manifest.get("run_depth") != 0
                or manifest.get("parent_run_id") is not None
                or manifest["status"] == "failed"
            ):
                raise ValueError("Finalized run identity, lineage or status does not permit resume")
            return {
                "run_id": manifest["run_id"],
                "out_dir": str(root),
                "dry_run": False,
                "execution_mode": "execute",
                "status": manifest["status"],
                "summary": manifest["summary"],
                "resumed": True,
            }
        checkpoint = Checkpoint(root, existing=True)
        snapshot = root / "config-snapshot.yml"
        # The snapshot came with the run folder: code it names runs only from --adapter-path,
        # and pages go off this machine only to a server the user named. Both are refused
        # before recovery touches anything.
        recorded = load_config(snapshot, validate_adapter=False)
        endpoints = trusted_endpoints(trust_endpoints)
        check_recorded_names(
            recorded.named_adapters,
            [recorded.classify_hook] if recorded.classify_hook else [],
            "run",
            root,
            adapter_path,
            endpoints,
        )
        checkpoint.require_resumable()
        assert checkpoint.job is not None
        job = checkpoint.job
        # The checkpoint keeps the recorded paths as source identity; reads go
        # wherever the verified bytes are now (the source index may relocate them).
        with named_by_record("run", root, adapter_path, endpoints):
            return _run(
                inputs=[checkpoint.sources[item["path"]] for item in job["inputs"]],
                config_path=snapshot,
                out_dir=root,
                dry_run=False,
                log_level=job["log_level"],
                adapter_path=adapter_path,
                _checkpoint=checkpoint,
                _spread_split=_spread_split,
            )


def _run(**arguments: Any) -> dict[str, Any]:
    # Carriers for page-image sources exist only while the run reads its pages.
    with ExitStack() as carriers:
        return _run_pages(**arguments, _carriers=carriers)


def _run_pages(
    *,
    inputs: list[Path],
    config_path: Path,
    out_dir: Path,
    dry_run: bool,
    log_level: str = "INFO",
    pages: str | None = None,
    page_selection: list[dict[str, Any]] | None = None,
    parent_run_id: str | None = None,
    parent_quality_by_page: dict[str, dict[str, Any]] | None = None,
    source_page_counts: dict[Path, int] | None = None,
    run_depth: int = 0,
    adapter_path: Path | None = None,
    routes_path: Path | None = None,
    _loaded_adapter: Any | None = None,
    _reproducibility_profile: dict[str, Any] | None = None,
    _phase_observer: PhaseObserver | None = None,
    _checkpoint: Any | None = None,
    _spread_split: dict[str, Any] | None = None,
    _spread_source_sha256: str | None = None,
    _carriers: ExitStack,
) -> dict[str, Any]:
    """Run the alpha PageLedger loop.

    ``pages`` limits a single-input run to the listed source pages
    (e.g. ``"1-8,81,100-110"``). Page ids keep the source numbering, so the
    ledger stays truthful about which physical pages were extracted —
    unlike splitting the PDF beforehand, which renumbers them.

    When ``page_selection`` is given (by ``rerun``), only the listed
    ``(source, page_number)`` pairs are planned and extracted, keeping their
    original ``page_id`` values for cross-run traceability. ``parent_run_id``
    and ``run_depth`` record rerun lineage in the manifest and the next
    rerun manifest. ``adapter_path`` is a directory prepended to ``sys.path``
    so custom adapters can be loaded without setting PYTHONPATH.
    """

    phase_clock = _PhaseClock(_phase_observer, "plan_setup")
    log_level = _normalize_log_level(log_level)
    execution_mode = "dry_run" if dry_run else "execute"
    _apply_adapter_path(adapter_path)
    # Construct adapters once in the execution path. Direct callers of
    # load_config retain its validation behavior.
    config = load_config(config_path, validate_adapter=False)
    if _checkpoint is None or _checkpoint.job is None:
        if _loaded_adapter is None:
            # A new run starts from the user's own config (replay reruns a recorded one).
            config.refuse_new_run_slips()
    effective_adapter_name, effective_adapter_options = _effective_adapter(config, run_depth)
    adapter_order = config.adapter_order
    adapter_order_names = (
        [str(entry["adapter"]) for entry in adapter_order] if adapter_order is not None else None
    )
    escalation: dict[str, Any] | None = (
        {
            "adapter_order": adapter_order_names,
            "step": run_depth,
        }
        if adapter_order_names is not None
        else None
    )
    if routes_path is not None and (pages is not None or page_selection is not None):
        raise ValueError("--routes cannot be combined with --pages or rerun page selection")
    adapter = _loaded_adapter
    if adapter is None and (not dry_run or routes_path is not None):
        if effective_adapter_name is not None:
            adapter = load_adapter(effective_adapter_name, effective_adapter_options)
            if callable(getattr(adapter, "close", None)):
                _carriers.callback(adapter.close)
    recovery_job = _checkpoint.job if _checkpoint is not None else None
    spread_input_record = None
    spread_map = _spread_split
    spread_settings = None
    spread_output_count = None
    if recovery_job is not None and recovery_job.get("inputs"):
        recovered_input = recovery_job["inputs"][0]
        spread_input_record = recovered_input.get("spread_split")
        if isinstance(spread_input_record, dict):
            processing = config.data.get("processing") or {}
            spread_settings = (
                processing.get("spread_split") if isinstance(processing, dict) else None
            )
            spread_map = {
                **(spread_settings or {}),
                "sha256": spread_input_record["sha256"],
                "pages": spread_input_record["pages"],
            }
            # The run kept only its own rows. The job that resumes it passes the whole
            # map, whose hash covers the PDF's page count.
            if (
                _spread_split is not None
                and _spread_split.get("sha256") == spread_input_record["sha256"]
            ):
                spread_map["source_page_count"] = _spread_split["source_page_count"]
            _spread_source_sha256 = recovered_input["sha256"]
            spread_output_count = recovered_input["page_count"]
    elif spread_map is not None:
        processing = config.data.get("processing") or {}
        spread_settings = processing.get("spread_split") if isinstance(processing, dict) else None
        if spread_settings is None:
            spread_settings = {
                key: spread_map[key] for key in ("aspect_threshold", "order", "dpi", "max_side")
            }
            if "keep_whole" in spread_map:
                spread_settings["keep_whole"] = ",".join(map(str, spread_map["keep_whole"]))
        spread_output_count = len(spread_map["pages"])
    if not dry_run and routes_path is None and recovery_job is None and not config.has_page_types:
        raise ValueError(
            "No extraction route: this config has no taxonomy.page_types, so every page "
            "would go to review and nothing would be extracted. Add taxonomy.page_types "
            "(pageledger init --run writes a working example), pass --routes with a "
            "reviewed route map, or use --adapter for a quick run. For an intentional "
            "review-only run, map a page type to default_action: review."
        )
    if (
        not dry_run
        and routes_path is None
        and recovery_job is None
        and _requires_adapter(config.default_action)
    ):
        if effective_adapter_name is None:
            raise ValueError(
                "No configured adapter; set run.adapter or run.adapter_order in the config"
            )
        assert adapter is not None
        action = config.default_action
        if _requires_adapter(action) and not adapter.supports(action):
            raise ValueError(f"Adapter '{adapter.name}' does not support action '{action}'")

    from ._session_cache import current_session_cache

    cache = current_session_cache()
    adapter_profile = (
        _reproducibility_profile
        if _loaded_adapter is not None
        else (
            cache.reproducibility_profile(adapter, lambda: build_reproducibility_profile(adapter))
            if cache is not None
            else build_reproducibility_profile(adapter)
        )
        if adapter is not None and not dry_run
        else None
    )

    if recovery_job is not None:
        from .checkpoint import adapter_identity

        if adapter_identity(adapter, adapter_profile) != recovery_job["identity"]:
            raise ValueError("Recovery adapter or package identity changed")
    started_at = recovery_job["started_at"] if recovery_job else _utc_now()
    run_id = recovery_job["run_id"] if recovery_job else f"run-{_utc_now_compact()}"
    selection_by_source: dict[Path, list[dict[str, Any]]] | None = None
    skipped_inputs: list[Path] = []
    if page_selection is None:
        input_paths, skipped_inputs = _expand_inputs(inputs)
    else:
        selection_by_source = _group_selection(page_selection)
        input_paths = list(selection_by_source)
    selected_page_numbers: list[int] | None = None
    if pages is not None:
        if len(input_paths) != 1:
            raise ValueError("--pages requires a single input file")
        selected_page_numbers = _parse_pages_expression(pages)
    images: dict[Path, ImageSource] = {}
    for path in input_paths:
        if is_image_source(path):
            images[path] = read_image_source(path)
            skipped_inputs.extend(path / name for name in images[path].skipped)
    _validate_adapter_inputs(input_paths, adapter_name=effective_adapter_name, images=images)

    def count_pages(source: Path) -> int:
        if source in images:
            return len(images[source].pages)
        if spread_map is not None:
            if spread_output_count is None:
                raise ValueError("Spread split output page count is missing")
            return spread_output_count
        return _planned_page_count(source, adapter=adapter, adapter_name=effective_adapter_name)

    if (
        spread_map is None
        and adapter is not None
        and not dry_run
        and callable(getattr(adapter, "preflight", None))
    ):
        if cache is not None:
            cache.preflight_once(adapter, input_paths)
        else:
            adapter.preflight(input_paths)
    if _checkpoint is None:
        _validate_out_dir(out_dir)

    imported_routes: dict[str, Any] | None = None
    route_warnings: list[str] = []
    page_counts: dict[Path, int] = {}
    if routes_path is not None:
        for source in input_paths:
            page_counts[source.resolve()] = count_pages(source)
        taxonomy = config.data.get("taxonomy") or {}
        page_types = set((taxonomy.get("page_types") or {}).keys())
        imported_routes, route_warnings = load_route_map(
            routes_path,
            inputs=input_paths,
            page_counts=page_counts,
            page_types=page_types,
        )
        actions = {
            page["action"]
            for document in imported_routes["documents"]
            for page in document["pages"]
            if _requires_adapter(page["action"])
        }
        if actions and adapter is None:
            raise ValueError(
                "No configured adapter; set run.adapter or run.adapter_order in the config"
            )
        for action in sorted(actions):
            assert adapter is not None
            if not adapter.supports(action):
                raise ValueError(f"Adapter '{adapter.name}' does not support action '{action}'")

    documents: list[dict[str, Any]] = []
    input_entries: list[dict[str, Any]] = []
    spread_data_by_path: dict[Path, bytes] = {}
    quarantine_queue: list[dict[str, Any]] = []
    provenance_entries: list[dict[str, Any]] = []
    extractor_entries: list[dict[str, Any]] = []
    log_entries: list[dict[str, Any]] = []
    usage_entries: list[dict[str, Any]] = []
    quality_entries: list[dict[str, Any]] = []
    repeated_text_keys: dict[str, str] = {}
    schema_spec = load_schema_spec(config.data)
    alignments: dict[str, dict[str, Any]] = {}
    pages_extracted = 0
    pages_failed = 0
    pages_not_attempted = 0
    tokens_total = 0
    estimated_cost_usd = 0.0
    cost_is_partial = False
    cost_bases: set[str] = set()
    extraction_seconds_values: list[float] = []
    budget_alerts: list[dict[str, Any]] = []
    alerted_budget_units: set[str] = set()
    unknown_capped: set[str] = set()
    failure_error: RuntimeError | None = None
    halt_reason: str | None = None
    attempted_page_ids: set[str] = set()
    consecutive_failures = 0

    prompt = config.default_prompt
    parent_routes: dict[str, dict[str, Any]] = {}
    imported_by_source = {
        Path(document["source"]): document
        for document in (imported_routes or {}).get("documents", [])
    }
    if recovery_job is not None:
        documents = recovery_job["documents"]
        input_entries = recovery_job["inputs"]
        imported_routes = recovery_job["imported_routes"]
        route_warnings = recovery_job["route_warnings"]
    else:
        for document_index, source in enumerate(input_paths, start=1):
            resolved_source = source.resolve()
            if imported_routes is not None:
                imported_document = imported_by_source[resolved_source]
                page_count = page_counts[resolved_source]
                routed_pages = [dict(page) for page in imported_document["pages"]]
            elif selection_by_source is None:
                page_count = count_pages(source)
                page_numbers: Sequence[int] = range(1, page_count + 1)
                if selected_page_numbers is not None:
                    highest = selected_page_numbers[-1]
                    if highest > page_count:
                        raise ValueError(
                            f"--pages selects page {highest} but {source} has {page_count} pages"
                        )
                    page_numbers = selected_page_numbers
                planned = [
                    (f"doc_{document_index:04d}_page_{page_number:04d}", page_number)
                    for page_number in page_numbers
                ]
            else:
                selected = selection_by_source[source]
                declared_page_count = (
                    source_page_counts.get(source.resolve())
                    if source_page_counts is not None
                    else None
                )
                page_count = (
                    declared_page_count if declared_page_count is not None else count_pages(source)
                )
                planned = [(item["page_id"], int(item["page_number"])) for item in selected]
                parent_routes.update(
                    (item["page_id"], item["route"]) for item in selected if item.get("route")
                )
                if any(page_number > page_count for _, page_number in planned):
                    raise ValueError(
                        f"Rerun selection exceeds the recorded source page count for {source}"
                    )
            if imported_routes is None:
                routed_pages = []
                for page_id, page_number in planned:
                    parent_route = parent_routes.get(page_id)
                    if parent_route is not None and not dry_run:
                        routed_pages.append(_rerun_route(config, parent_route))
                        continue
                    action = "review" if dry_run else config.default_action
                    reason = _route_reason(action=action, dry_run=dry_run)
                    page = {
                        "page_id": page_id,
                        "page_number": page_number,
                        "type": config.default_review_type,
                        "confidence": None,
                        "action": action,
                        "reason": reason,
                    }
                    if prompt is not None:
                        page["prompt"] = prompt
                    if _requires_adapter(action) and config.review_after_extraction(
                        config.default_review_type
                    ):
                        page["review"] = True
                    routed_pages.append(page)
            try:
                if source in images:
                    source_sha256 = images[source].sha256
                elif spread_map is not None:
                    from .spread_split import read_verified

                    data, source_sha256 = (
                        cache.source_bytes(source, _spread_source_sha256)
                        if cache is not None
                        else read_verified(source, _spread_source_sha256)
                    )
                    spread_data_by_path[source] = data
                else:
                    source_sha256 = _sha256_path(source)
            except OSError as exc:
                raise RuntimeError(f"Cannot read input file '{source}': {exc}") from exc
            input_entry: dict[str, Any] = {
                "path": str(source),
                "sha256": source_sha256,
                "page_count": page_count,
            }
            if source in images:
                input_entry.update(kind=KIND, images=images[source].manifest())
                if images[source].fetch is not None:
                    input_entry["iiif"] = images[source].fetch
            if spread_map is not None:
                from .spread_split import renderer_version

                rows_by_number = {row["output_page"]: row for row in spread_map["pages"]}
                input_entry["spread_split"] = {
                    "sha256": spread_map["sha256"],
                    "renderer": renderer_version(),
                    "pages": [rows_by_number[page["page_number"]] for page in routed_pages],
                }
            if selected_page_numbers is not None:
                input_entry["pages"] = pages
            elif selection_by_source is not None:
                input_entry["pages"] = ",".join(
                    str(item["page_number"]) for item in selection_by_source[source]
                )
            input_entries.append(input_entry)
            declared_sha256 = (
                imported_by_source[resolved_source].get("source_sha256")
                if imported_routes is not None
                else None
            )
            if declared_sha256 is not None and declared_sha256 != source_sha256:
                raise ValueError(f"Route map source_sha256 does not match input: {source}")
            documents.append(
                {
                    "source": str(resolved_source),
                    "source_sha256": source_sha256,
                    "page_count": page_count,
                    "pages": routed_pages,
                }
            )

    # Fresh and recovered plans share the same accounting. Input paths retain
    # their original spelling for adapter calls and provenance.
    planned_pages = [
        (Path(input_entry["path"]), page)
        for input_entry, document in zip(input_entries, documents, strict=True)
        for page in document["pages"]
    ]
    source_sha256_map = {Path(item["path"]): item["sha256"] for item in input_entries}
    input_entries_by_path = {Path(item["path"]): item for item in input_entries}
    readable_sources: dict[Path, Path] = {}
    if _checkpoint is not None and recovery_job is not None:
        located = _checkpoint.sources or _checkpoint.check_sources()
        readable_sources = {Path(recorded): path for recorded, path in located.items()}
    review_queue = [
        _review_queue_entry(page) for _, page in planned_pages if page["action"] == "review"
    ]
    pages_total = len(planned_pages)
    pages_routed_review = len(review_queue)
    pages_skipped = sum(page["action"] == "skip" for _, page in planned_pages)

    if recovery_job is not None:
        for _source, page in planned_pages:
            if _requires_adapter(page["action"]) and (
                adapter is None or not adapter.supports(page["action"])
            ):
                raise ValueError("Recovery adapter does not support a saved planned action")
    if parent_routes and not dry_run:
        for action in sorted({page["action"] for _, page in planned_pages}):
            if _requires_adapter(action) and (adapter is None or not adapter.supports(action)):
                raise ValueError(
                    f"The parent run routed pages to '{action}', which the rerun's adapter "
                    f"'{getattr(adapter, 'name', None)}' does not support"
                )
    # Only pages routed to the adapter count against max_pages; skip and review routes
    # (and a dry run, which extracts nothing) cost nothing.
    pages_to_extract = sum(
        not dry_run and _requires_adapter(page["action"]) for _, page in planned_pages
    )
    preflight_error = _preflight_budget_error(config=config, pages_total=pages_to_extract)
    if preflight_error is not None:
        raise BudgetExceededError(preflight_error)

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "raw").mkdir(exist_ok=True)
    (out_dir / "normalized").mkdir(exist_ok=True)

    config_snapshot = out_dir / "config-snapshot.yml"
    if recovery_job is None:
        if _checkpoint is None:
            copyfile(config_path, config_snapshot)
        else:
            from .checkpoint import atomic_bytes

            atomic_bytes(config_snapshot, config_path.read_bytes())
    skipped_input_names = (
        list(recovery_job.get("skipped_inputs", []))
        if recovery_job is not None
        else [path.name for path in skipped_inputs]
    )
    # What each page-image document's engine reads: a carrier PDF, or with an adapter
    # that reads images and not PDFs, the page images themselves.
    image_documents: dict[Path, ImageSource] = {}
    carrier_paths: dict[Path, Path] = {}
    input_types = getattr(adapter, "input_types", ())
    reads_images = "image" in input_types and "pdf" not in input_types
    # Built-in pdf_text renders nothing, so its carrier holds no image bytes.
    reads_text = isinstance(adapter, PdfTextAdapter)
    spread_rows_by_path: dict[Path, dict[int, dict[str, Any]]] = {}
    for input_path, input_entry, document in zip(
        input_paths, input_entries, documents, strict=True
    ):
        if isinstance(input_entry.get("spread_split"), dict):
            from .spread_split import CutError, renderer_version, verify_page_sizes
            from .spread_split import image_source as spread_image_source

            source = Path(input_entry["path"])
            readable = readable_sources.get(source, input_path)
            split_input = input_entry["spread_split"]
            source_data = spread_data_by_path.get(input_path)
            if source_data is None:
                # A recovered run reads its source again. Nothing is sent before the
                # cuts exist, so a failed read leaves the run as it was.
                from .spread_split import read_verified

                try:
                    source_data, _actual_sha256 = (
                        cache.source_bytes(readable, input_entry["sha256"])
                        if cache is not None
                        else read_verified(readable, input_entry["sha256"])
                    )
                except OSError as exc:
                    raise CutError(f"Cannot read input file '{readable}': {exc}") from exc
                except ValueError as exc:
                    raise CutError(str(exc)) from exc
            settings_value = spread_settings
            if settings_value is None:
                if spread_map is None:
                    raise ValueError("Spread split page map is missing")
                settings_value = {
                    key: spread_map[key] for key in ("aspect_threshold", "order", "dpi", "max_side")
                }
            # With the PDF's page count the check covers the whole source under the key
            # every stage of a job shares, so a job session asks pdfinfo once.
            geometry = {**settings_value, **split_input}
            if spread_map is not None and "source_page_count" in spread_map:
                geometry["source_page_count"] = spread_map["source_page_count"]
            verify_page_sizes(
                source_data,
                geometry,
                source_sha256=input_entry["sha256"],
                cache=cache,
            )
            rows_by_number = {row["output_page"]: row for row in split_input["pages"]}
            spread_rows_by_path[source] = rows_by_number
            read_pages = sorted(
                page["page_number"]
                for page in document["pages"]
                if _requires_adapter(page["action"])
            )
            carried = [] if reads_text else read_pages
            runtime_record = {
                **settings_value,
                **split_input,
                "output_page_count": input_entry["page_count"],
            }
            split_images = spread_image_source(readable, source_data, runtime_record, carried)
            image_documents[source] = split_images
            if dry_run or adapter is None or not read_pages:
                continue
            path, sha256 = _carriers.enter_context(carrier(split_images, carried))
            if recovery_job is None:
                input_entry["carrier"] = {"sha256": sha256, "derived": True, "pages": carried}
            elif input_entry.get("carrier", {}).get("sha256") != sha256 or _cuts_differ(
                _checkpoint, document, split_images
            ):
                recorded = split_input.get("renderer")
                current = renderer_version()
                if recorded != current:
                    raise CutError(
                        f"This stage was cut with {recorded}; this machine has {current}. "
                        "Finish it with the Poppler that cut it"
                    )
                raise CutError(
                    f"This stage's pages were cut again with {current} and the cuts differ "
                    "from the recorded ones"
                )
            carrier_paths[source] = path
            continue
        if input_entry.get("kind") != KIND:
            continue
        image_documents[Path(input_entry["path"])] = images[input_path]
        read_pages = sorted(
            page["page_number"] for page in document["pages"] if _requires_adapter(page["action"])
        )
        if dry_run or adapter is None or reads_images or not read_pages:
            continue
        carried = [] if reads_text else read_pages
        path, sha256 = _carriers.enter_context(carrier(images[input_path], carried))
        if recovery_job is None:
            input_entry["carrier"] = {"sha256": sha256, "derived": True, "pages": carried}
        elif input_entry.get("carrier", {}).get("sha256") != sha256:
            raise ValueError("Recovery page-image carrier differs from the recorded one")
        carrier_paths[Path(input_entry["path"])] = path

    if _checkpoint is not None and recovery_job is None:
        from .checkpoint import adapter_identity

        job_plan: dict[str, Any] = {
            "run_id": run_id,
            "started_at": started_at,
            "root": str(out_dir),
            "config_sha256": _sha256_path(config_snapshot),
            "config_source_path": str(config_path.resolve()),
            "identity": adapter_identity(adapter, adapter_profile),
            "inputs": input_entries,
            "documents": documents,
            "imported_routes": imported_routes,
            "route_warnings": route_warnings,
            "routing": (
                {
                    "source_path": str(routes_path.expanduser().resolve()),
                    "sha256": _sha256_path(routes_path),
                    "source_run_id": imported_routes["run_id"],
                }
                if routes_path is not None and imported_routes is not None
                else None
            ),
            "log_level": log_level,
        }
        if skipped_input_names:
            job_plan["skipped_inputs"] = skipped_input_names
        _checkpoint.initialize(job_plan)

    # One metadata template serves extracted and route-only runs.
    adapter_input_types: list[str] = []
    adapter_output_types: list[str] = []
    adapter_capabilities: list[str] = []
    extractor_template: dict[str, Any] = {}
    if adapter is not None:
        adapter_input_types = list(getattr(adapter, "input_types", ()))
        adapter_output_types = list(getattr(adapter, "output_types", ()))
        adapter_capabilities = list(getattr(adapter, "capabilities", ()))
        extractor_template = {
            "name": adapter.name,
            "adapter": adapter.name,
            "model": None,
            "version": adapter.version,
            "prompt_hash": _sha256_text(config.default_prompt or ""),
            "deterministic": adapter.deterministic,
            "input_types": adapter_input_types,
            "output_types": adapter_output_types,
            "capabilities": adapter_capabilities,
        }
        if adapter_profile is not None:
            extractor_template["reproducibility_profile"] = adapter_profile
        if effective_adapter_options:
            extractor_template["options"] = dict(effective_adapter_options)

    for source, page in planned_pages:
        phase_clock.switch("page_control")
        action = cast(str, page["action"])
        if dry_run or adapter is None or action in {"review", "skip"}:
            continue
        page_id = cast(str, page["page_id"])
        new_adapter_call = _checkpoint is None or _checkpoint.records[page_id]["state"] == "pending"
        if new_adapter_call:
            # Saved results still need replay at the cap; only new calls stop.
            stop = next(
                (
                    f"Budget reached before {page_id}: {unit}={current} max_{unit}={cap}"
                    for unit, cap, current in _budget_caps(
                        config,
                        pages_total=pages_extracted,
                        tokens_total=tokens_total,
                        estimated_cost_usd=estimated_cost_usd,
                    )
                    if current >= cap
                ),
                None,
            )
            if stop is None and unknown_capped:
                unit = sorted(unknown_capped)[0]
                stop = (
                    f"Budget cannot be checked before {page_id}: the adapter did not report "
                    f"the {unit} an earlier page used, so max_{unit} cannot be enforced. Set "
                    "run.pricing for the adapter, or run.budget.unknown_usage: continue to go "
                    "on without the check"
                )
            if stop is not None:
                failure_error = BudgetExceededError(stop)
                halt_reason = "budget"
                log_entries.append(
                    {
                        "schema_version": config.schema_version,
                        "timestamp": _utc_now(),
                        "level": "ERROR",
                        "run_id": run_id,
                        "page_id": page_id,
                        "adapter": adapter.name,
                        "status": "budget_exceeded",
                        "error": stop,
                    }
                )
                break
        attempted_page_ids.add(page_id)
        page_prompt = cast(str | None, page.get("prompt"))
        prompt_hash = _sha256_text(page_prompt or "")
        readable = readable_sources.get(source, source)
        reading, reading_sha256, page_image = readable, None, None
        if source in image_documents:
            page_image = image_documents[source].page(page["page_number"])
            reading = carrier_paths.get(source, page_image.path)
            reading_sha256 = read_sha256(input_entries_by_path[source], page["page_number"])

        check_evidence = functools.partial(
            _check_evidence_in_context,
            root=out_dir,
            source_sha256=reading_sha256,
            readable=readable,
            page_number=cast(int, page["page_number"]),
            prompt_sha256=prompt_hash,
        )
        phase_clock.switch("adapter_call")
        try:
            extract = _extract_adapter_page
            extract_kwargs: dict[str, Any] = {
                "config": config,
                "run_id": run_id,
                "log_entries": log_entries,
                "phase_clock": phase_clock,
                "check_result": check_evidence,
            }
            if _checkpoint is not None:
                extract = _checkpoint.extract
                extract_kwargs = {}
            result, extraction_seconds, extraction_started_at, attempt, adapter_error = extract(
                adapter=adapter,
                source=reading,
                page=page,
                prompt=page_prompt,
                **extract_kwargs,
            )
        finally:
            phase_clock.switch("page_control")
        if adapter_error is not None:
            pages_failed += 1
            consecutive_failures += 1
            review_queue.append(_review_queue_entry(page, "extraction_failed"))
            if config.on_page_error == "stop":
                failure_error = adapter_error
                halt_reason = "failure"
                break
            if (
                config.max_consecutive_failures > 0
                and consecutive_failures >= config.max_consecutive_failures
            ):
                failure_error = RuntimeError(
                    f"Circuit breaker opened after {consecutive_failures} consecutive page failures"
                )
                halt_reason = "failure"
                break
            continue
        assert result is not None
        if _checkpoint is not None:
            # A fresh call was checked in extraction; a saved one is checked again here.
            check_evidence(result)
        consecutive_failures = 0
        phase_clock.switch("raw_artifact")
        raw_artifact = Path("raw") / f"{page_id}.{_artifact_extension(result.format)}"
        raw_text = (
            result.content
            if isinstance(result.content, str)
            else json.dumps(result.content, ensure_ascii=False, allow_nan=False)
        )
        if _checkpoint is not None:
            from .checkpoint import atomic_bytes

            if _checkpoint.records[page_id]["state"] != "completed":
                atomic_bytes(out_dir / raw_artifact, raw_text.encode("utf-8"))
        else:
            write_text_atomic(out_dir / raw_artifact, raw_text)
        raw_sha256 = _sha256_path(out_dir / raw_artifact)
        phase_clock.switch("usage_budget_provenance")
        usage = _canonical_usage(result.usage)
        page_tokens = usage.get("tokens")
        page_cost, page_cost_basis = _derive_cost(
            usage,
            cost_per_page=config.cost_per_page,
            cost_per_1k_tokens=config.cost_per_1k_tokens,
        )
        pages_extracted += int(usage["pages"])
        if isinstance(page_tokens, int):
            tokens_total += page_tokens
        if extraction_seconds is not None:
            extraction_seconds_values.append(extraction_seconds)
        if page_cost is None:
            cost_is_partial = True
        else:
            assert page_cost_basis is not None
            cost_bases.add(page_cost_basis)
            estimated_cost_usd = _round_cost(estimated_cost_usd + page_cost)
        # A cap on a unit the adapter does not report cannot hold; an adapter that
        # declares itself local costs nothing to call again.
        if "local" not in adapter_capabilities and config.budget_unknown_usage == "stop":
            if config.budget_max_tokens is not None and not isinstance(page_tokens, int):
                unknown_capped.add("tokens")
            if config.budget_max_usd is not None and page_cost is None:
                unknown_capped.add("usd")
        usage_entries.append(usage)
        budget_error = _budget_error(
            config=config,
            page_id=page_id,
            pages_total=pages_extracted,
            tokens_total=tokens_total,
            estimated_cost_usd=estimated_cost_usd,
        )
        new_budget_alerts = _new_budget_alerts(
            config=config,
            page_id=page_id,
            timestamp=extraction_started_at,
            pages_total=pages_extracted,
            tokens_total=tokens_total,
            estimated_cost_usd=estimated_cost_usd,
            alerted_units=alerted_budget_units,
        )
        budget_alerts.extend(new_budget_alerts)
        alerted_budget_units.update(str(alert["unit"]) for alert in new_budget_alerts)
        # Preserve the v0.1 per-page log contract: once a threshold is
        # reached, later pages retain the scalar warning. The structured
        # alert list above separately records one first crossing per unit.
        budget_warning = _budget_warning(
            config=config,
            pages_total=pages_extracted,
            tokens_total=tokens_total,
            estimated_cost_usd=estimated_cost_usd,
        )
        extractor_entry = {**extractor_template, "model": result.model, "prompt_hash": prompt_hash}
        if extractor_entry not in extractor_entries:
            extractor_entries.append(extractor_entry)
        provenance_entries.append(
            _build_provenance_entry(
                schema_version=config.schema_version,
                run_id=run_id,
                page=page,
                source=source,
                source_sha256=(
                    read_sha256(input_entries_by_path[source], page["page_number"])
                    if spread_rows_by_path.get(source)
                    else source_sha256_map[source]
                ),
                adapter=adapter,
                result=result,
                usage=usage,
                raw_artifact=raw_artifact,
                raw_sha256=raw_sha256,
                prompt_hash=prompt_hash,
                timestamp=extraction_started_at,
                extraction_seconds=extraction_seconds,
                adapter_input_types=adapter_input_types,
                adapter_output_types=adapter_output_types,
                adapter_capabilities=adapter_capabilities,
                page_cost=page_cost,
                page_cost_basis=page_cost_basis,
                source_detail=_source_detail(
                    readable,
                    page,
                    adapter,
                    page_image,
                    spread_rows_by_path.get(source, {}).get(page["page_number"]),
                ),
            )
        )
        phase_clock.switch("quality")
        quality_entries.append(
            _build_quality_entry(
                schema_version=config.schema_version,
                page=page,
                # A page read through a carrier is an image: the archival file is not
                # opened again, and a cut page's number is not a PDF page number.
                source=None if source in image_documents else readable,
                result=result,
                adapter=adapter,
                parent_quality=(parent_quality_by_page or {}).get(page_id),
                language=config.language,
            )
        )
        repeat_key = repeated_text_key(result.content)
        if repeat_key is not None:
            repeated_text_keys[page_id] = repeat_key
        phase_clock.switch("alignment")
        if schema_spec is not None and result.format in ALIGNABLE_FORMATS:
            alignment = align_page(
                result.content,
                result.format,
                schema_spec,
                page=page,
                run_id=run_id,
                schema_version=config.schema_version,
                raw_artifact=raw_artifact.as_posix(),
            )
            if alignment is not None:
                normalized_path = out_dir / "normalized" / f"{page_id}.json"
                if _checkpoint is not None:
                    from .checkpoint import atomic_bytes

                    if _checkpoint.records[page_id]["state"] != "completed":
                        atomic_bytes(
                            normalized_path,
                            (
                                json.dumps(
                                    alignment,
                                    ensure_ascii=False,
                                    sort_keys=True,
                                    indent=2,
                                    allow_nan=False,
                                )
                                + "\n"
                            ).encode(),
                        )
                else:
                    write_json(normalized_path, alignment)
                alignments[page_id] = alignment
        if _checkpoint is not None:
            _checkpoint.complete(
                page_id,
                provenance=provenance_entries[-1],
                quality=quality_entries[-1],
                alignment=alignments.get(page_id),
            )
        phase_clock.switch("page_log_control")
        log_entries.append(
            {
                "schema_version": config.schema_version,
                "timestamp": extraction_started_at,
                "level": "ERROR" if budget_error else "INFO",
                "run_id": run_id,
                "page_id": page_id,
                "adapter": adapter.name,
                "status": "budget_exceeded" if budget_error else "extracted",
                "error": budget_error,
                "budget_warning": None if budget_error else budget_warning,
                "attempt": attempt,
            }
        )
        if budget_error is not None:
            failure_error = BudgetExceededError(budget_error)
            halt_reason = "budget"
            break

    if _checkpoint is not None:
        _checkpoint.check_sources()
    phase_clock.switch("halt_accounting_route")
    if halt_reason is not None:
        reason = (
            "not_attempted_after_budget"
            if halt_reason == "budget"
            else "not_attempted_after_failure"
        )
        for _source, page in planned_pages:
            if (
                _requires_adapter(cast(str, page["action"]))
                and page["page_id"] not in attempted_page_ids
            ):
                pages_not_attempted += 1
                review_queue.append(_review_queue_entry(page, reason))

    route_map = build_route_map(
        schema_version=config.schema_version,
        run_id=run_id,
        generated_at=(imported_routes or {}).get("generated_at", started_at),
        documents=documents,
        classifier=(imported_routes or {}).get("classifier"),
    )
    write_yaml(out_dir / "route-map.yml", route_map)

    phase_clock.switch("grading")
    mark_repeated_page_text(quality_entries, repeated_text_keys)
    for entry in quality_entries:
        entry.update(
            grade_page(
                entry,
                alignments.get(entry["page_id"]),
                config.grading_thresholds,
                quality_floors=schema_spec.quality if schema_spec else None,
            )
        )

    quality_warning_pages = sum(1 for entry in quality_entries if entry.get("warnings"))

    # A route-only execute run can have no extracted page while still having
    # adapter evidence suitable for a later bundle.
    if (
        not dry_run
        and adapter is not None
        and not extractor_entries
        and planned_pages
        and all(cast(str, page["action"]) in {"review", "skip"} for _source, page in planned_pages)
    ):
        extractor_entries.append(extractor_template)

    phase_clock.switch("policy_queues")
    routes = {page["page_id"]: page for document in documents for page in document["pages"]}
    review_queue, quarantine_queue = rebuild_policy_queues(
        config=config,
        quality_entries=quality_entries,
        alignments=alignments,
        routes=routes,
        review_queue=review_queue,
        quarantine_queue=quarantine_queue,
        generative_pages=generative_page_ids(provenance_entries),
    )

    phase_clock.switch("models")
    if failure_error:
        status = "failed"
    elif dry_run or pages_failed or pages_routed_review:
        status = "partial"
    else:
        status = "completed"
    quarantined_page_ids = {item["page_id"] for item in quarantine_queue}
    manifest = build_manifest(
        schema_version=config.schema_version,
        run_id=run_id,
        execution_mode=execution_mode,
        started_at=started_at,
        completed_at=_utc_now(),
        inputs=input_entries,
        parent_run_id=parent_run_id,
        run_depth=run_depth,
        config_sha256=_sha256_path(config_snapshot),
        config_source_paths=[
            (
                _checkpoint.job["config_source_path"]
                if _checkpoint is not None
                else str(config_path.resolve())
            )
        ],
        dataset_citation=config.dataset_citation,
        pages_total=pages_total,
        pages_extracted=pages_extracted,
        pages_failed=pages_failed,
        pages_not_attempted=pages_not_attempted,
        pages_skipped=pages_skipped,
        pages_routed_review=pages_routed_review,
        pages_quarantined=len(quarantined_page_ids),
        records_normalized=sum(len(alignment["records"]) for alignment in alignments.values()),
        estimated_cost_usd=estimated_cost_usd,
        quality_warning_pages=quality_warning_pages,
        status=status,
        extractors=extractor_entries,
        skipped_inputs=skipped_input_names,
        routing=(
            _checkpoint.job["routing"]
            if _checkpoint is not None
            else (
                {
                    "source_path": str(routes_path.expanduser().resolve()),
                    "sha256": _sha256_path(routes_path),
                    "source_run_id": imported_routes["run_id"],
                }
                if routes_path is not None and imported_routes is not None
                else None
            )
        ),
        escalation=escalation,
    )
    audit = build_audit(
        schema_version=config.schema_version,
        run_id=run_id,
        review_queue=review_queue,
        quarantine_queue=quarantine_queue,
    )
    phase_clock.switch("audit_write")
    write_json(out_dir / "audit.json", audit)

    write_text_atomic(out_dir / "audit.md", render_audit_markdown(audit))
    phase_clock.switch("ledger_jsonl_write")
    write_jsonl(out_dir / "provenance.jsonl", provenance_entries)
    write_jsonl(out_dir / "quality.jsonl", quality_entries)
    phase_clock.switch("cost_build_write")
    write_json(
        out_dir / "cost.json",
        _build_cost_report(
            schema_version=config.schema_version,
            run_id=run_id,
            execution_mode=execution_mode,
            config=config,
            pages_extracted=pages_extracted,
            tokens_total=tokens_total,
            usage_entries=usage_entries,
            estimated_cost_usd=estimated_cost_usd,
            cost_is_partial=cost_is_partial,
            cost_bases=cost_bases,
            extraction_seconds_values=extraction_seconds_values,
            provenance_entries=provenance_entries,
            budget_alerts=budget_alerts,
        ),
    )

    phase_clock.switch("rerun_build_write")
    rerun_escalation: dict[str, Any] | None = None
    if escalation is not None:
        assert adapter_order_names is not None
        rerun_escalation = {
            **escalation,
            "next_adapter": (
                adapter_order_names[run_depth + 1]
                if run_depth + 1 < len(adapter_order_names)
                else None
            ),
        }
    rerun_manifest = build_rerun_manifest(
        schema_version=config.schema_version,
        run_id=run_id,
        parent_run_id=run_id,
        created_at=_utc_now(),
        max_rerun_depth=config.max_rerun_depth,
        reason="dry_run" if dry_run else "audit_policy",
        audit=audit,
        route_map=route_map,
        quarantined_page_ids=quarantined_page_ids,
        run_depth=run_depth,
        grades={entry["page_id"]: entry["grade"] for entry in quality_entries},
        escalation=rerun_escalation,
        spread_stage=reads_spread_cuts(input_entries),
    )
    write_yaml(out_dir / "rerun-manifest.yml", rerun_manifest)

    phase_clock.switch("runlog_build_write")
    log_event = (
        log_entries
        if log_entries
        else [
            {
                "schema_version": config.schema_version,
                "timestamp": _utc_now(),
                "level": "INFO",
                "run_id": run_id,
                "execution_mode": execution_mode,
                "status": "dry_run_complete" if dry_run else "run_complete",
                "pages_total": pages_total,
                "pages_extracted": pages_extracted,
                "pages_skipped": pages_skipped,
                "pages_routed_review": pages_routed_review,
            }
        ]
    )
    log_event = [entry for entry in log_event if _should_log(cast(str, entry["level"]), log_level)]
    write_jsonl(out_dir / "run.log", log_event)
    # The manifest is the commit indicator for a fully written run directory.
    # Write it only after every artifact it points to exists.
    phase_clock.switch("manifest_commit")
    if _checkpoint is not None:
        from .checkpoint import atomic_bytes

        _checkpoint.validate()
        # Flush every completed artifact before publishing the commit indicator.
        import os

        for artifact in out_dir.rglob("*"):
            if artifact.is_file() and not artifact.is_symlink():
                with artifact.open("rb") as handle:
                    os.fsync(handle.fileno())
        atomic_bytes(
            out_dir / "manifest.json",
            (
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
                + "\n"
            ).encode(),
        )
    else:
        write_json(out_dir / "manifest.json", manifest)
    phase_clock.switch("result_return")
    if failure_error is not None:
        phase_clock.finish()
        raise failure_error

    config_warnings = getattr(config, "warnings", [])
    result = {
        "run_id": run_id,
        "out_dir": str(out_dir),
        "dry_run": dry_run,
        "execution_mode": execution_mode,
        "status": status,
        "summary": manifest["summary"],
        "quality_warning_pages": quality_warning_pages,
        "raw_artifact_count": len(provenance_entries),
        "config_warnings": [*config_warnings, *route_warnings],
    }
    if escalation is not None:
        result["escalation"] = escalation
    if budget_alerts:
        result["budget_alerts"] = budget_alerts
    if skipped_input_names:
        result["skipped_inputs"] = skipped_input_names
    if parent_run_id is not None:
        result["parent_run_id"] = parent_run_id
        result["rerun_depth"] = run_depth
    phase_clock.finish()
    return result


def rerun(
    *,
    parent_dir: Path,
    config_path: Path,
    out_dir: Path,
    dry_run: bool = False,
    log_level: str = "INFO",
    adapter_path: Path | None = None,
) -> dict[str, Any]:
    """Execute the rerun manifest of a previous run.

    Reads ``rerun-manifest.yml`` from ``parent_dir`` and re-extracts exactly
    the listed pages into a new run directory, preserving their original
    page ids. The config supplied here decides the adapter — pass a config
    with a stronger engine to re-extract weak pages.

    Enforces ``run.max_rerun_depth`` from the supplied config against the
    parent's recorded ``rerun_depth``. The parent ledger and derived rerun
    plan must verify, and every source must still match the parent checksum.
    """
    parent = parent_dir.expanduser().resolve()
    manifest_path = parent / "manifest.json"
    rerun_path = parent / "rerun-manifest.yml"
    if not manifest_path.is_file():
        raise ValueError(f"No manifest.json found in {parent}; not a run directory")
    if not rerun_path.is_file():
        raise ValueError(f"No rerun-manifest.yml found in {parent}")
    try:
        declared = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        declared = None  # verification below reports a manifest it cannot read
    if isinstance(declared, dict) and reads_spread_cuts(declared.get("inputs")):
        # A rerun is given the archival PDF and no carrier, so it would read whole PDF
        # pages under the cut pages' numbers. Refused before anything else is weighed.
        raise ValueError(
            f"{parent} is a stage run of a spread job. Its pages are cuts of PDF pages, "
            "which only the job can make again, so it cannot be rerun on its own. Read "
            "its pages again through the job: pageledger resume JOB_DIR"
        )
    from .verify import verify_run

    parent_verification = verify_run(parent)
    if parent_verification["status"] != "pass":
        codes = sorted({error["code"] for error in parent_verification["errors"]})
        raise ValueError("parent run verification failed; refusing rerun: " + ", ".join(codes))
    parent_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    parent_rerun = yaml.safe_load(rerun_path.read_text(encoding="utf-8"))
    if not isinstance(parent_rerun, dict):
        raise ValueError(f"Invalid rerun manifest: {rerun_path}")
    if "run_depth" not in parent_manifest and parent_manifest.get("parent_run_id") is not None:
        raise ValueError(
            "Parent rerun predates durable run_depth evidence; refusing ambiguous lineage"
        )

    _apply_adapter_path(adapter_path)
    config = load_config(config_path, validate_adapter=False)
    child_depth = int(parent_rerun.get("rerun_depth", 0)) + 1
    if child_depth > config.max_rerun_depth:
        raise ValueError(
            f"Max rerun depth reached: this rerun would be generation {child_depth} "
            f"but run.max_rerun_depth is {config.max_rerun_depth}"
        )
    if config.adapter_order is not None and child_depth >= len(config.adapter_order):
        raise ValueError(
            "Adapter chain exhausted: this rerun would be generation "
            f"{child_depth} but run.adapter_order has {len(config.adapter_order)} step(s)"
        )

    effective_adapter_name, _effective_options = _effective_adapter(config, child_depth)
    escalation_warnings: list[str] = []
    parent_escalation = parent_rerun.get("escalation")
    if isinstance(parent_escalation, dict):
        recorded_next = parent_escalation.get("next_adapter")
        if config.adapter_order is None:
            escalation_warnings.append(
                "Supplied run.adapter overrides the parent adapter chain"
                + (
                    f" planned next adapter '{recorded_next}'"
                    if isinstance(recorded_next, str)
                    else ""
                )
            )
        elif not _adapter_names_match(recorded_next, effective_adapter_name):
            escalation_warnings.append(
                "Supplied config selects adapter "
                f"'{effective_adapter_name}' for generation {child_depth}; "
                f"parent planned '{recorded_next}' (config wins)"
            )

    items = parent_rerun.get("items") or []
    if not items:
        raise ValueError(
            "Rerun manifest has no items to rerun "
            f"(rerun_status: {parent_rerun.get('rerun_status', 'unknown')})"
        )

    parent_route_path = parent / parent_manifest["artifacts"]["route_map"]
    parent_route = yaml.safe_load(parent_route_path.read_text(encoding="utf-8"))
    # Page ids name output files, so each must be one the parent routed, in PageLedger's
    # own form; the rerun keeps that routing (type, action, prompt, review hold).
    parent_pages = {
        page["page_id"]: page
        for document in parent_route.get("documents", [])
        for page in document.get("pages", [])
        if isinstance(page, dict)
    }
    routed_items = []
    for item in items:
        page_id = item.get("page_id") if isinstance(item, dict) else None
        if (
            not isinstance(page_id, str)
            or not _PAGE_ID.fullmatch(page_id)
            or page_id not in parent_pages
            or parent_pages[page_id].get("page_number") != item.get("page_number")
        ):
            raise ValueError(f"Rerun manifest names a page the parent run did not route: {item}")
        routed_items.append({**item, "route": parent_pages[page_id]})
    items = routed_items
    parent_inputs = parent_manifest.get("inputs", [])
    recorded_inputs: dict[str, dict[str, Any]] = {}
    for index, document in enumerate(parent_route.get("documents", [])):
        if (
            isinstance(document, dict)
            and isinstance(document.get("source"), str)
            and index < len(parent_inputs)
            and isinstance(parent_inputs[index], dict)
        ):
            recorded_inputs[str(Path(document["source"]).resolve())] = parent_inputs[index]
    source_page_counts: dict[Path, int] = {}
    relocated: dict[str, Path] = {}
    for source_str in sorted({str(item["source"]) for item in items}):
        source = Path(source_str)
        recorded_input = recorded_inputs.get(str(source.resolve()))
        recorded = recorded_input.get("sha256") if recorded_input else None
        kind = recorded_input.get("kind") if recorded_input else None
        if not source.exists():
            from .source_index import find_indexed

            located = find_indexed(recorded, kind) if isinstance(recorded, str) else None
            if located is None:
                raise ValueError(f"Rerun source no longer exists: {source}")
            # The parent keeps its recorded path; the child records where it read.
            relocated[source_str] = source = located
        elif not isinstance(recorded, str) or source_identity(source, kind) != recorded:
            raise ValueError(
                f"Source changed since parent run: {source} (sha256 does not match parent manifest)"
            )
        page_count = recorded_input.get("page_count") if recorded_input else None
        if not isinstance(page_count, int) or isinstance(page_count, bool) or page_count < 1:
            raise ValueError(f"Parent manifest lacks a valid source page_count for {source}")
        source_page_counts[source.resolve()] = page_count
    if relocated:
        items = [
            {**item, "source": str(relocated.get(str(item["source"]), item["source"]))}
            for item in items
        ]

    result = run(
        inputs=[],
        config_path=config_path,
        out_dir=out_dir,
        dry_run=dry_run,
        log_level=log_level,
        page_selection=items,
        parent_run_id=parent_manifest["run_id"],
        parent_quality_by_page={
            entry["page_id"]: entry for entry in read_jsonl(parent / "quality.jsonl")
        },
        source_page_counts=source_page_counts,
        run_depth=child_depth,
        adapter_path=adapter_path,
    )
    if escalation_warnings:
        result["escalation_warnings"] = escalation_warnings
    return result


def _effective_adapter(config: Any, run_depth: int) -> tuple[str | None, dict[str, Any]]:
    order = config.adapter_order
    if order is None:
        return config.adapter_name, config.adapter_options
    if run_depth >= len(order):
        raise ValueError(
            f"Adapter chain exhausted at generation {run_depth}: "
            f"run.adapter_order has {len(order)} step(s)"
        )
    entry = order[run_depth]
    return str(entry["adapter"]), dict(entry["adapter_options"])


def _adapter_names_match(recorded: Any, configured: str | None) -> bool:
    if not isinstance(recorded, str) or configured is None:
        return recorded is None and configured is None
    aliases = {"pdf": "pdf_text", "pdf_text": "pdf_text"}
    return aliases.get(recorded, recorded) == aliases.get(configured, configured)


# No source PageLedger reads has this many pages; a larger --pages number is a typo,
# refused before a range of that size is built.
MAX_PAGE_NUMBER = 1_000_000


def _parse_pages_expression(
    expression: str, page_count: int | None = None, *, option: str = "--pages"
) -> list[int]:
    """Parse a page selection like ``1-8,81,100-110`` into sorted numbers, refusing a
    page past ``page_count`` (when known) before any range is expanded."""
    ranges: list[tuple[int, int]] = []
    for part in expression.split(","):
        part = part.strip()
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if match is None:
            raise ValueError(f"{option}: cannot parse '{part}'; use forms like '1-8,81,100-110'")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        if start < 1 or end < start:
            raise ValueError(f"{option}: invalid range '{part}'")
        ranges.append((start, end))
    highest = max(end for _, end in ranges)
    if page_count is not None and highest > page_count:
        raise ValueError(f"{option} selects page {highest} but the source has {page_count} pages")
    if highest > MAX_PAGE_NUMBER:
        raise ValueError(f"{option}: page {highest} is past the end of any source")
    numbers: set[int] = set()
    for start, end in ranges:
        numbers.update(range(start, end + 1))
    return sorted(numbers)


def _group_selection(page_selection: list[dict[str, Any]]) -> dict[Path, list[dict[str, Any]]]:
    """Group rerun items by source path, preserving first-seen source order."""
    grouped: dict[Path, list[dict[str, Any]]] = {}
    for item in page_selection:
        for field in ("page_id", "page_number", "source"):
            if field not in item:
                raise ValueError(f"Rerun item missing required field '{field}': {item}")
        source = Path(str(item["source"]))
        if not source.exists():
            raise ValueError(f"Rerun source does not exist: {source}")
        grouped.setdefault(source, []).append(item)
    if not grouped:
        raise ValueError("Page selection is empty")
    return grouped


def _rerun_route(config: Any, parent: dict[str, Any]) -> dict[str, Any]:
    """A rerun page keeps the parent's routing; a page the parent never typed (a dry run's
    review) takes the supplied config's default, as a fresh run would."""
    if parent.get("reason") == "no_classifier_available":
        action = config.default_action
        page = {
            "page_id": parent["page_id"],
            "page_number": parent["page_number"],
            "type": config.default_review_type,
            "confidence": None,
            "action": action,
            "reason": _route_reason(action=action, dry_run=False),
        }
        if config.default_prompt is not None:
            page["prompt"] = config.default_prompt
    else:
        page = {
            key: parent[key]
            for key in (
                "page_id",
                "page_number",
                "type",
                "confidence",
                "action",
                "reason",
                "prompt",
            )
            if key in parent
        }
    if _requires_adapter(page["action"]) and (
        parent.get("review") is True or config.review_after_extraction(page["type"])
    ):
        page["review"] = True
    return page


def _route_reason(*, action: str, dry_run: bool) -> str:
    if dry_run:
        return "no_classifier_available"
    if action == "skip":
        return "configured_skip"
    if action == "review":
        return "configured_review"
    return "configured_adapter"


def _review_queue_entry(page: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
    return {
        "page_id": page["page_id"],
        "page_number": page["page_number"],
        "type": page["type"],
        "confidence": page.get("confidence"),
        "action": "review",
        "reason": reason or page["reason"],
    }


def _is_built_in(adapter: Any) -> bool:
    return type(adapter).__module__ == "pageledger.adapters"


def _requires_adapter(action: str) -> bool:
    return action not in {"review", "skip"}


def _planned_page_count(source: Path, *, adapter: Any, adapter_name: str | None) -> int:
    from ._session_cache import current_session_cache

    def _compute() -> int:
        if adapter is not None:
            return adapter_page_count(adapter, source)
        if source.suffix.lower() == ".pdf":
            if adapter_name in {"pdf_ocr", "vision"}:
                return ocr_pdf_page_count(source)
            if adapter_name in PDF_ADAPTER_NAMES or adapter_name is None:
                return pdf_page_count(source)
            return 1
        return paginate(source, allow_pdf=False)

    cache = current_session_cache()
    if cache is not None:
        key_name = getattr(adapter, "name", adapter_name) if adapter is not None else adapter_name
        return cache.page_count(source, key_name, _compute)
    return _compute()


def _apply_adapter_path(adapter_path: Path | None) -> None:
    """Prepend a directory to sys.path so custom adapter modules resolve."""
    if adapter_path is None:
        return
    resolved = adapter_path.expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"--adapter-path is not a directory: {adapter_path}")
    entry = str(resolved)
    if entry not in sys.path:
        sys.path.insert(0, entry)


def _normalize_log_level(log_level: str) -> str:
    normalized = log_level.upper()
    if normalized not in LOG_LEVELS:
        valid = ", ".join(LOG_LEVELS)
        raise ValueError(f"log_level must be one of: {valid}")
    return normalized


def _should_log(event_level: str, configured_level: str) -> bool:
    return LOG_LEVELS[event_level] >= LOG_LEVELS[configured_level]


def _expand_inputs(inputs: list[Path]) -> tuple[list[Path], list[Path]]:
    """Expand directories to their direct, non-hidden child files.

    Hidden entries (names starting with ".") include macOS .DS_Store files and
    AppleDouble "._*" sidecars. They are skipped and returned separately so the
    run can report them. Files named explicitly are always kept. A folder of
    page images is one document and stays a single input.
    """
    expanded: list[Path] = []
    skipped: list[Path] = []
    for path in inputs:
        if not path.exists():
            raise ValueError(f"Source file was not found: {path}")
        if path.is_dir() and is_image_source(path):
            expanded.append(path)
        elif path.is_dir():
            for child in sorted(path.iterdir()):
                if child.is_file():
                    (skipped if child.name.startswith(".") else expanded).append(child)
        else:
            expanded.append(path)
    if not expanded:
        raise ValueError("No input files found")
    return expanded, skipped


def _validate_adapter_inputs(
    inputs: list[Path], *, adapter_name: str | None, images: dict[Path, ImageSource]
) -> None:
    if adapter_name == "text" and images:
        raise ValueError(
            f"Adapter 'text' cannot read page images: {next(iter(images))}. "
            "Use an OCR adapter such as pdf_ocr or rapidocr."
        )
    if adapter_name == "text":
        pdf_inputs = [path for path in inputs if path.suffix.lower() == ".pdf"]
        if pdf_inputs:
            first = pdf_inputs[0]
            raise ValueError(
                f"Adapter 'text' cannot read PDF input: {first}. "
                "Use run.adapter: pdf_text for born-digital PDFs or "
                "run.adapter: pdf_ocr for scanned PDFs."
            )
    if adapter_name in PDF_ONLY_ADAPTER_NAMES:
        non_pdf_inputs = [
            path for path in inputs if path.suffix.lower() != ".pdf" and path not in images
        ]
        if non_pdf_inputs:
            first = non_pdf_inputs[0]
            raise ValueError(
                f"Adapter '{adapter_name}' only reads PDF inputs: {first}. "
                "Use run.adapter: text for UTF-8 text fixtures or provide a custom adapter."
            )


def _validate_out_dir(out_dir: Path) -> None:
    if not out_dir.exists():
        return
    if not out_dir.is_dir():
        raise ValueError(f"Output path exists and is not a directory: {out_dir}")
    if any(out_dir.iterdir()):
        raise ValueError(f"Output directory is not empty: {out_dir}")


def _backoff_seconds(backoff: str, attempt: int) -> float:
    """Delay before the next retry attempt. Exponential: 0.5s, 1s, 2s… capped at 8s."""
    if backoff != "exponential":
        return 0.0
    return min(0.5 * (2 ** (attempt - 1)), 8.0)


def _validate_extraction_result(adapter_name: str, result: Any) -> None:
    input_evidence = getattr(result, "input_evidence", None)
    if input_evidence is not None:
        from .image_evidence import validate_input_evidence

        validate_input_evidence(input_evidence)
        if input_evidence["model"] != result.model:
            raise ValueError("Image evidence actual model disagrees with extraction result")
        if input_evidence["kind"] == "page_tiles":
            from .image_evidence import validate_tile_text

            if not isinstance(result.content, str):
                raise ValueError("A reading in tiles must be text")
            validate_tile_text(input_evidence, result.content)
    layout = getattr(result, "layout", None)
    if layout is not None:
        from .layout import validate_layout

        try:
            validate_layout(layout)
        except ValueError as exc:
            raise ValueError(f"Adapter '{adapter_name}' {exc}") from None
    if not isinstance(result.content, (str, dict, list)):
        raise ValueError(f"Adapter '{adapter_name}' content must be string, object, or list")
    _require_json_serializable(
        f"Adapter '{adapter_name}' content must be JSON-serializable",
        result.content,
    )
    if not _string_keys(result.content):
        raise ValueError(f"Adapter '{adapter_name}' content keys must be strings")
    if not isinstance(result.format, str) or not result.format:
        raise ValueError(f"Adapter '{adapter_name}' format must be a non-empty string")
    if re.fullmatch(r"[A-Za-z0-9_]+", result.format) is None:
        raise ValueError(
            f"Adapter '{adapter_name}' format must contain only letters, numbers, and underscores"
        )
    _validate_optional_finite_number(adapter_name, "confidence", result.confidence)
    if result.confidence is not None and not 0 <= result.confidence <= 1:
        raise ValueError(f"Adapter '{adapter_name}' confidence must be between 0 and 1")
    if result.model is not None and not isinstance(result.model, str):
        raise ValueError(f"Adapter '{adapter_name}' model must be a string or null")
    if not isinstance(result.warnings, list):
        raise ValueError(f"Adapter '{adapter_name}' warnings must be a list")
    if not all(isinstance(warning, str) for warning in result.warnings):
        raise ValueError(f"Adapter '{adapter_name}' warnings must contain only strings")
    _require_json_serializable(
        f"Adapter '{adapter_name}' model and warnings must be valid Unicode text",
        [result.model, result.warnings],
    )
    confidence_detail = getattr(result, "confidence_detail", None)
    if confidence_detail is not None and not isinstance(confidence_detail, dict):
        raise ValueError(f"Adapter '{adapter_name}' confidence_detail must be a mapping or null")
    _require_json_serializable(
        f"Adapter '{adapter_name}' confidence_detail must be JSON-serializable",
        confidence_detail,
    )
    if not isinstance(result.usage, dict):
        raise ValueError(f"Adapter '{adapter_name}' usage must be a mapping")
    _require_json_serializable(
        f"Adapter '{adapter_name}' usage must be JSON-serializable",
        result.usage,
    )
    pages = result.usage.get("pages")
    if not isinstance(pages, int) or isinstance(pages, bool) or pages != 1:
        raise ValueError(
            f"Adapter '{adapter_name}' usage.pages must be exactly 1 "
            f"(the page is the canonical unit; each extract() call handles one page). "
            f"Got: {pages!r}"
        )
    tokens = result.usage.get("tokens")
    if tokens is not None and (not isinstance(tokens, int) or isinstance(tokens, bool)):
        raise ValueError(f"Adapter '{adapter_name}' usage.tokens must be an integer or null")
    if tokens is not None and tokens < 0:
        raise ValueError(f"Adapter '{adapter_name}' usage.tokens must be non-negative or null")
    compute_seconds = result.usage.get("compute_seconds")
    _validate_optional_finite_number(
        adapter_name, "usage.compute_seconds", compute_seconds, non_negative=True
    )
    cost_usd = result.usage.get("cost_usd")
    _validate_optional_finite_number(adapter_name, "usage.cost_usd", cost_usd, non_negative=True)


def _validate_optional_finite_number(
    adapter_name: str, field: str, value: Any, *, non_negative: bool = False
) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"Adapter '{adapter_name}' {field} must be a finite number or null")
    if non_negative and value < 0:
        raise ValueError(f"Adapter '{adapter_name}' {field} must be non-negative or null")


def _canonical_usage(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "pages": usage["pages"],
        "tokens": usage.get("tokens"),
        "compute_seconds": usage.get("compute_seconds"),
        "cost_usd": usage.get("cost_usd"),
    }


def _string_keys(value: Any) -> bool:
    """JSON writes a number key as a string, so a reading must use strings itself."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                return False
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return True


def _require_json_serializable(message: str, value: Any) -> None:
    try:
        # Records are written as UTF-8, so a lone surrogate must fail here, not at save.
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc


def _build_provenance_entry(
    *,
    schema_version: str,
    run_id: str,
    page: dict[str, Any],
    source: Path,
    source_sha256: str,
    adapter: Any,
    result: Any,
    usage: dict[str, Any],
    raw_artifact: Path,
    raw_sha256: str,
    prompt_hash: str,
    timestamp: str,
    extraction_seconds: float | None,
    adapter_input_types: list[str],
    adapter_output_types: list[str],
    adapter_capabilities: list[str],
    page_cost: float | None,
    page_cost_basis: str | None,
    source_detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "run_id": run_id,
        "page_id": page["page_id"],
        "source": {
            "path": str(source),
            "page_number": page["page_number"],
            "sha256": source_sha256,
            **(source_detail or {}),
        },
        "route": {
            "type": page["type"],
            "action": page["action"],
            "route_confidence": page["confidence"],
        },
        "extractor": {
            "adapter": adapter.name,
            "adapter_version": adapter.version,
            "model": result.model,
            "prompt_hash": prompt_hash,
            "deterministic": adapter.deterministic,
            "input_types": adapter_input_types,
            "output_types": adapter_output_types,
            "capabilities": adapter_capabilities,
        },
        "result": {
            "format": result.format,
            "confidence": result.confidence,
            "warnings": result.warnings,
            "raw_artifact": raw_artifact.as_posix(),
            "raw_sha256": raw_sha256,
        },
        "usage": usage,
        "metrics": usage,
        "cost": {"usd": page_cost, "basis": page_cost_basis},
        "extraction_seconds": extraction_seconds,
        "timestamp": timestamp,
        **(
            {"input_evidence": result.input_evidence}
            if getattr(result, "input_evidence", None) is not None
            else {}
        ),
        **(
            {"layout_sha256": layout_sha256(result.layout)}
            if getattr(result, "layout", None) is not None
            else {}
        ),
    }


def _cuts_differ(checkpoint: Any | None, document: dict[str, Any], images: ImageSource) -> bool:
    """Whether a page this run already finished was read from another cut than this one.

    A carrier takes a PNG's pixel data and none of its other chunks, so two Poppler
    builds can write different cuts that make the same carrier.
    """
    if checkpoint is None:
        return False
    for page in document["pages"]:
        completion = checkpoint.records.get(page["page_id"], {}).get("completion")
        if not isinstance(completion, dict):
            continue
        recorded = completion["provenance"]["source"].get("spread", {}).get("image")
        cut = images.pages[page["page_number"] - 1]
        if recorded is not None and cut.data is not None and recorded["sha256"] != cut.sha256:
            return True
    return False


def _source_detail(
    source: Path,
    page: dict[str, Any],
    adapter: Any,
    image: Any | None,
    spread_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A page's own image, and the native pixels of what an engine rendered, when known."""
    if spread_row is not None:
        spread: dict[str, Any] = {
            "source_pdf_page": spread_row["source_pdf_page"],
            "half": spread_row["half"],
            "crop_box": spread_row["crop_box"],
        }
        if image is not None and image.data is not None:
            spread["image"] = {
                "sha256": image.sha256,
                "bytes": image.bytes,
                "width": image.width,
                "height": image.height,
                "dpi": image.ppi[0],
            }
        return {"spread": spread}
    if image is not None:
        return {
            "image": image.record(),
            "native_pixels": {"width": image.width, "height": image.height},
        }
    if source.suffix.lower() != ".pdf" or "embedded_text" in getattr(adapter, "capabilities", ()):
        return {}
    native = native_page_pixels(source, page["page_number"])
    return {} if native is None else {"native_pixels": {"width": native[0], "height": native[1]}}


def _artifact_extension(result_format: str) -> str:
    return "txt" if result_format == "text" else result_format


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_now_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _sha256_path(path: Path) -> str:
    from ._session_cache import current_session_cache

    cache = current_session_cache()
    if cache is not None:
        return cache.file_sha256(path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
