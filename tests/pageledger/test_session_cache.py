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
