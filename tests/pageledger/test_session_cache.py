"""Regression tests for scoped per-execution SessionCache and incremental refresh."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pageledger._session_cache import current_session_cache, session_cache


def test_session_cache_closes_pdf_reader_handles_on_exit(tmp_path: Path) -> None:
    sample = tmp_path / "dummy.pdf"
    sample.write_bytes(b"%PDF-1.4")
    opened_handles = []

    def fake_opener(handle):
        opened_handles.append(handle)
        return ("reader", id(handle))

    with session_cache() as cache:
        r1 = cache.pdf_reader(sample, fake_opener)
        r2 = cache.pdf_reader(sample, fake_opener)
        assert r1 == r2
        assert len(opened_handles) == 1
        assert not opened_handles[0].closed
    assert opened_handles[0].closed


def test_session_cache_is_scoped_and_clears_on_exit(tmp_path: Path) -> None:
    sample = tmp_path / "doc.txt"
    sample.write_text("alpha", encoding="utf-8")

    assert current_session_cache() is None
    with session_cache() as cache:
        assert current_session_cache() is cache
        d1 = cache.file_sha256(sample)
        assert cache.file_sha256(sample) == d1
    assert current_session_cache() is None


def test_session_cache_detects_mid_session_file_mutation(tmp_path: Path) -> None:
    sample = tmp_path / "doc.txt"
    sample.write_text("original-bytes", encoding="utf-8")

    with session_cache() as cache:
        before = cache.file_sha256(sample)
        # Mutate contents (even with identical byte length) and bump mtime_ns.
        sample.write_text("tampered-bytes", encoding="utf-8")
        st = sample.stat()
        os.utime(sample, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        after = cache.file_sha256(sample)
        assert after != before


def test_session_cache_detects_mid_session_image_folder_mutation(tmp_path: Path) -> None:
    folder = tmp_path / "scans"
    folder.mkdir()
    img = folder / "0001.png"
    img.write_bytes(b"first")
    reads = 0

    def reader(p: Path) -> tuple[str, int]:
        nonlocal reads
        reads += 1
        return (p.name, len(list(p.iterdir())))

    with session_cache() as cache:
        assert cache.image_source(folder, reader) == ("scans", 1)
        assert cache.image_source(folder, reader) == ("scans", 1)
        assert reads == 1
        # Adding a file invalidates the directory stat signature immediately.
        (folder / "0002.png").write_bytes(b"second")
        assert cache.image_source(folder, reader) == ("scans", 2)
        assert reads == 2


def test_session_cache_invalidates_verified_stage_on_artifact_tamper(tmp_path: Path) -> None:
    child = tmp_path / "attempts" / "local_ocr-0001"
    (child / ".checkpoint" / "pages").mkdir(parents=True)
    (child / "raw").mkdir()
    (child / "normalized").mkdir()
    manifest = child / "manifest.json"
    checkpoint = child / "checkpoint.json"
    manifest.write_text("{}", encoding="utf-8")
    checkpoint.write_text("{}", encoding="utf-8")

    with session_cache() as cache:
        attempts = [
            {"attempt_id": "local_ocr-0001:doc_0001_page_0001", "page_id": "doc_0001_page_0001"}
        ]
        cache.put_verified_stage("local_ocr-0001", child, "cfg-sha", attempts)
        hit = cache.get_verified_stage("local_ocr-0001", child, "cfg-sha")
        assert hit == attempts
        # Returned copies must not alias the cached record.
        assert hit is not None
        hit[0]["attempt_id"] = "mutated"
        assert cache.get_verified_stage("local_ocr-0001", child, "cfg-sha") == attempts
        # Changing manifest invalidates the stage cache immediately.
        manifest.write_text('{"tampered": true}', encoding="utf-8")
        st = manifest.stat()
        os.utime(manifest, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert cache.get_verified_stage("local_ocr-0001", child, "cfg-sha") is None


@pytest.mark.parametrize("same_config", [True, False])
def test_session_cache_verified_stage_checks_config_sha256(
    tmp_path: Path, same_config: bool
) -> None:
    child = tmp_path / "attempts" / "stage-1"
    (child / ".checkpoint" / "pages").mkdir(parents=True)
    (child / "raw").mkdir()
    (child / "normalized").mkdir()
    (child / "manifest.json").write_text("{}", encoding="utf-8")
    (child / "checkpoint.json").write_text("{}", encoding="utf-8")

    with session_cache() as cache:
        attempts = [{"attempt_id": "stage-1:doc_0001_page_0001", "page_id": "doc_0001_page_0001"}]
        cache.put_verified_stage("stage-1", child, "sha-a", attempts)
        got = cache.get_verified_stage("stage-1", child, "sha-a" if same_config else "sha-b")
        assert (got is not None) is same_config


from test_image_evidence import image_descriptor  # noqa: E402

from pageledger.adapters import ExtractionResult, TextAdapter  # noqa: E402


class _BudgetBlankTextAdapter(TextAdapter):
    name = "blank_text"
    capabilities = ("local",)

    def extract(self, _source, *, page_id, page_number, action, prompt=None):
        return ExtractionResult("", "text", None, "stub-text", [], {"pages": 1})


class _BudgetMeteredImageAdapter(TextAdapter):
    name = "metered_image"
    capabilities = ("generative", "page_image")
    tokens_per_page = 10
    cost_per_page = 0.01

    def __init__(self, evidence_dir: str | None) -> None:
        self.evidence_dir = evidence_dir

    def extract(self, _source, *, page_id, page_number, action, prompt=None):
        assert self.evidence_dir is not None
        evidence = image_descriptor(
            Path(self.evidence_dir).parent, _source, page_number, prompt or ""
        )
        return ExtractionResult(
            f"Read page {page_number}",
            "text",
            None,
            "gemini-test-returned",
            [],
            {"pages": 1, "tokens": self.tokens_per_page, "cost_usd": self.cost_per_page},
            input_evidence=evidence,
        )


@pytest.mark.parametrize("limit_key,limit_val", [("max_tokens", 10_000), ("max_cost_usd", 100.0)])
def test_budget_limited_batch_avoids_quadratic_refresh_and_report_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_key: str, limit_val: int | float
) -> None:
    import yaml

    from pageledger import document_report, processing
    from pageledger.checkpoint import read_record
    from pageledger.processing import _batching, process, verify_job

    total_pages = 12
    source = tmp_path / "doc.txt"
    source.write_text(
        "\f".join(f"Page {i} text" for i in range(1, total_pages + 1)), encoding="utf-8"
    )

    def _load(name: str, options=None):
        if name == "blank_text":
            return _BudgetBlankTextAdapter()
        if name == "metered_image":
            adapter = _BudgetMeteredImageAdapter((options or {}).get("evidence_dir"))
            adapter.tokens_per_page = 10
            adapter.cost_per_page = 0.01
            return adapter
        raise AssertionError(f"Unexpected adapter {name}")

    monkeypatch.setattr("pageledger.runner.load_adapter", _load)

    cfg = tmp_path / "config.yml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
                "processing": {
                    "local_text": {"adapter": "blank_text"},
                    "local_ocr": {"adapter": "blank_text"},
                    "image": {"adapter": "metered_image"},
                    "batch": {"pages": 4, "concurrent": 2},
                    "limits": {
                        "max_image_pages": total_pages,
                        "max_attempt_pages": total_pages * 4,
                        limit_key: limit_val,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    counts = {"report": 0, "assessed_pages": 0}
    orig_report = document_report.write_document_report
    orig_assess_pages = processing._assess_pages

    def _count_report(*a, **kw):
        counts["report"] += 1
        return orig_report(*a, **kw)

    def _count_assess_pages(job, root, target_pages, **kw):
        pages_list = list(target_pages)
        counts["assessed_pages"] += len(pages_list)
        return orig_assess_pages(job, root, pages_list, **kw)

    monkeypatch.setattr(document_report, "write_document_report", _count_report)
    monkeypatch.setattr(processing, "_assess_pages", _count_assess_pages)

    out_dir = tmp_path / "job"
    res = process(source=source, config_path=cfg, out_dir=out_dir)
    assert res["status"] == "completed"
    job = read_record(out_dir / "job.json")
    assert _batching(job, "image") == (1, 1)
    # Across 3 stages with 12 pages published every 4 pages -> far fewer than per-page rebuilds.
    assert counts["report"] <= 10, f"Expected batched publish cadence, got {counts['report']}"
    # Linear O(N) page assessments (2 initial full refreshes + 3 stages * N pages + 1 final full verification) instead of O(N^2).
    assert counts["assessed_pages"] <= total_pages * 6, (
        f"Expected O(N) page assessments, got {counts['assessed_pages']}"
    )
    assert verify_job(out_dir)["status"] == "pass"


def test_budget_limited_batch_still_pauses_at_exact_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from pageledger.checkpoint import read_record
    from pageledger.processing import process, resume_job, verify_job

    source = tmp_path / "doc.txt"
    source.write_text("\f".join(f"Page {i} text" for i in range(1, 7)), encoding="utf-8")

    def _load(name: str, options=None):
        if name == "blank_text":
            return _BudgetBlankTextAdapter()
        if name == "metered_image":
            adapter = _BudgetMeteredImageAdapter((options or {}).get("evidence_dir"))
            adapter.tokens_per_page = 25
            adapter.cost_per_page = 0.10
            return adapter
        raise AssertionError(f"Unexpected adapter {name}")

    monkeypatch.setattr("pageledger.runner.load_adapter", _load)

    cfg = tmp_path / "config.yml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
                "processing": {
                    "local_text": {"adapter": "blank_text"},
                    "local_ocr": {"adapter": "blank_text"},
                    "image": {"adapter": "metered_image"},
                    "batch": {"pages": 4, "concurrent": 2},
                    "limits": {
                        "max_image_pages": 6,
                        "max_attempt_pages": 30,
                        "max_tokens": 50,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "job"
    paused = process(source=source, config_path=cfg, out_dir=out_dir)
    assert paused["status"] == "paused_budget"
    job = read_record(out_dir / "job.json")
    assert job["halt_reason"] == "budget:max_tokens"
    assert job["usage"]["image_calls"] == 2
    assert job["usage"]["tokens"] == 50
    assert verify_job(out_dir)["status"] == "pass"

    resumed = resume_job(out_dir, raise_limits={"max_tokens": 500})
    assert resumed["status"] == "completed"
    assert read_record(out_dir / "job.json")["usage"]["image_calls"] == 6
    assert verify_job(out_dir)["status"] == "pass"


def test_budget_limited_batch_scales_linearly_across_page_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from pageledger import document_report, processing_policy
    from pageledger.processing import process, verify_job

    def _run_for(page_count: int) -> dict[str, int]:
        run_root = tmp_path / f"n-{page_count}"
        run_root.mkdir()
        source = run_root / "doc.txt"
        source.write_text(
            "\f".join(f"Page {i} text" for i in range(1, page_count + 1)), encoding="utf-8"
        )

        def _load(name: str, options=None):
            if name == "blank_text":
                return _BudgetBlankTextAdapter()
            if name == "metered_image":
                adapter = _BudgetMeteredImageAdapter((options or {}).get("evidence_dir"))
                adapter.tokens_per_page = 10
                adapter.cost_per_page = 0.01
                return adapter
            raise AssertionError(f"Unexpected adapter {name}")

        cfg = run_root / "config.yml"
        cfg.write_text(
            yaml.safe_dump(
                {
                    "schema_version": "0.1",
                    "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
                    "processing": {
                        "local_text": {"adapter": "blank_text"},
                        "local_ocr": {"adapter": "blank_text"},
                        "image": {"adapter": "metered_image"},
                        "batch": {"pages": 4, "concurrent": 2},
                        "limits": {
                            "max_image_pages": page_count,
                            "max_attempt_pages": page_count * 4,
                            "max_tokens": 100_000,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        counts = {"report": 0, "assess_page": 0}
        orig_report = document_report.write_document_report
        orig_assess = processing_policy.assess_page

        def _count_report(*a, **kw):
            counts["report"] += 1
            return orig_report(*a, **kw)

        def _count_assess(*a, **kw):
            counts["assess_page"] += 1
            return orig_assess(*a, **kw)

        with monkeypatch.context() as mp:
            mp.setattr("pageledger.runner.load_adapter", _load)
            mp.setattr(document_report, "write_document_report", _count_report)
            mp.setattr(processing_policy, "assess_page", _count_assess)
            out_dir = run_root / "job"
            res = process(source=source, config_path=cfg, out_dir=out_dir)
            assert res["status"] == "completed"
            assert verify_job(out_dir)["status"] == "pass"
        return counts

    counts_8 = _run_for(8)
    counts_16 = _run_for(16)
    # Exact 2.0x linear scaling on assess_page (O(N^2) would be ~3.8x).
    assert counts_16["assess_page"] == counts_8["assess_page"] * 2, (
        f"Expected exact 2x linear assess_page scaling, got {counts_8} -> {counts_16}"
    )
    # Batched publish cadence scales at most linearly (ceiling effects allowed).
    assert counts_16["report"] <= counts_8["report"] * 2, (
        f"Expected <= 2x report rebuild scaling, got {counts_8} -> {counts_16}"
    )


def test_session_cache_invalidates_verified_stage_on_evidence_tamper(tmp_path: Path) -> None:
    child = tmp_path / "attempts" / "image-0001"
    (child / ".checkpoint" / "pages").mkdir(parents=True)
    (child / "raw").mkdir()
    (child / "normalized").mkdir()
    (child / "evidence").mkdir()
    (child / "manifest.json").write_text("{}", encoding="utf-8")
    (child / "checkpoint.json").write_text("{}", encoding="utf-8")
    img = child / "evidence" / "doc_0001_page_0001.jpg"
    img.write_bytes(b"original-jpeg")

    with session_cache() as cache:
        attempts = [
            {"attempt_id": "image-0001:doc_0001_page_0001", "page_id": "doc_0001_page_0001"}
        ]
        cache.put_verified_stage("image-0001", child, "cfg-sha", attempts)
        assert cache.get_verified_stage("image-0001", child, "cfg-sha") == attempts
        img.write_bytes(b"tampered-jpeg")
        st = img.stat()
        os.utime(img, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert cache.get_verified_stage("image-0001", child, "cfg-sha") is None


@pytest.mark.parametrize("pause_on_budget", [False, True])
def test_incremental_refresh_rejects_earlier_stage_tamper_before_terminal_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause_on_budget: bool
) -> None:
    import yaml

    from pageledger.checkpoint import read_record
    from pageledger.processing import process

    source = tmp_path / "doc.txt"
    source.write_text("\f".join(f"Page {i} text" for i in range(1, 5)), encoding="utf-8")
    out_dir = tmp_path / "job"
    tampered = {"done": False}

    class _TamperingImageAdapter(_BudgetMeteredImageAdapter):
        def extract(self, _source, *, page_id, page_number, action, prompt=None):
            if not tampered["done"] and page_number == 2:
                # Tamper an earlier completed image stage's retained evidence JPEG mid-run:
                # incremental refresh only verifies the new stage, and report publishing does
                # not re-hash earlier evidence images, so only final full verification catches it.
                first_evidence = next(
                    (out_dir / "attempts" / "image-0001" / "evidence").glob("*.jpg")
                )
                first_evidence.write_bytes(b"TAMPERED EVIDENCE BYTES")
                tampered["done"] = True
            return super().extract(
                _source, page_id=page_id, page_number=page_number, action=action, prompt=prompt
            )

    def _load(name: str, options=None):
        if name == "blank_text":
            return _BudgetBlankTextAdapter()
        if name == "metered_image":
            adapter = _TamperingImageAdapter((options or {}).get("evidence_dir"))
            adapter.tokens_per_page = 25
            adapter.cost_per_page = 0.01
            return adapter
        raise AssertionError(f"Unexpected adapter {name}")

    monkeypatch.setattr("pageledger.runner.load_adapter", _load)

    cfg = tmp_path / "config.yml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
                "processing": {
                    "local_text": {"adapter": "blank_text"},
                    "local_ocr": {"adapter": "blank_text"},
                    "image": {"adapter": "metered_image"},
                    "batch": {"pages": 4, "concurrent": 2},
                    "limits": {
                        "max_image_pages": 4,
                        "max_attempt_pages": 20,
                        "max_tokens": 50 if pause_on_budget else 500,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Child run verification failed|evidence|SHA-256"):
        process(source=source, config_path=cfg, out_dir=out_dir)
    assert tampered["done"]
    job = read_record(out_dir / "job.json")
    assert job["status"] not in {"completed", "paused_budget"}


@pytest.mark.parametrize(
    "rel_path",
    [
        "provenance.jsonl",
        "quality.jsonl",
        "run.log",
        "cost.json",
        "route-map.yml",
        "audit.md",
        "rerun-manifest.yml",
        "evidence/tiles/doc_0001_page_0001_t01.jpg",
    ],
)
def test_session_cache_invalidates_on_all_manifest_files_and_nested_evidence(
    tmp_path: Path, rel_path: str
) -> None:
    child = tmp_path / "attempts" / "image-0001"
    (child / ".checkpoint" / "pages").mkdir(parents=True)
    (child / "raw").mkdir()
    (child / "normalized").mkdir()
    (child / "manifest.json").write_text("{}", encoding="utf-8")
    (child / "checkpoint.json").write_text("{}", encoding="utf-8")
    target = child / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"original-bytes")

    with session_cache() as cache:
        attempts = [
            {"attempt_id": "image-0001:doc_0001_page_0001", "page_id": "doc_0001_page_0001"}
        ]
        cache.put_verified_stage("image-0001", child, "cfg-sha", attempts)
        assert cache.get_verified_stage("image-0001", child, "cfg-sha") == attempts
        target.write_bytes(b"tampered-bytes")
        st = target.stat()
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert cache.get_verified_stage("image-0001", child, "cfg-sha") is None


def test_retry_budget_pause_catches_earlier_stage_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from pageledger.adapters import AdapterFailure
    from pageledger.checkpoint import read_record
    from pageledger.processing import process

    source = tmp_path / "doc.txt"
    source.write_text("\f".join(f"Page {i} text" for i in range(1, 3)), encoding="utf-8")
    out_dir = tmp_path / "job"
    tampered = {"done": False}

    class _FailAndTamperImageAdapter(_BudgetMeteredImageAdapter):
        def extract(self, _source, *, page_id, page_number, action, prompt=None):
            if page_number == 2 and not tampered["done"]:
                # Tamper stage 1's evidence JPEG right before a transient failure triggers
                # _retry -> _stop_for_budget(max_image_pages).
                first_evidence = next(
                    (out_dir / "attempts" / "image-0001" / "evidence").glob("*.jpg")
                )
                first_evidence.write_bytes(b"TAMPERED BEFORE RETRY BUDGET PAUSE")
                tampered["done"] = True
                raise AdapterFailure("MODEL_TIMEOUT")
            return super().extract(
                _source, page_id=page_id, page_number=page_number, action=action, prompt=prompt
            )

    def _load(name: str, options=None):
        if name == "blank_text":
            return _BudgetBlankTextAdapter()
        if name == "metered_image":
            adapter = _FailAndTamperImageAdapter((options or {}).get("evidence_dir"))
            adapter.tokens_per_page = 10
            adapter.cost_per_page = 0.01
            return adapter
        raise AssertionError(f"Unexpected adapter {name}")

    monkeypatch.setattr("pageledger.runner.load_adapter", _load)

    cfg = tmp_path / "config.yml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
                "processing": {
                    "local_text": {"adapter": "blank_text"},
                    "local_ocr": {"adapter": "blank_text"},
                    "image": {"adapter": "metered_image"},
                    "batch": {"pages": 4, "concurrent": 2},
                    "limits": {
                        "max_image_pages": 2,
                        "max_attempt_pages": 20,
                        "max_tokens": 500,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Child run verification failed|evidence|SHA-256"):
        process(source=source, config_path=cfg, out_dir=out_dir)
    assert tampered["done"]
    job = read_record(out_dir / "job.json")
    assert job["status"] not in {"completed", "paused_budget"}


def test_resting_exit_preserves_halted_status_when_uncached_refresh_halts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pageledger import processing

    job: dict = {"status": "processing", "stages": [{"stage_id": "s1"}]}

    def _fake_refresh(j: dict, _root: Path, *, use_cache: bool = True, **_kw) -> None:
        assert use_cache is False
        j["status"] = "halted"
        j["halt_reason"] = "image_evidence_missing"

    monkeypatch.setattr(processing, "_refresh", _fake_refresh)
    assert processing._verify_before_resting_exit(job, tmp_path) is False
    assert job["status"] == "halted"


def test_without_artifact_cache_bypasses_digests_and_stages_but_preserves_source_bytes(
    tmp_path: Path,
) -> None:
    from pageledger._session_cache import without_artifact_cache

    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.4\nbody\n%%EOF\n")
    child = tmp_path / "attempts" / "stage-1"
    (child / ".checkpoint" / "pages").mkdir(parents=True)
    (child / "raw").mkdir()
    (child / "normalized").mkdir()
    manifest = child / "manifest.json"
    manifest.write_text('{"v": 1}', encoding="utf-8")
    (child / "checkpoint.json").write_text("{}", encoding="utf-8")

    with session_cache() as cache:
        data1, sha1 = cache.source_bytes(source, None)
        attempts = [{"attempt_id": "stage-1:doc_0001_page_0001", "page_id": "doc_0001_page_0001"}]
        cache.put_verified_stage("stage-1", child, "cfg-sha", attempts)
        m_sha1 = cache.file_sha256(manifest)
        # Same-size, same-mtime tamper on manifest to prove file_sha256 re-reads real bytes.
        st = manifest.stat()
        manifest.write_text('{"v": 2}', encoding="utf-8")
        os.utime(manifest, ns=(st.st_atime_ns, st.st_mtime_ns))

        with without_artifact_cache():
            assert cache.get_verified_stage("stage-1", child, "cfg-sha") is None
            assert cache.file_sha256(manifest) != m_sha1
            # source_bytes still serves the already-loaded in-memory copy without re-reading disk.
            data2, sha2 = cache.source_bytes(source, sha1)
            assert data2 == data1 and sha2 == sha1
