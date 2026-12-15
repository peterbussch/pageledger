"""Selection expansion keeps every earlier reading bound to its original plan."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from test_processing import launch

from pageledger.checkpoint import read_record, write_record
from pageledger.document_report import verify_document_report
from pageledger.processing import process, resume_job, verify_job

pytest_plugins = ("test_processing",)


def _job(path: Path) -> dict:
    return read_record(path / "job.json")


def test_added_pages_preserve_prior_attempts_and_verify(setup):
    source, config, root, _shared = setup
    launch(setup, pages="1")
    before = _job(root)
    files = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for stage in before["stages"]
        for path in (root / stage["run_path"]).rglob("*")
        if path.is_file()
    }

    result = resume_job(root, add_pages="2-3")

    after = _job(root)
    assert result["added_pages"] == [2, 3]
    assert result["already_selected"] == []
    assert after["selected_pages"] == [1, 2, 3]
    assert after["pages"][0] == before["pages"][0]
    assert all((root / name).read_bytes() == data for name, data in files.items())
    assert after["stages"][: len(before["stages"])] == before["stages"]
    assert verify_job(root)["status"] == "pass"


def test_expansion_is_idempotent_and_overlap_is_reported(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    first = resume_job(root, add_pages="1-2")
    assert first["added_pages"] == [2]
    assert first["already_selected"] == [1]
    payload = _job(root)
    second = resume_job(root, add_pages="1-2")
    assert second["added_pages"] == []
    assert second["already_selected"] == [1, 2]
    assert _job(root) == payload
    assert len(payload["selection_history"]) == 1


@pytest.mark.parametrize("expression", ["4", "2-x", "0", "3-2"])
def test_invalid_expansion_is_refused_without_changing_job(setup, expression):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    before = (root / "job.json").read_bytes()
    with pytest.raises(ValueError):
        resume_job(root, add_pages=expression)
    assert (root / "job.json").read_bytes() == before


def test_unparsable_range_names_add_pages(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    with pytest.raises(ValueError, match="^--add-pages: cannot parse"):
        resume_job(root, add_pages="2-x")


@pytest.mark.parametrize("status", ["processing", "halted", "failed"])
def test_unsettled_job_states_refuse_new_pages_without_writing(setup, status):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    job = _job(root)
    job["status"] = status
    job["halt_reason"] = (
        "attempt_stopped:local_text:RuntimeError" if status != "processing" else None
    )
    write_record(root / "job.json", job)
    before = (root / "job.json").read_bytes()
    with pytest.raises(ValueError, match="did not finish|stopped"):
        resume_job(root, add_pages="2")
    assert (root / "job.json").read_bytes() == before


def test_add_pages_and_retry_failed_are_refused(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    before = (root / "job.json").read_bytes()
    with pytest.raises(ValueError, match="cannot be combined with --retry-failed"):
        resume_job(root, add_pages="2", retry_failed=True)
    assert (root / "job.json").read_bytes() == before


def test_added_pages_can_raise_the_limit_after_a_completed_job(setup):
    _source, config, root, _shared = setup
    data = yaml.safe_load(config.read_text())
    data["processing"]["limits"]["max_attempt_pages"] = 20
    config.write_text(yaml.safe_dump(data))
    launch(setup, pages="1")
    before = _job(root)

    resume_job(root, add_pages="2", raise_limits={"max_attempt_pages": 30})

    after = _job(root)
    assert after["limits"]["max_attempt_pages"] == 30
    assert len(after["limits_history"]) == 1
    assert len(after["selection_history"]) == 1
    assert after["selection_history"][0]["before"]["stages"] == len(before["stages"])


def test_spent_attempt_budget_records_pages_then_raise_finishes(setup):
    _source, config, root, _shared = setup
    data = yaml.safe_load(config.read_text())
    data["processing"]["limits"]["max_attempt_pages"] = 1
    config.write_text(yaml.safe_dump(data))
    launch(setup, pages="1")
    result = resume_job(root, add_pages="2")
    assert result["status"] == "paused_budget"
    paused = _job(root)
    assert paused["selection_history"][0]["added"] == [2]
    assert next(page for page in paused["pages"] if page["page_number"] == 2)["attempts"] == []

    result = resume_job(root, raise_limits={"max_attempt_pages": 20})

    assert result["status"] == "completed"
    assert verify_job(root)["status"] == "pass"


def test_lower_page_is_inserted_in_order_with_its_own_stage_id(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="2-3")
    before = _job(root)
    resume_job(root, add_pages="1")
    after = _job(root)
    assert [page["page_number"] for page in after["pages"]] == [1, 2, 3]
    assert [page["page_id"] for page in after["pages"]] == [
        "doc_0001_page_0001",
        "doc_0001_page_0002",
        "doc_0001_page_0003",
    ]
    assert after["stages"][: len(before["stages"])] == before["stages"]
    assert any(stage["stage_id"] == "local_text-0001" for stage in after["stages"])


def test_report_and_verify_state_expansion(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    resume_job(root, add_pages="2-3")
    document = verify_document_report(root)
    assert document["selection_history"] == _job(root)["selection_history"]
    assert "Pages added on " in (root / "report.md").read_text()
    result = verify_job(root)
    assert result["selection"] == {"initial_pages": 1, "added_pages": 2, "expansions": 1}


def test_selection_anchor_catches_changed_prior_plan(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    resume_job(root, add_pages="2")
    job = _job(root)
    job["selection_history"][0]["before"]["evidence_sha256"] = "0" * 64
    write_record(root / "job.json", job)
    result = verify_job(root)
    assert result["status"] == "fail"
    assert result["error"].startswith("Pages were added to this job on ")


def test_added_pages_on_page_image_job_use_recorded_manifest_hash(setup, tmp_path):
    from test_image_sources import png

    _source, config, root, _shared = setup
    images = tmp_path / "images"
    images.mkdir()
    (images / "page-1.png").write_bytes(png())
    (images / "page-2.png").write_bytes(png(left=b"\x00\x00\xff", right=b"\xff\x00\x00"))
    data = yaml.safe_load(config.read_text())
    data["processing"]["start_stage"] = "image"
    data["processing"]["local_text"] = None
    data["processing"]["local_ocr"] = None
    data["processing"]["limits"]["max_image_pages"] = 5
    config.write_text(yaml.safe_dump(data))
    process(source=images, config_path=config, out_dir=root, pages="1")
    resume_job(root, add_pages="2")
    job = _job(root)
    assert job["pages"][1]["source_image_sha256"] == job["source"]["images"][1]["sha256"]


def test_moved_job_is_refused_before_its_record_changes(setup, tmp_path):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    moved = tmp_path / "moved"
    shutil.copytree(root, moved, ignore=shutil.ignore_patterns(".resume.lock"))
    before = (moved / "job.json").read_bytes()
    with pytest.raises(ValueError, match="resumes only where it was written"):
        resume_job(moved, add_pages="2")
    assert (moved / "job.json").read_bytes() == before
