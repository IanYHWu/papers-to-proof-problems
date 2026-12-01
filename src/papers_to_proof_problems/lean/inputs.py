"""Allowlisted NL inputs; private reference answers never enter authoring."""

import json
from pathlib import Path

from .sources import SourceRecord, encoded, sha256

SOURCE_FIELDS = (
    "paper_id",
    "title",
    "authors",
    "conference",
    "year",
    "node_id",
    "source_url",
    "pdf_url",
    "accepted_list_url",
    "source_pdf_sha256",
    "source_markdown_sha256",
    "input_dag_hash",
)


def read_rows(path: Path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 256 * 1024**2:
        raise ValueError("Problems must be a bounded regular JSONL file")
    rows = []

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate JSON field in problem input")
            value[key] = item
        return value

    def nonfinite(_):
        raise ValueError("Nonfinite problem input")

    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line, object_pairs_hook=unique, parse_constant=nonfinite)
        if not isinstance(row, dict):
            raise ValueError("Each problem must be a JSON object")
        rows.append(row)
    return rows


def load_problems(path: Path, *, limit=None):
    records, provenance, seen = [], {}, set()
    skipped = 0
    for row in read_rows(path):
        if row.get("prompt_type") != "proof_writing":
            skipped += 1
            continue
        identifier, problem = row.get("problem_id"), row.get("problem")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
            raise ValueError("Every proof-writing problem needs a stable problem_id")
        if identifier in seen:
            raise ValueError("Duplicate proof-writing problem_id")
        seen.add(identifier)
        if not isinstance(problem, str) or not problem.strip() or len(problem.encode()) > 131072:
            raise ValueError("Problem text must be nonempty and at most 128 KiB")
        packet = {"problem_id": identifier, "problem": problem}
        digest = sha256(encoded(packet))
        records.append(SourceRecord(digest, identifier, "local", problem, digest))
        provenance[digest] = {key: row[key] for key in SOURCE_FIELDS if key in row}
    if not records:
        raise ValueError("No proof_writing problems in the input")
    if limit is not None:
        if type(limit) is not int or limit < 1:
            raise ValueError("--limit must be positive")
        records = records[:limit]
    return records, {r.source_key: provenance[r.source_key] for r in records}, skipped


def load_references(path: Path | None, records):
    """Opt-in rescue guidance, matched by ID AND exact original NL text."""
    if path is None:
        return {}
    wanted = {r.problem_id: r for r in records}
    result, seen = {}, set()
    for row in read_rows(path):
        identifier = row.get("problem_id")
        if identifier not in wanted:
            continue
        if identifier in seen:
            raise ValueError("Duplicate reference problem_id")
        seen.add(identifier)
        record = wanted[identifier]
        if row.get("problem") != record.problem or row.get("prompt_type") != "proof_writing":
            raise ValueError("Reference answer does not match the exact NL source")
        answer = row.get("answer")
        if isinstance(answer, str) and answer.strip():
            if len(answer.encode()) > 131072:
                raise ValueError("Reference answer exceeds 128 KiB")
            result[record.source_key] = answer
    return result
