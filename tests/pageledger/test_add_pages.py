"""Selection expansion keeps every earlier reading bound to its original plan."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest
import yaml
from test_processing import launch

from pageledger import processing
from pageledger.checkpoint import digest, file_digest, read_record, write_record, writer_lock
from pageledger.document_report import verify_document_report
from pageledger.processing import process, resume_job, review_job, verify_job

pytest_plugins = ("test_processing",)


def _job(path: Path) -> dict:
    return read_record(path / "job.json")


def _limits(setup, **values) -> None:
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"].update(values)
    setup[1].write_text(yaml.safe_dump(data))


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != ".resume.lock"
    }


def _page(job: dict, number: int) -> dict:
    return next(page for page in job["pages"] if page["page_number"] == number)


def _interrupt_after_the_record(monkeypatch, root: Path, **arguments) -> None:
    """Stop an expansion where a crash hurts most: its pages are recorded, none is read."""

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(processing, "_continue", stop)
        with pytest.raises(KeyboardInterrupt):
            resume_job(root, **arguments)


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


# -- Behaviour (spec A-T03 to A-T19) ----------------------------------------------


def test_overlap_adds_only_new_pages(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    result = resume_job(root, add_pages="1-3")
    assert result["added_pages"] == [2, 3]
    assert result["already_selected"] == [1]
    assert _job(root)["selection_history"][0]["added"] == [2, 3]


def test_page_past_the_end_is_named_and_refused_unchanged(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    before = _tree(root)
    with pytest.raises(ValueError, match="Page 4 is past the end: the source has 3 pages"):
        resume_job(root, add_pages="2-4")
    assert _tree(root) == before


def test_another_build_is_refused_before_the_pages_are_recorded(setup, monkeypatch):
    """A job is read only by the build that wrote it. Told so after the expansion was
    recorded, the user would hold a job that owes pages no installed build will read."""
    _source, _config, root, shared = setup
    launch(setup, pages="1")
    before = _tree(root)
    shared["calls"].clear()
    monkeypatch.setattr(processing, "_package_code_sha256", lambda: "f" * 64)

    with pytest.raises(ValueError) as refusal:
        resume_job(root, add_pages="2")

    assert str(refusal.value) == (
        "This job was written by another PageLedger build. Pages can be added only by "
        "the build that wrote it; install that build, or start a new job for the pages."
    )
    assert _tree(root) == before
    assert shared["calls"] == []
    # Asking for pages the job already has records nothing, so no build is refused it.
    assert resume_job(root, add_pages="1")["added_pages"] == []
    assert "selection_history" not in _job(root)


def test_a_raise_without_new_pages_on_a_finished_job_is_still_refused(setup):
    _source, _config, root, _shared = setup
    _limits(setup, max_attempt_pages=20)
    launch(setup, pages="1")
    before = _tree(root)
    for arguments in ({}, {"add_pages": "1"}):
        with pytest.raises(ValueError, match="Limits can be raised only on a job paused"):
            resume_job(root, raise_limits={"max_attempt_pages": 30}, **arguments)
        assert _tree(root) == before


def test_add_pages_on_a_run_directory_is_refused(setup, capsys):
    from pageledger.cli import main

    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    child = root / _job(root)["stages"][0]["run_path"]
    before = _tree(root)

    assert main(["resume", str(child), "--add-pages", "2"]) == 1

    assert "--add-pages applies to document jobs made by pageledger process" in (
        capsys.readouterr().err
    )
    assert _tree(root) == before


def test_add_pages_through_the_command_line(setup, capsys):
    from pageledger.cli import main

    _source, _config, root, _shared = setup
    launch(setup, pages="1")

    assert main(["resume", str(root), "--add-pages", "2-3"]) == 0
    assert "Added source pages: 2, 3" in capsys.readouterr().out
    assert main(["resume", str(root), "--add-pages", "2-3", "--json"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["added_pages"] == [] and again["already_selected"] == [2, 3]
    assert _job(root)["selected_pages"] == [1, 2, 3]


@pytest.fixture
def image_first(setup, tmp_path):
    """A job of two page images that starts every page at the image stage."""
    from test_image_sources import png

    _source, config, root, shared = setup
    images = tmp_path / "images"
    images.mkdir()
    (images / "page-1.png").write_bytes(png())
    (images / "page-2.png").write_bytes(png(left=b"\x00\x00\xff", right=b"\xff\x00\x00"))
    data = yaml.safe_load(config.read_text())
    data["processing"]["start_stage"] = "image"
    data["processing"]["local_text"] = None
    data["processing"]["local_ocr"] = None
    config.write_text(yaml.safe_dump(data))
    shared["defective"] = set()
    return images, config, root, shared


def test_image_first_job_starts_added_pages_at_the_image_stage(image_first):
    images, config, root, shared = image_first
    process(source=images, config_path=config, out_dir=root, pages="1")
    shared["calls"].clear()

    resume_job(root, add_pages="2")

    assert shared["calls"] == [("image", 2)]
    added = _page(_job(root), 2)
    assert [attempt["stage"] for attempt in added["attempts"]] == ["image"]
    assert verify_job(root)["status"] == "pass"


def test_image_budget_blocks_added_pages(image_first):
    """A spent image budget pauses the job before the first new image is sent."""
    images, config, root, shared = image_first
    _limits((None, config), max_image_pages=1)
    process(source=images, config_path=config, out_dir=root, pages="1")
    shared["calls"].clear()

    result = resume_job(root, add_pages="2")

    job = _job(root)
    assert result["status"] == "paused_budget"
    assert shared["calls"] == []
    assert _page(job, 2)["attempts"] == []
    assert job["selection_history"][0]["added"] == [2]
    assert verify_job(root)["status"] == "pass"

    assert resume_job(root, raise_limits={"max_image_pages": 2})["status"] == "completed"
    assert shared["calls"] == [("image", 2)]
    assert verify_job(root)["status"] == "pass"


def test_an_addition_that_exactly_fits_the_budget_finishes(setup):
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=2)
    launch(setup, pages="1")

    assert resume_job(root, add_pages="2")["status"] == "completed"
    assert sum(len(page["attempts"]) for page in _job(root)["pages"]) == 2

    # One page more than the budget holds is recorded and waits; nothing of it is read.
    shared["calls"].clear()
    assert resume_job(root, add_pages="3")["status"] == "paused_budget"
    assert shared["calls"] == []
    assert _page(_job(root), 3)["attempts"] == []
    assert resume_job(root, raise_limits={"max_attempt_pages": 3})["status"] == "completed"
    assert shared["calls"] == [("local_text", 3)]
    assert verify_job(root)["status"] == "pass"


@pytest.mark.parametrize("finish", ["resume", "same_command"])
def test_a_crash_after_the_record_is_finished_by_resume(setup, monkeypatch, finish):
    _source, _config, root, shared = setup
    launch(setup, pages="1")
    shared["calls"].clear()

    _interrupt_after_the_record(monkeypatch, root, add_pages="2")

    held = _job(root)
    assert held["status"] == "processing" and held["selected_pages"] == [1, 2]
    assert _page(held, 2)["attempts"] == [] and shared["calls"] == []
    unfinished = verify_job(root)
    assert unfinished["status"] == "fail"
    assert unfinished["error"].startswith("This job did not finish")

    result = resume_job(root) if finish == "resume" else resume_job(root, add_pages="2")

    assert result["status"] == "completed"
    if finish == "same_command":
        assert result["added_pages"] == [] and result["already_selected"] == [2]
    job = _job(root)
    assert len(job["selection_history"]) == 1
    assert job["selection_history"] == held["selection_history"]
    assert _page(job, 2)["attempts"]
    assert verify_job(root)["status"] == "pass"


def test_the_same_add_and_raise_command_finishes_after_a_crash(setup, monkeypatch):
    """`--add-pages X --raise-limit K=V` records both in one write. Interrupted before
    a page is read, the same command again must finish the job, not be refused for a
    raise it already made."""
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=1)
    launch(setup, pages="1")
    command = {"add_pages": "2", "raise_limits": {"max_attempt_pages": 2}}

    _interrupt_after_the_record(monkeypatch, root, **command)

    held = _job(root)
    assert held["status"] == "processing" and held["limits"]["max_attempt_pages"] == 2
    assert len(held["limits_history"]) == 1 and len(held["selection_history"]) == 1

    result = resume_job(root, **command)

    job = _job(root)
    assert result["status"] == "completed"
    assert result["added_pages"] == [] and result["already_selected"] == [2]
    assert job["limits"]["max_attempt_pages"] == 2
    assert job["limits_history"] == held["limits_history"]
    assert job["selection_history"] == held["selection_history"]
    assert verify_job(root)["status"] == "pass"


def test_a_repeated_command_with_a_higher_limit_raises_it(setup, monkeypatch):
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=1)
    launch(setup, pages="1")
    _interrupt_after_the_record(
        monkeypatch, root, add_pages="2", raise_limits={"max_attempt_pages": 2}
    )

    result = resume_job(root, add_pages="2", raise_limits={"max_attempt_pages": 5})

    job = _job(root)
    assert result["status"] == "completed"
    assert job["limits"]["max_attempt_pages"] == 5
    assert [(entry["previous"], entry["value"]) for entry in job["limits_history"]] == [
        (1, 2),
        (2, 5),
    ]
    assert verify_job(root)["status"] == "pass"


def test_a_repeated_command_cannot_lower_or_invent_a_raise(setup, monkeypatch):
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=4)
    launch(setup, pages="1")
    _interrupt_after_the_record(monkeypatch, root, add_pages="2")
    before = _tree(root)

    # This expansion raised nothing, so the repeat has no raise of its own to skip;
    # a limit equal to the current one, or under it, is refused as it always is.
    for value in (4, 3):
        with pytest.raises(ValueError):
            resume_job(root, add_pages="2", raise_limits={"max_attempt_pages": value})
        assert _tree(root) == before
    assert resume_job(root, add_pages="2")["status"] == "completed"


def test_an_equal_raise_on_a_paused_job_is_still_refused(setup):
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=1)
    launch(setup, pages="1")
    assert resume_job(root, add_pages="2")["status"] == "paused_budget"
    before = _tree(root)
    with pytest.raises(ValueError):
        resume_job(root, raise_limits={"max_attempt_pages": 1})
    with pytest.raises(ValueError):
        resume_job(root, add_pages="2", raise_limits={"max_attempt_pages": 1})
    assert _tree(root) == before


def test_interrupted_retry_after_earlier_add_pages_cannot_bypass_raise_limit(setup):
    """Repeating an already-selected --add-pages range during an interrupted
    --retry-failed run must not unlock --raise-limit on a non-paused job."""
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=10, max_image_pages=10)
    launch(setup, pages="1")
    assert resume_job(root, add_pages="2")["status"] == "completed"

    job = _job(root)
    attempt_id = _page(job, 1)["attempts"][0]["attempt_id"]
    job["status"] = "processing"
    job["retry_failed"] = {
        "status": "completed",
        "halt_reason": None,
        "next_action": job["next_action"],
        "attempts": [attempt_id],
    }
    write_record(root / "job.json", job)
    before = _tree(root)

    with pytest.raises(ValueError, match="Limits can be raised only"):
        resume_job(root, add_pages="2", raise_limits={"max_attempt_pages": 25})
    assert _tree(root) == before


def test_processing_job_after_completed_add_pages_cannot_bypass_raise_limit(setup):
    """Even without retry_failed, repeating an already-completed expansion when no
    added page or post-expansion stage is unfinished must refuse --raise-limit."""
    _source, _config, root, shared = setup
    shared["defective"] = set()
    _limits(setup, max_attempt_pages=10, max_image_pages=10)
    launch(setup, pages="1")
    assert resume_job(root, add_pages="2")["status"] == "completed"

    job = _job(root)
    job["status"] = "processing"
    write_record(root / "job.json", job)
    before = _tree(root)

    with pytest.raises(ValueError, match="Limits can be raised only"):
        resume_job(root, add_pages="2", raise_limits={"max_attempt_pages": 25})
    assert _tree(root) == before


def test_reviews_made_before_the_expansion_survive_it(setup, tmp_path):
    source, _config, root, _shared = setup
    _limits(setup, max_image_pages=10, max_attempt_pages=40)
    launch(setup, pages="2")
    receipt = tmp_path / "review.json"
    receipt.write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "source_sha256": file_digest(source),
                "decisions": [
                    {
                        "page_id": "doc_0001_page_0002",
                        "page_number": 2,
                        "disposition": "source_defect",
                        "selected_attempt": None,
                        "output_sha256": None,
                        "reviewer": "synthetic reviewer",
                        "reason": "Visual inspection of source page",
                        "reviewed_at": "2026-12-14T12:00:00Z",
                    }
                ],
            }
        )
    )
    review_job(root, receipt)
    reviewed = _page(_job(root), 2)
    assert reviewed["disposition"] == "source_defect"

    resume_job(root, add_pages="1,3")

    job = _job(root)
    assert _page(job, 2) == reviewed
    assert [page["page_number"] for page in job["pages"]] == [1, 2, 3]
    assert verify_job(root)["status"] == "pass"
    # A receipt written before the expansion names its page by number and still applies.
    checked = review_job(root, receipt, dry_run=True)
    assert checked["status"] == "checked" and checked["decisions"] == {"source_defect": 1}


def test_a_sheet_written_before_the_expansion_is_refused_and_a_new_one_applies(setup, tmp_path):
    """A review sheet is bound to the set of pages it was written for. After an
    expansion it is refused whole, before anything is recorded; a new sheet applies."""
    import csv

    from pageledger.processing import create_review_sheet

    _source, _config, root, _shared = setup
    _limits(setup, max_image_pages=10, max_attempt_pages=40)
    launch(setup, pages="2")

    def decide(sheet: Path) -> None:
        with sheet.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        row = next(row for row in rows if row["page_number"] == "2")
        row.update(decision="source_defect", note="Checked against the source")
        with sheet.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    early = tmp_path / "early.csv"
    create_review_sheet(root, early)
    decide(early)
    resume_job(root, add_pages="1,3")
    before = (root / "job.json").read_bytes()

    with pytest.raises(ValueError, match="Review sheet was written for a different set of pages"):
        review_job(root, early, reviewer="A. Reader")
    assert (root / "job.json").read_bytes() == before

    late = tmp_path / "late" / "review.csv"
    late.parent.mkdir()
    create_review_sheet(root, late)
    decide(late)
    review_job(root, late, reviewer="A. Reader")
    assert _page(_job(root), 2)["disposition"] == "source_defect"
    assert verify_job(root)["status"] == "pass"


def test_a_second_command_in_the_folder_is_refused_by_the_lock(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    before = _tree(root)
    with writer_lock(root):
        with pytest.raises(ValueError, match="Another PageLedger command is already working"):
            resume_job(root, add_pages="2")
    assert _tree(root) == before
    assert resume_job(root, add_pages="2")["added_pages"] == [2]


def test_benchmark_page_among_added_pages_gets_the_benchmark_stage(setup):
    _source, config, root, shared = setup
    shared["defective"] = set()
    data = yaml.safe_load(config.read_text())
    data["processing"]["benchmark"] = {"stage": "local_ocr", "every_nth_page": 2}
    config.write_text(yaml.safe_dump(data))
    launch(setup, pages="1")
    assert ("local_ocr", 1) not in shared["calls"]

    resume_job(root, add_pages="2-3")

    assert ("local_ocr", 2) in shared["calls"]
    assert ("local_ocr", 3) not in shared["calls"]
    assert verify_job(root)["status"] == "pass"


def test_interleaved_additions_keep_every_earlier_reading(setup):
    """Start in the middle, add a page before it, then one after: each step leaves
    every file of the stages before it byte for byte as it was."""
    _source, _config, root, shared = setup
    shared["defective"] = set()
    launch(setup, pages="2")
    kept: dict[str, bytes] = {}
    for expression in ("1", "3"):
        job = _job(root)
        for stage in job["stages"]:
            folder = root / stage["run_path"]
            kept.update(
                {
                    path.relative_to(root).as_posix(): path.read_bytes()
                    for path in folder.rglob("*")
                    if path.is_file() and path.name != ".resume.lock"
                }
            )
        before = copy.deepcopy(job)

        resume_job(root, add_pages=expression)

        job = _job(root)
        assert job["stages"][: len(before["stages"])] == before["stages"]
        for page in before["pages"]:
            assert _page(job, page["page_number"]) == page
        assert all((root / name).read_bytes() == data for name, data in kept.items())
    assert job["selected_pages"] == [1, 2, 3]
    assert [stage["stage_id"] for stage in job["stages"]] == [
        "local_text",
        "local_text-0001",
        "local_text-0003",
    ]
    history = job["selection_history"]
    assert [entry["added"] for entry in history] == [[1], [3]]
    assert [entry["before"]["selected_pages"] for entry in history] == [1, 2]
    assert history[0]["previous_sha256"] is None
    assert history[1]["previous_sha256"] == digest(history[0])
    result = verify_job(root)
    assert result["status"] == "pass"
    assert result["selection"] == {"initial_pages": 1, "added_pages": 2, "expansions": 2}


def test_an_added_range_is_written_in_ascii_digits(setup):
    """The range is recorded for good, so digits of another script are refused."""
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    before = _tree(root)
    for expression in ("٣", "2-٣", "２"):
        with pytest.raises(ValueError, match="^--add-pages: cannot parse"):
            resume_job(root, add_pages=expression)
    assert _tree(root) == before


def test_report_counts_one_page_as_one_page(setup):
    _source, _config, root, _shared = setup
    launch(setup, pages="1")
    resume_job(root, add_pages="2-3")
    lines = (root / "report.md").read_text().splitlines()
    added = next(line for line in lines if line.startswith("Pages added on "))
    assert added.endswith(": 2-3 (1 page before).")
    assert lines[lines.index(added) + 1] == ""
    resume_job(root, add_pages="1")
    assert (
        sum(
            line.startswith("Pages added on ")
            for line in (root / "report.md").read_text().splitlines()
        )
        == 1
    )


# -- Tamper matrix (spec A-M01 to A-M15) ------------------------------------------


def _rechain(job: dict) -> None:
    history = job["selection_history"]
    for index, entry in enumerate(history):
        entry["previous_sha256"] = digest(history[index - 1]) if index else None


def _reanchor(job: dict) -> None:
    """Recompute every anchor and the chain: the edit of someone who knows the format."""
    history = job["selection_history"]
    for index, entry in enumerate(history):
        later = {number for item in history[index:] for number in item["added"]}
        before = sorted(set(job["selected_pages"]) - later)
        entry["before"]["selected_pages"] = len(before)
        entry["before"]["evidence_sha256"] = processing._selection_anchor(
            job, before, entry["before"]["stages"]
        )
    _rechain(job)


def _m01(job, root):
    job["selected_pages"].remove(1)
    job["pages"] = [page for page in job["pages"] if page["page_number"] != 1]
    job["stages"] = [stage for stage in job["stages"] if stage["pages"] != [1]]


def _m02(job, root):
    gone = job["stages"].pop(0)
    shutil.rmtree(root / gone["run_path"])
    for entry in job["selection_history"]:
        entry["before"]["stages"] -= 1
    for page in job["pages"]:
        page["attempts"] = [
            attempt
            for attempt in page["attempts"]
            if attempt["attempt_id"].split(":")[0] != gone["stage_id"]
        ]
    _rechain(job)


def _m03(job, root):
    job["stages"][0], job["stages"][1] = job["stages"][1], job["stages"][0]


def _m04(job, root):
    job["stages"][0]["pages"] = [1, 2]


def _m05(job, root):
    job["selection_history"][0]["added"] = [1, 2]
    job["selection_history"][0]["before"]["selected_pages"] = 0
    _rechain(job)


def _m06(entry, change):
    def mutate(job, root):
        job["selection_history"][entry]["before"]["stages"] += change
        _rechain(job)

    return mutate


def _m07(change):
    def mutate(job, root):
        job["selection_history"][1]["before"]["selected_pages"] += change

    return mutate


def _m08(job, root):
    job["selection_history"].pop(0)
    _reanchor(job)


def _m09(job, root):
    job["selection_history"].reverse()
    _reanchor(job)


def _added(value):
    def mutate(job, root):
        job["selection_history"][1]["added"] = value

    return mutate


def _m12(job, root):
    del job["selection_history"]


def _m13(job, root):
    raw = sorted((root / job["stages"][0]["run_path"] / "raw").iterdir())[0]
    raw.write_bytes(raw.read_bytes() + b"x")


def _m15_key(job, root):
    job["selection_history"][0]["note"] = "x"
    _rechain(job)


def _m15_hash(value):
    def mutate(job, root):
        job["selection_history"][1]["before"]["evidence_sha256"] = value

    return mutate


INVALID = "Document job selection history is invalid"
CHANGED = "The readings it held then have changed"
PLAN = "Document job attempt plan changed"
REPORT = "Document report differs from verified job evidence"


@pytest.fixture
def expanded(setup):
    """Page 1 read through three stages, then pages 2 and 3 added one at a time."""
    _source, _config, root, shared = setup
    shared["defective"] = {1, 2, 3}
    _limits(setup, max_image_pages=10, max_attempt_pages=40)
    launch(setup, pages="1")
    resume_job(root, add_pages="2")
    resume_job(root, add_pages="3")
    job = _job(root)
    assert [entry["before"]["stages"] for entry in job["selection_history"]] == [3, 6]
    assert verify_job(root)["status"] == "pass"
    return root


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(_m01, INVALID, id="M01-earlier-page-removed"),
        pytest.param(_m02, CHANGED, id="M02-earlier-stage-removed"),
        pytest.param(_m03, CHANGED, id="M03-earlier-stages-swapped"),
        pytest.param(_m04, PLAN, id="M04-earlier-stage-pages"),
        pytest.param(_m05, INVALID, id="M05-first-page-moved-into-added"),
        pytest.param(_m06(0, -1), CHANGED, id="M06-first-stage-count-lower"),
        pytest.param(_m06(0, 1), PLAN, id="M06-first-stage-count-higher"),
        pytest.param(_m06(1, -1), CHANGED, id="M06-second-stage-count-lower"),
        pytest.param(_m06(1, 1), PLAN, id="M06-second-stage-count-higher"),
        pytest.param(_m07(-1), INVALID, id="M07-selected-count-lower"),
        pytest.param(_m07(1), INVALID, id="M07-selected-count-higher"),
        pytest.param(_m08, REPORT, id="M08-first-entry-deleted"),
        pytest.param(_m09, INVALID, id="M09-entries-swapped"),
        pytest.param(_added([2, 3]), INVALID, id="M10-page-in-two-entries"),
        pytest.param(_added([3, 2]), INVALID, id="M11-added-unsorted"),
        pytest.param(_added([]), INVALID, id="M11-added-empty"),
        pytest.param(_added([4]), INVALID, id="M11-added-not-selected"),
        pytest.param(_added([True]), INVALID, id="M11-added-boolean"),
        pytest.param(_added(["3"]), INVALID, id="M11-added-text"),
        pytest.param(_m12, REPORT, id="M12-history-deleted"),
        pytest.param(_m13, "Recovery output changed", id="M13-raw-artifact-byte"),
        pytest.param(_m15_key, INVALID, id="M15-extra-key"),
        pytest.param(_m15_hash("0" * 63), INVALID, id="M15-hash-too-short"),
        pytest.param(_m15_hash("0" * 64), CHANGED, id="anchor-replaced"),
    ],
)
def test_a_changed_selection_history_fails_verify(expanded, mutate, message):
    """Each edit is signed again as the job record's own envelope, so only the checks
    on the history can catch it. None may pass, and none may be resumed."""
    root = expanded
    job = _job(root)
    mutate(job, root)
    write_record(root / "job.json", job)

    result = verify_job(root)

    assert result["status"] == "fail"
    assert message in result["error"], result["error"]
    if message != REPORT:
        # The other edits are caught by the published document, which a resume writes
        # again from job.json: the history is a record, and job.json is its only copy.
        with pytest.raises(ValueError):
            resume_job(root)


def test_a_consistent_second_reading_of_an_earlier_page_fails_verify(setup, tmp_path):
    """Spec A-M14: no silent rewrite. An earlier stage is replaced by another complete,
    self-consistent reading of the same page under the same stage id, and the job's
    record of the page is brought in line. Only the anchor remembers the first reading."""
    source, config, root, shared = setup
    shared["defective"] = set()
    launch(setup, pages="1")
    resume_job(root, add_pages="2")
    first = _job(root)

    shared["texts"] = {"local_text": "Another reading of the same page entirely. " * 8}
    other = tmp_path / "other"
    process(source=source, config_path=config, out_dir=other, pages="1")
    second = _job(other)
    assert (
        _page(second, 1)["attempts"][0]["raw_sha256"]
        != (_page(first, 1)["attempts"][0]["raw_sha256"])
    )

    child = root / "attempts" / "local_text"
    shutil.rmtree(child)
    shutil.copytree(other / "attempts" / "local_text", child)
    checkpoint = read_record(child / "checkpoint.json")
    checkpoint["root"] = str(child)
    write_record(child / "checkpoint.json", checkpoint)
    job = _job(root)
    job["pages"][0] = second["pages"][0]
    job["stages"][0] = second["stages"][0]
    write_record(root / "job.json", job)

    result = verify_job(root)

    assert result["status"] == "fail"
    assert CHANGED in result["error"], result["error"]
    with pytest.raises(ValueError, match=CHANGED):
        resume_job(root)


@pytest.mark.parametrize(
    "damage",
    [
        lambda job: job.__setitem__("stages", "local_text"),
        lambda job: job["stages"].__setitem__(0, "local_text"),
        lambda job: job["stages"][0].pop("pages"),
        lambda job: job["stages"][0].__setitem__("pages", ["1"]),
        lambda job: job["stages"][0].__setitem__("stage_id", 7),
    ],
    ids=["stages-text", "stage-text", "no-pages", "pages-text", "id-number"],
)
def test_a_malformed_stage_plan_is_refused_and_does_not_crash(expanded, damage):
    root = expanded
    job = _job(root)
    damage(job)
    write_record(root / "job.json", job)

    result = verify_job(root)

    assert result["status"] == "fail"
    assert result["error"] == "Document job attempt plan changed"
    with pytest.raises(ValueError, match="Document job attempt plan changed"):
        resume_job(root, add_pages="1")
