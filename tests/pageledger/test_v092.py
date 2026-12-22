"""The 0.9.2 recovery, image-first and audit improvements."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml
from test_processing import (  # noqa: F401  (setup is a fixture)
    StageAdapter,
    _batched,
    launch,
    setup,
)
from test_tiled_jobs import (  # noqa: F401  (tiled_job is a fixture)
    _timing_out,
    needs_pdfinfo,
    tiled_job,
)

from pageledger import processing
from pageledger.adapters import ADAPTER_FAILURE_CODES, AdapterFailure
from pageledger.checkpoint import file_digest, read_record
from pageledger.cli import main
from pageledger.export import export_job
from pageledger.processing import process, resume_job, review_job, verify_job
from pageledger.processing_config import processing_config

ROOT = Path(__file__).parents[2]
NOTHING_ELIGIBLE = "No page was eligible to retry"


@pytest.fixture
def failing(setup, monkeypatch):  # noqa: F811
    """Failures for the stub readers, by (stage, page), for as long as they stay in the plan."""
    plan: dict = {}
    original = StageAdapter.extract

    def extract(self, source, **kwargs):
        failure = plan.get((self.stage, kwargs["page_number"]))
        if failure is not None:
            self.calls.append((self.stage, kwargs["page_number"]))
            raise failure
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", extract)
    return plan


def _limits(fixture, **values) -> None:
    data = yaml.safe_load(fixture[1].read_text())
    data["processing"]["limits"].update(values)
    fixture[1].write_text(yaml.safe_dump(data))


def _roomy(fixture) -> None:
    _limits(fixture, max_image_pages=10, max_attempt_pages=40)


def _job(fixture) -> dict:
    return read_record(fixture[2] / "job.json")


def _page(job: dict, number: int) -> dict:
    return next(page for page in job["pages"] if page["page_number"] == number)


def _images(job: dict, number: int) -> list[tuple[str, str]]:
    """A page's image attempts: the stage each was made in, and how it ended."""
    return [
        (attempt["attempt_id"].split(":")[0], attempt["outcome"])
        for attempt in _page(job, number)["attempts"]
        if attempt["stage"] == "image"
    ]


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path.name != ".resume.lock"
    }


def _coverage(root: Path) -> dict:
    """A passing job's page_coverage, with every page in exactly one group."""
    coverage = verify_job(root)["page_coverage"]
    assert set(coverage) == {
        "selected_pages",
        "completed_image_pages",
        "completed_pages",
        "failed_pages",
        "pending_pages",
    }
    failed, pending = coverage["failed_pages"], coverage["pending_pages"]
    assert not set(failed) & set(pending)
    assert coverage["completed_pages"] + len(failed) + len(pending) == coverage["selected_pages"]
    for key in ("completed_image_pages", "failed_pages", "pending_pages"):
        assert coverage[key] == sorted(set(coverage[key]))
    return coverage


def _decide(fixture, tmp_path, number: int, disposition: str) -> dict:
    """Record a person's decision on one page from a receipt bound to the source."""
    receipt = tmp_path / f"review-{number}.json"
    receipt.write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "source_sha256": file_digest(fixture[0]),
                "decisions": [
                    {
                        "page_id": f"doc_0001_page_{number:04d}",
                        "page_number": number,
                        "disposition": disposition,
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
    return receipt


def _validate_job_schema(root: Path) -> None:
    from jsonschema import Draft202012Validator

    schema = json.loads((ROOT / "schemas" / "job.schema.json").read_text())
    Draft202012Validator(schema).validate(json.loads((root / "job.json").read_text()))


# -- resume --retry-failed: what it asks again ----------------------------------


@pytest.mark.parametrize(
    "code",
    ["MODEL_TIMEOUT", "MODEL_EMPTY_RESPONSE", "MODEL_RATE_LIMIT", "MODEL_NETWORK_ERROR"],
)
def test_retry_failed_reads_a_page_a_completed_job_held_after_transient_failures(
    setup,  # noqa: F811
    failing,
    capsys,
    code,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure(code)
    assert launch(setup)["status"] == "completed"
    held = _job(setup)
    # The page failed, was asked once more by the job, failed again and is held.
    assert _images(held, 2) == [("image-0002", "failed"), ("image-0002-retry-1", "failed")]
    assert _page(held, 2)["disposition"] == "provider_failure"
    assert _coverage(setup[2])["failed_pages"] == [2]
    kept = {
        stage["stage_id"]: _tree_bytes(setup[2] / stage["run_path"])
        for stage in held["stages"]
        if stage["status"] == "halted"
    }
    earlier = [dict(attempt) for attempt in _page(held, 2)["attempts"]]

    failing.clear()
    calls = len(setup[3]["calls"])
    assert main(["resume", str(setup[2]), "--retry-failed", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert result["retry_failed"]["eligible_pages"] == [2]
    assert result["retry_failed"]["requested_pages"] == [2]
    assert setup[3]["calls"][calls:] == [("image", 2)]

    job = _job(setup)
    assert _images(job, 2) == [
        ("image-0002", "failed"),
        ("image-0002-retry-1", "failed"),
        ("image-0002-retry-2", "completed"),
    ]
    # The failed attempts are the evidence they were: same files, same records.
    for stage_id, before in kept.items():
        assert _tree_bytes(setup[2] / "attempts" / stage_id) == before
    assert _page(job, 2)["attempts"][: len(earlier)] == earlier
    assert "retry_failed" not in job
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [2, 3],
        "completed_pages": 3,
        "failed_pages": [],
        "pending_pages": [],
    }


def test_retry_failed_reads_the_page_a_quota_failure_halted_and_the_job_goes_on(
    setup,  # noqa: F811
    failing,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_QUOTA")
    assert launch(setup)["status"] == "halted"
    halted = _job(setup)
    assert halted["halt_reason"].startswith("attempt_stopped:image-0002:")
    assert _page(halted, 3)["next_action"] == "image"
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [],
        "completed_pages": 1,
        "failed_pages": [2],
        "pending_pages": [3],
    }
    # Without the flag a quota failure is not asked again.
    calls = len(setup[3]["calls"])
    assert resume_job(setup[2])["status"] == "halted"
    assert setup[3]["calls"][calls:] == []

    failing.clear()
    result = resume_job(setup[2], retry_failed=True)
    assert result["status"] == "completed"
    assert result["retry_failed"]["requested_pages"] == [2]
    assert setup[3]["calls"][calls:] == [("image", 2), ("image", 3)]
    job = _job(setup)
    assert job["halt_reason"] is None
    assert _images(job, 2) == [("image-0002", "failed"), ("image-0002-retry-1", "completed")]
    assert _coverage(setup[2])["completed_pages"] == 3


def test_retry_failed_reads_a_page_whose_adapter_subprocess_timed_out(setup, failing):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = subprocess.TimeoutExpired(cmd="reader", timeout=30)
    assert launch(setup)["status"] == "halted"
    failure = _page(_job(setup), 2)["attempts"][-1]["failure"]
    assert (failure["code"], failure["type"]) == ("adapter_failure", "TimeoutExpired")

    failing.clear()
    calls = len(setup[3]["calls"])
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"
    assert setup[3]["calls"][calls:] == [("image", 2), ("image", 3)]
    assert verify_job(setup[2])["status"] == "pass"


def test_retry_failed_after_a_credential_is_repaired_numbers_each_retry(setup, failing):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_AUTH")
    assert launch(setup)["status"] == "halted"
    reason = _job(setup)["halt_reason"]

    # The credential is still refused: each explicit retry is a new recorded attempt,
    # and the job stays halted for the reason it had.
    for _ in range(2):
        result = resume_job(setup[2], retry_failed=True)
        assert result["status"] == "halted"
        assert result["retry_failed"]["requested_pages"] == [2]
        assert _job(setup)["halt_reason"] == reason
    assert verify_job(setup[2])["job_status"] == "halted"

    failing.clear()
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"
    job = _job(setup)
    assert _images(job, 2) == [
        ("image-0002", "failed"),
        ("image-0002-retry-1", "failed"),
        ("image-0002-retry-2", "failed"),
        ("image-0002-retry-3", "completed"),
    ]
    # A refused credential read nothing, so those attempts are not image calls.
    assert job["usage"]["image_calls"] == 2
    assert verify_job(setup[2])["status"] == "pass"


def test_a_retry_that_fails_like_a_halt_halts_a_completed_job_until_it_is_read(
    setup,  # noqa: F811
    failing,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_TIMEOUT")
    assert launch(setup)["status"] == "completed"

    # The retry is an ordinary read: a failure that halts a job halts this one.
    failing[("image", 2)] = AdapterFailure("MODEL_QUOTA")
    assert resume_job(setup[2], retry_failed=True)["status"] == "halted"
    job = _job(setup)
    assert job["halt_reason"].startswith("attempt_stopped:image-0002-retry-2:")
    assert "retry_failed" not in job

    failing.clear()
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"
    assert _images(_job(setup), 2)[-1] == ("image-0002-retry-3", "completed")
    assert verify_job(setup[2])["status"] == "pass"


# -- resume --retry-failed: what it leaves alone ---------------------------------


@pytest.mark.parametrize(
    "code", ["MODEL_CONTENT_FILTERED", "MODEL_RECITATION", "MODEL_OUTPUT_TRUNCATED"]
)
def test_retry_failed_does_not_ask_again_for_a_refused_or_cut_off_page(
    setup,  # noqa: F811
    failing,
    capsys,
    code,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure(code)
    assert launch(setup)["status"] == "completed"
    before = _tree_bytes(setup[2] / "attempts")

    failing.clear()
    calls = len(setup[3]["calls"])
    assert main(["resume", str(setup[2]), "--retry-failed", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert result["retry_failed"]["eligible_pages"] == []
    assert result["retry_failed"]["requested_pages"] == []
    assert result["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)
    assert setup[3]["calls"][calls:] == []
    assert _tree_bytes(setup[2] / "attempts") == before

    # On screen the command says so too, before where the job stands.
    assert main(["resume", str(setup[2]), "--retry-failed"]) == 0
    assert NOTHING_ELIGIBLE in capsys.readouterr().out


def test_retry_failed_does_not_ask_again_for_a_page_a_person_reviewed(
    setup,  # noqa: F811
    failing,
    tmp_path,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_QUOTA")
    assert launch(setup)["status"] == "halted"
    review_job(setup[2], _decide(setup, tmp_path, 2, "source_defect"))
    assert _page(_job(setup), 2)["disposition"] == "source_defect"

    failing.clear()
    calls = len(setup[3]["calls"])
    result = resume_job(setup[2], retry_failed=True)
    assert result["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)
    assert setup[3]["calls"][calls:] == []
    assert verify_job(setup[2])["status"] == "pass"


@needs_pdfinfo
def test_retry_failed_does_not_buy_again_the_tiles_of_a_page_partly_read(
    tiled_job,  # noqa: F811
    monkeypatch,
):
    source, config, root, log = tiled_job
    _timing_out(monkeypatch, 3)
    assert process(source=source, config_path=config, out_dir=root)["status"] == "completed"
    reading = next(a for a in read_record(root / "job.json")["pages"][0]["attempts"][::-1])
    assert reading["outcome"] == "failed"
    assert [t["outcome"] for t in reading["input_evidence"]["tiles"]] == [
        "completed",
        "completed",
        "failed",
    ]

    rendered = len(log.read_text().splitlines())
    result = resume_job(root, retry_failed=True)
    assert result["status"] == "completed"
    assert result["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)
    assert len(log.read_text().splitlines()) == rendered


@needs_pdfinfo
def test_retry_failed_reads_again_a_tiled_page_none_of_whose_tiles_was_read(
    tiled_job,  # noqa: F811
    monkeypatch,
):
    source, config, root, _ = tiled_job
    _timing_out(monkeypatch, 1, 2)
    assert process(source=source, config_path=config, out_dir=root)["status"] == "completed"
    first = read_record(root / "job.json")["pages"][0]
    assert first["disposition"] == "provider_failure"

    # The page is read again whole, so every tile of its plan counts against the limit:
    # a completed job takes a higher one together with the retry.
    blocked = resume_job(root, retry_failed=True)
    assert blocked["status"] == "paused_budget"
    assert read_record(root / "job.json")["halt_reason"] == "budget:max_image_requests"
    result = resume_job(root, raise_limits={"max_image_requests": 40})
    assert result["status"] == "completed"
    job = read_record(root / "job.json")
    planned = {stage["stage_id"]: stage for stage in job["stages"]}
    retry = planned["image-0001-retry-2"]
    assert retry["status"] == "completed"
    assert retry["tiles"] == planned["image-0001"]["tiles"]
    assert job["pages"][0]["selected_attempt"].startswith("image-0001-retry-2:")
    assert verify_job(root)["status"] == "pass"


def test_retry_failed_on_a_job_with_nothing_failed_says_so(setup, capsys):  # noqa: F811
    assert launch(setup)["status"] == "completed"
    assert main(["resume", str(setup[2]), "--retry-failed", "--json"]) == 0
    said = json.loads(capsys.readouterr().out)["retry_failed"]
    assert (said["eligible_pages"], said["requested_pages"]) == ([], [])
    assert said["message"].startswith(NOTHING_ELIGIBLE)

    paused = setup[2].parent / "paused"
    _limits(setup, max_image_pages=1)
    assert process(source=setup[0], config_path=setup[1], out_dir=paused)["status"] == (
        "paused_budget"
    )
    result = resume_job(paused, retry_failed=True)
    assert result["status"] == "paused_budget"
    assert result["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)


# -- resume --retry-failed: a halt it does not resolve stands (S1) ----------------


@pytest.mark.parametrize(
    ("quota_page", "other_page"),
    [(2, 3), (3, 2)],
    ids=["the-halting-stage-is-retried", "another-stage-is-retried"],
)
def test_retry_failed_keeps_a_job_halted_while_a_stage_it_cannot_retry_stops_it(
    setup,  # noqa: F811
    failing,
    quota_page,
    other_page,
):
    # Two pages of one batch fail at once: one in a way a retry can change, one not.
    _batched(setup, pages=3, concurrent=3, count=3, max_image_pages=10)
    failing[("image", quota_page)] = AdapterFailure("MODEL_QUOTA")
    failing[("image", other_page)] = RuntimeError("socket closed mid-response")
    assert launch(setup)["status"] == "halted"
    halted = _job(setup)
    assert halted["halt_reason"].startswith("attempt_stopped:image-0002:")
    assert [s["stage_id"] for s in halted["stages"] if s["status"] == "halted"] == [
        "image-0002",
        "image-0003",
    ]

    failing.clear()
    calls = len(setup[3]["calls"])
    result = resume_job(setup[2], retry_failed=True)
    assert setup[3]["calls"][calls:] == [("image", quota_page)]
    assert result["retry_failed"]["requested_pages"] == [quota_page]
    assert result["status"] == "halted"
    job = _job(setup)
    assert (job["status"], job["halt_reason"], job["next_action"]) == (
        "halted",
        halted["halt_reason"],
        halted["next_action"],
    )
    assert _images(job, quota_page)[-1][1] == "completed"
    assert _images(job, other_page) == [(f"image-{other_page:04d}", "failed")]
    assert "retry_failed" not in job
    verified = verify_job(setup[2])
    assert (verified["status"], verified["job_status"]) == ("pass", "halted")
    assert _coverage(setup[2])["failed_pages"] == [other_page]

    # Asked again, nothing is left to retry and the halt still stands.
    again = resume_job(setup[2], retry_failed=True)
    assert again["status"] == "halted"
    assert again["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)
    assert setup[3]["calls"][calls:] == [("image", quota_page)]


def test_retry_failed_leaves_an_uncertain_paid_request_and_its_halt(setup, failing):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_TIMEOUT")  # held after its retry
    failing[("image", 3)] = KeyboardInterrupt()  # the process dies mid-request
    with pytest.raises(KeyboardInterrupt):
        launch(setup)
    failing.clear()
    calls = len(setup[3]["calls"])
    assert resume_job(setup[2])["status"] == "halted"
    halted = _job(setup)
    assert halted["halt_reason"].startswith("attempt_stopped:image-0003:")
    assert _images(halted, 3) == [("image-0003", "outcome_unknown")]

    result = resume_job(setup[2], retry_failed=True)
    # Page 2 is read; the request whose outcome is unknown is not made again.
    assert setup[3]["calls"][calls:] == [("image", 2)]
    assert result["status"] == "halted"
    job = _job(setup)
    assert job["halt_reason"] == halted["halt_reason"]
    assert _images(job, 3) == [("image-0003", "outcome_unknown")]
    assert _page(job, 3)["disposition"] == "outcome_unknown"
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [2],
        "completed_pages": 2,
        "failed_pages": [3],
        "pending_pages": [],
    }


def test_retry_failed_leaves_an_untyped_failure_and_its_halt(setup, failing, capsys):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_CONTENT_FILTERED")  # held; the job goes on
    failing[("image", 3)] = RuntimeError("socket closed mid-response")
    assert launch(setup)["status"] == "halted"
    halted = _job(setup)
    assert halted["halt_reason"].startswith("attempt_stopped:image-0003:")

    failing.clear()
    calls = len(setup[3]["calls"])
    assert main(["resume", str(setup[2]), "--retry-failed", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "halted"
    assert result["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)
    assert setup[3]["calls"][calls:] == []
    assert _job(setup)["halt_reason"] == halted["halt_reason"]


def test_retry_failed_does_not_apply_to_a_job_a_review_halted(setup, failing, tmp_path):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_TIMEOUT")  # held, and eligible on its own
    failing[("image", 3)] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        launch(setup)
    failing.clear()
    # A decision on the page whose stage was cut off halts the interrupted job.
    review_job(setup[2], _decide(setup, tmp_path, 3, "source_defect"))
    halted = _job(setup)
    assert (halted["status"], halted["halt_reason"]) == ("halted", "review_changed_plan")

    calls = len(setup[3]["calls"])
    result = resume_job(setup[2], retry_failed=True)
    assert result["status"] == "halted"
    assert result["retry_failed"]["message"].startswith("--retry-failed was not applied")
    assert result["retry_failed"]["requested_pages"] == []
    assert setup[3]["calls"][calls:] == []
    job = _job(setup)
    assert (job["halt_reason"], job["next_action"]) == (
        "review_changed_plan",
        halted["next_action"],
    )
    with pytest.raises(ValueError, match="Limits can be raised only"):
        resume_job(setup[2], retry_failed=True, raise_limits={"max_image_pages": 20})


def test_an_interrupted_retry_keeps_the_halt_and_is_not_made_again(setup, failing):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_QUOTA")
    assert launch(setup)["status"] == "halted"
    halted = _job(setup)

    failing[("image", 2)] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        resume_job(setup[2], retry_failed=True)
    # The request and the standing it started from are on disk before the first call.
    interrupted = _job(setup)
    assert interrupted["status"] == "processing"
    assert interrupted["retry_failed"] == {
        "status": "halted",
        "halt_reason": halted["halt_reason"],
        "next_action": halted["next_action"],
        "attempts": ["image-0002:doc_0001_page_0002"],
    }
    _validate_job_schema(setup[2])
    unfinished = verify_job(setup[2])
    assert (unfinished["status"], unfinished["reason"]) == ("fail", "unfinished")
    assert "page_coverage" not in unfinished

    failing.clear()
    calls = len(setup[3]["calls"])
    assert resume_job(setup[2])["status"] == "halted"
    job = _job(setup)
    assert job["halt_reason"] == halted["halt_reason"]
    assert "retry_failed" not in job
    assert _images(job, 2) == [("image-0002", "failed"), ("image-0002-retry-1", "outcome_unknown")]
    again = resume_job(setup[2], retry_failed=True)
    assert again["retry_failed"]["message"].startswith(NOTHING_ELIGIBLE)
    assert setup[3]["calls"][calls:] == []
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [],
        "completed_pages": 1,
        "failed_pages": [2],
        "pending_pages": [3],
    }


# -- resume --retry-failed: a retry the budget blocks is owed (S2) -----------------


def _halted_at_the_exact_image_limit(setup, failing, max_attempt_pages=40) -> dict:  # noqa: F811
    """Three pages, three image calls allowed; the last page halts on quota."""
    setup[3]["defective"] = {1, 2, 3}
    _limits(setup, max_image_pages=3, max_attempt_pages=max_attempt_pages)
    failing[("image", 3)] = AdapterFailure("MODEL_QUOTA")
    assert launch(setup)["status"] == "halted"
    failing.clear()
    job = _job(setup)
    assert job["usage"]["image_calls"] == 3
    return job


@pytest.mark.parametrize("flag_again", [True, False], ids=["with-the-flag", "raise-limit-alone"])
def test_a_retry_the_budget_blocks_is_owed_until_the_limit_is_raised(
    setup,  # noqa: F811
    failing,
    flag_again,
):
    halted = _halted_at_the_exact_image_limit(setup, failing)
    calls = len(setup[3]["calls"])

    blocked = resume_job(setup[2], retry_failed=True)
    assert blocked["status"] == "paused_budget"
    assert "--raise-limit max_image_pages=N" in blocked["next_action"]
    assert blocked["retry_failed"]["eligible_pages"] == [3]
    assert blocked["retry_failed"]["requested_pages"] == []
    assert "still owed" in blocked["retry_failed"]["message"]
    paused = _job(setup)
    assert paused["halt_reason"] == "budget:max_image_pages"
    assert paused["retry_failed"] == {
        "status": "halted",
        "halt_reason": halted["halt_reason"],
        "next_action": halted["next_action"],
        "attempts": ["image-0003:doc_0001_page_0003"],
    }
    _validate_job_schema(setup[2])
    assert setup[3]["calls"][calls:] == []
    assert _coverage(setup[2])["failed_pages"] == [3]
    # Still paused, and still owed, until a limit is raised.
    assert resume_job(setup[2])["status"] == "paused_budget"
    assert "retry_failed" in _job(setup)

    result = resume_job(setup[2], raise_limits={"max_image_pages": 6}, retry_failed=flag_again)
    assert result["status"] == "completed"
    assert setup[3]["calls"][calls:] == [("image", 3)]
    job = _job(setup)
    assert "retry_failed" not in job
    assert _images(job, 3) == [("image-0003", "failed"), ("image-0003-retry-1", "completed")]
    assert job["usage"]["image_calls"] == 4
    assert [item["limit"] for item in job["limits_history"]] == ["max_image_pages"]
    assert _coverage(setup[2])["completed_image_pages"] == [1, 2, 3]


def test_retry_failed_with_raise_limit_reads_the_page_of_a_halted_job_at_once(
    setup,  # noqa: F811
    failing,
    capsys,
):
    _halted_at_the_exact_image_limit(setup, failing)
    calls = len(setup[3]["calls"])
    # A limit alone is still raised only on a paused job.
    with pytest.raises(ValueError, match="Limits can be raised only"):
        resume_job(setup[2], raise_limits={"max_image_pages": 6})

    command = ["resume", str(setup[2]), "--retry-failed", "--raise-limit", "max_image_pages=6"]
    assert main([*command, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert result["retry_failed"]["requested_pages"] == [3]
    assert setup[3]["calls"][calls:] == [("image", 3)]
    job = _job(setup)
    assert job["limits"]["max_image_pages"] == 6
    assert verify_job(setup[2])["status"] == "pass"


def test_a_retry_stays_owed_across_each_limit_that_blocks_it(setup, failing):  # noqa: F811
    # Nine attempts used of nine, three image calls of three: two limits block the retry.
    halted = _halted_at_the_exact_image_limit(setup, failing, max_attempt_pages=9)
    calls = len(setup[3]["calls"])
    assert resume_job(setup[2], retry_failed=True)["status"] == "paused_budget"
    assert _job(setup)["halt_reason"] == "budget:max_attempt_pages"

    assert resume_job(setup[2], raise_limits={"max_attempt_pages": 10})["status"] == (
        "paused_budget"
    )
    job = _job(setup)
    assert job["halt_reason"] == "budget:max_image_pages"
    assert job["retry_failed"]["halt_reason"] == halted["halt_reason"]
    assert setup[3]["calls"][calls:] == []

    assert resume_job(setup[2], raise_limits={"max_image_pages": 4})["status"] == "completed"
    assert setup[3]["calls"][calls:] == [("image", 3)]
    assert "retry_failed" not in _job(setup)
    assert verify_job(setup[2])["status"] == "pass"


# -- resume: a job another build wrote (S3) ----------------------------------------


@pytest.mark.parametrize(
    ("code", "retry_failed"),
    [("MODEL_QUOTA", True), ("MODEL_TIMEOUT", True), ("MODEL_AUTH", True), ("MODEL_AUTH", False)],
    ids=["retry-failed-halted", "retry-failed-completed", "retry-failed-auth", "resume-auth"],
)
def test_a_job_another_build_wrote_is_refused_before_any_retry_request(
    setup,  # noqa: F811
    failing,
    monkeypatch,
    code,
    retry_failed,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure(code)
    status = launch(setup)["status"]
    assert status == ("completed" if code == "MODEL_TIMEOUT" else "halted")
    failing.clear()
    assert verify_job(setup[2])["status"] == "pass"
    before = _tree_bytes(setup[2])
    calls = len(setup[3]["calls"])

    monkeypatch.setattr(processing, "_package_code_sha256", lambda: "f" * 64)
    for _ in range(2):
        with pytest.raises(ValueError, match="implementation changed; refusing pending work"):
            resume_job(setup[2], retry_failed=retry_failed)
    # No request was made, and the job is the one that verified: not left `processing`.
    assert setup[3]["calls"][calls:] == []
    assert _tree_bytes(setup[2]) == before
    assert _job(setup)["status"] == status
    assert verify_job(setup[2])["status"] == "pass"


# -- limits: the response that crosses one (F3) -------------------------------------


def test_the_last_page_crossing_the_token_limit_completes_the_job(setup):  # noqa: F811
    # Nine attempts of 10 tokens each: the last response takes usage from 80 past 89.
    setup[3]["defective"] = {1, 2, 3}
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"] = {"max_image_pages": 3, "max_tokens": 89}
    setup[1].write_text(yaml.safe_dump(data))

    assert launch(setup)["status"] == "completed"
    job = _job(setup)
    assert (job["status"], job["halt_reason"]) == ("completed", None)
    assert job["usage"]["tokens"] == 90 > job["limits"]["max_tokens"]
    assert all(_images(job, number)[-1][1] == "completed" for number in (1, 2, 3))
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [1, 2, 3],
        "completed_pages": 3,
        "failed_pages": [],
        "pending_pages": [],
    }
    assert resume_job(setup[2])["status"] == "completed"


def test_a_page_crossing_the_token_limit_with_pages_left_pauses_for_a_higher_limit(
    setup,  # noqa: F811
):
    setup[3]["defective"] = {1, 2, 3}
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"] = {"max_image_pages": 3, "max_tokens": 79}
    setup[1].write_text(yaml.safe_dump(data))

    assert launch(setup)["status"] == "paused_budget"
    job = _job(setup)
    assert job["halt_reason"] == "budget:max_tokens"
    assert _coverage(setup[2])["pending_pages"] == [3]
    assert resume_job(setup[2], raise_limits={"max_tokens": 500})["status"] == "completed"
    assert verify_job(setup[2])["status"] == "pass"


def test_image_budget_completes_at_exact_page_count_and_pauses_one_below(setup):  # noqa: F811
    setup[3]["defective"] = {1, 2, 3}
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))
    assert launch(setup)["status"] == "completed"
    coverage = _coverage(setup[2])
    assert coverage["completed_image_pages"] == [1, 2, 3]
    assert coverage["completed_pages"] == 3
    assert _job(setup)["usage"]["image_calls"] == 3

    job_root = setup[2].parent / "one-below"
    _limits(setup, max_image_pages=2)
    assert (
        process(source=setup[0], config_path=setup[1], out_dir=job_root)["status"]
        == "paused_budget"
    )
    assert read_record(job_root / "job.json")["usage"]["image_calls"] == 2
    assert _coverage(job_root) == {
        "selected_pages": 3,
        "completed_image_pages": [1, 2],
        "completed_pages": 2,
        "failed_pages": [],
        "pending_pages": [3],
    }
    assert resume_job(job_root, raise_limits={"max_image_pages": 3})["status"] == "completed"
    assert _coverage(job_root)["pending_pages"] == []


# -- image-first jobs ----------------------------------------------------------------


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


def test_image_first_job_verifies_exports_inspects_and_resumes(setup, tmp_path, capsys):  # noqa: F811
    _configure_image_first(setup, max_attempt_pages=0)
    result = launch(setup, pages="2-3")
    assert result["status"] == "paused_budget"
    job = _job(setup)
    assert job["policy"]["start_stage"] == "image"
    _validate_job_schema(setup[2])
    assert {stage["stage"] for stage in job["stages"]} == set()
    assert all(page["next_action"] == "image" for page in job["pages"])

    assert _coverage(setup[2]) == {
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
    final = _job(setup)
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


def test_an_image_first_page_that_fails_is_held_and_can_be_retried(setup, failing):  # noqa: F811
    _configure_image_first(setup, max_attempt_pages=10, max_image_pages=10)
    failing[("image", 2)] = AdapterFailure("MODEL_TIMEOUT")
    assert launch(setup)["status"] == "completed"
    held = _page(_job(setup), 2)
    assert (held["disposition"], held["selected_attempt"]) == ("provider_failure", None)
    # Failed, not pending: the page waits for a person or a retry, not for a stage.
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [1, 3],
        "completed_pages": 2,
        "failed_pages": [2],
        "pending_pages": [],
    }

    failing.clear()
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"
    assert _coverage(setup[2])["completed_image_pages"] == [1, 2, 3]


def test_image_first_requires_image_adapter_and_default_config_is_unchanged(setup):  # noqa: F811
    config = yaml.safe_load(setup[1].read_text())
    default = processing_config(config, pdf=False)
    assert launch(setup)["status"] == "completed"
    baseline = _job(setup)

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


# -- verify: page_coverage and disk-grounded hashing ---------------------------------


def test_page_coverage_counts_a_page_a_person_called_blank_as_completed(setup, tmp_path):  # noqa: F811
    result = launch(setup, review_path=_decide(setup, tmp_path, 1, "reviewed_blank"))
    assert result["status"] == "completed"
    assert _page(_job(setup), 1)["selected_attempt"] is None
    assert _coverage(setup[2]) == {
        "selected_pages": 3,
        "completed_image_pages": [2, 3],
        "completed_pages": 3,
        "failed_pages": [],
        "pending_pages": [],
    }


def test_page_coverage_moves_a_failed_page_to_completed_once_a_person_decides_it(
    setup,  # noqa: F811
    failing,
    tmp_path,
):
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_CONTENT_FILTERED")
    assert launch(setup)["status"] == "completed"
    assert _coverage(setup[2])["failed_pages"] == [2]
    review_job(setup[2], _decide(setup, tmp_path, 2, "reviewed_blank"))
    coverage = _coverage(setup[2])
    assert (coverage["completed_pages"], coverage["failed_pages"]) == (3, [])


def test_a_failing_verify_has_no_page_coverage(setup):  # noqa: F811
    setup[3]["defective"] = {1, 2, 3}
    _limits(setup, max_image_pages=6)
    assert launch(setup)["status"] == "completed"
    root = setup[2]
    assert _coverage(root)["completed_pages"] == 3

    def changed(path: Path, data: bytes) -> dict:
        original = path.read_bytes()
        path.write_bytes(data(original))
        try:
            return verify_job(root)
        finally:
            path.write_bytes(original)

    def flip(original: bytes) -> bytes:
        return bytes([original[0] ^ 1]) + original[1:]

    # Whichever stage the check stops at, a failing result reports no counts.
    for stage in _job(setup)["stages"]:
        raw = sorted((root / stage["run_path"] / "raw").iterdir())[0]
        result = changed(raw, flip)
        assert result["status"] == "fail", stage["stage_id"]
        assert "page_coverage" not in result, stage["stage_id"]
    for path, data in (
        (root / "report.md", lambda original: original + b"x"),
        (root / "job.json", lambda original: original[:-20]),
    ):
        result = changed(path, data)
        assert result["status"] == "fail" and "page_coverage" not in result
    assert _coverage(root)["completed_pages"] == 3


def test_verify_fails_after_a_retained_failed_attempt_is_mutated(setup, failing):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_QUOTA")
    assert launch(setup)["status"] == "halted"
    failing.clear()
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"

    failed = next(stage for stage in _job(setup)["stages"] if stage["status"] == "halted")
    checkpoint = setup[2] / failed["run_path"] / "checkpoint.json"
    recorded = checkpoint.read_bytes()
    checkpoint.write_bytes(recorded[:-1] + b"]")
    result = verify_job(setup[2])
    assert result["status"] == "fail" and "page_coverage" not in result


def test_verify_is_disk_grounded_and_parallelizes_independent_hashes(setup, monkeypatch):  # noqa: F811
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


def test_verify_rechecks_parallel_image_evidence_against_disk(setup):  # noqa: F811
    setup[3]["defective"] = {1, 2, 3}
    setup[1].write_text(setup[1].read_text().replace("max_image_pages: 2", "max_image_pages: 3"))
    assert launch(setup)["status"] == "completed"
    job = _job(setup)
    stage = next(stage for stage in job["stages"] if stage["stage"] == "image")
    image = next((setup[2] / stage["run_path"] / "evidence").glob("*.jpg"))
    original = image.read_bytes()
    changed = bytearray(original)
    changed[-10] ^= 1
    image.write_bytes(changed)
    result = verify_job(setup[2])
    assert result["status"] == "fail"
    assert "artifact bytes or SHA-256 changed" in result["error"]


# -- lockstep ------------------------------------------------------------------------


def test_rate_limit_code_is_in_failure_contract_schema_and_every_adapter_doc():
    schema = json.loads((ROOT / "schemas" / "checkpoint-page.schema.json").read_text())
    code = "MODEL_RATE_LIMIT"
    assert code in ADAPTER_FAILURE_CODES
    assert code in str(schema)
    assert code in processing.TRANSIENT_FAILURES and code in processing.RETRY_FAILED_CODES
    for name in ("processing-spec", "adapter-protocol", "troubleshooting", "vision-adapter"):
        assert code in (ROOT / "docs" / f"{name}.md").read_text(), name
    # The protocol page lists every code an adapter may raise.
    protocol = (ROOT / "docs" / "adapter-protocol.md").read_text()
    assert not [item for item in sorted(ADAPTER_FAILURE_CODES) if f"`{item}`" not in protocol]


def test_what_retry_failed_asks_again_never_includes_what_is_not_asked_again():
    assert not processing.RETRY_FAILED_CODES & processing.NOT_ASKED_AGAIN
    assert processing.RETRY_FAILED_CODES <= ADAPTER_FAILURE_CODES
    assert processing.RETRY_FAILED_CODES == processing.TRANSIENT_FAILURES | {
        "MODEL_AUTH",
        "MODEL_QUOTA",
    }


def test_job_schema_allows_the_image_start_and_an_owed_retry():
    properties = json.loads((ROOT / "schemas" / "job.schema.json").read_text())["properties"][
        "payload"
    ]["properties"]
    assert properties["policy"]["properties"]["start_stage"]["enum"] == ["local_text", "image"]
    assert set(properties["retry_failed"]["properties"]) == processing.RETRY_REQUEST_KEYS


def test_interrupted_retry_after_publication_does_not_auto_issue_a_second_retry(
    setup,  # noqa: F811
    failing,
):
    # Crash window (F1): if a process dies after a retry stage fails transiently and
    # publishes, while `retry_failed` is still on disk, plain resume must settle the
    # marker without requesting another retry automatically.
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_TIMEOUT")
    assert launch(setup)["status"] == "completed"
    first_failed_id = _page(_job(setup), 2)["attempts"][-1]["attempt_id"]
    assert first_failed_id.startswith("image-0002-retry-1:")

    # Run --retry-failed; the new explicit retry attempt also fails transiently.
    assert resume_job(setup[2], retry_failed=True)["status"] == "completed"
    second_failed_id = _page(_job(setup), 2)["attempts"][-1]["attempt_id"]
    assert second_failed_id != first_failed_id
    assert second_failed_id.startswith("image-0002-retry-2:")

    # Simulate an interruption right before job.pop("retry_failed") by restoring the
    # marker that was on disk when `-retry-2` published.
    job = _job(setup)
    job["retry_failed"] = {
        "status": "completed",
        "halt_reason": None,
        "next_action": job["next_action"],
        "attempts": [first_failed_id],
    }
    job["status"] = "processing"
    processing._save(job, setup[2])

    calls_before = len(setup[3]["calls"])
    settled = resume_job(setup[2])
    assert settled["status"] == "completed"
    assert setup[3]["calls"][calls_before:] == []
    after = _job(setup)
    assert "retry_failed" not in after
    assert _images(after, 2) == [
        ("image-0002", "failed"),
        ("image-0002-retry-1", "failed"),
        ("image-0002-retry-2", "failed"),
    ]
    assert verify_job(setup[2])["status"] == "pass"


def test_loader_rejects_malformed_retry_failed_attempts(setup, failing):  # noqa: F811
    _roomy(setup)
    failing[("image", 2)] = AdapterFailure("MODEL_TIMEOUT")
    assert launch(setup)["status"] == "completed"
    for bad_attempts in ([], [""], ["dup", "dup"], [123], "not-a-list"):
        job = _job(setup)
        job["retry_failed"] = {
            "status": "completed",
            "halt_reason": None,
            "next_action": "",
            "attempts": bad_attempts,
        }
        processing._save(job, setup[2])
        with pytest.raises(ValueError, match="retry request is invalid"):
            processing._load(setup[2])
