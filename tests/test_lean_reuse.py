"""Attempt-local reuse with harmless fake engines; no Lean or model execution."""

from copy import deepcopy
from pathlib import Path

import pytest

from papers_to_proof_problems.lean import check_reuse
from papers_to_proof_problems.lean import runtime as lean

pytestmark = pytest.mark.usefixtures("lean_execution")


class Engine(lean.LeanRuntime):
    def __init__(self, tmp_path):
        image, manifest = tmp_path / "engine.sif", tmp_path / "engine.json"
        image.write_bytes(b"fake immutable image")
        manifest.write_text("{}")
        self.config = lean.LeanConfig(image=image, manifest=manifest, defer_target_replay=False)
        self.calls = []
        self.version = "first"
        self.failures = {}

    @property
    def identity(self):
        return {**lean.ENVIRONMENT, "fake_engine_version": self.version}

    def elaborate(self, statement, definitions="", proof=None):
        self.calls.append((statement, definitions, proof))
        failure = self.failures.get(statement) if proof is not None else None
        if failure:
            return None, {
                "timeout": failure == "unknown",
                "log": "failed to synthesize Decidable"
                if failure == "unsupported"
                else "fake failure",
            }
        return {
            "goal": ["c", ["s", ["a"], "True"], []],
            "constants": [],
            "elaborated_goal": statement,
        }, {}

    def replay(self, goal, proof=None):
        return {"verified": True, "kernel_replayed": True, "axioms": []}, {}


@pytest.fixture
def setup(tmp_path):
    engine = Engine(tmp_path)
    root = tmp_path / "attempt-0"
    candidate = {
        "statement": "True",
        "definitions": "",
        "reference_proof": "True.intro",
        "hypothesis_witness": {"statement": "1 = 1", "proof": "rfl"},
        "bounded_tests": [
            {"name": "one", "proposition": "2 = 2", "expected": True},
            {"name": "two", "proposition": "3 = 3", "expected": True},
        ],
    }
    cache = lean.CandidateCheckCache(
        root, public_context={"source_key": "x", "problem": "original"}
    )
    return engine, candidate, cache


def run(engine, candidate, cache):
    return lean.check_candidate(candidate, runtime=engine, reuse=cache)


def events(report):
    return {row["name"]: row for row in report["authoring_reuse"]["obligations"]}


def test_reuses_successful_exact_obligations_with_durable_originals(setup):
    engine, candidate, cache = setup
    first = run(engine, candidate, cache)
    calls = len(engine.calls)
    second = run(engine, candidate, cache)
    assert len(engine.calls) == calls
    assert all(row["cache_hit"] for row in events(second).values())
    assert not any(row["cache_hit"] for row in events(first).values())
    assert second["checks"]["wellformed"]["kernel_replayed"] is False
    assert second["checks"]["reference_proof"]["kernel_replayed"] is False
    assert "no fresh kernel replay" in second["checks"]["wellformed"]["reason"]
    originals = check_reuse.validate_candidate_reuse(
        second,
        candidate,
        attempt_root=cache.root,
        public_context={"source_key": "x", "problem": "original"},
    )
    assert len(originals) == 5
    assert originals == check_reuse.enumerate_bound_receipts(first)
    for artifact in originals:
        receipt = lean.lean_json_loads(Path(artifact["path"]).read_bytes())
        assert receipt["fresh_kernel_replayed"] is True
        assert receipt["schema"] == "lean-authoring-obligation-v1"
        assert receipt["result"]["status"] == "pass"


def test_reference_repair_reuses_target_witness_and_tests(setup):
    engine, candidate, cache = setup
    run(engine, candidate, cache)
    revised = {**candidate, "reference_proof": "by trivial"}
    report = run(engine, revised, cache)
    assert events(report)["reference_proof"]["cache_hit"] is False
    assert all(
        row["cache_hit"] for name, row in events(report).items() if name != "reference_proof"
    )
    check_reuse.validate_candidate_reuse(report, revised)


@pytest.mark.parametrize("changed", ["witness", "test"])
def test_independent_obligation_repair_only_recomputes_changed_input(setup, changed):
    engine, candidate, cache = setup
    run(engine, candidate, cache)
    revised = deepcopy(candidate)
    name = "hypothesis_witness" if changed == "witness" else "bounded_tests[1]"
    if changed == "witness":
        revised["hypothesis_witness"]["proof"] = "by rfl"
    else:
        revised["bounded_tests"][1]["proposition"] = "4 = 4"
    report = run(engine, revised, cache)
    assert events(report)[name]["cache_hit"] is False
    assert all(row["cache_hit"] for other, row in events(report).items() if other != name)
    assert report["source_sha256"] != lean._digest(candidate)
    check_reuse.validate_candidate_reuse(report, revised)


@pytest.mark.parametrize("status", ["fail", "unknown", "unsupported"])
def test_failure_unknown_and_unsupported_are_never_reused(setup, status):
    engine, candidate, cache = setup
    engine.failures["3 = 3"] = status
    first = run(engine, candidate, cache)
    assert first["checks"]["bounded_tests"]["tests"][1]["status"] == status
    second = run(engine, candidate, cache)
    assert events(second)["bounded_tests[1]"]["cache_hit"] is False
    assert events(second)["bounded_tests[1]"]["retained"] is False
    assert events(second)["bounded_tests[0]"]["cache_hit"] is True
    engine.failures.clear()
    third = run(engine, candidate, cache)
    assert events(third)["bounded_tests[1]"]["cache_hit"] is False
    assert events(run(engine, candidate, cache))["bounded_tests[1]"]["cache_hit"] is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("statement", "1 = 1"),
        ("definitions", "def thing : Nat := 1"),
        ("nl_statement", "a new public problem"),
        ("sample_id", "another"),
    ],
)
def test_public_target_changes_invalidate_every_obligation(setup, field, value):
    engine, candidate, cache = setup
    run(engine, candidate, cache)
    report = run(engine, {**candidate, field: value}, cache)
    assert not any(row["cache_hit"] for row in events(report).values())


def test_statement_alias_conflicts_fail_before_cache_lookup(setup):
    engine, candidate, cache = setup
    run(engine, candidate, cache)
    previous = len(engine.calls)
    report = run(engine, {**candidate, "lean_statement": "False"}, cache)
    assert report["status"] == "fail"
    assert len(engine.calls) == previous
    assert "authoring_reuse" not in report
    alias = deepcopy(candidate)
    alias["lean_statement"] = alias.pop("statement")
    assert not any(row["cache_hit"] for row in events(run(engine, alias, cache)).values())


def test_new_cache_never_discovers_previous_disk_or_source_state(setup):
    engine, candidate, cache = setup
    first = run(engine, candidate, cache)
    restarted = lean.CandidateCheckCache(cache.root, public_context={"source_key": "other"})
    second = run(engine, candidate, restarted)
    assert not any(row["cache_hit"] for row in events(second).values())
    assert set(a["path"] for a in check_reuse.enumerate_bound_receipts(first)).isdisjoint(
        a["path"] for a in check_reuse.enumerate_bound_receipts(second)
    )


def test_validator_rejects_changed_candidate_original_and_source_context(setup):
    engine, candidate, cache = setup
    run(engine, candidate, cache)
    report = run(engine, candidate, cache)
    with pytest.raises(ValueError, match="candidate binding"):
        check_reuse.validate_candidate_reuse(report, {**candidate, "reference_proof": "by trivial"})
    with pytest.raises(ValueError, match="context"):
        check_reuse.validate_candidate_reuse(
            report, candidate, public_context={"source_key": "different"}
        )
    Path(events(report)["target"]["original_receipt_path"]).write_text("{}")
    with pytest.raises(ValueError, match="digest"):
        check_reuse.validate_candidate_reuse(report, candidate)


@pytest.mark.parametrize("edit", ["events", "row_freshness", "source_list", "unretained_success"])
def test_validator_rejects_incomplete_or_relabelled_success_provenance(setup, edit):
    engine, candidate, cache = setup
    run(engine, candidate, cache)
    report = deepcopy(run(engine, candidate, cache))
    if edit == "events":
        report["authoring_reuse"]["obligations"] = []
    elif edit == "row_freshness":
        report["checks"]["reference_proof"]["kernel_replayed"] = True
    elif edit == "source_list":
        report["authoring_reuse"]["binding"]["checker_sources"] = []
    else:
        event = events(report)["target"]
        event.update(retained=False, cache_hit=False, fresh_kernel_replayed=False)
    with pytest.raises(ValueError):
        check_reuse.validate_candidate_reuse(report, candidate)


@pytest.mark.parametrize(
    "marker", ["kernel_replayed", "fresh_kernel_replayed", "cache_hit", "reason"]
)
def test_missing_reuse_metadata_cannot_relabel_explicit_reused_success(setup, marker):
    engine, candidate, cache = setup
    plain = lean.check_candidate(candidate, runtime=engine)
    assert check_reuse.validate_candidate_reuse(plain, candidate) == []
    row = plain["checks"]["reference_proof"]
    row.pop("kernel_replayed", None)
    row[marker] = check_reuse._REUSED_REASON if marker == "reason" else marker == "cache_hit"
    with pytest.raises(ValueError, match="missing original receipt provenance"):
        check_reuse.validate_candidate_reuse(plain, candidate)
