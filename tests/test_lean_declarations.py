"""Versioned bounded declarations, compile gates and pinned symbol RPC."""

import json

import pytest

from papers_to_proof_problems.lean import runtime as lean

HEADER = lean.DEFINITIONS_V2_HEADER


def test_dependent_declaration_split_and_legacy_identity():
    definitions = HEADER + "def base : Nat := 2\nabbrev twice : Nat := base + base\n"
    lean.validate_public({"statement": "twice = 4", "definitions": definitions})
    assert lean.definition_commands(definitions) == [
        "def base : Nat := 2",
        "abbrev twice : Nat := base + base",
    ]
    assert lean.definition_commands("def old : Nat := 2") is None
    assert lean.candidate_hash({"statement": "True"}) == lean.candidate_hash(
        {"statement": "True", "definitions": ""}
    )


@pytest.mark.parametrize(
    "body",
    [
        "axiom evil : False",
        "structure Evil where\n  proof : False",
        "inductive Evil where",
        "def x := 1\nattribute [simp] x",
        "def x := 1\nset_option maxHeartbeats 0",
        "def x := 1\n#eval IO.println 1",
        "unsafe def x := 1",
        "def x := by exact 1",
        "def x := run_elab return Lean.mkNatLit 1",
        "macro x : term => `(1)",
        "def x : False := sorryAx False true",
        "def problemGoal := False",
        "def pipelineProof.hidden := True",
        "def x := 1\ndef x := 2",
        "def x := 1\nnamespace Evil",
        "private def x := 1",
        "def x := 1\n-- def hidden := 2",
        "def x := 1 /-\ndef hidden := 2\n-/",
        'def x := "def hidden := 2"',
    ],
)
def test_versioned_declaration_attacks_rejected(body):
    with pytest.raises(ValueError):
        lean.validate_public({"statement": "True", "definitions": HEADER + body})


def test_declaration_count_and_source_budgets():
    lean.validate_public(
        {
            "statement": "True",
            "definitions": HEADER + "\n".join(f"def d{i} := {i}" for i in range(32)),
        }
    )
    with pytest.raises(ValueError, match="32"):
        lean.validate_public(
            {
                "statement": "True",
                "definitions": HEADER + "\n".join(f"def d{i} := {i}" for i in range(33)),
            }
        )
    with pytest.raises(ValueError, match="source limit"):
        lean.validate_public(
            {"statement": "True", "definitions": HEADER + "def x := " + " " * lean.MAX_SOURCE_BYTES}
        )


class CapturingRuntime(lean.LeanRuntime):
    def __init__(self, capability=True):
        self.capability = capability
        self.config = None

    @property
    def identity(self):
        return {"fixture": True}

    def _run(self, source, inputs):
        self.source = source
        self.payload = json.loads(inputs["payload.json"])
        packet = {"goal": [], "declarations": []}
        if self.capability:
            packet["declaration_policy"] = "bounded-definitions-v2"
        return packet, {"log": ""}


def test_versioned_payload_requires_checker_capability():
    runtime = CapturingRuntime()
    assert runtime.elaborate("True", HEADER + "def x := 1")[0]
    assert runtime.payload["definition_commands"] == ["def x := 1"]
    legacy = CapturingRuntime(False)
    packet, diag = legacy.elaborate("True", HEADER + "def x := 1")
    assert packet is None and diag["required_capability"] == "bounded-definitions-v2"
    assert legacy.elaborate("True", "def x := 1")[0]
    assert "declaration_policy" not in legacy.payload


def test_symbol_rpc_never_interpolates_queries_as_source():
    runtime = CapturingRuntime()
    runtime.lookup_symbols(["Matrix.mul"])
    assert runtime.payload == {"queries": ["Matrix.mul"]}
    assert "Matrix.mul" not in runtime.source
    for query in ["x\n#eval IO.println 1", "x;def evil:=1", "x" * 129]:
        with pytest.raises(ValueError):
            runtime.lookup_symbols([query])


def test_symbol_query_extraction_and_result_bounds(tmp_path):
    class Symbols:
        identity = {"fixture": True}

        def lookup_symbols(self, names):
            assert names == ["Matrix.mul"]
            return {
                "schema": "lean-symbol-lookup-v1",
                "queries": names,
                "matches": [
                    {"query": names[0], "name": "Matrix.mul_apply", "type": "fixture type"}
                ],
            }, {}

    # The runtime wrapper accepts explicit LeanRuntime instances only.
    runtime = CapturingRuntime()
    runtime.lookup_symbols = Symbols().lookup_symbols
    report = {
        "checks": {"wellformed": {"diagnostics": {"log": "error: unknown constant 'Matrix.mul'"}}}
    }
    result = lean.lookup_candidate_symbols({"statement": "True"}, report, tmp_path, runtime=runtime)
    assert result["status"] == "available"
    assert (tmp_path / "symbol_lookup.json").exists()
