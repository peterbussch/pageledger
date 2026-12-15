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
from test_image_evidence import image_descriptor
from test_processing import launch, setup  # noqa: F401  (setup is a fixture)

from pageledger import adapters, runner
from pageledger.artifacts import json_text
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
    assert _codes(report) == {"recovery_record_mismatch"}


def test_a_run_claiming_010_1_without_artifact_hashes_fails(setup):  # noqa: F811
    child = _children(_job(setup))[0]
    manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
    del manifest["artifact_sha256"]
    with _tampered(child / "manifest.json", lambda _: json_text(manifest).encode()):
        report = verify_run(child, check_external_sources=False)
    assert _codes(report) == {"artifact_hash_missing"}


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
