"""Problem-only input records and private immutable artifacts."""

import hashlib
import json
import os
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

_FILE_DIGESTS = OrderedDict()
_FILE_DIGEST_LOCK = threading.Lock()


def _file_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def sha256_file(path: Path, *, cache=False) -> str:
    """Hash a stable plain file; never follow aliases into mutable runtime data."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        import stat

        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Hash input must be a regular file")
        cache_key = (str(path.absolute()), _file_identity(before))
        result = None
        if cache:
            with _FILE_DIGEST_LOCK:
                result = _FILE_DIGESTS.get(cache_key)
        if result is None:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                result = hashlib.file_digest(stream, "sha256").hexdigest()
        if _file_identity(before) != _file_identity(os.fstat(descriptor)) or _file_identity(
            before
        ) != _file_identity(path.lstat()):
            raise ValueError("Hash input changed while reading")
        # Images can be several GiB. Reuse only their digest, bound to the full
        # unchanged file identity; no mathematical check result is cached here.
        if cache:
            with _FILE_DIGEST_LOCK:
                _FILE_DIGESTS[cache_key] = result
                _FILE_DIGESTS.move_to_end(cache_key)
                while len(_FILE_DIGESTS) > 512:
                    _FILE_DIGESTS.popitem(last=False)
        return result
    finally:
        os.close(descriptor)


class SourceError(ValueError):
    """Sanitized source-ingestion failure code."""


def encoded(value) -> bytes:
    return (
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        + "\n"
    ).encode()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def private_write(path: Path, data: bytes, *, replace=False) -> None:
    """Publish a private regular file atomically, optionally replacing state."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Refuse symlinked storage paths, including pre-existing ancestors.
    if path.parent.resolve() != Path(os.path.abspath(path.parent)) or path.is_symlink():
        raise SourceError("unsafe_artifact_path")
    if path.exists() and not replace:
        raise SourceError("artifact_already_exists")
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if not replace and path.exists():
            raise SourceError("artifact_already_exists")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@dataclass(frozen=True)
class SourceRecord:
    source_key: str
    problem_id: str
    split: str
    problem: str
    source_sha256: str
    dataset: str = "papers-to-proof-problems"
    revision: str = "local"

    def packet(self) -> dict:
        """The only source information passed to a model."""
        return {"problem_id": self.problem_id, "problem": self.problem}
