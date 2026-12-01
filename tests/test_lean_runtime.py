from pathlib import Path

import pytest

from papers_to_proof_problems.lean.runtime import (
    ENVIRONMENT,
    LeanConfig,
    LeanRuntime,
    _semantic_report,
    candidate_hash,
    check_candidate,
    check_proof,
    validate_public,
)

pytestmark = pytest.mark.usefixtures("lean_execution")


def test_public_envelope_and_environment_pins():
    validate_public(
        {
            "lean_statement": "∀ n : ℕ, n + 0 = n",
            "nl_statement": "x",
            "sample_id": "x",
            "definitions": "",
            "environment": ENVIRONMENT,
            "imports": ["Mathlib"],
        }
    )
    with pytest.raises(ValueError, match="pinned"):
        validate_public(
            {"statement": "True", "environment": {**ENVIRONMENT, "lean_version": "4.20.0"}}
        )
    with pytest.raises(ValueError, match="conflict"):
        validate_public({"statement": "False", "lean_statement": "True"})


@pytest.mark.parametrize(
    "source",
    ["True\n#eval IO.println 1", "by exact True", "sorry", "True `evil", "Lean.ofReduceBool"],
)
def test_statement_programs_and_command_injection_rejected(source):
    with pytest.raises(ValueError):
        validate_public({"statement": source})


def test_hash_is_fixed_target_only():
    a = {"statement": "True", "reference_proof": "True.intro", "rationale": "a"}
    b = {"lean_statement": "True", "reference_proof": "by trivial", "rationale": "b"}
    assert candidate_hash(a) == candidate_hash(b)
    assert candidate_hash(a) != candidate_hash({"statement": "False"})


@pytest.fixture
def launcher_fixture(tmp_path, monkeypatch):
    """Exercise the real trusted runner with a harmless executable instead of Lean."""
    import sys

    from papers_to_proof_problems.lean import runtime as lean

    class Runtime(LeanRuntime):
        @property
        def identity(self):
            return {"mock": True}

        def _runtime_image(self):
            return tmp_path / "inert-rootfs"

    (tmp_path / "inert.sif").touch()
    (tmp_path / "inert.json").write_text("{}")
    runtime = Runtime(LeanConfig(image=tmp_path / "inert.sif", manifest=tmp_path / "inert.json"))
    options = {
        "returncode": 0,
        "stdout": "",
        "stderr": "",
        "failure": None,
        "ancestor_output": b"",
        "recreate_status": False,
    }
    popen = lean.subprocess.Popen

    def launch(command, **kwargs):
        bind = command[command.index("--bind") + 1]
        incoming, outgoing, launch_status = [Path(item.split(":")[0]) for item in bind.split(",")]
        fake_lean = incoming.parent / "fixture-lean"
        packet_text = '{"goal": [], "declarations": []}'
        fake_lean.write_text(
            f"#!{sys.executable}\n"
            "import os,sys\nfrom pathlib import Path\n"
            f"print({options['stdout']!r})\n"
            f"print({options['stderr']!r}, file=sys.stderr)\n"
            f"if {bool(options['ancestor_output'])}:\n"
            ' descriptor=os.open(f"/proc/{os.getppid()}/fd/1", os.O_WRONLY)\n'
            f" os.write(descriptor, {options['ancestor_output']!r});os.close(descriptor)\n"
            f"if {options['recreate_status']}:\n"
            f" channel=Path({str(launch_status / 'channel')!r})\n"
            ' assert not channel.exists(), "trusted FIFO remained accessible"\n'
            f" channel.write_bytes({lean._LEAN_EXEC_FAILED!r})\n"
            f"Path({str(outgoing / 'result.json')!r}).write_text({packet_text!r})\n"
            f"sys.exit({options['returncode']})\n"
        )
        fake_lean.chmod(0o700)
        runner = incoming / "runner.py"
        source = runner.read_text().replace("/output/", str(outgoing) + "/")
        source = source.replace("/launch-status/", str(launch_status) + "/")
        source = source.replace("/input/", str(incoming) + "/")
        executable = incoming.parent / "missing-lean" if options["failure"] == "exec" else fake_lean
        source = source.replace("/opt/lean/bin/lean", str(executable))
        if options["failure"] == "setup":
            source = "raise RuntimeError('fixture resource setup failed')\n" + source
        runner.write_text(source)
        if options["failure"] == "container":
            return popen(
                [
                    sys.executable,
                    "-c",
                    'import sys; print("FATAL: fixture namespace failed"); sys.exit(255)',
                ],
                **kwargs,
            )
        # Like Singularity's init, retain ancestor stdout while execing the
        # runner. Candidate code can reopen it through /proc; it is untrusted.
        runner_command = [sys.executable, str(runner), *command[-3:]]
        wrapper = f"import subprocess,sys;sys.exit(subprocess.call({runner_command!r}))"
        return popen([sys.executable, "-c", wrapper], **kwargs)

    monkeypatch.setattr(lean.shutil, "which", lambda _: "/unit/singularity")
    monkeypatch.setattr(lean.subprocess, "Popen", launch)
    return runtime, options


@pytest.mark.parametrize(
    "output",
    [
        "ordinary candidate output",
        "FATAL: candidate tactic stdout",
        "Error for command candidate output",
        "ERROR: candidate namespace output",
        "\x00lean-launch-v1:exec-failed\n",
    ],
)
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_candidate_output_cannot_classify_launcher_failure(launcher_fixture, output, stream):
    runtime, options = launcher_fixture
    options[stream] = output
    packet, diagnostics = runtime._run("fixture exporter", {})
    assert packet == {"goal": [], "declarations": []}
    assert diagnostics["returncode"] == 0
    assert output in diagnostics["log"]


@pytest.mark.parametrize("returncode", [1, 126, 127, 255])
def test_candidate_exit_status_is_not_launcher_failure(launcher_fixture, returncode):
    runtime, options = launcher_fixture
    options.update(returncode=returncode, stdout="FATAL: candidate chose this exit status")
    packet, diagnostics = runtime._run("fixture exporter", {})
    assert packet is None
    assert diagnostics["returncode"] == returncode and diagnostics["timeout"] is False


def test_candidate_cannot_forge_status_through_ancestor_stdout_or_recreated_fifo(launcher_fixture):
    from papers_to_proof_problems.lean import runtime as lean

    runtime, options = launcher_fixture
    options.update(ancestor_output=lean._LEAN_EXEC_FAILED, recreate_status=True)
    packet, diagnostics = runtime._run("fixture exporter", {})
    assert packet == {"goal": [], "declarations": []}
    assert diagnostics["returncode"] == 0


@pytest.mark.parametrize("failure", ["container", "setup", "exec"])
def test_trusted_startup_failures_remain_infrastructure_errors(launcher_fixture, failure):
    runtime, options = launcher_fixture
    options["failure"] = failure
    with pytest.raises(RuntimeError, match="Lean container transport/setup failed"):
        runtime._run("fixture exporter", {})


class FixtureRuntime(LeanRuntime):
    def __init__(self):
        self.calls = []
        # Explicit paths: the default config would hash the selected 2 GB image.
        from types import SimpleNamespace

        self.config = SimpleNamespace(
            proof_timeout_seconds=300, timeout_seconds=90, defer_target_replay=False
        )

    @property
    def identity(self):
        return {**ENVIRONMENT, "fixture": True}

    def elaborate(self, statement, definitions="", proof=None):
        self.calls.append((statement, proof))
        return {
            "goal": ["c", ["s", ["a"], "True"], []],
            "constants": [],
            "elaborated_goal": statement,
        }, {}

    def replay(self, goal, proof=None):
        return {"verified": True, "kernel_replayed": True, "axioms": []}, {}


def test_missing_checks_are_honest_and_diagnostics_do_not_assume_target():
    engine = FixtureRuntime()
    report = check_candidate({"statement": "True"}, runtime=engine)
    assert report["checks"]["wellformed"]["status"] == "pass"
    assert report["checks"]["hypothesis_witness"]["status"] == "unknown"
    assert report["checks"]["bounded_tests"]["status"] == "unsupported"
    assert report["status"] == "unknown" and report["valid"] is False
    report = check_candidate(
        {
            "statement": "True",
            "reference_proof": "True.intro",
            "witness_obligation": "∃ n : ℕ, n = 0",
            "witness_proof": "by exact ⟨0, rfl⟩",
            "bounded_tests": [{"name": "zero", "proposition": "(0 : ℕ) = 0", "expected": True}],
        },
        runtime=engine,
    )
    assert report["checks"]["bounded_tests"]["status"] == "pass"
    assert ("∃ n : ℕ, n = 0", "by exact ⟨0, rfl⟩") in engine.calls
    assert not any("True.intro" in statement for statement, _ in engine.calls)


def test_elaborated_lints_identify_nat_operations_and_unused_binder():
    packet = {
        "constants": ["Nat.sub", "Nat.div"],
        "goal": ["f", ["s", ["a"], "n"], ["c", ["a"], []], ["c", ["a"], []], 0],
    }
    codes = {item["code"] for item in _semantic_report(packet)["lints"]}
    assert {"Nat.sub", "Nat.div", "unused_forall_binder"} <= codes


def test_submitted_proof_timeout_is_unknown_invalid():
    class TimeoutRuntime(FixtureRuntime):
        def elaborate(self, statement, definitions="", proof=None):
            if proof is not None:
                return None, {"timeout": True, "returncode": -9, "log": "budget exhausted"}
            return super().elaborate(statement, definitions, proof)

    report = check_proof({"statement": "True"}, "by trivial", runtime=TimeoutRuntime())
    assert report["status"] == "unknown" and not report["valid"]
    assert not report.get("infrastructure_error")


def test_target_failure_is_judge_infrastructure_error():
    class BrokenTargetRuntime(FixtureRuntime):
        def elaborate(self, statement, definitions="", proof=None):
            return None, {"timeout": False, "returncode": 1, "log": "target failed"}

    report = check_proof({"statement": "True"}, "True.intro", runtime=BrokenTargetRuntime())
    assert report["status"] == "unknown" and report["infrastructure_error"]


def test_diagnostic_infrastructure_failure_cannot_reuse_wellformed_pass():
    class BrokenProofRuntime(FixtureRuntime):
        def elaborate(self, statement, definitions="", proof=None):
            if proof is not None:
                raise RuntimeError("container setup unavailable")
            return super().elaborate(statement, definitions, proof)

    report = check_candidate(
        {"statement": "True", "reference_proof": "True.intro"}, runtime=BrokenProofRuntime()
    )
    assert report["infrastructure_error"] and report["status"] == "unknown"
    assert report["checks"].get("reference_proof", {}).get("status") != "pass"


@pytest.mark.parametrize("status", ["fail", "unknown"])
def test_authored_obligation_target_failure_is_not_masked_by_proof_placeholder(status):
    from papers_to_proof_problems.lean import runtime as lean

    target = {"status": status, "reason": "authored target invalid or unresolved"}
    result = {
        "infrastructure_error": True,
        "checks": {
            "wellformed": target,
            "proof": {"status": "unknown", "reason": "awaiting target validation"},
        },
    }
    assert lean._obligation_result(result) == target


@pytest.mark.parametrize("proof_status", ["pass", "unknown"])
@pytest.mark.parametrize("target", [{}, {"wellformed": {"status": "pass"}}])
def test_obligation_infrastructure_cannot_be_hidden_by_proof_result(proof_status, target):
    from papers_to_proof_problems.lean import runtime as lean

    with pytest.raises(RuntimeError, match="diagnostic proof infrastructure"):
        lean._obligation_result(
            {"infrastructure_error": True, "checks": {**target, "proof": {"status": proof_status}}}
        )


@pytest.mark.parametrize("kind", ["reference", "witness", "bounded"])
def test_nested_proof_infrastructure_stays_unknown_in_candidate_report(monkeypatch, kind):
    from papers_to_proof_problems.lean import runtime as lean

    candidate = {"statement": "True"}
    if kind == "reference":
        candidate["reference_proof"] = "by trivial"
    elif kind == "witness":
        candidate.update(witness_obligation="True", witness_proof="by trivial")
    else:
        candidate["bounded_tests"] = [{"name": "fixture", "proposition": "True", "expected": True}]
    monkeypatch.setattr(
        lean,
        "check_proof",
        lambda *args, **kwargs: {
            "status": "unknown",
            "valid": False,
            "infrastructure_error": True,
            "checks": {"wellformed": {"status": "pass"}, "proof": {"status": "unknown"}},
        },
    )
    report = lean.check_candidate(candidate, runtime=FixtureRuntime())
    assert report["infrastructure_error"] and report["status"] == "unknown"
    assert not report["valid"]
