"""Mock-only cold-path deferral checks; no Lean or subprocess execution."""

import time

import pytest

from papers_to_proof_problems.lean import runtime as lean

pytestmark = pytest.mark.usefixtures("lean_execution")


class Runtime(lean.LeanRuntime):
    def __init__(self, tmp_path, *, deferred=True):
        (tmp_path / "unused.sif").touch()
        (tmp_path / "unused.json").write_text("{}")
        self.config = lean.LeanConfig(
            image=tmp_path / "unused.sif",
            manifest=tmp_path / "unused.json",
            defer_target_replay=deferred,
        )
        self.calls = []
        self.target_export_fails = False
        self.target_replay_fails = False
        self.proof_export_fails = False
        self.proof_replay_fails = False
        self.wrong_target = False
        self.missing_proof = False
        self.target_only_axiom = False
        self.expire_before_fallback = False
        self.expire_during_fallback = False
        self.mutate_exported_target = False
        self.proof_diagnostics = {
            "returncode": 1,
            "timeout": False,
            "log": "original proof rejection",
        }
        self.target_packet = None

    @property
    def identity(self):
        return {**lean.ENVIRONMENT, "fixture": True}

    def elaborate(self, statement, definitions="", proof=None):
        self.calls.append("target_elaboration" if proof is None else "proof_elaboration")
        if proof is None:
            if self.target_export_fails:
                return None, {"returncode": 1, "timeout": False, "log": "target export rejected"}
            self.target_packet = {
                "goal": ["fixture", statement],
                "target_axioms": ["Custom.targetAxiom"] if self.target_only_axiom else [],
            }
            return self.target_packet, {}
        if self.expire_before_fallback:
            lean._PROOF_DEADLINE.set(time.monotonic() - 1)
        if self.proof_export_fails:
            return None, dict(self.proof_diagnostics)
        if self.mutate_exported_target:
            self.target_packet["goal"] = ["changed by proof process wrapper"]
        packet = {"goal": ["wrong target"] if self.wrong_target else ["fixture", statement]}
        if not self.missing_proof:
            packet["proof"] = proof
        return packet, {}

    def replay(self, goal, proof=None):
        self.calls.append("target_fallback_replay" if proof is None else "combined_replay")
        if proof is None and self.expire_during_fallback:
            lean._PROOF_DEADLINE.set(time.monotonic() - 1)
        if self.target_replay_fails or goal.get("target_axioms"):
            return None, {
                "returncode": 1,
                "timeout": False,
                "log": "invalid target or target-only axiom",
            }
        if proof is not None and (
            self.proof_replay_fails or proof.get("goal") != goal.get("goal") or "proof" not in proof
        ):
            return None, dict(self.proof_diagnostics)
        return {"verified": True, "kernel_replayed": True, "axioms": []}, {}


def test_positive_deferred_check_uses_three_process_boundaries_and_audits_fixed_target(tmp_path):
    eager, deferred = Runtime(tmp_path, deferred=False), Runtime(tmp_path)
    old = lean.check_proof({"statement": "True"}, "by trivial", runtime=eager)
    new = lean.check_proof({"statement": "True"}, "by trivial", runtime=deferred)
    assert old["valid"] and new["valid"]
    assert eager.calls == [
        "target_elaboration",
        "target_fallback_replay",
        "proof_elaboration",
        "combined_replay",
    ]
    assert deferred.calls == ["target_elaboration", "proof_elaboration", "combined_replay"]
    assert (
        old["candidate_hash"] == new["candidate_hash"]
        and old["source_sha256"] == new["source_sha256"]
    )
    evidence = new["target_validation"]
    assert evidence["verified_by"] == "combined_replay" and evidence["fresh_kernel_replayed"]
    assert evidence["fallback"] is None and evidence["stage_order"] == deferred.calls
    assert new["checks"]["proof"]["kernel_replayed"] is True
    assert "combined target/proof" in new["checks"]["wellformed"]["reason"]
    assert "target_validation" not in old


def test_independent_target_packet_is_frozen_before_untrusted_proof_export(tmp_path):
    engine = Runtime(tmp_path)
    engine.mutate_exported_target = True
    report = lean.check_proof({"statement": "True"}, "by trivial", runtime=engine)
    assert report["valid"]
    assert report["target_validation"]["verified_by"] == "combined_replay"


@pytest.mark.parametrize(
    "failure", ["proof_export_fails", "proof_replay_fails", "wrong_target", "missing_proof"]
)
@pytest.mark.parametrize("timeout", [False, True])
def test_proof_failure_requires_valid_target_fallback_and_preserves_original_diagnostics(
    tmp_path, failure, timeout
):
    engine = Runtime(tmp_path)
    setattr(engine, failure, True)
    if timeout:
        engine.proof_diagnostics = {
            "returncode": -9,
            "timeout": True,
            "log": "original proof timeout",
        }
    report = lean.check_proof({"statement": "True"}, "by trivial", runtime=engine)
    assert not report["valid"] and not report.get("infrastructure_error")
    assert report["status"] == ("unknown" if timeout else "fail")
    assert report["checks"]["wellformed"]["status"] == "pass"
    assert report["checks"]["proof"]["diagnostics"] == engine.proof_diagnostics
    evidence = report["target_validation"]
    assert evidence["verified_by"] == "standalone_fallback" and evidence["fresh_kernel_replayed"]
    assert evidence["fallback"]["attempted"] and evidence["fallback"]["status"] == "pass"
    assert engine.calls[-1] == "target_fallback_replay"


def test_target_export_failure_remains_immediate_infrastructure_unknown(tmp_path):
    engine = Runtime(tmp_path)
    engine.target_export_fails = True
    report = lean.check_proof({"statement": "True"}, "by trivial", runtime=engine)
    assert not report["valid"] and report["infrastructure_error"] and report["status"] == "unknown"
    assert engine.calls == ["target_elaboration"]
    assert not report["target_validation"]["fresh_kernel_replayed"]


def test_failed_combined_and_target_fallback_is_not_a_mathematical_proof_rejection(tmp_path):
    engine = Runtime(tmp_path)
    engine.target_replay_fails = True
    report = lean.check_proof({"statement": "True"}, "by trivial", runtime=engine)
    assert report["infrastructure_error"] and report["status"] == "unknown" and not report["valid"]
    assert report["checks"]["proof"]["status"] == "unknown"
    assert report["target_validation"]["fallback"]["status"] == "fail"
    assert engine.calls == [
        "target_elaboration",
        "proof_elaboration",
        "combined_replay",
        "target_fallback_replay",
    ]


def test_axiom_used_only_by_target_type_or_definition_is_still_audited(tmp_path):
    engine = Runtime(tmp_path)
    engine.target_only_axiom = True
    report = lean.check_proof({"statement": "True"}, "by trivial", runtime=engine)
    assert not report["valid"] and report["infrastructure_error"]
    assert "combined_replay" in engine.calls and engine.calls[-1] == "target_fallback_replay"
    assert report["target_validation"]["fresh_kernel_replayed"] is False


@pytest.mark.parametrize("when", ["before", "during"])
def test_exhausted_fallback_deadline_is_infrastructure_unknown(tmp_path, when):
    engine = Runtime(tmp_path)
    engine.proof_export_fails = True
    setattr(engine, "expire_" + when + "_fallback", True)
    report = lean.check_proof({"statement": "True"}, "by trivial", runtime=engine)
    assert report["infrastructure_error"] and report["status"] == "unknown" and not report["valid"]
    assert report["checks"]["wellformed"]["diagnostics"]["timeout"] is True
    assert report["checks"]["proof"]["status"] == "unknown"
    assert report["checks"]["proof"]["diagnostics"] == engine.proof_diagnostics
    assert report["target_validation"]["fallback"]["attempted"] is (when == "during")


@pytest.mark.parametrize("proof", [None, "", "by\x00 trivial"])
def test_existing_proof_source_bounds_still_run_before_any_deferred_stage(tmp_path, proof):
    engine = Runtime(tmp_path)
    report = lean.check_proof({"statement": "True"}, proof, runtime=engine)
    assert not report["valid"] and engine.calls == []


@pytest.mark.parametrize("statement", ["by exact True", "True\n#eval IO.println 1", "sorry"])
def test_existing_public_metaprogram_guards_run_before_any_deferred_stage(tmp_path, statement):
    engine = Runtime(tmp_path)
    report = lean.check_proof({"statement": statement}, "by trivial", runtime=engine)
    assert not report["valid"] and engine.calls == []
