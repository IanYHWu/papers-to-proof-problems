"""Offline downstream integration with real author/reviewer stage freezing."""

import json
from types import SimpleNamespace

import pytest

from papers_to_proof_problems.lean import authoring, pipeline
from papers_to_proof_problems.lean.config import LeanSettings
from papers_to_proof_problems.lean.inputs import load_problems, load_references
from papers_to_proof_problems.lean.runtime import ENVIRONMENT, candidate_hash
from papers_to_proof_problems.lean.sources import encoded

IDENTITY = {**ENVIRONMENT, "fixture": True}

pytestmark = pytest.mark.usefixtures("lean_execution")


@pytest.fixture
def settings():
    return LeanSettings(
        checker_image="/unused/checker.sif",
        checker_manifest="/unused/environment.json",
        solver_image="/unused/solver.sif",
        solver_image_sha256="a" * 64,
        pi_directory="/unused/pi",
        cpus=1,
    )


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


@pytest.fixture
def problems(tmp_path):
    path = tmp_path / "nl.jsonl"
    path.write_bytes(
        encoded(
            {
                "problem_id": "p1",
                "prompt_type": "proof_writing",
                "problem": "Prove that every natural number equals itself.",
                "answer": "PRIVATE_REFERENCE",
                "rubric": "PRIVATE_RUBRIC",
                "title": "Source paper",
                "source_url": "https://example.org/paper",
            }
        )
        + encoded(
            {"problem_id": "s1", "prompt_type": "proof_strategy", "problem": "Plan this proof."}
        )
    )
    return path


def send(body, key, timeout):
    request = json.loads(body)
    stage = request["text"]["format"]["name"]
    assert "PRIVATE_REFERENCE" not in body.decode() and "PRIVATE_RUBRIC" not in body.decode()
    if stage in {"author", "repair"}:
        value = {
            "decision": "candidate",
            "reason": "faithful",
            "definitions": "",
            "statement": "∀ n : ℕ, n = n",
            "reference_proof": "PRIVATE_AUTHOR_PROOF",
            "hypothesis_witness": {"statement": "", "proof": ""},
            "bounded_tests": [],
            "assumptions": [],
            "rationale": "PRIVATE_AUTHOR_RATIONALE",
        }
    else:
        assert "PRIVATE_AUTHOR" not in body.decode()
        value = {
            "verdict": "accept",
            "exactness": "pass",
            "assumptions_faithful": "pass",
            "conclusion_complete": "pass",
            "wellposed": "pass",
            "reasons": ["The domains, hypotheses and full conclusion match the source problem."],
            "unresolved_issues": [],
        }
        if stage == "diagnostic_review":
            value.update(
                nonvacuity={"status": "not_applicable", "reason": "No hypotheses"},
                bounded_tests={"status": "not_applicable", "reason": "No tests"},
                limitations_resolved=True,
            )
    return encoded(
        {
            "id": "resp_fixture",
            "model": authoring.MODEL,
            "status": "completed",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 20,
                "total_tokens": 30,
                "output_tokens_details": {"reasoning_tokens": 10},
            },
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": json.dumps(value)}],
                }
            ],
        }
    )


def checks(candidate, directory):
    return {
        "status": "unknown",
        "environment": IDENTITY,
        "checks": {
            "wellformed": {"status": "pass"},
            "bounded_tests": {"status": "unsupported"},
            "hypothesis_witness": {"status": "unknown"},
            "reference_proof": {"status": "unknown"},
        },
    }


def author(record, directory, **kwargs):
    return authoring.process_source(record, directory, checker=checks, **kwargs)


def preflight(settings, **kwargs):
    return SimpleNamespace(identity=IDENTITY), {"checker": IDENTITY, "fixture": True}


def verification(public, proof, **kwargs):
    return {
        "valid": True,
        "status": "pass",
        "candidate_hash": candidate_hash(public),
        "environment": IDENTITY,
        "checks": {"proof": {"kernel_replayed": True}},
    }


def run(problems, output, settings, **kwargs):
    return pipeline.run(
        problems,
        output,
        settings,
        author=author,
        assets_preflight=preflight,
        proof_checker=verification,
        send=send,
        key_loader=lambda: "offline-key",
        **kwargs,
    )


def test_end_to_end_public_private_separation_first_success_and_sealed_resume(
    problems, tmp_path, settings
):
    calls = []

    def pi(settings, prompt, workspace, directory, **kwargs):
        public = json.loads((workspace / "instance.json").read_text())
        assert "PRIVATE" not in json.dumps(public)
        assert sorted(p.name for p in workspace.iterdir()) == [
            "helpers.py",
            "instance.json",
            "instruction.md",
        ]
        calls.append(public)
        # The model can edit its own packet, but grading must use the original.
        (workspace / "instance.json").write_text('{"lean_statement":"False"}')
        (workspace / "submission.json").write_bytes(
            encoded({"nl_proof": "Reflexivity.", "lean_proof": "by intro n; rfl"})
        )
        return {"status": "completed"}

    output = tmp_path / "lean"
    result = run(problems, output, settings, pi_runner=pi)
    assert result["verified"] == 1 and len(calls) == 1
    public = rows(output / "lean.problems.public.jsonl")[0]
    assert public["lean_statement"] == "∀ n : ℕ, n = n"
    assert public["source"]["source_url"] == "https://example.org/paper"
    assert "PRIVATE" not in json.dumps(public)
    solutions = rows(output / "lean.solutions.private.jsonl")
    assert solutions[0]["solution"]["lean_proof"] == "by intro n; rfl"
    assert not solutions[0]["reference_assisted"]
    assert output.stat().st_mode & 0o077 == 0
    assert (output / "lean.solutions.private.jsonl").stat().st_mode & 0o077 == 0
    assert run(problems, output, settings, pi_runner=pi, resume=True)["verified"] == 1
    assert len(calls) == 1
    outcome = next((output / "problems").glob("*/outcome.json"))
    outcome.write_text("{}")
    before = (output / "lean.problems.public.jsonl").read_bytes()
    with pytest.raises(ValueError, match="evidence changed"):
        run(problems, output, settings, pi_runner=pi, resume=True)
    assert (output / "lean.problems.public.jsonl").read_bytes() == before


@pytest.mark.parametrize("failure", ["no_submission", "fake_certificate", "infrastructure"])
def test_solver_failures_never_become_verified(problems, tmp_path, settings, failure, monkeypatch):
    calls = []

    def pi(settings, prompt, workspace, directory, **kwargs):
        calls.append(kwargs["rescue"])
        if failure != "no_submission":
            (workspace / "submission.json").write_bytes(
                encoded({"nl_proof": "Fake.", "lean_proof": "by trivial"})
            )
        return {"status": "unknown" if failure == "infrastructure" else "completed"}

    if failure == "fake_certificate":
        monkeypatch.setitem(
            run.__globals__, "verification", lambda *a, **k: {"valid": True, "status": "pass"}
        )
    output = tmp_path / "lean"
    result = run(problems, output, settings, pi_runner=pi)
    assert result["verified"] == 0 and result["admitted"] == 1
    assert rows(output / "lean.solutions.private.jsonl") == []
    assert len(calls) == (1 if failure == "infrastructure" else 3)
    assert all(not rescue for rescue in calls)


@pytest.mark.parametrize(
    "issues,expected",
    [
        ("no_issues", "verified"),
        ("incomplete_background", "verified"),
        ("semantic_mismatch", "needs_review"),
        ("uncertain", "needs_review"),
        ("bad_schema", "needs_review"),
        (None, "needs_review"),
        ([], "needs_review"),
    ],
)
def test_private_reference_rescue_requires_issue_classification_and_fresh_blind_review(
    problems, tmp_path, settings, issues, expected
):
    calls, stages = [], []

    def transport(body, key, timeout):
        stages.append(json.loads(body)["text"]["format"]["name"])
        return send(body, key, timeout)

    def pi(settings, prompt, workspace, directory, **kwargs):
        calls.append(kwargs["rescue"])
        if kwargs["rescue"]:
            assert (workspace / "reference.private.txt").read_text() == "PRIVATE_REFERENCE"
            (workspace / "submission.json").write_bytes(
                encoded({"nl_proof": "Reflexivity.", "lean_proof": "by intro n; rfl"})
            )
            (workspace / "formulation_issues.json").write_bytes(
                encoded(
                    [] if issues == "bad_schema" else {"verdict": issues, "explanation": "Reviewed"}
                )
            )
        else:
            assert not (workspace / "reference.private.txt").exists()
        return {"status": "completed"}

    output = tmp_path / "lean"
    result = pipeline.run(
        problems,
        output,
        settings,
        references=problems,
        author=author,
        assets_preflight=preflight,
        proof_checker=verification,
        send=transport,
        key_loader=lambda: "offline-key",
        pi_runner=pi,
    )
    assert result["states"] == {expected: 1}
    assert calls == [False, False, False, True]
    assert stages.count("semantic_review") == (2 if expected == "verified" else 1)
    assert "PRIVATE_REFERENCE" not in (output / "lean.admitted.public.jsonl").read_text()


def test_formalization_only_and_ambiguous_resume(problems, tmp_path, settings):
    output = tmp_path / "lean"

    def unexpected(*a, **k):
        pytest.fail("Pi must not be called in formalization-only mode")

    result = run(problems, output, settings, formalize_only=True, pi_runner=unexpected)
    assert result["states"] == {"formalized": 1} and result["verified"] == 0
    next((output / "problems").glob("*/seal.json")).unlink()
    with pytest.raises(ValueError, match="ambiguous"):
        run(problems, output, settings, formalize_only=True, pi_runner=unexpected, resume=True)


def test_input_projection_and_reference_matching(problems, tmp_path):
    records, provenance, skipped = load_problems(problems)
    assert len(records) == 1 and skipped == 1
    assert "PRIVATE" not in json.dumps(records[0].packet())
    assert "rubric" not in json.dumps(provenance)
    assert load_references(None, records) == {}
    assert load_references(problems, records)[records[0].source_key] == "PRIVATE_REFERENCE"
    changed = tmp_path / "mismatch.jsonl"
    changed.write_bytes(
        encoded(
            {
                "problem_id": "p1",
                "prompt_type": "proof_writing",
                "problem": "A different problem",
                "answer": "x",
            }
        )
    )
    with pytest.raises(ValueError, match="exact NL source"):
        load_references(changed, records)


def test_preflight_failure_precedes_all_model_calls(problems, tmp_path, settings):
    def unavailable(*a, **k):
        raise ValueError("Missing runtime")

    with pytest.raises(ValueError, match="Missing runtime"):
        pipeline.run(
            problems,
            tmp_path / "lean",
            settings,
            assets_preflight=unavailable,
            author=lambda *a, **k: pytest.fail("No paid stages before preflight"),
        )
    assert not (tmp_path / "lean").exists()


def test_admission_authenticates_reused_blind_review_after_diagnostic_repair(
    problems, tmp_path, settings
):
    stages = []

    class Checker:
        full_calls = 0

        def compile(self, candidate, directory):
            return checks(candidate, directory)

        def __call__(self, candidate, directory):
            self.full_calls += 1
            report = checks(candidate, directory)
            if self.full_calls == 1:
                report["checks"]["bounded_tests"] = {"status": "fail"}
            return report

    checker = Checker()

    def produce(record, directory, **kwargs):
        return authoring.process_source(record, directory, checker=checker, **kwargs)

    def transport(body, key, timeout):
        stages.append(json.loads(body)["text"]["format"]["name"])
        return send(body, key, timeout)

    output = tmp_path / "lean"
    result = pipeline.run(
        problems,
        output,
        settings,
        author=produce,
        send=transport,
        assets_preflight=preflight,
        key_loader=lambda: "offline-key",
        formalize_only=True,
    )
    assert result["states"] == {"formalized": 1}
    assert stages.count("semantic_review") == 1 and stages.count("repair") == 1
    assert (
        len(list(output.glob("problems/*/authoring/attempt-*/round-01/semantic_review/reuse.json")))
        == 1
    )


def _add_second_problem(problems):
    first = json.loads(problems.read_text().splitlines()[0])
    second = {
        **first,
        "problem_id": "p2",
        "problem": "Again, prove every natural number equals itself.",
    }
    problems.write_bytes(encoded(first) + encoded(second))


def test_resume_refuses_a_sealed_outcome_copied_to_another_source(problems, tmp_path, settings):
    import shutil

    _add_second_problem(problems)
    output = tmp_path / "lean"
    run(problems, output, settings, formalize_only=True)
    records, _, _ = load_problems(problems)
    source = output / "problems" / records[0].source_key
    destination = output / "problems" / records[1].source_key
    shutil.rmtree(destination)
    shutil.copytree(source, destination)
    before = (output / "lean.admitted.public.jsonl").read_bytes()
    with pytest.raises(ValueError, match="current NL source"):
        run(problems, output, settings, formalize_only=True, resume=True)
    assert (output / "lean.admitted.public.jsonl").read_bytes() == before


def _write_submission(settings, prompt, workspace, directory, **kwargs):
    (workspace / "submission.json").write_bytes(
        encoded({"nl_proof": "Reflexivity.", "lean_proof": "by intro n; rfl"})
    )
    return {"status": "completed"}


def test_submitted_proof_timeout_allows_the_next_attempt(problems, tmp_path, settings):
    calls = []

    def check(public, proof, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return {
                "status": "unknown",
                "valid": False,
                "checks": {
                    "wellformed": {"status": "pass"},
                    "proof": {"status": "unknown", "diagnostics": {"timeout": True}},
                },
            }
        return verification(public, proof, **kwargs)

    output = tmp_path / "lean"
    result = pipeline.run(
        problems,
        output,
        settings,
        author=author,
        assets_preflight=preflight,
        pi_runner=_write_submission,
        proof_checker=check,
        send=send,
        key_loader=lambda: "offline-key",
    )
    assert result["verified"] == 1 and len(calls) == 2
    outcome = json.loads(next(output.glob("problems/*/outcome.json")).read_text())
    assert outcome["solve"]["attempts"][0] == {
        "attempt": "solve-01",
        "status": "unknown",
        "reason": "proof_timeout",
    }


@pytest.mark.parametrize("failure", ["no_submission", "invalid_proof", "pi_unknown"])
def test_failed_rescue_retains_semantic_warnings(problems, tmp_path, settings, failure):
    def pi(settings, prompt, workspace, directory, **kwargs):
        if kwargs["rescue"]:
            (workspace / "formulation_issues.json").write_bytes(
                encoded(
                    {
                        "verdict": "semantic_mismatch",
                        "explanation": "The target omits a source hypothesis.",
                    }
                )
            )
            if failure == "invalid_proof":
                _write_submission(settings, prompt, workspace, directory)
        return {
            "status": "unknown" if kwargs["rescue"] and failure == "pi_unknown" else "completed"
        }

    output = tmp_path / "lean"
    result = pipeline.run(
        problems,
        output,
        settings,
        references=problems,
        author=author,
        assets_preflight=preflight,
        pi_runner=pi,
        proof_checker=lambda *a, **k: {"status": "fail", "valid": False},
        send=send,
        key_loader=lambda: "offline-key",
    )
    assert result["states"] == {"needs_review": 1}
    note = next(output.glob("problems/*/rescue/formulation_issues.json"))
    assert json.loads(note.read_text())["verdict"] == "semantic_mismatch"
    assert rows(output / "lean.problems.public.jsonl") == []


def test_rescue_review_failure_is_sealed_and_does_not_abort_the_collection(
    problems, tmp_path, settings
):
    _add_second_problem(problems)
    reviews = []

    def transport(body, key, timeout):
        if json.loads(body)["text"]["format"]["name"] == "semantic_review":
            reviews.append(1)
            if len(reviews) % 2 == 0:
                raise authoring.AuthoringError("provider_http_429")
        return send(body, key, timeout)

    def pi(settings, prompt, workspace, directory, **kwargs):
        if kwargs["rescue"]:
            (workspace / "formulation_issues.json").write_bytes(
                encoded({"verdict": "no_issues", "explanation": "Faithful."})
            )
            return _write_submission(settings, prompt, workspace, directory)
        return {"status": "completed"}

    output = tmp_path / "lean"
    options = dict(
        references=problems,
        author=author,
        assets_preflight=preflight,
        pi_runner=pi,
        proof_checker=verification,
        send=transport,
        key_loader=lambda: "offline-key",
    )
    result = pipeline.run(problems, output, settings, **options)
    assert result["states"] == {"unknown": 2} and result["finished"] == 2
    assert len(reviews) == 4
    assert pipeline.run(problems, output, settings, resume=True, **options)["finished"] == 2
    assert len(reviews) == 4  # no automatic retry of the failed paid review


@pytest.mark.parametrize("phase", ["authoring", "verification"])
def test_resource_failure_is_a_durable_outcome(problems, tmp_path, settings, phase):
    from papers_to_proof_problems.lean.process_resources import ProcessResourceError

    def failure(*args, **kwargs):
        raise ProcessResourceError("aggregate process-tree RSS memory budget exceeded")

    output = tmp_path / "lean"
    options = dict(
        author=failure if phase == "authoring" else author,
        proof_checker=failure if phase == "verification" else verification,
        pi_runner=_write_submission,
        assets_preflight=preflight,
        send=send,
        key_loader=lambda: "offline-key",
    )
    result = pipeline.run(problems, output, settings, **options)
    expected = "error" if phase == "authoring" else "unknown"
    assert result["states"] == {expected: 1}
    assert pipeline.run(problems, output, settings, resume=True, **options)["states"] == {
        expected: 1
    }


@pytest.mark.parametrize("reasons", [[], ["   "]])
def test_rescue_blind_review_requires_written_reasons(problems, tmp_path, settings, reasons):
    reviews = []

    def transport(body, key, timeout):
        response = json.loads(send(body, key, timeout))
        if json.loads(body)["text"]["format"]["name"] == "semantic_review":
            reviews.append(1)
            if len(reviews) == 2:
                block = response["output"][0]["content"][0]
                result = json.loads(block["text"])
                result["reasons"] = reasons
                block["text"] = json.dumps(result)
        return encoded(response)

    def pi(settings, prompt, workspace, directory, **kwargs):
        if kwargs["rescue"]:
            (workspace / "formulation_issues.json").write_bytes(
                encoded({"verdict": "no_issues", "explanation": "Faithful."})
            )
            return _write_submission(settings, prompt, workspace, directory)
        return {"status": "completed"}

    output = tmp_path / "lean"
    result = pipeline.run(
        problems,
        output,
        settings,
        references=problems,
        author=author,
        assets_preflight=preflight,
        pi_runner=pi,
        proof_checker=verification,
        send=transport,
        key_loader=lambda: "offline-key",
    )
    assert result["states"] == {"needs_review": 1}
    assert len(reviews) == 2


def test_resume_refuses_another_runs_outcome_with_the_same_nl_source(problems, tmp_path, settings):
    import shutil

    first, second = tmp_path / "first", tmp_path / "second"
    run(problems, first, settings, formalize_only=True)
    row = json.loads(problems.read_text().splitlines()[0])
    row["source_url"] = "https://example.org/updated-paper-source"
    problems.write_bytes(encoded(row))
    run(problems, second, settings, formalize_only=True)
    source = next((first / "problems").iterdir())
    destination = second / "problems" / source.name
    shutil.rmtree(destination)
    shutil.copytree(source, destination)
    before = (second / "lean.admitted.public.jsonl").read_bytes()
    with pytest.raises(ValueError, match="different run identity"):
        run(problems, second, settings, formalize_only=True, resume=True)
    assert (second / "lean.admitted.public.jsonl").read_bytes() == before
