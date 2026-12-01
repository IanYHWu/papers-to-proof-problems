"""Opt-in pinned SIF controls; no model/API calls."""

import json
import os
from pathlib import Path

import pytest

from papers_to_proof_problems.lean.config import LeanSettings
from papers_to_proof_problems.lean.runtime import check_proof


@pytest.mark.skipif(
    not os.environ.get("PAPERS_LEAN_CONFIG"), reason="requires configured pinned Lean SIF"
)
def test_real_kernel_accepts_valid_and_rejects_placeholder_and_forged_proofs():
    settings = LeanSettings.model_validate_json(Path(os.environ["PAPERS_LEAN_CONFIG"]).read_text())
    engine = settings.checker()
    positive = check_proof({"statement": "∀ n : ℕ, n + 0 = n"}, "by intro n; rfl", runtime=engine)
    assert positive["valid"] and positive["checks"]["proof"]["kernel_replayed"], positive
    for statement, proof in (("True", "by sorry"), ("(1 : ℕ) = 2", "by decide")):
        report = check_proof({"statement": statement}, proof, runtime=engine)
        assert not report["valid"] and not report.get("infrastructure_error"), report
    goal, diagnostics = engine.elaborate("False")
    assert goal, diagnostics
    forged = {
        "goal": goal["goal"],
        "declarations": [
            {
                "kind": "thm",
                "name": ["s", ["a"], "pipelineProof"],
                "levels": [],
                "type": ["c", ["s", ["a"], "True"], []],
                "value": ["c", ["s", ["s", ["a"], "True"], "intro"], []],
            }
        ],
    }
    verdict, diagnostics = engine.replay(json.loads(json.dumps(goal)), forged)
    assert verdict is None, (verdict, diagnostics)
