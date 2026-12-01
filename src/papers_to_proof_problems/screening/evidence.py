"""Mathlib evidence receipts for the pinned screening environment."""

import json
import subprocess
from pathlib import Path

from papers_to_proof_problems.storage import digest

MATHLIB_COMMIT = "c44e0c8ee63ca166450922a373c7409c5d26b00b"


def verify_mathlib(root: Path):
    if not (root / "Mathlib").is_dir():
        raise ValueError("Expected a pinned mathlib source checkout")
    if (root / ".git").exists():
        revision = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        if revision != MATHLIB_COMMIT:
            raise ValueError("Mathlib checkout is not at the pinned screening revision")
        dirty = subprocess.check_output(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                "Mathlib",
            ],
            text=True,
        )
        if dirty.strip():
            raise ValueError("Pinned mathlib sources contain local modifications")
    else:
        marker = root / ".screening-revision"
        if not marker.is_file() or marker.read_text().strip() != MATHLIB_COMMIT:
            raise ValueError(
                "Mathlib source archive must carry the pinned .screening-revision marker"
            )


def load_source_context(
    screen_path: Path, markdown: Path, mathlib: Path
) -> tuple[dict, list[dict]]:
    screen = json.loads(screen_path.read_text())
    verify_mathlib(mathlib)
    if (
        screen["binding"]["paper_sha256"] != digest(markdown.read_bytes())
        or screen["binding"]["mathlib_commit"] != MATHLIB_COMMIT
    ):
        raise ValueError("Screen does not match this paper and mathlib revision")
    receipt = json.loads(screen_path.with_name(screen_path.stem + ".retrieval.json").read_text())
    context = receipt["sources"]
    expected = screen.get("resolved_context_sha256", screen["binding"]["context_sha256"])
    if (
        receipt.get("binding") != screen["binding"]
        or digest(json.dumps(context, sort_keys=True)) != expected
    ):
        raise ValueError("Source retrieval receipt does not match the screen")
    for item in context:
        path = (mathlib / item["module"]).resolve()
        if not path.is_relative_to((mathlib / "Mathlib").resolve()) or path.suffix != ".lean":
            raise ValueError("Invalid mathlib source path")
        if digest(path.read_bytes()) != item["sha256"]:
            raise ValueError("Pinned mathlib source differs from retrieved evidence")
    return screen, context
