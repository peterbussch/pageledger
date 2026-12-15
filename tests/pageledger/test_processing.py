"""A document job owns cross-attempt recovery, budgets and evidence."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import jsonschema
import pytest
import yaml
from test_image_evidence import image_descriptor

from pageledger import processing, runner
from pageledger.adapters import ExtractionResult, TextAdapter
from pageledger.checkpoint import Checkpoint, file_digest, read_record
from pageledger.processing import process, resume_job, review_job, verify_job

TEXT = "The synthetic document contains complete readable prose for this source page. " * 8


class StageAdapter(TextAdapter):
    calls = []
    stage = "local_text"
    failure = None
    defective = set()

    def extract(self, source, *, page_id, page_number, action, prompt=None):
        self.calls.append((self.stage, page_number))
        if self.failure and self.stage == "image":
            raise self.failure
        defective = page_number in self.defective and not (
            getattr(self, "text_only_defective", False) and self.stage != "local_text"
        )
        warnings = ["coverage_defect"] if defective else []
        warnings += getattr(self, "warn", {}).get(self.stage, [])
        evidence = (
            image_descriptor(Path(self.evidence_dir).parent, source, page_number, prompt)
            if self.stage in {"image", "second_opinion"}
            else None
        )
        content = TEXT
        if self.stage == "local_text" and getattr(self, "numeric", False):
            content = TEXT.replace("source page", "source page 13")
        if self.stage == "local_ocr" and getattr(self, "different", False):
            content = (
                TEXT.replace("source page", "source page 14")
                if getattr(self, "numeric", False)
                else "Unrelated OCR result with entirely different words. " * 8
            )
        if self.stage in {"local_text", "local_ocr"} and getattr(self, "generative_only", False):
            content = ""
        if self.stage == "local_text" and getattr(self, "scanned", False):
            content = ""
        if self.stage == "image" and getattr(self, "generative_only", False):
            content = TEXT
        content = getattr(self, "texts", {}).get(self.stage, content)
        return ExtractionResult(
            content,
            "text",
            1.0,
            "gemini-test-returned" if evidence else "synthetic",
            warnings,
            {"pages": 1, "tokens": 10, "cost_usd": None},
            input_evidence=evidence,
        )


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    source.write_text(TEXT + "\f" + TEXT + "\f" + TEXT)
    config = tmp_path / "config.yml"
    data = {
        "schema_version": "0.1",
        "run": {"adapter": "text"},
        "processing": {stage: {"adapter": stage} for stage in ("local_text", "local_ocr", "image")},
        "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
    }
    data["processing"]["limits"] = {"max_image_pages": 2, "max_attempt_pages": 10}
    config.write_text(yaml.safe_dump(data))
    shared = {"calls": [], "defective": {2, 3}, "failure": None}

    def adapter(name, *args, **kwargs):
        value = StageAdapter()
        value.calls = shared["calls"]
        object.__setattr__(value, "stage", name)
        object.__setattr__(value, "failure", shared["failure"])
        object.__setattr__(value, "defective", shared["defective"])
        object.__setattr__(value, "different", shared.get("different", False))
        object.__setattr__(value, "numeric", shared.get("numeric", False))
        object.__setattr__(value, "generative_only", shared.get("generative_only", False))
        object.__setattr__(value, "text_only_defective", shared.get("text_only_defective", False))
        object.__setattr__(value, "scanned", shared.get("scanned", False))
        object.__setattr__(value, "texts", shared.get("texts", {}))
        object.__setattr__(value, "warn", shared.get("warn", {}))
        object.__setattr__(
            value,
            "capabilities",
            ("generative",)
            if name == "image" and (shared.get("generative_only") or shared.get("texts"))
            else (),
        )
        object.__setattr__(value, "evidence_dir", args[0].get("evidence_dir") if args else None)
        return value

    monkeypatch.setattr(runner, "load_adapter", adapter)
    return source, config, tmp_path / "job", shared


def launch(setup, **kwargs):
    source, config, out, _ = setup
    return process(source=source, config_path=config, out_dir=out, **kwargs)


def test_process_names_the_first_page_past_the_source_end(setup):
    source, config, out, _ = setup
    with pytest.raises(ValueError, match="Page 4 is past the end: the source has 3 pages"):
        process(source=source, config_path=config, out_dir=out, pages="2-6")
    with pytest.raises(ValueError, match="Page 120 is past the end: the source has 3 pages"):
        process(source=source, config_path=config, out_dir=out, pages="120-130")
    assert not out.exists()


def test_a_pdf_is_refused_before_the_job_exists_when_pdf_support_is_missing(
    setup, monkeypatch, capsys
):
    from pageledger import adapters as adapters_module
    from pageledger.cli import main

    def missing_pypdf():
        raise ValueError("PDF support requires the optional dependency: install pageledger[pdf]")

    monkeypatch.setattr(adapters_module, "_load_pypdf", missing_pypdf)
    _, config, out, _ = setup
    source = out.parent / "book.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    with pytest.raises(ValueError, match=r'pip install "pageledger\[pdf\]"'):
        process(source=source, config_path=config, out_dir=out)
    assert not out.exists()

    assert main(["process", str(source), "--engine", "none", "--out", str(out)]) == 1
    captured = capsys.readouterr()
    assert (
        "cannot read PDFs. Add PDF support, then run the command again: "
        'pip install "pageledger[pdf]"'
    ) in captured.err
    assert "Reading book.pdf" not in captured.err
    assert "source container" not in captured.err + captured.out
    assert not out.exists()


def test_serial_escalation_preserves_exact_denominator_and_review_holds(setup):
    result = launch(setup, pages="2-3")
    assert result["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["source"]["page_count"] == 3
    assert job["selected_pages"] == [2, 3]
    assert setup[3]["calls"] == [
        ("local_text", 2),
        ("local_text", 3),
        ("local_ocr", 2),
        ("local_ocr", 3),
        ("image", 2),
        ("image", 3),
    ]
    assert all(page["disposition"] == "coverage_defect" for page in job["pages"])
    assert all(len(page["attempts"]) == 3 for page in job["pages"])
    assert verify_job(setup[2])["status"] == "pass"
    assert (setup[2] / "report.md").is_file()


def test_job_language_config_reaches_child_quality_lines(setup):
    data = yaml.safe_load(setup[1].read_text())
    data["language"] = {"script": "Cyrillic"}
    data["processing"]["limits"]["max_image_pages"] = 3
    setup[1].write_text(yaml.safe_dump(data))

    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    first_stage = next(stage for stage in job["stages"] if stage["stage"] == "local_text")
    lines = (setup[2] / first_stage["run_path"] / "quality.jsonl").read_text().splitlines()
    quality = json.loads(lines[0])
    assert "script_mismatch" in quality["warnings"]


def test_cross_engine_disagreement_with_held_attempt_is_not_review_evidence(setup):
    setup[3]["defective"] = {1}
    setup[3]["text_only_defective"] = True
    setup[3]["different"] = True
    launch(setup, pages="1")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert "engine_disagreement" not in page["review_reasons"]
    assert page["next_action"] == "review"


def test_numeric_disagreement_with_held_attempt_is_not_review_evidence(setup):
    setup[3]["defective"] = {1}
    setup[3]["text_only_defective"] = True
    setup[3]["numeric"] = True
    setup[3]["different"] = True
    launch(setup, pages="1")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert "numeric_disagreement" not in page["review_reasons"]


def test_held_text_layer_is_not_comparison_evidence_against_clean_ocr(setup):
    setup[3]["defective"] = {1}
    setup[3]["text_only_defective"] = True
    setup[3]["different"] = True
    launch(setup, pages="1")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["selected_attempt"].startswith("local_ocr-")
    assert "engine_disagreement" not in page["review_reasons"]
    assert "numeric_disagreement" not in page["review_reasons"]


def test_generative_only_selection_is_unconfirmed(setup):
    setup[3]["defective"] = {1}
    setup[3]["generative_only"] = True
    launch(setup, pages="1")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["selected_attempt"].startswith("image-")
    assert "unconfirmed_model_output" in page["review_reasons"]


def test_clean_classic_selection_is_not_held_by_generative_second_opinion(setup):
    from pageledger.processing_policy import assess_page

    page = {
        "attempts": [
            {
                "attempt_id": "classic",
                "outcome": "completed",
                "raw_artifact": "a",
                "raw_sha256": "x",
                "text": "same",
                "adapter_capabilities": [],
            },
            {
                "attempt_id": "model",
                "outcome": "completed",
                "raw_artifact": "b",
                "raw_sha256": "y",
                "text": "same",
                "adapter_capabilities": ["generative"],
            },
        ],
        "comparisons": [
            {
                "left_attempt": "classic",
                "right_attempt": "model",
                "agreement_ratio": 1.0,
                "number_differences": [],
            }
        ],
    }
    assert "unconfirmed_model_output" not in assess_page(page)["review_reasons"]


def test_agreeing_second_attempt_confirms_generative_selection():
    from pageledger.processing_policy import assess_page

    page = {
        "attempts": [
            {
                "attempt_id": "classic",
                "outcome": "completed",
                "raw_artifact": "a",
                "raw_sha256": "x",
                "text": "same",
                "adapter_capabilities": [],
                "warnings": ["coverage_defect"],
            },
            {
                "attempt_id": "model",
                "outcome": "completed",
                "raw_artifact": "b",
                "raw_sha256": "y",
                "text": "same",
                "adapter_capabilities": ["generative"],
            },
        ],
        "comparisons": [
            {
                "left_attempt": "classic",
                "right_attempt": "model",
                "agreement_ratio": 1.0,
                "number_differences": [],
            }
        ],
    }
    assessed = assess_page(page)
    assert assessed["selected_attempt"] == "model"
    assert "unconfirmed_model_output" in assessed["review_reasons"]


def test_benchmark_samples_source_page_numbers(setup):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["benchmark"] = {"stage": "local_ocr", "every_nth_page": 2}
    setup[1].write_text(yaml.safe_dump(data))
    launch(setup)
    assert ("local_ocr", 2) in setup[3]["calls"]
    assert ("local_ocr", 1) not in setup[3]["calls"]


def test_child_completion_before_job_commit_is_adopted_without_repeating(setup, monkeypatch):
    from pageledger import processing

    original = processing._refresh

    def stop(job, root):
        if any((root / stage["run_path"] / "manifest.json").exists() for stage in job["stages"]):
            raise KeyboardInterrupt
        return original(job, root)

    with monkeypatch.context() as patch:
        patch.setattr(processing, "_refresh", stop)
        with pytest.raises(KeyboardInterrupt):
            launch(setup)
    resume_job(setup[2])
    assert setup[3]["calls"].count(("local_text", 1)) == 1
    assert len(setup[3]["calls"]) == 7


def test_started_image_outcome_halts_all_later_calls(setup):
    setup[3]["failure"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        launch(setup)
    before = list(setup[3]["calls"])
    result = resume_job(setup[2])
    assert result["status"] == "halted"
    assert setup[3]["calls"] == before
    assert read_record(setup[2] / "job.json")["pages"][1]["disposition"] == "outcome_unknown"


def test_shared_image_budget_stops_queue(setup):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_image_pages"] = 1
    setup[1].write_text(yaml.safe_dump(data))
    assert launch(setup)["status"] == "paused_budget"
    assert [call for call in setup[3]["calls"] if call[0] == "image"] == [("image", 2)]
    assert read_record(setup[2] / "job.json")["usage"]["image_calls"] == 1
    assert resume_job(setup[2], raise_limits={"max_image_pages": 2})["status"] == "completed"
    assert [call for call in setup[3]["calls"] if call[0] == "image"] == [
        ("image", 2),
        ("image", 3),
    ]
    assert verify_job(setup[2])["status"] == "pass"


def test_source_mutation_stops_resume_before_calls(setup, monkeypatch):
    original = Checkpoint.save

    def stop(self, page_id, record):
        original(self, page_id, record)
        if record["state"] == "response":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoint, "save", stop)
        with pytest.raises(KeyboardInterrupt):
            launch(setup)
    before = list(setup[3]["calls"])
    setup[0].write_text("changed")
    with pytest.raises(ValueError, match="source"):
        resume_job(setup[2])
    assert setup[3]["calls"] == before


def test_bound_reviewed_blank_and_source_defect_skip_all_engines(setup, tmp_path):
    review = tmp_path / "review.json"
    review.write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "source_sha256": file_digest(setup[0]),
                "decisions": [
                    dict(
                        page_id=f"doc_0001_page_{n:04d}",
                        page_number=n,
                        disposition=disposition,
                        selected_attempt=None,
                        output_sha256=None,
                        reviewer="synthetic reviewer",
                        reason="Visual inspection of source page",
                        reviewed_at="2026-09-11T12:00:00Z",
                    )
                    for n, disposition in [
                        (1, "reviewed_blank"),
                        (2, "source_defect"),
                        (3, "illustration"),
                    ]
                ],
            }
        )
    )
    result = launch(setup, review_path=review)
    assert result["status"] == "completed"
    assert setup[3]["calls"] == []
    assert verify_job(setup[2])["status"] == "pass"
    review_job(setup[2], review)
    assert setup[3]["calls"] == []


def test_tampered_selected_output_fails_verification(setup):
    launch(setup)
    job = read_record(setup[2] / "job.json")
    selected = job["pages"][0]["attempts"][0]["raw_artifact"]
    (setup[2] / selected).write_text("changed")
    assert verify_job(setup[2])["status"] == "fail"
    with pytest.raises(ValueError, match="Recovery output changed or completed output is missing"):
        resume_job(setup[2])


def test_invalid_pdf_gets_failed_container_report_without_invented_pages(setup):
    pytest.importorskip("pypdf")  # without it a PDF is refused before the job exists
    pdf = setup[0].with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-invalid synthetic container")
    result = process(source=pdf, config_path=setup[1], out_dir=setup[2])
    assert result["status"] == "halted"
    job = read_record(setup[2] / "job.json")
    assert job["source"]["page_count"] is None
    assert job["pages"] == []
    assert setup[3]["calls"] == []
    assert "source_container_invalid" in job["halt_reason"]


def test_verify_says_when_the_job_it_passes_had_halted(setup, capsys):
    pytest.importorskip("pypdf")
    from pageledger.cli import main

    pdf = setup[0].with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-invalid synthetic container")
    process(source=pdf, config_path=setup[1], out_dir=setup[2])
    result = verify_job(setup[2])
    assert result["status"] == "pass"
    assert result["job_status"] == "halted"
    assert "start a new job" in result["job_next_action"]
    capsys.readouterr()
    assert main(["verify", str(setup[2])]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == "Status: pass"
    assert printed[2].startswith("The job itself halted: 0 pages read. ")
    assert printed[2].endswith("Then start a new job.")


def test_verify_adds_nothing_for_a_job_that_finished(setup, capsys):
    from pageledger.cli import main

    launch(setup)
    assert "job_status" not in verify_job(setup[2])
    capsys.readouterr()
    assert main(["verify", str(setup[2])]) == 0
    assert "The job itself" not in capsys.readouterr().out


def _encrypted_pdf(path, *, algorithm, user_password=""):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt(user_password=user_password, owner_password="owner", algorithm=algorithm)
    writer.write(path)
    return path


def test_source_inspection_reads_pdf_with_only_an_owner_password(tmp_path):
    pytest.importorskip("pypdf")
    pytest.importorskip("cryptography")
    from pageledger.processing_source import inspect_source

    source = _encrypted_pdf(tmp_path / "restricted.pdf", algorithm="AES-256")
    assert inspect_source(source) == (1, {"status": "none", "count": 0})


def test_pdf_that_needs_a_password_halts_with_a_typed_reason(setup):
    pytest.importorskip("pypdf")
    pdf = _encrypted_pdf(setup[0].with_suffix(".pdf"), algorithm="RC4-128", user_password="s3cret")
    result = process(source=pdf, config_path=setup[1], out_dir=setup[2])
    assert result["status"] == "halted"
    job = read_record(setup[2] / "job.json")
    assert job["halt_reason"] == "source_container_invalid:unsupported_encryption"
    assert "password" in job["next_action"]
    assert "s3cret" not in (setup[2] / "job.json").read_text(encoding="utf-8")
    assert setup[3]["calls"] == []


def test_uncertain_ocr_page_is_reported_as_uncertain_not_incomplete(setup, monkeypatch):
    from pageledger.processing_policy import HOLD_POLICY

    extract = StageAdapter.extract

    def uncertain(self, source, **kwargs):
        result = extract(self, source, **kwargs)
        return dataclasses.replace(result, warnings=["low_confidence"] if result.warnings else [])

    monkeypatch.setattr(StageAdapter, "extract", uncertain)
    result = launch(setup, pages="2")
    job = read_record(setup[2] / "job.json")
    assert job["hold_policy"] == HOLD_POLICY
    assert job["pages"][0]["disposition"] == "low_confidence"
    report = (setup[2] / "report.md").read_text(encoding="utf-8")
    assert "| The engine local_text was unsure of many words; the same is true of " in report
    assert "held for `low_confidence`" in report
    assert "Text may be missing or damaged" not in report
    assert verify_job(setup[2])["status"] == "pass", result


def _limit_attempts(setup, max_attempt_pages):
    source, config, out, shared = setup
    data = yaml.safe_load(config.read_text())
    data["processing"]["limits"]["max_attempt_pages"] = max_attempt_pages
    config.write_text(yaml.safe_dump(data))
    shared["defective"] = set()
    return process(source=source, config_path=config, out_dir=out)


def test_attempt_limit_processes_a_prefix_then_pauses(setup):
    result = _limit_attempts(setup, 2)
    assert result["status"] == "paused_budget"
    job = read_record(setup[2] / "job.json")
    assert job["usage"]["attempt_pages"] == 2
    assert job["halt_reason"] == "budget:max_attempt_pages"
    assert "--raise-limit max_attempt_pages=" in job["next_action"]
    assert verify_job(setup[2])["status"] == "pass"

    resumed = resume_job(setup[2], raise_limits={"max_attempt_pages": 3})

    assert resumed["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["usage"]["attempt_pages"] == 3
    assert job["limits"]["max_attempt_pages"] == 3
    raised = [(h["limit"], h["previous"], h["value"]) for h in job["limits_history"]]
    assert raised == [("max_attempt_pages", 2, 3)]
    assert verify_job(setup[2])["status"] == "pass"


def test_paused_job_stays_paused_without_a_higher_limit(setup):
    _limit_attempts(setup, 2)
    assert resume_job(setup[2])["status"] == "paused_budget"
    for bad, reason in (
        ({"max_attempt_pages": 2}, "max_attempt_pages must be raised above 2"),
        ({"max_attempt_pages": 1}, "max_attempt_pages must be raised above 2"),
        ({"max_retries": 5}, "max_retries is not a processing limit"),
    ):
        with pytest.raises(ValueError, match=reason):
            resume_job(setup[2], raise_limits=bad)
    assert read_record(setup[2] / "job.json")["usage"]["attempt_pages"] == 2


def test_limits_can_only_be_raised_on_a_paused_job(setup):
    assert launch(setup)["status"] == "completed"
    with pytest.raises(ValueError, match="paused"):
        resume_job(setup[2], raise_limits={"max_attempt_pages": 50})


def test_resume_cli_raises_a_limit(setup, capsys):
    from pageledger.cli import main

    _limit_attempts(setup, 1)
    code = main(["resume", str(setup[2]), "--raise-limit", "max_attempt_pages=3", "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"


def test_unknown_paid_cost_stops_before_second_image(setup):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_cost_usd"] = 5
    setup[1].write_text(yaml.safe_dump(data))
    assert launch(setup)["status"] == "halted"
    job = read_record(setup[2] / "job.json")
    assert job["halt_reason"] == "budget:unknown_paid_cost"
    assert job["usage"]["cost_usd"] is None
    assert job["usage"]["image_calls"] == 1
    assert verify_job(setup[2])["status"] == "pass"


def test_token_budget_accumulates_across_local_and_ocr(setup):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_tokens"] = 35
    setup[1].write_text(yaml.safe_dump(data))
    # The response that crosses the limit is kept; the limit stops the next page, and
    # a higher one lets the job go on.
    assert launch(setup)["status"] == "paused_budget"
    assert setup[3]["calls"] == [
        ("local_text", 1),
        ("local_text", 2),
        ("local_text", 3),
        ("local_ocr", 2),
    ]
    job = read_record(setup[2] / "job.json")
    assert job["halt_reason"] == "budget:max_tokens"
    assert job["usage"]["tokens"] == 40
    assert verify_job(setup[2])["status"] == "pass"
    assert resume_job(setup[2], raise_limits={"max_tokens": 500})["status"] == "completed"
    assert verify_job(setup[2])["status"] == "pass"


def test_partial_image_failure_is_retained_never_selected_or_retried(setup, monkeypatch):
    # A reading cut off at max_tokens holds its page; the job goes on to the others.
    from pageledger.adapters import AdapterFailure

    original = StageAdapter.extract

    def clipped(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if self.stage == "image":
            raise AdapterFailure("MODEL_OUTPUT_TRUNCATED", partial_result=result)
        return result

    monkeypatch.setattr(StageAdapter, "extract", clipped)
    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    page = job["pages"][1]
    assert page["disposition"] == "provider_failure"
    assert page["selected_attempt"].startswith("local_text:")
    partial = page["attempts"][-1]
    assert partial["failure"]["code"] == "MODEL_OUTPUT_TRUNCATED"
    assert (setup[2] / partial["raw_artifact"]).read_text() == TEXT
    calls = list(setup[3]["calls"])
    assert resume_job(setup[2])["status"] == "completed"
    assert setup[3]["calls"] == calls
    assert verify_job(setup[2])["status"] == "pass"
    (setup[2] / partial["raw_artifact"]).unlink()
    assert verify_job(setup[2])["status"] == "fail"
    assert not (setup[2] / partial["raw_artifact"]).exists()


def test_forged_internally_consistent_report_is_not_authoritative_over_job(setup):
    from pageledger.document_report import _document_text, render_document_report

    launch(setup)
    path = setup[2] / "document.json"
    report = json.loads(path.read_text())
    report["source_retention"]["preservation"] = "preserved"
    path.write_text(_document_text(report))
    (setup[2] / "report.md").write_text(render_document_report(report))
    assert verify_job(setup[2])["status"] == "fail"


def test_verify_job_rejects_selected_output_without_its_attempt(setup):
    from pageledger.document_report import _document_text

    launch(setup, pages="1")
    path = setup[2] / "document.json"
    report = json.loads(path.read_text())
    assert report["pages"][0]["selected_output"] is not None
    report["pages"][0]["attempts"] = []
    path.write_text(_document_text(report))

    result = verify_job(setup[2])

    assert result["status"] == "fail"
    assert "selected output attempt is missing" in result["error"]


def test_verify_job_accepts_a_legacy_report_without_format_marker(setup):
    from pageledger.checkpoint import read_record
    from pageledger.document_report import (
        build_document_report,
        render_document_report,
        render_transcript,
    )

    launch(setup)
    report = build_document_report(read_record(setup[2] / "job.json"), setup[2], report_format=None)
    (setup[2] / "document.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    (setup[2] / "transcript.md").write_text(render_transcript(report))
    (setup[2] / "report.md").write_text(render_document_report(report))

    assert verify_job(setup[2])["status"] == "pass"


def test_scanned_page_read_cleanly_by_ocr_does_not_need_a_person(setup):
    from pageledger.processing_policy import HOLD_POLICY

    setup[3].update(scanned=True, defective=set())
    assert launch(setup, pages="1")["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["hold_policy"] == HOLD_POLICY
    page = job["pages"][0]
    assert page["selected_attempt"].startswith("local_ocr")
    assert page["disposition"] == "unreviewed_text"
    assert page["review_reasons"] == []
    report = (setup[2] / "report.md").read_text(encoding="utf-8")
    assert "Need a person" not in report
    assert "no person has checked it: 1 page (1)." in report
    assert verify_job(setup[2])["status"] == "pass"


def test_job_written_by_0_6_0_still_verifies_with_its_blank_hold(setup, monkeypatch):
    import pageledger.processing as processing_module

    setup[3].update(scanned=True, defective=set())
    with monkeypatch.context() as patch:
        patch.setattr(processing_module, "HOLD_POLICY", "0.6")
        assert launch(setup, pages="1")["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["hold_policy"] == "0.6"
    assert job["pages"][0]["disposition"] == "blank_candidate"
    assert verify_job(setup[2])["status"] == "pass"


class _FakeLexicon:
    identity = {"provider": "pymorphy3", "language": "ru", "version": "test", "dictionary": "test"}

    def known(self, word):
        return word.lower() in {"работа", "была", "написана", "поныне", "полные", "москве"}


def _escalating(setup, monkeypatch, *, rough=True, **processing):
    import pageledger.processing as processing_module

    data = yaml.safe_load(setup[1].read_text())
    triggers = ["hold", "rough", "disagreement"] if rough else ["hold", "disagreement"]
    data["processing"].update(escalate_on=triggers, **processing)
    if rough:
        data["processing"]["lexicon"] = {
            "provider": "pymorphy3",
            "language": "ru",
            "rough_below": 0.95,
        }
    setup[1].write_text(yaml.safe_dump(data))
    monkeypatch.setattr(processing_module, "load_lexicon", lambda config, **_: _FakeLexicon())
    # Every reading of the fixture text is judged rough by this stand-in.
    monkeypatch.setattr(
        processing_module,
        "roughness",
        lambda text, lexicon: {"known_share": 0.5, "words": 40, "unknown": ["x"]} if text else None,
    )


def test_a_rough_page_climbs_and_the_job_verifies(setup, monkeypatch):
    setup[3].update(defective=set())
    _escalating(setup, monkeypatch)
    assert launch(setup, pages="1")["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["lexicon"] == _FakeLexicon.identity
    page = job["pages"][0]
    assert [a["stage"] for a in page["attempts"]] == ["local_text", "local_ocr", "image"]
    assert page["triggers"][0]["trigger"] == "rough"
    report = (setup[2] / "report.md").read_text(encoding="utf-8")
    assert "| Stage | Pages read | Tokens | Seconds |" in report
    assert "by trigger (a page can be sent on more than once): `rough` 2." in report
    assert verify_job(setup[2])["status"] == "pass"


def test_disagreeing_engines_climb_to_the_reader(setup, monkeypatch):
    setup[3].update(defective=set(), different=True)
    _escalating(
        setup, monkeypatch, rough=False, benchmark={"stage": "local_ocr", "every_nth_page": 1}
    )
    assert launch(setup, pages="1")["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert [a["stage"] for a in page["attempts"]] == ["local_text", "local_ocr", "image"]
    assert page["triggers"][0]["trigger"] == "disagreement"


def test_always_sends_a_clean_page_up_to_the_reader(setup):
    setup[3].update(defective=set())
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["escalate_on"] = ["hold", "always"]
    setup[1].write_text(yaml.safe_dump(data))
    assert launch(setup, pages="1")["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert [a["stage"] for a in page["attempts"]] == ["local_text", "local_ocr", "image"]
    assert [(t["trigger"], t["stage"]) for t in page["triggers"]] == [
        ("always", "local_text"),
        ("always", "local_ocr"),
    ]
    assert verify_job(setup[2])["status"] == "pass"


def test_a_contested_job_takes_the_readers_text_over_clean_ocr(setup, monkeypatch):
    import pageledger.processing as processing_module

    _contesting(setup, monkeypatch)
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["escalate_on"] = ["hold", "always"]
    data["processing"]["lexicon"].pop("rough_below")
    setup[1].write_text(yaml.safe_dump(data))
    # OCR reads smoothly here; without contest it would stay the selected text.
    monkeypatch.setattr(processing_module, "roughness", lambda text, lexicon: None)
    assert launch(setup, pages="1")["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["selected_attempt"].startswith("image")
    assert page["disposition"] == "contested"
    assert verify_job(setup[2])["status"] == "pass"


def test_contest_with_a_lexicon_and_no_escalation_triggers(setup, monkeypatch):
    import pageledger.processing as processing_module

    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["contest"] = {"rules": "ru-print-0.1"}
    data["processing"]["lexicon"] = {"provider": "pymorphy3", "language": "ru"}
    setup[1].write_text(yaml.safe_dump(data))
    monkeypatch.setattr(processing_module, "load_lexicon", lambda config, **_: _FakeLexicon())
    assert launch(setup, pages="2")["status"] == "completed"
    assert verify_job(setup[2])["status"] == "pass"


def test_a_job_refuses_to_verify_under_another_lexicon(setup, monkeypatch):
    setup[3].update(defective=set())
    _escalating(setup, monkeypatch)
    assert launch(setup, pages="1")["status"] == "completed"

    class Other:
        identity = {**_FakeLexicon.identity, "dictionary": "other"}

    import pageledger.processing as processing_module

    monkeypatch.setattr(processing_module, "load_lexicon", lambda config, **_: Other())
    result = verify_job(setup[2])
    assert result["status"] == "fail"
    assert "Install the recorded version" in result["error"]


READER = "Работа была написана поныне в Москве. " * 8
# RapidOCR's н for п, which the glyph rule settles, and a real word the reader changed.
LITERAL = "Работа была нанисана полные в Москве. " * 8


def _contesting(setup, monkeypatch, literal=LITERAL):
    import pageledger.processing as processing_module

    _escalating(
        setup,
        monkeypatch,
        contest={"rules": "ru-print-0.1"},
        local_ocr={"adapter": "rapidocr"},
    )
    setup[3].update(defective=set(), texts={"rapidocr": literal, "image": READER})
    # The text layer reads worst and only the reader smoothly, so the page climbs to
    # the reader and RapidOCR is its literal witness.
    shares = {TEXT: 0.3, literal: 0.5}
    monkeypatch.setattr(
        processing_module,
        "roughness",
        lambda text, lexicon: (
            {"known_share": shares[text], "words": 40, "unknown": ["x"]} if text in shares else None
        ),
    )


def test_a_readers_changes_are_contested_and_the_artifact_verifies(setup, monkeypatch):
    _contesting(setup, monkeypatch)
    assert launch(setup, pages="1")["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["selected_attempt"].startswith("image")
    assert page["disposition"] == "contested"
    assert page["review_reasons"] == ["contested"]
    contested = page["contested"]
    assert (contested["open"], contested["by_rule"], contested["by_review"]) == (8, 8, 0)
    assert contested["kinds"] == {"glyph": 8, "word": 8}
    artifact = setup[2] / contested["artifact"]
    record = json.loads(artifact.read_text(encoding="utf-8"))
    assert {s["witness"] for s in record["spans"] if s["status"] == "open"} == {"полные"}
    assert record["witness"]["adapter"] == "rapidocr"
    report = (setup[2] / "report.md").read_text(encoding="utf-8")
    assert (
        "Contested spans on 1 pages: glyph 8, word 8. Settled by rule: 8; by adjudication: 0; "
        "open: 8, holding 1 pages. Adjudicated pages: 0." in report
    )
    assert "Contested spans: [8 of 16 open](<contested/doc_0001_page_0001.json>)." in report
    _validate_schemas(setup[2], contested=contested["artifact"])
    assert verify_job(setup[2])["status"] == "pass"

    artifact.write_text(artifact.read_text(encoding="utf-8").replace("полные", "поныне"))
    result = verify_job(setup[2])
    assert result["status"] == "fail" and "Contested spans differ" in result["error"]


def _validate_schemas(root, **artifacts):
    paths = {"job": "job.json", "document": "document.json", **artifacts}
    for name, path in paths.items():
        schema = json.loads((Path(__file__).parents[2] / f"schemas/{name}.schema.json").read_text())
        jsonschema.validate(json.loads((root / path).read_text(encoding="utf-8")), schema)


def test_a_page_whose_spans_all_settle_by_rule_is_adjudicated(setup, monkeypatch):
    _contesting(setup, monkeypatch, literal=READER.replace("написана", "нанисана"))
    assert launch(setup, pages="1")["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["disposition"] == "adjudicated_text"
    assert (page["contested"]["open"], page["contested"]["by_rule"]) == (0, 8)
    # Rules keep the reader's words, so there is nothing to edit.
    assert "edition" not in page
    document = json.loads((setup[2] / "document.json").read_text(encoding="utf-8"))
    assert document["counts"]["adjudicated_pages"] == 1
    assert document["counts"]["unresolved_pages"] == 1
    assert verify_job(setup[2])["status"] == "pass"


def _answer(root, out, text, confidence="high"):
    from pageledger.cli import main

    assert main(["adjudicate", str(root), "--packets", str(out)]) == 0
    assert (out / "INSTRUCTIONS.md").is_file()
    packet = json.loads((out / "doc_0001_page_0001.json").read_text(encoding="utf-8"))
    assert (out / packet["image"]["path"]).is_file()
    # Blind: both readings, in sorted order, and not which engine read which.
    assert {tuple(span["candidates"]) for span in packet["spans"]} == {("полные", "поныне")}
    assert not {"base", "witness", "kind"} & set(packet["spans"][0])
    assert "base" not in packet and "witness" not in packet
    answer = {
        "page_id": packet["page_id"],
        "contested_sha256": packet["contested_sha256"],
        "decisions": [
            {"span_id": span["span_id"], "text": text, "confidence": confidence, "note": ""}
            for span in packet["spans"]
        ],
    }
    (out / "doc_0001_page_0001.decisions.json").write_text(json.dumps(answer, ensure_ascii=False))
    schemas = Path(__file__).parents[2] / "schemas"
    for name, value in (("adjudication-packet", packet), ("adjudication-decisions", answer)):
        jsonschema.validate(value, json.loads((schemas / f"{name}.schema.json").read_text()))
    return answer


def test_an_answer_without_a_note_is_recorded_and_a_bad_one_is_named(setup, monkeypatch, tmp_path):
    from pageledger.processing import adjudicate_job

    _contesting(setup, monkeypatch)
    assert launch(setup, pages="1")["status"] == "completed"
    answer = _answer(setup[2], tmp_path / "packets", "полные")
    path = tmp_path / "packets" / "doc_0001_page_0001.decisions.json"
    # Gemini 3.1 Pro left the note out of all 39 answers on a page in the 0.8 dogfood.
    answer["decisions"][1]["confidence"] = "certain"
    for decision in answer["decisions"]:
        del decision["note"]
    path.write_text(json.dumps(answer, ensure_ascii=False))
    with pytest.raises(ValueError, match="decision 2 needs confidence high, medium or low"):
        adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    answer["decisions"][1]["confidence"] = "high"
    path.write_text(json.dumps(answer, ensure_ascii=False))
    adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert {d["note"] for d in page["adjudications"][0]["decisions"]} == {""}
    assert page["disposition"] == "adjudicated_text"
    assert verify_job(setup[2])["status"] == "pass"


def test_adjudicated_decisions_make_an_edition_that_verifies_and_exports(
    setup, monkeypatch, tmp_path
):
    from pageledger.export import export_job
    from pageledger.processing import adjudicate_job

    _contesting(setup, monkeypatch)
    assert launch(setup, pages="1")["status"] == "completed"
    # The page image shows what the literal engine read: the reader replaced a printed word.
    _answer(setup[2], tmp_path / "packets", "полные")
    checked = adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test", dry_run=True)
    assert checked["status"] == "checked"
    assert "adjudications" not in read_record(setup[2] / "job.json")["pages"][0]

    from pageledger.cli import main

    command = ["adjudicate", str(setup[2]), "--decisions", str(tmp_path / "packets")]
    assert main([*command, "--reviewer", "agent:test"]) == 0
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["adjudications"][0]["reviewer"] == "agent:test"
    assert page["disposition"] == "adjudicated_text"
    assert page["contested"]["by_review"] == 8
    edition = (setup[2] / page["edition"]["artifact"]).read_text(encoding="utf-8")
    assert edition == READER.replace("поныне", "полные")
    transcript = (setup[2] / "transcript.md").read_text(encoding="utf-8")
    assert "[Selected reading: the engine image, with its settled differences applied](<" in (
        transcript
    )
    assert READER.replace("поныне", "полные") in transcript
    _validate_schemas(setup[2])
    assert verify_job(setup[2])["status"] == "pass"
    out = tmp_path / "export.txt"
    export_job(setup[2], out, format="txt")
    assert READER.replace("поныне", "полные") in out.read_text(encoding="utf-8")
    assert "Edition: editions/doc_0001_page_0001.txt" in out.read_text(encoding="utf-8")
    export_job(setup[2], tmp_path / "export.jsonl", format="jsonl")
    line = json.loads((tmp_path / "export.jsonl").read_text(encoding="utf-8"))
    schema = json.loads((Path(__file__).parents[2] / "schemas/export-page.schema.json").read_text())
    jsonschema.validate(line, schema)
    assert line["edition"]["path"] == page["edition"]["artifact"]
    assert line["attempt"]["output_sha256"] != line["edition"]["sha256"]

    # Summaries in job.json are rebuilt too.
    from pageledger.checkpoint import write_record

    job = read_record(setup[2] / "job.json")
    job["pages"][0]["contested"]["open"] = 99
    write_record(setup[2] / "job.json", job)
    assert verify_job(setup[2])["status"] == "fail"
    job["pages"][0]["contested"]["open"] = 0
    write_record(setup[2] / "job.json", job)
    assert verify_job(setup[2])["status"] == "pass"

    # The edition is rebuilt from the receipts; a changed file does not verify.
    (setup[2] / page["edition"]["artifact"]).write_text(READER)
    result = verify_job(setup[2])
    assert result["status"] == "fail" and "Edition texts differ" in result["error"]


def _adjudicated(setup, monkeypatch, tmp_path):
    from pageledger.processing import adjudicate_job

    _contesting(setup, monkeypatch)
    launch(setup, pages="1")
    _answer(setup[2], tmp_path / "packets", "полные")
    adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    return read_record(setup[2] / "job.json")["pages"][0]


def _review(setup, tmp_path, decision):
    import csv

    from pageledger.processing import create_review_sheet

    sheet = tmp_path / "review.csv"
    # A fresh sheet each time: review --sheet does not write over one.
    sheet.unlink(missing_ok=True)
    (tmp_path / "review.csv.binding.json").unlink(missing_ok=True)
    create_review_sheet(setup[2], sheet)
    rows = list(csv.DictReader(sheet.read_text(encoding="utf-8-sig").splitlines()))
    rows[0]["decision"] = decision
    with sheet.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
    return review_job(setup[2], sheet, reviewer="person:test")


def test_accepting_an_adjudicated_page_accepts_its_edition(setup, monkeypatch, tmp_path):
    page = _adjudicated(setup, monkeypatch, tmp_path)
    assert _review(setup, tmp_path, "accept")["status"] == "completed"
    reviewed = read_record(setup[2] / "job.json")["pages"][0]
    assert reviewed["disposition"] == "reviewed_text"
    decision = reviewed["review"]["decisions"][0]
    assert decision["output_sha256"] == page["edition"]["sha256"]
    transcript = (setup[2] / "transcript.md").read_text(encoding="utf-8")
    assert READER.replace("поныне", "полные") in transcript
    assert verify_job(setup[2])["status"] == "pass"


def test_choosing_another_reading_publishes_that_reading(setup, monkeypatch, tmp_path):
    page = _adjudicated(setup, monkeypatch, tmp_path)
    witness = page["contested"]["witness_attempt"]
    assert _review(setup, tmp_path, f"use:{witness}")["status"] == "completed"
    transcript = (setup[2] / "transcript.md").read_text(encoding="utf-8")
    assert LITERAL in transcript
    assert verify_job(setup[2])["status"] == "pass"


def test_a_held_witness_is_answered_once_every_span_is_settled(setup, monkeypatch, tmp_path):
    from pageledger.processing import adjudicate_job

    _contesting(setup, monkeypatch)
    data = yaml.safe_load(setup[1].read_text())
    data["processing"].pop("escalate_on")
    data["processing"]["lexicon"].pop("rough_below")
    setup[1].write_text(yaml.safe_dump(data))
    # The page climbs on holds alone: an empty text layer, then OCR unsure of itself.
    setup[3].update(scanned=True, warn={"rapidocr": ["low_confidence"]})
    launch(setup, pages="1")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["disposition"] == "contested"
    assert "low_confidence" in page["review_reasons"]
    _answer(setup[2], tmp_path / "packets", "полные")
    adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["disposition"] == "adjudicated_text"
    assert {(s["reason"], s["attempt"].split(":")[0]) for s in page["contested"]["superseded"]} == {
        ("blank_candidate", "local_text"),
        ("low_confidence", "local_ocr-0001"),
    }
    assert verify_job(setup[2])["status"] == "pass"


def test_a_changed_contest_procedure_is_refused_not_rewritten(setup, monkeypatch, tmp_path):
    import pageledger.processing as processing_module

    _adjudicated(setup, monkeypatch, tmp_path)
    artifact = setup[2] / "contested/doc_0001_page_0001.json"
    kept = artifact.read_bytes()
    original = processing_module.contest_spans
    monkeypatch.setattr(processing_module, "contest_spans", lambda *a, **k: original(*a, **k)[1:])
    result = verify_job(setup[2])
    assert result["status"] == "fail" and "another PageLedger version" in result["error"]
    with pytest.raises(ValueError, match="another PageLedger version"):
        _review(setup, tmp_path, "accept")
    assert artifact.read_bytes() == kept


def test_old_answers_are_not_recorded_again_under_another_name(setup, monkeypatch, tmp_path):
    from pageledger.processing import adjudicate_job, adjudication_packets

    _adjudicated(setup, monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="name no open span"):
        adjudicate_job(setup[2], tmp_path / "packets", reviewer="person:test")
    with pytest.raises(ValueError, match="not empty"):
        adjudication_packets(setup[2], tmp_path / "packets")


def test_a_decision_short_of_high_confidence_leaves_the_span_open(setup, monkeypatch, tmp_path):
    from pageledger.processing import adjudicate_job

    _contesting(setup, monkeypatch)
    launch(setup, pages="1")
    _answer(setup[2], tmp_path / "packets", "полные", confidence="medium")
    adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert page["disposition"] == "contested" and page["contested"]["open"] == 8
    assert len(page["adjudications"]) == 1 and "edition" not in page
    assert verify_job(setup[2])["status"] == "pass"


def test_decisions_for_other_spans_are_refused(setup, monkeypatch, tmp_path):
    from pageledger.processing import adjudicate_job

    _contesting(setup, monkeypatch)
    launch(setup, pages="1")
    answer = _answer(setup[2], tmp_path / "packets", "полные")
    stale = tmp_path / "packets" / "doc_0001_page_0001.decisions.json"
    stale.write_text(json.dumps({**answer, "contested_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="answer other spans"):
        adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    answer["decisions"][0]["span_id"] = "sp_" + "0" * 16
    stale.write_text(json.dumps(answer))
    with pytest.raises(ValueError, match="name no open span"):
        adjudicate_job(setup[2], tmp_path / "packets", reviewer="agent:test")
    with pytest.raises(ValueError, match="--reviewer"):
        adjudicate_job(setup[2], tmp_path / "packets", reviewer=" ")


def test_verify_job_rebuilds_legacy_hold_policy_artifacts(setup):
    from pageledger.checkpoint import write_record
    from pageledger.document_report import (
        build_document_report,
        render_document_report,
        render_transcript,
    )

    launch(setup)
    job_path = setup[2] / "job.json"
    job = read_record(job_path)
    job.pop("hold_policy", None)
    for page in job["pages"]:
        page.pop("comparisons", None)
        for attempt in page["attempts"]:
            attempt.pop("adapter_capabilities", None)
    # A legacy job records what the legacy rules decided, such as each held page's next rung.
    processing._refresh(job, setup[2], materialize=False)
    for page in job["pages"]:
        for attempt in page["attempts"]:
            attempt.pop("text", None)
    write_record(job_path, job)
    report = build_document_report(job, setup[2], report_format="0.5.1")
    (setup[2] / "document.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    (setup[2] / "transcript.md").write_text(render_transcript(report))
    (setup[2] / "report.md").write_text(render_document_report(report))
    assert verify_job(setup[2])["status"] == "pass"


@pytest.mark.parametrize(
    "reason,label",
    [
        ("engine_disagreement", "Two readings share fewer than 60% of their words"),
        ("numeric_disagreement", "Two readings give different numbers"),
        ("unconfirmed_model_output", "A generative model wrote the text, and no other engine"),
    ],
)
def test_new_review_dispositions_render_in_report(setup, reason, label):
    from pageledger.document_report import build_document_report, render_document_report

    launch(setup, pages="1")
    job = read_record(setup[2] / "job.json")
    job["pages"][0]["disposition"] = reason
    job["pages"][0]["review_reasons"] = [reason]
    rendered = render_document_report(build_document_report(job, setup[2]))
    assert label in rendered


def test_read_only_source_inspection_counts_annotations_without_exposing_contents(tmp_path):
    pytest.importorskip("pypdf")
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

    from pageledger.processing_source import inspect_source

    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    page[NameObject("/Annots")] = ArrayObject(
        [
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Text"),
                        NameObject("/Contents"): TextStringObject(
                            "Synthetic private annotation, never report its body"
                        ),
                    }
                )
            )
            for _ in range(19)
        ]
    )
    source = tmp_path / "annotations.pdf"
    writer.write(source)
    before = file_digest(source)
    assert inspect_source(source) == (1, {"status": "present", "count": 19})
    assert file_digest(source) == before


def test_declared_pdf_count_mismatch_fails_without_reindexing(tmp_path):
    pytest.importorskip("pypdf")
    from pypdf import PdfWriter
    from pypdf.generic import NameObject, NumberObject

    from pageledger.processing_source import inspect_source

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer._pages.get_object()[NameObject("/Count")] = NumberObject(130)
    source = tmp_path / "miscount.pdf"
    writer.write(source)
    with pytest.raises(ValueError, match="Declared PDF page count"):
        inspect_source(source)


def test_process_cli_and_resume_job_dispatch(setup, capsys):
    from pageledger.cli import main

    setup[3]["defective"] = set()
    assert (
        main(
            ["process", str(setup[0]), "--config", str(setup[1]), "--out", str(setup[2]), "--json"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    assert main(["resume", str(setup[2]), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["job_id"]
    assert main(["verify-job", str(setup[2]), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pass"
    from pageledger.document_report import render_document_report

    report_path = setup[2] / "document.json"
    report = json.loads(report_path.read_text())
    report.pop("stage_accounting")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    (setup[2] / "report.md").write_text(render_document_report(report))
    assert verify_job(setup[2])["status"] == "pass"


@pytest.mark.parametrize(
    ("review", "message"),
    [
        ([], "This review file is not a JSON object"),
        (
            {"schema_version": "0.1", "decisions": [], "rows": []},
            "not a review receipt (it has rows; it lacks source_sha256)",
        ),
        (
            {"schema_version": "0.2", "source_sha256": "a" * 64, "decisions": []},
            "schema_version is '0.2'",
        ),
        (
            {"schema_version": "0.1", "source_sha256": "b" * 64, "decisions": []},
            "made for another document: its source_sha256 is bbbbbbbbbbbb…",
        ),
        (
            {"schema_version": "0.1", "source_sha256": "a" * 64, "decisions": {}},
            "decisions must be a list",
        ),
    ],
)
def test_a_review_file_is_refused_saying_what_is_wrong(review, message):
    from pageledger.processing import _review_decisions

    with pytest.raises(ValueError, match=re.escape(message)):
        _review_decisions({"source": {"sha256": "a" * 64}, "pages": []}, review)


def test_process_projects_attempts_before_extraction(setup, capsys):
    source, config, out, _shared = setup
    data = yaml.safe_load(config.read_text())
    data["processing"]["limits"]["max_attempt_pages"] = 2
    config.write_text(yaml.safe_dump(data))

    events: list[dict] = []
    result = process(source=source, config_path=config, out_dir=out, progress=events.append)

    assert result["status"] == "paused_budget"
    assert capsys.readouterr().err == ""
    assert (
        "up to 9 attempts are possible for 3 selected pages across 3 configured stages"
        in events[0]["notice"]
    )
    stages = [event for event in events if "stage" in event]
    assert stages[0] == {
        "stage": "local_text",
        "pages": [1, 2],  # max_attempt_pages: 2
        "selected": 3,
        "done": 0,
        "held": 0,
        "page_images": False,
    }
    assert all(event["selected"] == 3 for event in stages)


@pytest.mark.parametrize("failure", [False, True])
def test_job_and_document_artifacts_validate_against_schemas(setup, failure):
    from jsonschema import validate

    if failure:
        setup[3]["failure"] = RuntimeError("synthetic provider unavailable")
    launch(setup)
    schemas = Path(__file__).resolve().parents[2] / "schemas"
    for name in ("job", "document"):
        validate(
            json.loads((setup[2] / f"{name}.json").read_text()),
            json.loads((schemas / f"{name}.schema.json").read_text()),
        )


def test_dollar_cap_is_enforced_within_local_batch(setup, monkeypatch):
    from dataclasses import replace

    original = StageAdapter.extract

    def billed(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        return replace(result, usage={**result.usage, "cost_usd": 2.0})

    monkeypatch.setattr(StageAdapter, "extract", billed)
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_cost_usd"] = 1.0
    setup[1].write_text(yaml.safe_dump(data))
    assert launch(setup)["status"] == "paused_budget"
    assert read_record(setup[2] / "job.json")["halt_reason"] == "budget:max_cost_usd"
    assert setup[3]["calls"] == [("local_text", 1)]
    assert read_record(setup[2] / "job.json")["usage"]["known_cost_usd"] == 2.0
    assert resume_job(setup[2], raise_limits={"max_cost_usd": 20.0})["status"] == "completed"
    assert verify_job(setup[2])["status"] == "pass"


def test_initialization_interruption_produces_explicit_halt_without_calls(setup, monkeypatch):
    def stop(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Checkpoint, "initialize", stop)
        with pytest.raises(KeyboardInterrupt):
            launch(setup)
    assert resume_job(setup[2])["status"] == "halted"
    assert setup[3]["calls"] == []
    assert read_record(setup[2] / "job.json")["halt_reason"] == "initialization_incomplete"
    assert verify_job(setup[2])["status"] == "pass"


def test_a_bad_stage_option_fails_before_the_job_exists(setup, monkeypatch):
    from pageledger.adapters import load_adapter

    # The real loader, so the vision adapter checks its own options.
    monkeypatch.setattr(runner, "load_adapter", load_adapter)
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["local_text"] = {"adapter": "text"}
    data["processing"]["local_ocr"] = {"adapter": "text"}
    data["processing"]["image"] = {
        "adapter": "vision",
        "adapter_options": {
            "base_url": "http://127.0.0.1:1/v1",
            "model": "m",
            "timeout_seconds": 900,
        },
    }
    setup[1].write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="processing.image: vision timeout_seconds"):
        launch(setup)
    assert not setup[2].exists()


def test_a_child_that_raises_during_setup_leaves_a_job_that_verifies(setup, monkeypatch):
    # 0.7 recorded attempt_stopped, then verify rebuilt it as initialization_incomplete
    # and refused the job's own report.
    original = runner.run

    def broken(*args, **kwargs):
        if "image" in str(kwargs.get("out_dir")):
            Path(kwargs["out_dir"]).mkdir()
            raise ValueError("adapter refused its options")
        return original(*args, **kwargs)

    monkeypatch.setattr(runner, "run", broken)
    result = launch(setup)
    job = read_record(setup[2] / "job.json")
    assert result["status"] == "halted"
    assert job["halt_reason"].startswith("attempt_stopped:image-")
    assert verify_job(setup[2])["status"] == "pass"


@pytest.mark.parametrize("field", ["page_id", "disposition"])
def test_malformed_review_scalar_leaves_job_unchanged(setup, tmp_path, field):
    launch(setup)
    job = read_record(setup[2] / "job.json")
    chosen = job["pages"][0]["attempts"][0]
    decision = dict(
        page_id=chosen["page_id"],
        page_number=1,
        disposition="reviewed_text",
        selected_attempt=chosen["attempt_id"],
        output_sha256=chosen["raw_sha256"],
        reason="Checked against source",
        reviewer="Synthetic reviewer",
        reviewed_at="2026-09-11T18:00:00Z",
    )
    decision[field] = []
    receipt = {
        "schema_version": "0.1",
        "source_sha256": job["source"]["sha256"],
        "decisions": [decision],
    }
    review = tmp_path / "decisions.json"
    review.write_text(json.dumps(receipt))
    before = {p: p.read_bytes() for p in setup[2].rglob("*") if p.is_file()}
    calls = list(setup[3]["calls"])

    with pytest.raises(ValueError, match="Review"):
        review_job(setup[2], review)

    assert {p: p.read_bytes() for p in setup[2].rglob("*") if p.is_file()} == before
    assert setup[3]["calls"] == calls


def test_replacing_review_retains_history_without_calls(setup, tmp_path):
    launch(setup)
    job = read_record(setup[2] / "job.json")
    chosen = job["pages"][0]["attempts"][0]
    receipt = {
        "schema_version": "0.1",
        "source_sha256": job["source"]["sha256"],
        "decisions": [
            dict(
                page_id=chosen["page_id"],
                page_number=1,
                disposition="reviewed_text",
                selected_attempt=chosen["attempt_id"],
                output_sha256=chosen["raw_sha256"],
                reason="Checked against source",
                reviewer="Synthetic reviewer",
                reviewed_at="2026-09-11T18:00:00Z",
            )
        ],
    }
    review = tmp_path / "decisions.json"
    review.write_text(json.dumps(receipt))
    review_job(setup[2], review)
    receipt["decisions"][0]["reason"] = "Rechecked source and notes"
    review.write_text(json.dumps(receipt))
    review_job(setup[2], review)
    review_job(setup[2], review)
    page = read_record(setup[2] / "job.json")["pages"][0]
    assert len(page["review_history"]) == 2
    assert page["review"] == page["review_history"][-1]
    assert len(setup[3]["calls"]) == 7
    assert verify_job(setup[2])["status"] == "pass"


def test_image_configuration_cannot_silently_skip_disabled_ocr(setup):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["local_ocr"] = None
    setup[1].write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="local_ocr"):
        launch(setup)
    assert not setup[2].exists()


def test_native_non_token_usage_does_not_block_known_image_token_budget(setup, monkeypatch):
    from dataclasses import replace

    original = StageAdapter.extract

    def tokens(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        return replace(
            result, usage={**result.usage, "tokens": 10 if self.stage == "image" else None}
        )

    monkeypatch.setattr(StageAdapter, "extract", tokens)
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_tokens"] = 100
    setup[1].write_text(yaml.safe_dump(data))
    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["usage"]["image_calls"] == 2
    assert job["usage"]["tokens"] == 20
    assert job["usage"]["tokens_known"] is False
    assert job["usage"]["paid_tokens_known"] is True


def test_review_during_interruption_cannot_execute_an_obsolete_pending_plan(
    setup, monkeypatch, tmp_path
):
    def stop(**kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(runner, "run", stop)
        with pytest.raises(KeyboardInterrupt):
            launch(setup)
    receipt = {
        "schema_version": "0.1",
        "source_sha256": file_digest(setup[0]),
        "decisions": [
            dict(
                page_id="doc_0001_page_0001",
                page_number=1,
                disposition="source_defect",
                selected_attempt=None,
                output_sha256=None,
                reviewer="Synthetic reviewer",
                reason="Missing source strokes",
                reviewed_at="2026-09-11T18:00:00Z",
            )
        ],
    }
    review = tmp_path / "review.json"
    review.write_text(json.dumps(receipt))
    assert review_job(setup[2], review)["status"] == "halted"
    assert resume_job(setup[2])["status"] == "halted"
    assert setup[3]["calls"] == []


@pytest.mark.parametrize("limit,value", [("max_tokens", 10), ("max_cost_usd", 1.0)])
def test_reaching_exact_budget_cap_stops_before_next_local_request(
    setup, monkeypatch, limit, value
):
    from dataclasses import replace

    original = StageAdapter.extract

    def billed(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        return replace(result, usage={**result.usage, "cost_usd": 1.0})

    monkeypatch.setattr(StageAdapter, "extract", billed)
    config = yaml.safe_load(setup[1].read_text())
    config["processing"]["limits"][limit] = value
    setup[1].write_text(yaml.safe_dump(config))
    paused = launch(setup)
    assert paused["status"] == "paused_budget"
    assert read_record(setup[2] / "job.json")["halt_reason"] == f"budget:{limit}"
    assert setup[3]["calls"] == [("local_text", 1)]
    assert verify_job(setup[2])["status"] == "pass"
    done = resume_job(setup[2], raise_limits={limit: value * 10})
    assert done["status"] == "completed"
    assert setup[3]["calls"][:3] == [("local_text", 1), ("local_text", 2), ("local_text", 3)]
    assert verify_job(setup[2])["status"] == "pass"


def test_refresh_checks_shared_source_once_for_all_child_runs(setup, monkeypatch):
    from pageledger.processing import _refresh

    launch(setup)
    job = read_record(setup[2] / "job.json")
    original = Path.open
    reads = []

    def counted(path, *args, **kwargs):
        if path == setup[0]:
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    _refresh(job, setup[2])
    assert len(reads) == 1
    # Verification checks the source once, outside the rebuild, and only reports on it.
    reads.clear()
    _refresh(job, setup[2], materialize=False)
    assert reads == []


@pytest.mark.parametrize("completed", [False, True])
def test_resume_rejects_child_using_a_different_config(setup, monkeypatch, tmp_path, completed):
    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(runner, "run", stop)
        with pytest.raises(KeyboardInterrupt):
            launch(setup)
    job = read_record(setup[2] / "job.json")
    stage = job["stages"][0]
    alternate = tmp_path / "alternate.yml"
    config = yaml.safe_load((setup[2] / stage["config_path"]).read_text())
    config["run"]["adapter"] = "alternate_engine"
    alternate.write_text(yaml.safe_dump(config))
    kwargs = dict(
        inputs=[setup[0]],
        config_path=alternate,
        out_dir=setup[2] / stage["run_path"],
        dry_run=False,
        pages=",".join(map(str, stage["pages"])),
        resumable=True,
    )
    if completed:
        runner.run(**kwargs)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(Checkpoint, "extract", stop)
            with pytest.raises(KeyboardInterrupt):
                runner.run(**kwargs)
    before = list(setup[3]["calls"])
    with pytest.raises(ValueError, match="configuration"):
        resume_job(setup[2])
    assert setup[3]["calls"] == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("budget", {"max_pages": 1}),
        ("pricing", {"cost_per_page": 5}),
        ("grading", {"review_below_grade": "C"}),
        ("rerun_if", [{"grade_below": "C"}]),
        ("quarantine_if", [{"grade_below": "D"}]),
        ("adapter_options", {"dpi": 400}),
        ("max_rerun_depth", 2),
        ("max_consecutive_failures", 3),
    ],
)
def test_process_rejects_run_controls_it_would_ignore(setup, key, value):
    data = yaml.safe_load(setup[1].read_text())
    data["run"][key] = value
    setup[1].write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match=rf"process does not use run\.{key}"):
        launch(setup)
    assert not setup[2].exists()


def test_process_warns_about_redundant_run_adapter_and_taxonomy(setup):
    result = launch(setup)
    assert result["status"] == "completed"
    warnings = result["config_warnings"]
    assert any("run.adapter is ignored by process" in w for w in warnings)
    assert any("taxonomy is ignored by process" in w for w in warnings)


def test_process_without_run_section_has_no_config_warnings(setup):
    data = yaml.safe_load(setup[1].read_text())
    del data["run"]
    del data["taxonomy"]
    setup[1].write_text(yaml.safe_dump(data))
    result = launch(setup)
    assert result["status"] == "completed"
    assert "config_warnings" not in result


def test_interrupted_builtin_local_stage_retries_only_unfinished_pages(setup, monkeypatch):
    original = StageAdapter.extract
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["local_text"]["adapter"] = "text"
    setup[1].write_text(yaml.safe_dump(data))
    stopped = []

    def interrupt(self, source, **kwargs):
        if self.stage == "text" and kwargs["page_number"] == 2 and not stopped:
            stopped.append(True)
            raise KeyboardInterrupt
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", interrupt)
    with pytest.raises(KeyboardInterrupt):
        launch(setup)
    assert resume_job(setup[2])["status"] == "completed"
    assert setup[3]["calls"].count(("text", 1)) == 1
    assert setup[3]["calls"].count(("text", 2)) == 1
    job = read_record(setup[2] / "job.json")
    assert any(a["outcome"] == "outcome_unknown" for a in job["pages"][1]["attempts"])
    assert any("-retry-" in stage["stage_id"] for stage in job["stages"])
    assert verify_job(setup[2])["status"] == "pass"


@pytest.mark.parametrize(
    "status",
    [402, None],  # None: a subscription reader reports a usage limit without an HTTP status
)
def test_optional_quota_failure_holds_page_and_continues_other_pages(setup, monkeypatch, status):
    from pageledger.adapters import AdapterFailure

    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["second_opinion"] = {"adapter": "second_opinion"}
    data["processing"]["limits"]["max_image_pages"] = 10
    setup[1].write_text(yaml.safe_dump(data))
    original = StageAdapter.extract

    def quota(self, source, **kwargs):
        if self.stage == "second_opinion":
            raise AdapterFailure("MODEL_QUOTA", http_status=status)
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", quota)
    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert (
        len([a for p in job["pages"] for a in p["attempts"] if a["stage"] == "second_opinion"]) == 2
    )
    assert job["pages"][1]["disposition"] == "provider_failure"
    assert job["pages"][2]["disposition"] == "provider_failure"
    assert verify_job(setup[2])["status"] == "pass"


def test_local_recovery_is_bounded_and_does_not_retry_custom_adapters(setup, monkeypatch):
    original = StageAdapter.extract
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["local_text"]["adapter"] = "text"
    setup[1].write_text(yaml.safe_dump(data))
    calls = []

    def interrupt(self, source, **kwargs):
        calls.append((self.stage, kwargs["page_number"]))
        if kwargs["page_number"] == 2:
            raise KeyboardInterrupt
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", interrupt)
    with pytest.raises(KeyboardInterrupt):
        launch(setup)
    with pytest.raises(KeyboardInterrupt):
        resume_job(setup[2])
    before = list(calls)
    assert resume_job(setup[2])["status"] == "halted"
    assert calls == before and calls.count(("text", 2)) == 2


def test_uncertain_custom_local_stage_still_requires_reconciliation(setup, monkeypatch):
    original = StageAdapter.extract

    def interrupt(self, source, **kwargs):
        if self.stage == "local_text" and kwargs["page_number"] == 2:
            raise KeyboardInterrupt
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", interrupt)
    with pytest.raises(KeyboardInterrupt):
        launch(setup)
    before = list(setup[3]["calls"])
    assert resume_job(setup[2])["status"] == "halted"
    assert setup[3]["calls"] == before


def _batched(setup, *, pages=4, concurrent=2, count=6, **limits):
    source, config, _, shared = setup
    source.write_text("\f".join([TEXT] * count))
    shared["defective"] = set(range(1, count + 1))
    data = yaml.safe_load(config.read_text())
    data["processing"]["limits"].update(
        {"max_image_pages": count, "max_attempt_pages": 4 * count, **limits}
    )
    if pages:
        data["processing"]["batch"] = {"pages": pages, "concurrent": concurrent}
    config.write_text(yaml.safe_dump(data))


def _readings(root):
    job = read_record(root / "job.json")
    return [
        (page["disposition"], page["selected_attempt"], [a["attempt_id"] for a in page["attempts"]])
        for page in job["pages"]
    ]


def test_a_batch_reads_image_pages_at_once_and_records_what_a_serial_job_does(
    setup, monkeypatch, tmp_path
):
    import threading

    from pageledger import processing

    _batched(setup, pages=4, concurrent=3)
    original = StageAdapter.extract
    lock, active, peak = threading.Lock(), [0], [0]
    three_at_once = threading.Event()

    def slow(self, *args, **kwargs):
        if self.stage == "image":
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                if active[0] == 3:
                    three_at_once.set()
            # Hold each read until three overlap, so a slow machine still shows the batch's width.
            three_at_once.wait(timeout=2)
            with lock:
                active[0] -= 1
        return original(self, *args, **kwargs)

    refreshes = []
    refresh = processing._refresh
    monkeypatch.setattr(StageAdapter, "extract", slow)
    monkeypatch.setattr(
        processing, "_refresh", lambda *a, **k: (refreshes.append(1), refresh(*a, **k))[1]
    )
    assert launch(setup)["status"] == "completed"
    assert peak[0] == 3
    assert verify_job(setup[2])["status"] == "pass"
    batched, batched_refreshes = _readings(setup[2]), len(refreshes)

    data = yaml.safe_load(setup[1].read_text())
    del data["processing"]["batch"]
    setup[1].write_text(yaml.safe_dump(data))
    refreshes.clear()
    serial = tmp_path / "serial"
    process(source=setup[0], config_path=setup[1], out_dir=serial)
    assert _readings(serial) == batched
    # local_text in one child, then six local_ocr and six image pages in batches of four
    assert batched_refreshes < len(refreshes)


def _failing_image(monkeypatch, fails):
    from pageledger.adapters import AdapterFailure

    original = StageAdapter.extract

    def flaky(self, source, **kwargs):
        if self.stage == "image" and fails.get(kwargs["page_number"]):
            fails[kwargs["page_number"]] -= 1
            raise AdapterFailure(fails.get("code", "MODEL_TIMEOUT"))
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", flaky)


@pytest.mark.parametrize(
    "code", ["MODEL_CONTENT_FILTERED", "MODEL_RECITATION", "MODEL_OUTPUT_TRUNCATED"]
)
def test_a_page_the_image_reader_refuses_or_cuts_off_is_held_and_the_job_goes_on(
    setup, monkeypatch, code
):
    # One refused or cut-off page must not leave the rest of a volume unread. It is not
    # asked again: the same request buys the same answer, or the same toss of a coin.
    _failing_image(monkeypatch, {2: 1, "code": code})
    assert launch(setup)["status"] == "completed"
    pages = read_record(setup[2] / "job.json")["pages"]
    images = {
        page["page_number"]: [a["outcome"] for a in page["attempts"] if a["stage"] == "image"]
        for page in pages
    }
    assert images == {1: [], 2: ["failed"], 3: ["completed"]}
    assert pages[1]["disposition"] == "provider_failure"
    assert pages[1]["next_action"] == "review"
    assert verify_job(setup[2])["status"] == "pass"


def test_a_timed_out_image_page_is_read_again_once(setup, monkeypatch):
    # The retry is one more image request; the pages after it in its batch are still read.
    _batched(setup, max_image_pages=7)
    _failing_image(monkeypatch, {2: 1})
    assert launch(setup)["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][1]
    assert [a["outcome"] for a in page["attempts"] if a["stage"] == "image"] == [
        "failed",
        "completed",
    ]
    assert page["attempts"][-1]["attempt_id"] == "image-0002-retry-1:doc_0001_page_0002"
    assert all(
        any(a["stage"] == "image" and a["outcome"] == "completed" for a in page["attempts"])
        for page in read_record(setup[2] / "job.json")["pages"]
    )
    assert verify_job(setup[2])["status"] == "pass"


def test_an_image_page_that_fails_twice_is_held_and_the_job_goes_on(setup, monkeypatch):
    # the retry is a request like any other and counts against the image budget
    _batched(setup, pages=None, max_image_pages=7)
    _failing_image(monkeypatch, {2: 2})
    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert job["pages"][1]["disposition"] == "provider_failure"
    assert job["pages"][1]["next_action"] == "review"
    assert all(
        any(a["stage"] == "image" and a["outcome"] == "completed" for a in page["attempts"])
        for page in job["pages"]
        if page["page_number"] != 2
    )
    assert verify_job(setup[2])["status"] == "pass"


def test_a_retry_stopped_by_the_image_budget_is_owed_after_a_raise(setup, monkeypatch):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_image_pages"] = 1
    setup[1].write_text(yaml.safe_dump(data))
    _failing_image(monkeypatch, {2: 1})

    assert launch(setup)["status"] == "paused_budget"
    assert read_record(setup[2] / "job.json")["halt_reason"] == "budget:max_image_pages"

    # The raise pays for the retry first; the next page waits for another raise.
    assert resume_job(setup[2], raise_limits={"max_image_pages": 2})["status"] == "paused_budget"
    assert resume_job(setup[2], raise_limits={"max_image_pages": 4})["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    images = {
        page["page_number"]: [a["outcome"] for a in page["attempts"] if a["stage"] == "image"]
        for page in job["pages"]
    }
    assert images == {1: [], 2: ["failed", "completed"], 3: ["completed"]}
    assert job["usage"]["image_calls"] == 3
    assert job["pages"][1]["disposition"] != "provider_failure"
    # Resuming a finished job buys nothing more.
    calls = list(setup[3]["calls"])
    resume_job(setup[2])
    assert setup[3]["calls"] == calls
    assert verify_job(setup[2])["status"] == "pass"


def test_a_zero_image_budget_reads_the_cheaper_rungs_then_pauses_before_any_image_call(setup):
    # One machine reads the literal rungs; another, which can reach the image reader,
    # resumes the job in the same folder with a raised limit.
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_image_pages"] = 0
    setup[1].write_text(yaml.safe_dump(data))

    assert launch(setup)["status"] == "paused_budget"
    job = read_record(setup[2] / "job.json")
    assert job["halt_reason"] == "budget:max_image_pages"
    assert job["usage"]["image_calls"] == 0
    assert [c for c in setup[3]["calls"] if c[0] == "image"] == []
    assert ("local_ocr", 2) in setup[3]["calls"] and ("local_ocr", 3) in setup[3]["calls"]
    assert verify_job(setup[2])["status"] == "pass"

    assert resume_job(setup[2], raise_limits={"max_image_pages": 2})["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    assert [c for c in setup[3]["calls"] if c[0] == "image"] == [("image", 2), ("image", 3)]
    raised = [(h["limit"], h["previous"], h["value"]) for h in job["limits_history"]]
    assert raised == [("max_image_pages", 0, 2)]
    assert verify_job(setup[2])["status"] == "pass"


def test_a_page_reviewed_during_the_pause_is_not_retried(setup, monkeypatch, tmp_path):
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["limits"]["max_image_pages"] = 1
    setup[1].write_text(yaml.safe_dump(data))
    _failing_image(monkeypatch, {2: 1})
    assert launch(setup)["status"] == "paused_budget"
    page = read_record(setup[2] / "job.json")["pages"][1]
    ocr = next(a for a in page["attempts"] if a["stage"] == "local_ocr")
    receipt = tmp_path / "review.json"
    decision = {
        "page_id": page["page_id"],
        "page_number": 2,
        "disposition": "reviewed_text",
        "selected_attempt": ocr["attempt_id"],
        "output_sha256": ocr["raw_sha256"],
        "reviewer": "person:reader",
        "reason": "Read against the page",
        "reviewed_at": "2026-11-10T12:00:00Z",
    }
    receipt.write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "source_sha256": page["source_sha256"],
                "decisions": [decision],
            }
        )
    )
    review_job(setup[2], receipt)

    assert resume_job(setup[2], raise_limits={"max_image_pages": 4})["status"] == "completed"
    # The failed request raised before it was counted here; only page 3 is read.
    images = [c for c in setup[3]["calls"] if c[0] == "image"]
    assert [number for _, number in images] == [3]
    assert read_record(setup[2] / "job.json")["usage"]["image_calls"] == 2
    assert verify_job(setup[2])["status"] == "pass"


def test_an_image_quota_failure_still_halts_the_job(setup, monkeypatch):
    _batched(setup)
    _failing_image(monkeypatch, {2: 1, "code": "MODEL_QUOTA"})
    result = launch(setup)
    assert result["status"] == "halted"
    assert read_record(setup[2] / "job.json")["halt_reason"].startswith(
        "attempt_stopped:image-0002:"
    )
    assert verify_job(setup[2])["status"] == "pass"


def test_an_image_auth_failure_halts_the_job_and_resume_finishes_it(setup, monkeypatch):
    _batched(setup)
    _failing_image(monkeypatch, {2: 1, "code": "MODEL_AUTH"})
    result = launch(setup)
    assert result["status"] == "halted"
    halted_job = read_record(setup[2] / "job.json")
    assert halted_job["halt_reason"].startswith("attempt_stopped:image-0002:")
    assert "pageledger resume" in halted_job["next_action"]
    assert verify_job(setup[2])["status"] == "pass"

    resumed = resume_job(setup[2])
    assert resumed["status"] == "completed"
    final_job = read_record(setup[2] / "job.json")
    page2 = next(p for p in final_job["pages"] if p["page_number"] == 2)
    page3 = next(p for p in final_job["pages"] if p["page_number"] == 3)
    assert [a["outcome"] for a in page2["attempts"] if a["stage"] == "image"] == [
        "failed",
        "completed",
    ]
    assert [a["outcome"] for a in page3["attempts"] if a["stage"] == "image"] == ["completed"]
    assert verify_job(setup[2])["status"] == "pass"


def test_a_token_limit_keeps_pages_one_at_a_time(setup):
    from pageledger.processing import _batching

    _batched(setup, max_tokens=10_000)
    launch(setup)
    job = read_record(setup[2] / "job.json")
    assert job["policy"]["batch"] == {"pages": 4, "concurrent": 2}
    assert _batching(job, "image") == (1, 1)


@pytest.mark.parametrize(
    "batch",
    [{"pages": 0, "concurrent": 1}, {"pages": 2, "concurrent": 3}, {"pages": 2}, [2, 1]],
)
def test_a_bad_batch_is_refused(batch):
    from pageledger.processing_config import processing_config

    with pytest.raises(ValueError, match="processing.batch"):
        processing_config(
            {"processing": {"local_text": {"adapter": "text"}, "batch": batch}}, pdf=False
        )


def _with_second_opinion(setup, monkeypatch, code, fails):
    from pageledger.adapters import AdapterFailure

    # Every page is read, and the retry is one more attempt on top.
    _batched(setup, max_image_pages=20, max_attempt_pages=30)
    data = yaml.safe_load(setup[1].read_text())
    data["processing"]["second_opinion"] = {"adapter": "second_opinion"}
    setup[1].write_text(yaml.safe_dump(data))
    original = StageAdapter.extract

    def failing(self, source, **kwargs):
        if self.stage == "second_opinion" and fails.get(kwargs["page_number"]):
            fails[kwargs["page_number"]] -= 1
            raise AdapterFailure(code)
        return original(self, source, **kwargs)

    monkeypatch.setattr(StageAdapter, "extract", failing)


def test_a_truncated_second_opinion_holds_its_page_and_the_job_goes_on(setup, monkeypatch):
    _with_second_opinion(setup, monkeypatch, "MODEL_OUTPUT_TRUNCATED", {2: 1})
    assert launch(setup)["status"] == "completed"
    job = read_record(setup[2] / "job.json")
    page = job["pages"][1]
    assert page["disposition"] == "provider_failure"
    assert page["attempts"][-1]["attempt_id"] == "second_opinion-0002:doc_0001_page_0002"
    later = [
        a
        for p in job["pages"]
        if p["page_number"] > 2
        for a in p["attempts"]
        if a["stage"] == "second_opinion"
    ]
    assert later and all(a["outcome"] == "completed" for a in later)
    assert verify_job(setup[2])["status"] == "pass"


def test_a_timed_out_second_opinion_is_asked_again_once(setup, monkeypatch):
    _with_second_opinion(setup, monkeypatch, "MODEL_TIMEOUT", {2: 1})
    assert launch(setup)["status"] == "completed"
    page = read_record(setup[2] / "job.json")["pages"][1]
    assert [a["outcome"] for a in page["attempts"] if a["stage"] == "second_opinion"] == [
        "failed",
        "completed",
    ]
    assert verify_job(setup[2])["status"] == "pass"
