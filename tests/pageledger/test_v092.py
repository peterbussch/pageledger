"""The 0.9.2 recovery, image-first and audit improvements."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import yaml
from test_processing import launch  # noqa: F401

from pageledger import processing
from pageledger.adapters import ADAPTER_FAILURE_CODES, AdapterFailure
from pageledger.checkpoint import read_record, write_record
from pageledger.cli import main
from pageledger.export import export_job
from pageledger.processing import process, resume_job, verify_job
from pageledger.processing_config import processing_config

pytest_plugins = ["test_processing"]


def _configure_image_first(fixture, *, max_attempt_pages: int, max_image_pages: int = 3) -> None:
    config = yaml.safe_load(fixture[1].read_text())
    policy = config["processing"]
    for name in ("local_text", "local_ocr", "second_ocr", "local_image"):
        policy.pop(name, None)
    policy.update(
        start_stage="image",
        image={"adapter": "image"},
        limits={
            "max_attempt_pages": max_attempt_pages,
            "max_image_pages": max_image_pages,
        },
    )
    fixture[1].write_text(yaml.safe_dump(config))


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("code", ["MODEL_EMPTY_RESPONSE", "MODEL_TIMEOUT", "MODEL_RATE_LIMIT"])
def test_retry_failed_keeps_the_failed_attempt_and_continues_pages(
    setup, monkeypatch, capsys, code
):
    setup[3]["defective"] = {2, 3}
    setup[3]["failure"] = AdapterFailure(code)
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))

    with monkeypatch.context() as force_halt:
        force_halt.setattr(processing, "_failure_action", lambda *_: "halt")
        assert launch(setup)["status"] == "halted"

    halted = read_record(setup[2] / "job.json")
    failed_stage = next(
        stage
        for stage in halted["stages"]
        if stage["status"] == "halted" and stage["stage"] == "image"
    )
    failed_dir = setup[2] / failed_stage["run_path"]
    before = _tree_bytes(failed_dir)
    failed_page = next(page for page in halted["pages"] if page["page_number"] == 2)
    failed_attempt = failed_page["attempts"][-1]
    assert failed_page["attempts"][-1]["failure"]["code"] == code
    assert verify_job(setup[2])["page_coverage"]["failed_pages"] == [2]

    halted["halt_reason"] = "adapter_failure"
    write_record(setup[2] / "job.json", halted)
    setup[3]["failure"] = None
    if code == "MODEL_EMPTY_RESPONSE":
        assert main(["resume", str(setup[2]), "--retry-failed", "--json"]) == 0
        resumed = json.loads(capsys.readouterr().out)
    else:
        resumed = resume_job(setup[2], retry_failed=True)
    assert resumed["status"] == "completed"
    assert _tree_bytes(failed_dir) == before

    job = read_record(setup[2] / "job.json")
    page_two = next(page for page in job["pages"] if page["page_number"] == 2)
    page_three = next(page for page in job["pages"] if page["page_number"] == 3)
    assert (
        next(
            attempt
            for attempt in page_two["attempts"]
            if attempt["attempt_id"] == failed_attempt["attempt_id"]
        )
        == failed_attempt
    )
    assert [
        attempt["outcome"] for attempt in page_two["attempts"] if attempt["stage"] == "image"
    ] == [
        "failed",
        "completed",
    ]
    assert any(
        attempt["stage"] == "image" and attempt["outcome"] == "completed"
        for attempt in page_three["attempts"]
    )
    coverage = verify_job(setup[2])["page_coverage"]
    assert coverage == {
        "selected_pages": 3,
        "completed_image_pages": [2, 3],
        "completed_pages": 3,
        "failed_pages": [],
        "pending_pages": [],
    }
    assert verify_job(setup[2])["status"] == "pass"


def test_verify_fails_after_a_retained_failed_attempt_is_mutated(setup, monkeypatch):
    setup[3]["defective"] = {2, 3}
    setup[3]["failure"] = AdapterFailure("MODEL_EMPTY_RESPONSE")
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))
    with monkeypatch.context() as force_halt:
        force_halt.setattr(processing, "_failure_action", lambda *_: "halt")
        assert launch(setup)["status"] == "halted"
    setup[3]["failure"] = None
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"

    job = read_record(setup[2] / "job.json")
    failed = next(stage for stage in job["stages"] if stage["status"] == "halted")
    checkpoint = setup[2] / failed["run_path"] / "checkpoint.json"
    assert checkpoint.is_file()
    recorded = checkpoint.read_bytes()
    checkpoint.write_bytes(recorded[:-1] + b"]")
    assert verify_job(setup[2])["status"] == "fail"


def test_image_first_job_verifies_exports_inspects_and_resumes(setup, tmp_path, capsys):
    _configure_image_first(setup, max_attempt_pages=0)
    result = launch(setup, pages="2-3")
    assert result["status"] == "paused_budget"
    job = read_record(setup[2] / "job.json")
    assert job["policy"]["start_stage"] == "image"
    from jsonschema import Draft202012Validator

    job_schema = json.loads((Path(__file__).parents[2] / "schemas" / "job.schema.json").read_text())
    envelope = json.loads((setup[2] / "job.json").read_text())
    Draft202012Validator(job_schema).validate(envelope)
    assert {stage["stage"] for stage in job["stages"]} == set()
    assert all(page["next_action"] == "image" for page in job["pages"])

    verified = verify_job(setup[2])
    assert verified["status"] == "pass"
    assert verified["page_coverage"] == {
        "selected_pages": 2,
        "completed_image_pages": [],
        "completed_pages": 0,
        "failed_pages": [],
        "pending_pages": [2, 3],
    }
    output = tmp_path / "pending.md"
    assert export_job(setup[2], output, format="md") == 2
    assert output.is_file()
    assert main(["inspect", str(setup[2]), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["selected_pages"] == [2, 3]

    assert main(["resume", str(setup[2]), "--raise-limit", "max_attempt_pages=2", "--json"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["status"] == "completed"
    final = read_record(setup[2] / "job.json")
    assert [stage["stage"] for stage in final["stages"]] == ["image", "image"]
    assert all(
        [attempt["stage"] for attempt in page["attempts"]] == ["image"] for page in final["pages"]
    )
    assert (setup[2] / "document.json").is_file()
    review_page = tmp_path / "review"
    assert main(["review", str(setup[2]), "--out", str(review_page), "--images", "none"]) == 0
    assert (review_page / "index.html").is_file()
    capsys.readouterr()

    assert main(["verify", str(setup[2]), "--json"]) == 0
    verify_json = json.loads(capsys.readouterr().out)
    assert verify_json["page_coverage"] == {
        "selected_pages": 2,
        "completed_image_pages": [2, 3],
        "completed_pages": 2,
        "failed_pages": [],
        "pending_pages": [],
    }


def test_image_first_requires_image_adapter_and_default_config_is_unchanged(setup):
    config = yaml.safe_load(setup[1].read_text())
    default = processing_config(config, pdf=False)
    assert launch(setup)["status"] == "completed"
    baseline = read_record(setup[2] / "job.json")

    config["processing"]["start_stage"] = "local_text"
    assert processing_config(config, pdf=False) == default
    setup[1].write_text(yaml.safe_dump(config))
    explicit_root = setup[2].parent / "explicit-default"
    assert (
        process(source=setup[0], config_path=setup[1], out_dir=explicit_root)["status"]
        == "completed"
    )
    explicit = read_record(explicit_root / "job.json")
    assert explicit["config"] == baseline["config"]
    assert explicit["config_sha256"] == baseline["config_sha256"]
    assert explicit["policy"] == baseline["policy"]
    assert [stage["stage_id"] for stage in explicit["stages"]] == [
        stage["stage_id"] for stage in baseline["stages"]
    ]
    assert [[attempt["stage"] for attempt in page["attempts"]] for page in explicit["pages"]] == [
        [attempt["stage"] for attempt in page["attempts"]] for page in baseline["pages"]
    ]

    _configure_image_first(setup, max_attempt_pages=3)
    config = yaml.safe_load(setup[1].read_text())
    del config["processing"]["image"]
    setup[1].write_text(yaml.safe_dump(config))
    invalid_root = setup[2].parent / "invalid-image-first"
    with pytest.raises(ValueError, match="start_stage: image requires processing.image"):
        process(source=setup[0], config_path=setup[1], out_dir=invalid_root)
    assert not invalid_root.exists()


def test_image_budget_completes_at_exact_page_count_and_pauses_one_below(setup):
    setup[3]["defective"] = {1, 2, 3}
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))
    assert launch(setup)["status"] == "completed"
    coverage = verify_job(setup[2])["page_coverage"]
    assert coverage["completed_image_pages"] == [1, 2, 3]
    assert coverage["completed_pages"] == 3
    assert read_record(setup[2] / "job.json")["usage"]["image_calls"] == 3

    job_root = setup[2].parent / "one-below"
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_image_pages"] = 2
    config_path = setup[1].parent / "one-below.yml"
    config_path.write_text(yaml.safe_dump(data))
    assert (
        process(source=setup[0], config_path=config_path, out_dir=job_root)["status"]
        == "paused_budget"
    )
    job = read_record(job_root / "job.json")
    assert job["usage"]["image_calls"] == 2
    assert resume_job(job_root, raise_limits={"max_image_pages": 3})["status"] == "completed"
    assert verify_job(job_root)["status"] == "pass"


def test_verify_is_disk_grounded_and_parallelizes_independent_hashes(setup, monkeypatch):
    import pageledger.verify as verify_module
    from pageledger._session_cache import session_cache

    setup[3]["defective"] = {1, 2, 3}
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))
    assert launch(setup)["status"] == "completed"

    original = verify_module._sha256_disk
    lock = threading.Lock()
    active = 0
    maximum = 0

    def measured(path):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        try:
            return original(path)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(verify_module, "_sha256_disk", measured)
    with session_cache() as cache:
        monkeypatch.setattr(cache, "file_sha256", lambda _path: "0" * 64)
        result = verify_job(setup[2])
    assert result["status"] == "pass"
    assert maximum > 1
    assert maximum <= 4


def test_verify_rechecks_parallel_image_evidence_against_disk(setup):
    setup[3]["defective"] = {1, 2, 3}
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))
    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    stage = next(stage for stage in job["stages"] if stage["stage"] == "image")
    image = next((setup[2] / stage["run_path"] / "evidence").glob("*.jpg"))
    original = image.read_bytes()
    changed = bytearray(original)
    changed[-10] ^= 1
    image.write_bytes(changed)
    result = verify_job(setup[2])
    assert result["status"] == "fail"
    assert "artifact bytes or SHA-256 changed" in result["error"]


def test_rate_limit_code_is_in_failure_contract_and_schema():
    schema = json.loads(
        (Path(__file__).parents[2] / "schemas" / "checkpoint-page.schema.json").read_text()
    )
    code = "MODEL_RATE_LIMIT"
    assert code in ADAPTER_FAILURE_CODES
    assert code in str(schema)

    job_schema = json.loads((Path(__file__).parents[2] / "schemas" / "job.schema.json").read_text())
    assert job_schema["properties"]["payload"]["properties"]["policy"]["properties"]["start_stage"][
        "enum"
    ] == ["local_text", "image"]
