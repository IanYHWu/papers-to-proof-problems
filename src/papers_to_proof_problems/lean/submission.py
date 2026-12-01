"""Bounded JSON submissions for natural-language and formal Lean proofs."""

import json
import os
import re
import stat
from pathlib import Path

MAX_SUBMISSION_BYTES = 1024 * 1024
MAX_NL_PROOF_CHARS = 128 * 1024
MAX_LEAN_PROOF_CHARS = 128 * 1024


def validate_submission(value):
    if not isinstance(value, dict) or set(value) != {"nl_proof", "lean_proof"}:
        raise ValueError("submission requires exactly nl_proof and lean_proof")
    for key, limit in (("nl_proof", MAX_NL_PROOF_CHARS), ("lean_proof", MAX_LEAN_PROOF_CHARS)):
        text = value[key]
        if not isinstance(text, str) or not text.strip() or len(text) > limit or "\x00" in text:
            raise ValueError(f"{key} must be a nonempty bounded string")
        try:
            text.encode("utf-8")
        except UnicodeError as error:
            raise ValueError(f"{key} must be UTF-8 text") from error
    if not re.match(r"^\s*by(?:\s|$)", value["lean_proof"]):
        raise ValueError("lean_proof must be a Lean tactic term beginning with by")
    try:
        proof_bytes = value["lean_proof"].encode("utf-8")
    except UnicodeError as error:
        raise ValueError("lean_proof must be UTF-8 text") from error
    if len(proof_bytes) > MAX_LEAN_PROOF_CHARS:
        raise ValueError("lean_proof exceeds the Lean source byte limit")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("nonfinite JSON constant")


def read_json_file(path, *, max_bytes=MAX_SUBMISSION_BYTES):
    """Read one regular file without following symlinks or blocking on FIFOs."""
    try:
        descriptor = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ValueError("submission must be a readable regular file") from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= max_bytes:
            raise ValueError("submission must be a nonempty bounded regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(max_bytes + 1)
    finally:
        os.close(descriptor)
    if not data or len(data) > max_bytes:
        raise ValueError("submission exceeds byte limit")
    try:
        value = json.loads(
            data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant
        )
    except (UnicodeDecodeError, RecursionError, json.JSONDecodeError) as error:
        raise ValueError("submission must contain bounded UTF-8 JSON") from error
    return value


def read_submission(path):
    return validate_submission(read_json_file(path))
