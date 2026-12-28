"""Scoped per-execution stat-verified cache for document job processing.

Active only while ``process()`` or ``resume_job()`` runs, and discarded when the
call exits. Every cached entry is keyed by live filesystem ``stat`` identity
(device, inode, size, mtime_ns), so any source or artifact mutation during a job
misses the cache immediately and triggers full re-hashing and verification.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

_FileSig = tuple[int, int, int, int]
_DirSig = tuple[tuple[str, int, int, int, int], ...]
_TreeSig = tuple[tuple[str, str, int, int, int, int], ...]


def _file_sig(path: Path) -> _FileSig | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _file_sig_or_raise(path: Path) -> _FileSig | None:
    """Stat signature that returns None only for a missing path and lets I/O errors rise."""
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _dir_sig(path: Path) -> _DirSig | None:
    try:
        entries: list[tuple[str, int, int, int, int]] = []
        with os.scandir(path) as it:
            for entry in it:
                st = entry.stat(follow_symlinks=True)
                entries.append((entry.name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
        entries.sort()
        return tuple(entries)
    except OSError:
        return None


def _tree_sig(root: Path) -> _TreeSig | None:
    """Recursive non-symlink stat signature covering both files and subdirectories.

    Returns None if root or any descendant is a symlink, special file, or unreadable.
    """
    try:
        if root.is_symlink() or not root.is_dir():
            return None
        entries: list[tuple[str, str, int, int, int, int]] = []
        pending = [root]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as it:
                for entry in it:
                    if entry.is_symlink():
                        return None
                    path = Path(entry.path)
                    rel = path.relative_to(root).as_posix()
                    if entry.is_dir(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        entries.append(("D", rel, st.st_dev, st.st_ino, 0, 0))
                        pending.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        entries.append(("F", rel, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
                    else:
                        return None
        entries.sort()
        return tuple(entries)
    except OSError:
        return None


def _stage_disk_sig(child: Path) -> _TreeSig | None:
    """Stat signature of a completed child run's durable verification inputs.

    Walks the entire child directory tree without following symlinks so stray root
    or ``.checkpoint/`` files, empty evidence subdirectories, nested files under
    ``raw/`` or ``normalized/``, and any manifest-bound file changes all miss cache.
    """
    if (
        not (child / "manifest.json").is_file()
        or not (child / "checkpoint.json").is_file()
        or not (child / ".checkpoint" / "pages").is_dir()
        or not (child / "raw").is_dir()
        or not (child / "normalized").is_dir()
    ):
        return None
    return _tree_sig(child)


def _adapter_key(adapter: Any) -> tuple[Any, ...] | None:
    try:
        cls = type(adapter)
        state = getattr(adapter, "__dict__", None)
        frozen_state = (
            tuple(sorted((k, repr(v)) for k, v in state.items() if not k.startswith("_")))
            if isinstance(state, dict)
            else repr(adapter)
        )
        return (
            cls.__module__,
            cls.__qualname__,
            getattr(adapter, "name", None),
            getattr(adapter, "version", None),
            frozen_state,
        )
    except Exception:
        return None


class SessionCache:
    """Thread-safe stat-verified cache scoped to one document job invocation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._file_sha256: dict[tuple[str, _FileSig], str] = {}
        self._source_bytes: dict[tuple[str, _FileSig], tuple[bytes, str]] = {}
        self._source_lock = threading.Lock()
        self._spread_sizes: dict[tuple[str, int], list[tuple[float, float]]] = {}
        self._spread_sizes_lock = threading.Lock()
        self._image_sources: dict[tuple[str, Any], Any] = {}
        self._page_counts: dict[tuple[str, _FileSig, str | None], int] = {}
        self._package_sha256: tuple[_DirSig, str] | None = None
        self._adapter_profiles: dict[tuple[Any, ...], Any] = {}
        self._preflighted: set[tuple[Any, ...]] = set()
        self._verified_stages: dict[
            tuple[str, str], tuple[tuple[Any, ...], str, list[dict[str, Any]]]
        ] = {}
        self._pdf_readers: dict[tuple[str, _FileSig], tuple[Any, Any]] = {}

    def close(self) -> None:
        with self._lock:
            readers = list(self._pdf_readers.values())
            self._pdf_readers.clear()
            self._source_bytes.clear()
            self._spread_sizes.clear()
        for handle, _reader in readers:
            try:
                handle.close()
            except OSError:
                pass

    def pdf_reader(self, path: Path, opener: Callable[[Any], Any]) -> Any | None:
        """Return an open, stat-verified PDF reader for the duration of this session."""
        if _BYPASS_ARTIFACTS.get():
            return None
        resolved = str(path.resolve())
        sig = _file_sig(path)
        if sig is None:
            return None
        key = (resolved, sig)
        with self._lock:
            hit = self._pdf_readers.get(key)
            if hit is not None:
                return hit[1]
            handle = path.open("rb")
            try:
                reader = opener(handle)
            except Exception:
                handle.close()
                raise
            self._pdf_readers[key] = (handle, reader)
            return reader

    def file_sha256(self, path: Path) -> str:
        bypass = _BYPASS_ARTIFACTS.get()
        resolved = str(path.resolve())
        sig = _file_sig(path)
        if not bypass and sig is not None:
            key = (resolved, sig)
            with self._lock:
                hit = self._file_sha256.get(key)
            if hit is not None:
                return hit
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        digest = hasher.hexdigest()
        with self._lock:
            if bypass:
                # Evict stale digests for this path so later cached reads cannot see pre-tamper hashes.
                stale = [k for k in self._file_sha256 if k[0] == resolved]
                for k in stale:
                    del self._file_sha256[k]
            if sig is not None:
                self._file_sha256[(resolved, sig)] = digest
        return digest

    def source_bytes(self, path: Path, sha256: str | None) -> tuple[bytes, str]:
        """Read and verify a large spread source once for this process or resume call."""
        from .spread_split import read_verified

        resolved = str(path.resolve())
        with self._source_lock:
            signature = _file_sig_or_raise(path)
            if signature is None:
                raise FileNotFoundError(f"Source is missing: {path}")
            key = (resolved, signature)
            with self._lock:
                cached = self._source_bytes.get(key)
            if cached is not None:
                data, digest = cached
                if sha256 is not None and digest != sha256:
                    raise ValueError("Document job source changed or is missing")
                return data, digest
            data, digest = read_verified(path, sha256)
            after = _file_sig_or_raise(path)
            if after != signature:
                raise ValueError("Document job source changed or is missing")
            with self._lock:
                self._source_bytes[key] = (data, digest)
                self._file_sha256[key] = digest
            return data, digest

    def spread_page_sizes(
        self, sha256: str, page_count: int, compute: Callable[[], list[tuple[float, float]]]
    ) -> list[tuple[float, float]]:
        """Poppler's page geometry for one verified source, asked for once in this session.

        Stages that run at the same time wait for the first to ask, so pdfinfo is fed
        the source once however many of them start together.
        """
        key = (sha256, page_count)
        with self._spread_sizes_lock:
            with self._lock:
                cached = self._spread_sizes.get(key)
            if cached is not None:
                return cached
            value = compute()
            with self._lock:
                self._spread_sizes[key] = value
            return value

    def image_source(self, path: Path, reader: Callable[[Path], T]) -> T:
        bypass = _BYPASS_ARTIFACTS.get()
        resolved = str(path.resolve())
        sig: Any = _dir_sig(path) if path.is_dir() else _file_sig(path)
        if not bypass and sig is not None:
            key = (resolved, sig)
            with self._lock:
                hit = self._image_sources.get(key)
            if hit is not None:
                return hit  # type: ignore[no-any-return]
        result = reader(path)
        with self._lock:
            if bypass:
                stale = [k for k in self._image_sources if k[0] == resolved]
                for k in stale:
                    del self._image_sources[k]
            if sig is not None:
                self._image_sources[(resolved, sig)] = result
        return result

    def page_count(self, path: Path, adapter_name: str | None, counter: Callable[[], int]) -> int:
        bypass = _BYPASS_ARTIFACTS.get()
        resolved = str(path.resolve())
        sig = _file_sig(path)
        if not bypass and sig is not None:
            key = (resolved, sig, adapter_name)
            with self._lock:
                hit = self._page_counts.get(key)
            if hit is not None:
                return hit
        count = counter()
        with self._lock:
            if bypass:
                stale = [k for k in self._page_counts if k[0] == resolved]
                for k in stale:
                    del self._page_counts[k]
            if sig is not None:
                self._page_counts[(resolved, sig, adapter_name)] = count
        return count

    def package_code_sha256(self, package_dir: Path, computer: Callable[[], str]) -> str:
        bypass = _BYPASS_ARTIFACTS.get()
        sig = _dir_sig(package_dir)
        if not bypass and sig is not None:
            with self._lock:
                if self._package_sha256 is not None and self._package_sha256[0] == sig:
                    return self._package_sha256[1]
        digest = computer()
        with self._lock:
            if bypass:
                self._package_sha256 = None
            if sig is not None:
                self._package_sha256 = (sig, digest)
        return digest

    def reproducibility_profile(self, adapter: Any, builder: Callable[[], Any]) -> Any:
        key = _adapter_key(adapter)
        if key is not None:
            with self._lock:
                if key in self._adapter_profiles:
                    return self._adapter_profiles[key]
        profile = builder()
        if key is not None:
            with self._lock:
                self._adapter_profiles[key] = profile
        return profile

    def preflight_once(self, adapter: Any, inputs: list[Path]) -> None:
        key = _adapter_key(adapter)
        sigs = tuple(
            (str(p.resolve()), _dir_sig(p) if p.is_dir() else _file_sig(p)) for p in inputs
        )
        full_key = (key, sigs) if key is not None else None
        if full_key is not None:
            with self._lock:
                if full_key in self._preflighted:
                    return
        adapter.preflight(inputs)
        if full_key is not None:
            with self._lock:
                self._preflighted.add(full_key)

    def get_verified_stage(
        self, stage_id: str, child: Path, config_sha256: str
    ) -> list[dict[str, Any]] | None:
        key = (stage_id, str(child))
        if _BYPASS_ARTIFACTS.get():
            with self._lock:
                self._verified_stages.pop(key, None)
            return None
        sig = _stage_disk_sig(child)
        if sig is None:
            return None
        with self._lock:
            entry = self._verified_stages.get(key)
        if entry is None or entry[0] != sig or entry[1] != config_sha256:
            return None
        return [dict(attempt) for attempt in entry[2]]

    def put_verified_stage(
        self, stage_id: str, child: Path, config_sha256: str, attempts: list[dict[str, Any]]
    ) -> None:
        if _BYPASS_ARTIFACTS.get():
            return
        sig = _stage_disk_sig(child)
        if sig is None:
            return
        key = (stage_id, str(child))
        frozen = [dict(attempt) for attempt in attempts]
        with self._lock:
            self._verified_stages[key] = (sig, config_sha256, frozen)


_CURRENT: ContextVar[SessionCache | None] = ContextVar("pageledger_session_cache", default=None)
_BYPASS_ARTIFACTS: ContextVar[bool] = ContextVar("pageledger_bypass_artifact_cache", default=False)


def current_session_cache() -> SessionCache | None:
    return _CURRENT.get()


def artifact_cache_bypassed() -> bool:
    return _BYPASS_ARTIFACTS.get()


@contextmanager
def session_cache() -> Iterator[SessionCache]:
    """Install a fresh per-execution cache (or reuse an enclosing one)."""
    existing = _CURRENT.get()
    if existing is not None:
        yield existing
        return
    cache = SessionCache()
    token = _CURRENT.set(cache)
    try:
        yield cache
    finally:
        cache.close()
        _CURRENT.reset(token)


@contextmanager
def without_session_cache() -> Iterator[None]:
    """Make every file check in an audit read the current bytes from disk."""
    token = _CURRENT.set(None)
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def without_artifact_cache() -> Iterator[None]:
    """Bypass stage and file-digest caches while preserving in-memory spread source bytes."""
    token = _BYPASS_ARTIFACTS.set(True)
    try:
        yield
    finally:
        _BYPASS_ARTIFACTS.reset(token)
