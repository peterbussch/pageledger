"""Shared fixtures for the PageLedger test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

import pageledger
import pageledger.adapters as adapters_module

_CHECKOUT = Path(__file__).resolve().parents[2]
_IMPORTED = Path(pageledger.__file__).resolve()
if not _IMPORTED.is_relative_to(_CHECKOUT):
    # Another checkout's editable install (e.g. ~/Code/pageledger/.venv run
    # from a worktree) would otherwise be tested silently in place of this one.
    raise pytest.UsageError(
        f"tests in {_CHECKOUT} imported pageledger from {_IMPORTED}; "
        "use this checkout's own environment (uv run) or put it first on PYTHONPATH"
    )


@pytest.fixture(autouse=True)
def _no_host_source_index(monkeypatch):
    """Keep the host's ~/.config/pageledger/source-index.tsv out of every test."""
    monkeypatch.setenv("PAGELEDGER_SOURCE_INDEX", "")


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch):
    """IIIF fetch resolves hosts other than the one named; every test name is public here."""
    import pageledger.iiif as iiif

    monkeypatch.setattr(iiif, "_addresses", lambda host: ["93.184.215.14"])


# Taken before any test patches one of them; each is cleared by name, as the repo
# invariant in test_repo_invariants.py reads this file for those names.
_tesseract_model_string = adapters_module._tesseract_model_string
_tesseract_installed_langs = adapters_module._tesseract_installed_langs
_pypdf_model_string = adapters_module._pypdf_model_string
_pdftoppm_model_string = adapters_module._pdftoppm_model_string
_pdftoppm_problem = adapters_module._pdftoppm_problem


def _clear_subprocess_caches() -> None:
    _tesseract_model_string.cache_clear()
    _tesseract_installed_langs.cache_clear()
    _pypdf_model_string.cache_clear()
    _pdftoppm_model_string.cache_clear()
    _pdftoppm_problem.cache_clear()


@pytest.fixture(autouse=True)
def _clear_adapter_identity_caches():
    """Keep adapter runtime identity caches from leaking between tests.

    They are keyed on binary paths that mocked tests fake identically, so a
    warm cache would let one test's fake answers satisfy another's.
    """
    _clear_subprocess_caches()
    yield
    _clear_subprocess_caches()


@pytest.fixture(autouse=True)
def _no_pdftoppm_probe(monkeypatch):
    """Tests put fake pdftoppm scripts on PATH. The health probe would run them, and pass
    over a fake that draws no page to the real Poppler; tests of the probe call it directly."""
    monkeypatch.setattr(adapters_module, "_pdftoppm_problem", lambda path: None)
