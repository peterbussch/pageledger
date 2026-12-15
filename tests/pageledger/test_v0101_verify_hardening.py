"""0.10.1: verify finds a byte changed, removed or added anywhere a job or run records.

Four gaps closed here were found by tamper tests on 0.10.0: a deleted stage
manifest, bytes appended to a JSON, JSONL or YAML file, a flipped byte inside
cost.json or quality.jsonl, and an extra file in evidence/. Each tamper is tried
on a job written now and on the same job made legacy-shaped (no artifact hashes,
no stage manifest hashes, as 0.9.1 and 0.10.0 wrote it), and on a 0.8.0 job.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from test_image_evidence import image_descriptor
from test_processing import launch, setup  # noqa: F401  (setup is a fixture)

from pageledger import adapters, runner
from pageledger.artifacts import json_text, jsonl_text, yaml_text
from pageledger.checkpoint import Checkpoint, read_record, write_record
from pageledger.processing import verify_job
from pageledger.verify import verify_run

RELEASES = Path(__file__).parents[1] / "fixtures" / "stability" / "releases"


def _job(setup) -> Path:  # noqa: F811
    assert launch(setup, pages="2-3")["status"] == "completed"
    root = setup[2].resolve()
    assert verify_job(root)["status"] == "pass"
    return root


def _children(root: Path) -> list[Path]:
    return sorted(path for path in (root / "attempts").iterdir() if path.is_dir())


def _image_child(root: Path) -> Path:
    return next(child for child in _children(root) if (child / "evidence").is_dir())


def _make_legacy(root: Path) -> None:
    """Rewrite a job as 0.9.1 and 0.10.0 wrote it: no hashes of manifests or artifacts."""
    for child in _children(root):
        path = child / "manifest.json"
        if path.is_file():
            manifest = json.loads(path.read_text(encoding="utf-8"))
            del manifest["artifact_sha256"]
            manifest["pageledger_version"] = "0.9.1"
            path.write_text(json_text(manifest), encoding="utf-8")
        route_path = child / "route-map.yml"
        if route_path.is_file():
            route = yaml.safe_load(route_path.read_text(encoding="utf-8"))
            route["pageledger_version"] = "0.9.1"
            route_path.write_text(yaml_text(route), encoding="utf-8")
    job = read_record(root / "job.json")
    for stage in job["stages"]:
        stage.pop("manifest_sha256")
    write_record(root / "job.json", job)


@pytest.fixture(params=["new", "legacy"])
def job(request, setup):  # noqa: F811
    root = _job(setup)
    if request.param == "legacy":
        _make_legacy(root)
        assert verify_job(root)["status"] == "pass"
    return root


@contextmanager
def _tampered(path: Path, change: Callable[[bytes], bytes]) -> Iterator[None]:
    original = path.read_bytes()
    path.write_bytes(change(original))
    try:
        yield
    finally:
        path.write_bytes(original)


def _codes(report: dict, kind: str = "errors") -> set[str]:
    return {issue["code"] for issue in report[kind]}


# -- 1. A deleted stage manifest ------------------------------------------------------


def test_a_new_job_records_each_stage_manifest_and_each_run_artifact_hash(setup):  # noqa: F811
    root = _job(setup)
    stages = read_record(root / "job.json")["stages"]
    assert stages and all("manifest_sha256" in stage for stage in stages)
    for child in _children(root):
        manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["pageledger_version"] == "0.10.1"
        assert set(manifest["artifact_sha256"]) == {
            "audit",
            "audit_md",
            "cost",
            "provenance",
            "quality",
            "rerun_manifest",
            "route_map",
            "run_log",
        }


def test_a_deleted_stage_manifest_fails_and_is_named(job):
    for child in _children(job):
        manifest = child / "manifest.json"
        saved = manifest.read_bytes()
        manifest.unlink()
        try:
            result = verify_job(job)
        finally:
            manifest.write_bytes(saved)
        assert result["status"] == "fail"
        assert f"attempts/{child.name}/manifest.json is missing" in result["error"]
    assert verify_job(job)["status"] == "pass"


def test_a_changed_stage_manifest_fails_against_the_hash_the_job_records(setup):  # noqa: F811
    root = _job(setup)
    manifest = _children(root)[0] / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["completed_at"] = "2000-01-01T00:00:00Z"
    with _tampered(manifest, lambda _: json_text(data).encode()):
        result = verify_job(root)
    assert result["status"] == "fail"
    assert "differs from the SHA-256 job.json records" in result["error"]


def test_a_halted_stage_without_a_manifest_still_verifies(setup):  # noqa: F811
    source, config, out, shared = setup
    shared["failure"] = adapters.AdapterFailure("MODEL_RATE_LIMIT")
    launch(setup, pages="2")
    stages = read_record(out / "job.json")["stages"]
    halted = [stage for stage in stages if stage["status"] == "halted"]
    assert halted and not (out / halted[0]["run_path"] / "manifest.json").exists()
    assert "manifest_sha256" not in halted[0]
    assert verify_job(out)["status"] == "pass"


# -- 2. Bytes appended to JSON, JSONL and YAML ledger files ----------------------------

LEDGER_FILES = [
    "job.json",
    "document.json",
    "{child}/manifest.json",
    "{child}/checkpoint.json",
    "{child}/.checkpoint/pages/doc_0001_page_0002.json",
    "{child}/audit.json",
    "{child}/cost.json",
    "{child}/provenance.jsonl",
    "{child}/quality.jsonl",
    "{child}/run.log",
    "{child}/route-map.yml",
    "{child}/rerun-manifest.yml",
]
SUFFIXES = {
    "newline": b"\n",
    "space": b" ",
    "crlf": b"\r\n",
    "garbage": b"garbage",
    "json_token": b"{}",
    "json_record": b'{"page_id": "doc_0001_page_0002"}\n',
    "yaml_comment": b"# note\n",
    "yaml_document": b"---\nextra: 1\n",
    "yaml_end": b"...\n",
}


def test_every_ledger_file_refuses_any_appended_bytes(job):
    child = _image_child(job).relative_to(job).as_posix()
    passed = []
    for name in LEDGER_FILES:
        path = job / name.format(child=child)
        assert path.read_bytes().endswith(b"\n"), name  # PageLedger's own trailing newline
        for label, suffix in SUFFIXES.items():
            with _tampered(path, lambda data, suffix=suffix: data + suffix):
                if verify_job(job)["status"] != "fail":
                    passed.append(f"{name} + {label}")
    assert passed == []
    assert verify_job(job)["status"] == "pass"


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("{child}/cost.json", lambda data: data.replace(b'": ', b'":  ', 1)),
        ("{child}/manifest.json", lambda data: data.replace(b"\n  ", b"\n   ", 1)),
        ("{child}/quality.jsonl", lambda data: data.replace(b", ", b",  ", 1)),
        ("{child}/route-map.yml", lambda data: b"# added\n" + data),
        ("document.json", lambda data: b" " + data),
        ("job.json", lambda data: data.replace(b'": ', b'":\t', 1)),
    ],
)
def test_whitespace_inserted_inside_a_file_fails(job, name, change):
    path = job / name.format(child=_image_child(job).relative_to(job).as_posix())
    with _tampered(path, change):
        assert verify_job(job)["status"] == "fail"


def test_a_standalone_run_names_the_file_with_appended_bytes(tmp_path):
    out = _text_run(tmp_path)
    for name in ("manifest.json", "cost.json", "quality.jsonl", "route-map.yml"):
        with _tampered(out / name, lambda data: data + b"\n"):
            report = verify_run(out)
        assert report["status"] == "fail"
        assert any(
            issue["code"] == "artifact_bytes_invalid" and issue["artifact"] == name
            for issue in report["errors"]
        ), name
    assert verify_run(out)["status"] == "pass"


# -- 3. A byte flipped inside cost.json or quality.jsonl ------------------------------


@pytest.mark.parametrize("name", ["cost.json", "quality.jsonl"])
def test_any_single_byte_flip_fails(job, name):
    child = _image_child(job)
    path = child / name
    survived = []
    for index in range(len(path.read_bytes())):

        def flip(data: bytes, index: int = index) -> bytes:
            return data[:index] + bytes([data[index] ^ 0x01]) + data[index + 1 :]

        with _tampered(path, flip):
            if verify_run(child, check_external_sources=False)["status"] != "fail":
                survived.append(index)
    assert survived == []
    with _tampered(path, lambda data: data.replace(b"1", b"2", 1)):
        assert verify_job(job)["status"] == "fail"


def test_new_runs_name_the_artifact_whose_hash_differs(setup):  # noqa: F811
    child = _image_child(_job(setup))
    cost = json.loads((child / "cost.json").read_text(encoding="utf-8"))
    cost["tokens_total"] += 1
    with _tampered(child / "cost.json", lambda _: json_text(cost).encode()):
        report = verify_run(child, check_external_sources=False)
    assert {"artifact_hash_mismatch", "cost_evidence_mismatch"} <= _codes(report)


def test_legacy_runs_find_a_changed_value_by_derivation_and_recovery_record(setup):  # noqa: F811
    root = _job(setup)
    _make_legacy(root)
    child = _image_child(root)
    cost = json.loads((child / "cost.json").read_text(encoding="utf-8"))
    cost["usage"]["tokens"] += 1
    with _tampered(child / "cost.json", lambda _: json_text(cost).encode()):
        report = verify_run(child, check_external_sources=False)
    assert _codes(report) == {"cost_evidence_mismatch"}

    lines = (child / "quality.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[0])
    entry["character_count"] += 1
    lines[0] = json.dumps(entry, sort_keys=True)
    with _tampered(child / "quality.jsonl", lambda _: ("\n".join(lines) + "\n").encode()):
        report = verify_run(child, check_external_sources=False)
    assert {"recovery_record_mismatch", "quality_evidence_mismatch"} <= _codes(report)


def test_a_run_claiming_010_1_without_artifact_hashes_fails(setup):  # noqa: F811
    child = _children(_job(setup))[0]
    manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
    del manifest["artifact_sha256"]
    with _tampered(child / "manifest.json", lambda _: json_text(manifest).encode()):
        report = verify_run(child, check_external_sources=False)
    assert _codes(report) == {"artifact_hash_missing"}


def test_a_standalone_run_cannot_be_downgraded_to_legacy_via_manifest(tmp_path):
    """Stripping artifact_sha256 and lowering or removing manifest.pageledger_version fails."""
    out = _text_run(tmp_path)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    downgraded = dict(manifest)
    downgraded.pop("artifact_sha256")
    downgraded["pageledger_version"] = "0.10.0"

    quality_lines = [
        json.loads(line)
        for line in (out / "quality.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    quality_lines[1]["character_count"] += 1  # grade unchanged

    with (
        _tampered(out / "manifest.json", lambda _: json_text(downgraded).encode()),
        _tampered(out / "quality.jsonl", lambda _: jsonl_text(quality_lines).encode()),
    ):
        report = verify_run(out, check_external_sources=False)
    assert report["status"] == "fail"
    assert {"artifact_hash_missing", "version_mismatch", "quality_evidence_mismatch"} <= _codes(
        report
    )

    unversioned = dict(manifest)
    unversioned.pop("artifact_sha256")
    unversioned.pop("pageledger_version")
    cost = json.loads((out / "cost.json").read_text(encoding="utf-8"))
    cost["tokens_total"] += 1

    with (
        _tampered(out / "manifest.json", lambda _: json_text(unversioned).encode()),
        _tampered(out / "cost.json", lambda _: json_text(cost).encode()),
    ):
        report = verify_run(out, check_external_sources=False)
    assert report["status"] == "fail"
    assert {"artifact_hash_missing", "version_mismatch", "cost_evidence_mismatch"} <= _codes(report)

    # Even if both manifest.json and route-map.yml are rewritten to an older or absent version,
    # raw-derived quality metrics and cost totals still fail closed.
    route = yaml.safe_load((out / "route-map.yml").read_text(encoding="utf-8"))
    downgraded_route = dict(route, pageledger_version="0.10.0")
    with (
        _tampered(out / "manifest.json", lambda _: json_text(downgraded).encode()),
        _tampered(out / "route-map.yml", lambda _: yaml_text(downgraded_route).encode()),
        _tampered(out / "quality.jsonl", lambda _: jsonl_text(quality_lines).encode()),
    ):
        report = verify_run(out, check_external_sources=False)
    assert report["status"] == "fail"
    assert "quality_evidence_mismatch" in _codes(report)

    unversioned_route = dict(route)
    unversioned_route.pop("pageledger_version")
    with (
        _tampered(out / "manifest.json", lambda _: json_text(unversioned).encode()),
        _tampered(out / "route-map.yml", lambda _: yaml_text(unversioned_route).encode()),
        _tampered(out / "cost.json", lambda _: json_text(cost).encode()),
    ):
        report = verify_run(out, check_external_sources=False)
    assert report["status"] == "fail"
    assert "cost_evidence_mismatch" in _codes(report)

    ancient = dict(unversioned, pageledger_version="0.4.0")
    ancient_route = dict(unversioned_route, pageledger_version="0.4.0")
    with (
        _tampered(out / "manifest.json", lambda _: json_text(ancient).encode()),
        _tampered(out / "route-map.yml", lambda _: yaml_text(ancient_route).encode()),
        _tampered(out / "cost.json", lambda _: json_text(cost).encode()),
    ):
        report = verify_run(out, check_external_sources=False)
    assert report["status"] == "fail"
    assert "cost_evidence_mismatch" in _codes(report)


# -- 4. Files in evidence/ that no record names ---------------------------------------


def _jpeg_like(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xd9")


def test_an_extra_file_in_evidence_fails(job):
    child = _image_child(job)
    evidence = child / "evidence"
    for name in ("extra.jpg", "doc_0001_page_0002-copy.jpg", "notes.txt"):
        _jpeg_like(evidence / name)
        try:
            result = verify_job(job)
            report = verify_run(child, check_external_sources=False)
        finally:
            (evidence / name).unlink()
        assert result["status"] == "fail", name
        assert "evidence_artifact_unreferenced" in _codes(report), name
    (evidence / "sub").mkdir()
    _jpeg_like(evidence / "sub" / "page.jpg")
    assert "evidence_artifact_unreferenced" in _codes(
        verify_run(child, check_external_sources=False)
    )
    shutil.rmtree(evidence / "sub")
    assert verify_job(job)["status"] == "pass"


def test_a_symlink_in_evidence_fails(job, tmp_path):
    child = _image_child(job)
    outside = tmp_path / "outside.jpg"
    _jpeg_like(outside)
    for name in ("link.jpg", "linked-folder"):
        (child / "evidence" / name).symlink_to(outside if name.endswith(".jpg") else tmp_path)
        try:
            report = verify_run(child, check_external_sources=False)
            result = verify_job(job)
        finally:
            (child / "evidence" / name).unlink()
        assert "evidence_path_invalid" in _codes(report)
        assert result["status"] == "fail"


def test_a_hidden_copy_artifact_in_evidence_is_named_not_failed(job):
    child = _image_child(job)
    stray = child / "evidence" / "._doc_0001_page_0002.jpg"
    _jpeg_like(stray)
    report = verify_run(child, check_external_sources=False)
    assert report["status"] == "pass"
    assert "stray_file" in _codes(report, "warnings")
    assert verify_job(job)["status"] == "pass"


def test_a_hidden_directory_in_evidence_fails_and_is_inspected_recursively(job, tmp_path):
    child = _image_child(job)
    hidden_dir = child / "evidence" / ".hidden"
    hidden_dir.mkdir()
    try:
        # Even an empty hidden directory fails.
        report = verify_run(child, check_external_sources=False)
        assert report["status"] == "fail"
        assert "evidence_artifact_unreferenced" in _codes(report)
        assert verify_job(job)["status"] == "fail"

        # An extra file inside a hidden directory is reported.
        evil = hidden_dir / "evil.txt"
        evil.write_text("smuggled", encoding="utf-8")
        report = verify_run(child, check_external_sources=False)
        assert report["status"] == "fail"
        assert any(
            issue["code"] == "evidence_artifact_unreferenced"
            and issue.get("artifact") == "evidence/.hidden/evil.txt"
            for issue in report["errors"]
        )
        assert verify_job(job)["status"] == "fail"
        evil.unlink()

        # A hidden file inside a hidden directory is NOT treated as an allowed stray file.
        secret = hidden_dir / ".secret"
        secret.write_text("smuggled", encoding="utf-8")
        report = verify_run(child, check_external_sources=False)
        assert report["status"] == "fail"
        assert any(
            issue["code"] == "evidence_artifact_unreferenced"
            and issue.get("artifact") == "evidence/.hidden/.secret"
            for issue in report["errors"]
        )
        secret.unlink()

        # A symlink inside a hidden directory fails as evidence_path_invalid.
        outside = tmp_path / "escape.txt"
        outside.write_text("outside", encoding="utf-8")
        link = hidden_dir / "escape_symlink"
        link.symlink_to(outside)
        report = verify_run(child, check_external_sources=False)
        assert report["status"] == "fail"
        assert any(
            issue["code"] == "evidence_path_invalid"
            and issue.get("artifact") == "evidence/.hidden/escape_symlink"
            for issue in report["errors"]
        )
        assert verify_job(job)["status"] == "fail"
        link.unlink()
    finally:
        shutil.rmtree(hidden_dir)
    assert verify_job(job)["status"] == "pass"


def _image_run(tmp_path: Path, monkeypatch, *, fail: bool, resumable: bool) -> Path:
    source = tmp_path / "source.txt"
    source.write_text("one\ftwo")
    config = tmp_path / "config.yml"
    config.write_text(
        "schema_version: '0.1'\nrun:\n  adapter: text\n"
        f"  on_page_error: {'stop' if resumable else 'continue'}\n"
        "taxonomy:\n  page_types:\n    prose:\n      default_action: transcribe_text\n"
    )
    out = tmp_path / "run"

    class ImageAdapter(adapters.TextAdapter):
        def extract(self, source, *, page_id, page_number, action, prompt):
            # A custom adapter names its images as it likes: here, page-N.jpg.
            descriptor = image_descriptor(out, source, page_number, prompt or "")
            if fail and page_number == 2:
                raise adapters.AdapterFailure("MODEL_RATE_LIMIT")
            return adapters.ExtractionResult(
                content="text",
                format="text",
                confidence=None,
                model="gemini-test-returned",
                warnings=[],
                usage={"pages": 1, "tokens": 3},
                input_evidence=descriptor,
            )

    monkeypatch.setattr(runner, "load_adapter", lambda *a: ImageAdapter())
    try:
        runner.run(
            inputs=[source], config_path=config, out_dir=out, dry_run=False, resumable=resumable
        )
    except RuntimeError:
        assert resumable and fail
    return out


def test_the_image_of_a_failed_request_is_accounted_for(tmp_path, monkeypatch):
    out = _image_run(tmp_path, monkeypatch, fail=True, resumable=False)
    assert (out / "evidence" / "page-2.jpg").is_file()
    assert verify_run(out)["status"] == "pass"
    for extra in ("notes.txt", "nested/page-9.jpg"):
        _jpeg_like(out / "evidence" / extra)
        assert "evidence_artifact_unreferenced" in _codes(verify_run(out)), extra
        (out / "evidence" / extra).unlink()


def test_a_run_without_failed_requests_refuses_any_unnamed_image(tmp_path, monkeypatch):
    out = _image_run(tmp_path, monkeypatch, fail=False, resumable=False)
    assert verify_run(out)["status"] == "pass"
    _jpeg_like(out / "evidence" / "page-9.jpg")
    assert "evidence_artifact_unreferenced" in _codes(verify_run(out))


def test_an_unfinished_stage_run_refuses_an_extra_evidence_file(tmp_path, monkeypatch):
    out = _image_run(tmp_path, monkeypatch, fail=True, resumable=True)
    assert not (out / "manifest.json").exists()
    Checkpoint(out, existing=True, verify_sources=False)
    _jpeg_like(out / "evidence" / "extra.txt")
    with pytest.raises(ValueError, match=r"Unexpected recovery evidence artifact: evidence/extra"):
        Checkpoint(out, existing=True, verify_sources=False)


# -- Backward compatibility -----------------------------------------------------------


def test_a_0_8_0_job_and_run_still_verify_and_refuse_appended_bytes(tmp_path):
    job = tmp_path / "job"
    run = tmp_path / "run"
    shutil.copytree(RELEASES / "0.8.0" / "job", job)
    shutil.copytree(RELEASES / "0.8.0" / "run", run)
    assert verify_job(job)["status"] == "pass"
    assert verify_run(run)["status"] == "pass"
    child = _children(job)[0]
    assert "artifact_sha256" not in json.loads((child / "manifest.json").read_text())
    for path in (job / "job.json", child / "quality.jsonl", child / "cost.json"):
        with _tampered(path, lambda data: data + b" \n"):
            assert verify_job(job)["status"] == "fail", path.name
    with _tampered(run / "route-map.yml", lambda data: data + b"# note\n"):
        assert "artifact_bytes_invalid" in _codes(verify_run(run))
    (child / "manifest.json").unlink()
    assert "manifest.json is missing" in verify_job(job)["error"]


def test_legacy_and_current_runs_reject_spurious_or_duplicate_run_log_entries(tmp_path):
    """A schema-valid run_complete summary or duplicate entry appended to run.log fails."""
    # 1. Legacy 0.8.0 fixture: appending a schema-valid run_complete line fails.
    legacy = tmp_path / "run-080"
    shutil.copytree(RELEASES / "0.8.0" / "run", legacy)
    assert verify_run(legacy, check_external_sources=False)["status"] == "pass"
    manifest = json.loads((legacy / "manifest.json").read_text(encoding="utf-8"))
    summary = manifest["summary"]
    log_entries = [
        json.loads(line) for line in (legacy / "run.log").read_text(encoding="utf-8").splitlines()
    ]
    spurious_summary = {
        "schema_version": manifest["schema_version"],
        "timestamp": "2026-11-11T02:29:25Z",
        "level": "INFO",
        "run_id": manifest["run_id"],
        "execution_mode": manifest["execution_mode"],
        "status": "run_complete",
        "pages_total": summary["pages_total"],
        "pages_extracted": summary["pages_extracted"],
        "pages_skipped": summary["pages_skipped"],
        "pages_routed_review": summary["pages_routed_review"],
    }
    with _tampered(
        legacy / "run.log",
        lambda _: jsonl_text([*log_entries, spurious_summary]).encode(),
    ):
        report = verify_run(legacy, check_external_sources=False)
    assert report["status"] == "fail"
    assert "run_log_mismatch" in _codes(report)

    # Appending a duplicate extracted line on 0.8.0 also fails.
    with _tampered(
        legacy / "run.log",
        lambda _: jsonl_text([*log_entries, dict(log_entries[0])]).encode(),
    ):
        report = verify_run(legacy, check_external_sources=False)
    assert report["status"] == "fail"
    assert "run_log_duplicate" in _codes(report)

    # 2. A dry-run (summary-only run.log) rejects a duplicate dry_run_complete line
    # even when downgraded to legacy shape (no artifact_sha256).
    source = tmp_path / "doc.txt"
    source.write_text("only page\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\ntaxonomy:\n  page_types:\n    prose:\n'
        "      default_action: transcribe_text\nrun:\n  adapter: text\n",
        encoding="utf-8",
    )
    dry = tmp_path / "dry-run"
    runner.run(inputs=[source], config_path=config, out_dir=dry, dry_run=True)
    assert verify_run(dry)["status"] == "pass"
    dry_entries = [
        json.loads(line) for line in (dry / "run.log").read_text(encoding="utf-8").splitlines()
    ]
    assert len(dry_entries) == 1 and dry_entries[0]["status"] == "dry_run_complete"
    # Current 0.10.1 run: caught by both artifact_hash_mismatch and run_log_duplicate.
    with _tampered(dry / "run.log", lambda _: jsonl_text([*dry_entries, dry_entries[0]]).encode()):
        report = verify_run(dry)
    assert report["status"] == "fail"
    assert {"artifact_hash_mismatch", "run_log_duplicate"} <= _codes(report)

    # Legacy-shaped dry run (no artifact_sha256): still caught by run_log_duplicate.
    dry_manifest = json.loads((dry / "manifest.json").read_text(encoding="utf-8"))
    dry_manifest.pop("artifact_sha256")
    dry_manifest["pageledger_version"] = "0.10.0"
    dry_route = yaml.safe_load((dry / "route-map.yml").read_text(encoding="utf-8"))
    dry_route["pageledger_version"] = "0.10.0"
    with (
        _tampered(dry / "manifest.json", lambda _: json_text(dry_manifest).encode()),
        _tampered(dry / "route-map.yml", lambda _: yaml_text(dry_route).encode()),
        _tampered(dry / "run.log", lambda _: jsonl_text([*dry_entries, dry_entries[0]]).encode()),
    ):
        report = verify_run(dry)
    assert report["status"] == "fail"
    assert "run_log_duplicate" in _codes(report)

    # Omitting execution_mode or summary counts from a legacy dry_run_complete fails.
    stripped_summary = dict(dry_entries[0])
    stripped_summary.pop("execution_mode")
    stripped_summary.pop("pages_total")
    with (
        _tampered(dry / "manifest.json", lambda _: json_text(dry_manifest).encode()),
        _tampered(dry / "route-map.yml", lambda _: yaml_text(dry_route).encode()),
        _tampered(dry / "run.log", lambda _: jsonl_text([stripped_summary]).encode()),
    ):
        report = verify_run(dry)
    assert report["status"] == "fail"
    assert "run_log_mismatch" in _codes(report)

    # Appending a fabricated retry entry after extracted on 0.8.0 (max_retries=0) fails.
    forged_retry = {
        "schema_version": manifest["schema_version"],
        "timestamp": "2026-11-11T02:29:25Z",
        "level": "WARNING",
        "run_id": manifest["run_id"],
        "page_id": "doc_0001_page_0001",
        "adapter": "text",
        "status": "retry",
        "attempt": 1,
        "max_retries": 0,
        "error": {"status": "retry", "message": "forged"},
    }
    with _tampered(
        legacy / "run.log",
        lambda _: jsonl_text([*log_entries, forged_retry]).encode(),
    ):
        report = verify_run(legacy, check_external_sources=False)
    assert report["status"] == "fail"
    assert "run_log_mismatch" in _codes(report)


def test_json_string_and_dict_readings_round_trip_verify(tmp_path, monkeypatch):
    """format='json' works for both verbatim JSON strings and structured dicts/lists."""
    for label, content in [
        ("json_string", '{"b":2,"a":1}'),
        ("json_dict", {"b": 2, "a": 1}),
    ]:
        work = tmp_path / label
        work.mkdir()
        source = work / "doc.txt"
        source.write_text("one page\n", encoding="utf-8")
        config = work / "pageledger.yml"
        config.write_text(
            'schema_version: "0.1"\ntaxonomy:\n  page_types:\n    prose:\n'
            "      default_action: transcribe_text\nrun:\n  adapter: text\n",
            encoding="utf-8",
        )
        out = work / "run"

        class JsonAdapter(adapters.TextAdapter):
            def extract(self, source, *, page_id, page_number, action, prompt, payload=content):
                return adapters.ExtractionResult(
                    content=payload,
                    format="json",
                    confidence=None,
                    model="json-test",
                    warnings=[],
                    usage={"pages": 1, "tokens": 2},
                )

        monkeypatch.setattr(runner, "load_adapter", lambda *a: JsonAdapter())
        runner.run(inputs=[source], config_path=config, out_dir=out, dry_run=False)
        report = verify_run(out)
        assert report["status"] == "pass", (label, report)


def test_legacy_quality_rejects_deleted_fields_swapped_warnings_and_forged_parent(tmp_path):
    """Legacy 0.8.0 quality.jsonl rejects deleted required fields, swapped warnings, and forged parent counts."""
    legacy = tmp_path / "run-080"
    shutil.copytree(RELEASES / "0.8.0" / "run", legacy)
    assert verify_run(legacy, check_external_sources=False)["status"] == "pass"
    lines = [
        json.loads(line)
        for line in (legacy / "quality.jsonl").read_text(encoding="utf-8").splitlines()
    ]

    for field in ("text_quality", "embedded_text_comparison"):
        mutated = [dict(lines[0]), dict(lines[1])]
        mutated[0].pop(field)
        with _tampered(legacy / "quality.jsonl", lambda _, rows=mutated: jsonl_text(rows).encode()):
            report = verify_run(legacy, check_external_sources=False)
        assert report["status"] == "fail", field
        assert "quality_evidence_mismatch" in _codes(report), field

    swapped = [dict(lines[0]), json.loads(json.dumps(lines[1]))]
    swapped[1]["warnings"] = ["fragmented_text"]
    swapped[1]["grade_detail"]["reasons"] = ["1 quality warning: fragmented_text"]
    with _tampered(legacy / "quality.jsonl", lambda _: jsonl_text(swapped).encode()):
        report = verify_run(legacy, check_external_sources=False)
    assert report["status"] == "fail"
    assert "quality_evidence_mismatch" in _codes(report)

    forged_parent = [json.loads(json.dumps(lines[0])), dict(lines[1])]
    cc = forged_parent[0]["character_count"]
    forged_parent[0]["output_integrity"] = {
        "instruction_markers": [],
        "parent_character_count": 50,
        "character_delta": cc - 50,
        "character_ratio": round(cc / 50, 4),
    }
    with _tampered(legacy / "quality.jsonl", lambda _: jsonl_text(forged_parent).encode()):
        report = verify_run(legacy, check_external_sources=False)
    assert report["status"] == "fail"
    assert "quality_evidence_mismatch" in _codes(report)


def _reverse_keys(value):
    if isinstance(value, dict):
        return {k: _reverse_keys(value[k]) for k in reversed(list(value.keys()))}
    if isinstance(value, list):
        return [_reverse_keys(item) for item in value]
    return value


def test_canonical_json_checks_reject_type_sign_whitespace_and_key_permutation(tmp_path, setup):  # noqa: F811
    """normalized/*.json and document.json reject bool/int/float/-0.0, whitespace, and key swaps."""
    # 1. Finalized & unfinished 0.10.1 resumable run with schema alignment.
    source = tmp_path / "table.txt"
    source.write_text("| place | pop |\n| --- | --- |\n| Kazan | 0 |\n", encoding="utf-8")
    config = tmp_path / "schema.yml"
    config.write_text(
        'schema_version: "0.1"\n'
        "taxonomy:\n"
        "  page_types:\n"
        "    prose:\n"
        "      default_action: transcribe_text\n"
        "run:\n"
        "  adapter: text\n"
        "schema:\n"
        "  name: pop\n"
        "  columns:\n"
        "    - {name: place, type: string, required: true}\n"
        "    - {name: pop, type: number, required: true}\n",
        encoding="utf-8",
    )
    out = tmp_path / "schema-run"

    class TableAdapter(adapters.TextAdapter):
        def extract(self, source, *, page_id, page_number, action, prompt):
            return adapters.ExtractionResult(
                content="| place | pop |\n| --- | --- |\n| Kazan | 0.0 |\n",
                format="markdown_table",
                confidence=None,
                model="table-test",
                warnings=[],
                usage={"pages": 1, "tokens": 5},
            )

    orig_load = runner.load_adapter
    runner.load_adapter = lambda *a, **k: TableAdapter()
    try:
        runner.run(inputs=[source], config_path=config, out_dir=out, dry_run=False, resumable=True)
    finally:
        runner.load_adapter = orig_load

    assert verify_run(out)["status"] == "pass"
    norm_path = out / "normalized" / "doc_0001_page_0001.json"
    norm = json.loads(norm_path.read_text(encoding="utf-8"))
    mutated = json.loads(json.dumps(norm))
    mutated["metrics"]["required_column_coverage"] = True  # 1.0 -> true
    mutated["metrics"]["coercion_error_count"] = False  # 0 -> false
    mutated["metrics"]["row_count"] = 1.0  # 1 -> 1.0
    mutated["records"][0]["pop"] = -0.0  # 0.0 -> -0.0

    with _tampered(norm_path, lambda _: json_text(mutated).encode()):
        report = verify_run(out)
        assert report["status"] == "fail"
        assert "normalized_evidence_mismatch" in _codes(report)
        with pytest.raises(ValueError, match="Normalized completion changed"):
            Checkpoint(out, existing=True, verify_sources=False)

    # Unfinished resumable run (manifest removed): trailing whitespace in normalized/*.json fails.
    saved_manifest = (out / "manifest.json").read_bytes()
    (out / "manifest.json").unlink()
    try:
        with _tampered(norm_path, lambda data: data + b"   \n\n"):
            report = verify_run(out)
            assert report["status"] == "fail"
            assert "checkpoint_invalid" in _codes(report)
            with pytest.raises(ValueError, match="Normalized completion changed"):
                Checkpoint(out, existing=True, verify_sources=False)
    finally:
        (out / "manifest.json").write_bytes(saved_manifest)

    # 2. 0.10.1 job: recursively reversing JSON object keys in document.json fails verify_job.
    job_root = _job(setup)
    doc_path = job_root / "document.json"
    doc_data = json.loads(doc_path.read_text(encoding="utf-8"))
    reversed_doc = json.dumps(_reverse_keys(doc_data), ensure_ascii=False, indent=2) + "\n"
    with _tampered(doc_path, lambda _: reversed_doc.encode("utf-8")):
        assert verify_job(job_root)["status"] == "fail"


def test_symlinks_for_declared_artifacts_and_checkpoint_entries_fail(setup, tmp_path):  # noqa: F811
    """Declared artifacts, .checkpoint/, and .checkpoint/pages/ refuse symlinks and stray entries."""
    job_root = _job(setup)
    child = _children(job_root)[0]

    # Symlinked cost.json inside run dir fails both verify_run and verify_job.
    cost_path = child / "cost.json"
    hidden_cost = child / ".hidden_cost.json"
    cost_path.rename(hidden_cost)
    cost_path.symlink_to(hidden_cost.name)
    try:
        assert "artifact_path_invalid" in _codes(verify_run(child, check_external_sources=False))
        assert verify_job(job_root)["status"] == "fail"
    finally:
        cost_path.unlink()
        hidden_cost.rename(cost_path)

    # Symlinked raw/ directory fails verify_run.
    raw_dir = child / "raw"
    hidden_raw = child / ".hidden_raw"
    raw_dir.rename(hidden_raw)
    raw_dir.symlink_to(hidden_raw.name)
    try:
        assert "artifact_path_invalid" in _codes(verify_run(child, check_external_sources=False))
    finally:
        raw_dir.unlink()
        hidden_raw.rename(raw_dir)

    # Dot-named symlink inside .checkpoint/pages/ and extra file in .checkpoint/ fail both.
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    escape_link = child / ".checkpoint" / "pages" / ".escape"
    escape_link.symlink_to(outside)
    try:
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))
        assert verify_job(job_root)["status"] == "fail"
    finally:
        escape_link.unlink()

    smuggled = child / ".checkpoint" / "smuggled.txt"
    smuggled.write_text("smuggled", encoding="utf-8")
    try:
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))
        assert verify_job(job_root)["status"] == "fail"
    finally:
        smuggled.unlink()

    # External .checkpoint symlink, wiped checkpoint.json, and extra page record fail verify_run.
    external_cp = tmp_path / "external_cp"
    shutil.move(str(child / ".checkpoint"), str(external_cp))
    (child / ".checkpoint").symlink_to(external_cp)
    try:
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))
    finally:
        (child / ".checkpoint").unlink()
        shutil.move(str(external_cp), str(child / ".checkpoint"))

    cp_file = child / "checkpoint.json"
    saved_cp = cp_file.read_bytes()
    write_record(cp_file, {})
    try:
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))
    finally:
        cp_file.write_bytes(saved_cp)

    extra_page = child / ".checkpoint" / "pages" / "extra.json"
    write_record(extra_page, {"run_id": "x", "page_id": "extra", "state": "pending"})
    try:
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))
    finally:
        extra_page.unlink()

    assert verify_job(job_root)["status"] == "pass"


def test_legacy_cost_alerts_are_derived_and_reject_tamper_and_injection(tmp_path):
    """_check_cost_derived derives budget alerts from provenance and rejects forged alerts."""
    source = tmp_path / "doc.txt"
    source.write_text("page one\fpage two\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\n'
        "taxonomy:\n"
        "  page_types:\n"
        "    prose:\n"
        "      default_action: transcribe_text\n"
        "run:\n"
        "  adapter: text\n"
        "  budget:\n"
        "    warn_pages: 1\n",
        encoding="utf-8",
    )
    out = tmp_path / "alert-run"
    runner.run(inputs=[source], config_path=config, out_dir=out, dry_run=False)
    assert verify_run(out)["status"] == "pass"

    # Rewrite to legacy 0.10.0 shape (no artifact_sha256).
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    manifest.pop("artifact_sha256")
    manifest["pageledger_version"] = "0.10.0"
    route = yaml.safe_load((out / "route-map.yml").read_text(encoding="utf-8"))
    route["pageledger_version"] = "0.10.0"
    cost = json.loads((out / "cost.json").read_text(encoding="utf-8"))
    assert cost.get("alerts")

    flipped = json.loads(json.dumps(cost))
    ts = flipped["alerts"][0]["timestamp"]
    flipped["alerts"][0]["timestamp"] = ("2025" if ts.startswith("2026") else "2026") + ts[4:]
    with (
        _tampered(out / "manifest.json", lambda _: json_text(manifest).encode()),
        _tampered(out / "route-map.yml", lambda _: yaml_text(route).encode()),
        _tampered(out / "cost.json", lambda _: json_text(flipped).encode()),
    ):
        report = verify_run(out)
    assert report["status"] == "fail"
    assert "cost_evidence_mismatch" in _codes(report)

    injected = json.loads(json.dumps(cost))
    injected["alerts"] = [{"arbitrary_smuggled_alert": "unvalidated"}]
    with (
        _tampered(out / "manifest.json", lambda _: json_text(manifest).encode()),
        _tampered(out / "route-map.yml", lambda _: yaml_text(route).encode()),
        _tampered(out / "cost.json", lambda _: json_text(injected).encode()),
    ):
        report = verify_run(out)
    assert report["status"] == "fail"
    assert "cost_evidence_mismatch" in _codes(report)


def test_failed_request_evidence_rejects_non_jpeg_and_partial_evidence_smuggling(
    tmp_path, monkeypatch
):
    """Non-JPEG payloads in evidence/ fail even after a failed request, and partial evidence closes unrecorded allowance."""
    out = _image_run(tmp_path, monkeypatch, fail=True, resumable=False)
    smuggled = out / "evidence" / "smuggled_binary.jpg"
    smuggled.write_bytes(b"\x7fELF" + b"\x00" * 64)
    try:
        report = verify_run(out)
        assert report["status"] == "fail"
        assert "evidence_artifact_unreferenced" in _codes(report)
    finally:
        smuggled.unlink()

    # Halted resumable run where the failed page kept partial_result.input_evidence
    # rejects even a valid JPEG that is not named by partial_result.
    work = tmp_path / "partial"
    work.mkdir()
    source = work / "source.txt"
    source.write_text("one\ftwo")
    config = work / "config.yml"
    config.write_text(
        "schema_version: '0.1'\nrun:\n  adapter: text\n  on_page_error: stop\n"
        "taxonomy:\n  page_types:\n    prose:\n      default_action: transcribe_text\n"
    )
    partial_out = work / "run"

    class PartialFailureAdapter(adapters.TextAdapter):
        def extract(self, source, *, page_id, page_number, action, prompt):
            descriptor = image_descriptor(partial_out, source, page_number, prompt or "")
            if page_number == 2:
                partial = adapters.ExtractionResult(
                    content="partial",
                    format="text",
                    confidence=None,
                    model="gemini-test-returned",
                    warnings=[],
                    usage={"pages": 1, "tokens": 2},
                    input_evidence=descriptor,
                )
                raise adapters.AdapterFailure("MODEL_RATE_LIMIT", partial_result=partial)
            return adapters.ExtractionResult(
                content="text",
                format="text",
                confidence=None,
                model="gemini-test-returned",
                warnings=[],
                usage={"pages": 1, "tokens": 3},
                input_evidence=descriptor,
            )

    monkeypatch.setattr(runner, "load_adapter", lambda *a: PartialFailureAdapter())
    with pytest.raises(RuntimeError):
        runner.run(
            inputs=[source], config_path=config, out_dir=partial_out, dry_run=False, resumable=True
        )
    Checkpoint(partial_out, existing=True, verify_sources=False)
    extra_jpg = partial_out / "evidence" / "extra.jpg"
    shutil.copyfile(partial_out / "evidence" / "page-2.jpg", extra_jpg)
    with pytest.raises(ValueError, match=r"Unexpected recovery evidence artifact: evidence/extra"):
        Checkpoint(partial_out, existing=True, verify_sources=False)


def test_repeated_structured_json_with_permuted_keys_verifies(tmp_path, monkeypatch):
    """Three equivalent JSON dict readings with permuted keys trigger repeated_page_text and verify."""
    source = tmp_path / "three.txt"
    source.write_text("p1\fp2\fp3\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\ntaxonomy:\n  page_types:\n    prose:\n'
        "      default_action: transcribe_text\nrun:\n  adapter: text\n",
        encoding="utf-8",
    )
    out = tmp_path / "run"
    payloads = [
        {"a": 1, "b": 2},
        {"b": 2, "a": 1},
        {"b": 2, "a": 1},
    ]

    class PermutedJsonAdapter(adapters.TextAdapter):
        def extract(self, source, *, page_id, page_number, action, prompt):
            return adapters.ExtractionResult(
                content=payloads[page_number - 1],
                format="json",
                confidence=None,
                model="json-repeat-test",
                warnings=[],
                usage={"pages": 1, "tokens": 2},
            )

    monkeypatch.setattr(runner, "load_adapter", lambda *a: PermutedJsonAdapter())
    runner.run(inputs=[source], config_path=config, out_dir=out, dry_run=False)
    qualities = [
        json.loads(line)
        for line in (out / "quality.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert all("repeated_page_text" in entry["warnings"] for entry in qualities)
    report = verify_run(out)
    assert report["status"] == "pass", report


def test_absolute_and_parent_traversal_declared_artifact_paths_fail(tmp_path):
    """Declared artifacts cannot bypass symlink checks via absolute paths or '..' segments."""
    out = _text_run(tmp_path)
    (out / "sub").mkdir()
    hidden_cost = out / ".hidden_cost.json"
    (out / "cost.json").rename(hidden_cost)
    link_cost = out / "cost_link.json"
    link_cost.symlink_to(hidden_cost.name)
    try:
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        for bad_path in (
            "sub/../cost_link.json",
            str(link_cost.resolve().parent / "cost_link.json"),
        ):
            mutated = json.loads(json.dumps(manifest))
            mutated["artifacts"]["cost"] = bad_path
            with _tampered(out / "manifest.json", lambda _, m=mutated: json_text(m).encode()):
                report = verify_run(out, check_external_sources=False)
            assert report["status"] == "fail", bad_path
            assert "artifact_path_invalid" in _codes(report), bad_path
    finally:
        link_cost.unlink()
        hidden_cost.rename(out / "cost.json")


def test_checkpoint_documents_reject_malformed_duplicate_and_conflicting_entries(setup):  # noqa: F811
    """_check_recovery_records strictly validates every checkpoint.json document and page."""
    job_root = _job(setup)
    child = _children(job_root)[0]
    cp_file = child / "checkpoint.json"
    original_bytes = cp_file.read_bytes()
    original_cp = read_record(cp_file)

    try:
        # 1. Extra malformed document entry alongside valid documents.
        bad_doc = json.loads(json.dumps(original_cp))
        bad_doc["documents"].append({"source": "bogus", "pages": "not-a-list"})
        write_record(cp_file, bad_doc)
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))

        # 2. Duplicate page_id entry.
        dup_page = json.loads(json.dumps(original_cp))
        dup_page["documents"][0]["pages"].append(dict(dup_page["documents"][0]["pages"][0]))
        write_record(cp_file, dup_page)
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))

        # 3. Conflicting page action metadata vs route-map.yml.
        conflict = json.loads(json.dumps(original_cp))
        conflict["documents"][0]["pages"][0]["action"] = "skip"
        write_record(cp_file, conflict)
        assert "checkpoint_invalid" in _codes(verify_run(child, check_external_sources=False))
    finally:
        cp_file.write_bytes(original_bytes)
    assert verify_job(job_root)["status"] == "pass"


def test_retry_after_budget_exceeded_fails_on_legacy_run_log(tmp_path):
    """A retry recorded after budget_exceeded is rejected even when max_retries >= 1."""
    source = tmp_path / "doc.txt"
    source.write_text("page one\fpage two\fpage three\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\n'
        "taxonomy:\n"
        "  page_types:\n"
        "    prose:\n"
        "      default_action: transcribe_text\n"
        "run:\n"
        "  adapter: text\n"
        "  retry:\n"
        "    max_retries: 1\n"
        "  pricing:\n"
        "    cost_per_page: 50.0\n"
        "  budget:\n"
        "    max_usd: 75\n",
        encoding="utf-8",
    )
    out = tmp_path / "budget-run"
    with pytest.raises(RuntimeError):
        runner.run(inputs=[source], config_path=config, out_dir=out, dry_run=False)
    assert verify_run(out)["status"] == "pass"

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    manifest.pop("artifact_sha256")
    manifest["pageledger_version"] = "0.10.0"
    route = yaml.safe_load((out / "route-map.yml").read_text(encoding="utf-8"))
    route["pageledger_version"] = "0.10.0"
    entries = [
        json.loads(line) for line in (out / "run.log").read_text(encoding="utf-8").splitlines()
    ]
    assert any(entry["status"] == "budget_exceeded" for entry in entries)
    forged_retry = {
        "schema_version": manifest["schema_version"],
        "timestamp": "2026-12-15T00:00:01Z",
        "level": "WARNING",
        "run_id": manifest["run_id"],
        "page_id": entries[-1]["page_id"],
        "adapter": "text",
        "status": "retry",
        "attempt": 1,
        "max_retries": 1,
        "error": {"status": "retry", "message": "impossible retry after budget_exceeded"},
    }
    with (
        _tampered(out / "manifest.json", lambda _: json_text(manifest).encode()),
        _tampered(out / "route-map.yml", lambda _: yaml_text(route).encode()),
        _tampered(out / "run.log", lambda _: jsonl_text([*entries, forged_retry]).encode()),
    ):
        report = verify_run(out)
    assert report["status"] == "fail"
    assert "run_log_mismatch" in _codes(report)


def _text_run(tmp_path: Path) -> Path:
    source = tmp_path / "doc.txt"
    source.write_text("short\fa second clean page of text\n", encoding="utf-8")
    config = tmp_path / "pageledger.yml"
    config.write_text(
        'schema_version: "0.1"\ntaxonomy:\n  page_types:\n    prose:\n'
        "      default_action: transcribe_text\nrun:\n  adapter: text\n",
        encoding="utf-8",
    )
    out = tmp_path / "run"
    runner.run(inputs=[source], config_path=config, out_dir=out, dry_run=False)
    return out
