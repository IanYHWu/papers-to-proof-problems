"""Atomic artifacts, input-bound checkpoints, and an exclusive writer lock."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def fingerprint(value) -> str:
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False))


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path: Path, value) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


def write_jsonl(path: Path, rows: list[dict]) -> None:
    write_text(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def implementation_hash() -> str:
    """Bind reuse to installed Python and prompt assets, including wheel installs."""
    root = Path(__file__).parent
    return fingerprint(
        {
            p.relative_to(root).as_posix(): digest(p.read_bytes())
            for p in sorted(root.rglob("*"))
            if p.suffix in {".py", ".txt"} and p.relative_to(root).parts[0] != "lean"
        }
    )


@contextmanager
def run_directory(root: Path, binding: dict, resume: bool):
    if root.exists() and not resume:
        raise ValueError(
            "Output already exists; use --resume with identical inputs or a new directory"
        )
    if resume and not (root / "run-binding.json").is_file():
        raise ValueError("Cannot resume a directory without run-binding.json")
    root.mkdir(parents=True, exist_ok=resume)
    with (root / ".writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another controller is writing this run") from exc
        try:
            path = root / "run-binding.json"
            if resume:
                if read_json(path) != binding:
                    raise ValueError(
                        "Run inputs, configuration, or implementation changed; use a new output directory"
                    )
            else:
                write_json(path, binding)
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class Checkpoints:
    """Keep completed work; interrupted/failed stages are retried on resume."""

    def __init__(self, root: Path):
        self.root = root

    async def call(self, name: str, inputs, operation):
        path = self.root / f"{name}.json"
        binding = fingerprint(inputs)
        previous = read_json(path)
        if previous is not None:
            if (
                previous["binding"] != binding
                or fingerprint(previous["result"]) != previous["result_sha256"]
            ):
                raise ValueError(f"Checkpoint inputs or artifact changed: {path}")
            return previous["result"]
        result = await operation()
        write_json(
            path,
            {
                "binding": binding,
                "result_sha256": fingerprint(result),
                "completed_at": now(),
                "result": result,
            },
        )
        return result
