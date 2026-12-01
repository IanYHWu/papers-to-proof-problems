"""Optional sequential NL → reviewed Lean target → Pi → independent replay.

The ordinary paper/DAG/question pipeline has no dependency on this controller.
Every paid stage is immutable. Resume reuses sealed outcomes, and refuses an
interrupted problem instead of silently repeating requests of unknown cost.
"""

import logging
import os
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from papers_to_proof_problems.storage import now, run_directory

from . import authoring
from .check_reuse import validate_candidate_reuse
from .config import ASSETS, LeanSettings, preflight
from .inputs import load_problems, load_references
from .pi import run_pi
from .resources import cpu_lease
from .runtime import ENVIRONMENT, candidate_hash, check_proof, validate_public
from .sources import encoded, private_write, sha256, sha256_file
from .submission import read_submission

logger = logging.getLogger(__name__)


def implementation_identity():
    root = Path(__file__).resolve().parent
    files = {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.suffix in {".py", ".md", ".mjs", ".json", ".lean", ".sh", ".def"}
    }
    files["shared/storage.py"] = sha256_file(root.parent / "storage.py")
    return sha256(encoded(files))


def _read(path):
    return authoring.decode(path.read_bytes())


def _seal(directory: Path):
    files = {
        p.relative_to(directory).as_posix(): sha256_file(p)
        for p in sorted(directory.rglob("*"))
        if p.is_file() and p.name != "seal.json"
    }
    # The Pi workspace is untrusted. Archive only regular files and refuse
    # aliases; it is removed from the durable tree before sealing below.
    private_write(
        directory / "seal.json", encoded({"schema": "lean-problem-seal-v1", "files": files})
    )


def _verify_seal(directory: Path):
    seal = _read(directory / "seal.json")
    files = seal.get("files", {})
    if not files or seal.get("schema") != "lean-problem-seal-v1":
        raise ValueError("Invalid Lean outcome seal")
    actual = {
        p.relative_to(directory).as_posix()
        for p in directory.rglob("*")
        if p.is_file() and p.name != "seal.json"
    }
    if actual != set(files):
        raise ValueError("Lean outcome artifact set changed")
    for name, digest in files.items():
        path = directory / name
        if (
            path.is_symlink()
            or not path.resolve().is_relative_to(directory)
            or sha256_file(path) != digest
        ):
            raise ValueError("Lean outcome evidence changed")
    return _read(directory / "outcome.json")


def admitted_packet(record, decision, checker_identity, provenance, *, max_output_tokens=24576):
    """Verify authoring stage freezes, then construct the public allowlist."""
    round_dir = Path(decision["round"])
    candidate = _read(round_dir / "candidate.json")
    review = _read(round_dir / "semantic_review.json")
    diagnostics = _read(round_dir / "diagnostic_review.json")
    checks = _read(round_dir / "programmatic_checks.json")
    for name, value in (
        ("candidate", candidate),
        ("semantic_review", review),
        ("diagnostic_review", diagnostics),
        ("programmatic_checks", checks),
    ):
        if decision.get(name + "_sha256") != sha256(encoded(value)):
            raise ValueError("Authoring decision evidence mismatch")
    for stage in ("semantic_review", "diagnostic_review"):
        request = authoring.build_request(
            stage, record, candidate=candidate, checks=checks, max_output_tokens=max_output_tokens
        )
        authoring.verify_frozen_stage(round_dir / stage, request)
    validate_candidate_reuse(
        checks, candidate, attempt_root=Path(decision["attempt"]), public_context=asdict(record)
    )
    if (
        not authoring.approved_review(review)
        or not authoring.approved_review(diagnostics, diagnostics=True)
        or not authoring.diagnostic_review_consistent(candidate, checks, diagnostics)
        or not authoring.statement_passed(checks)
        or authoring.checker_failed(checks)
        or checks.get("infrastructure_error")
        or checks.get("environment") != checker_identity
    ):
        raise ValueError("Formalization lacks independent admission evidence")
    packet = {
        "schema": "paper-lean-problem-v1",
        "problem_id": record.problem_id,
        "source_sha256": record.source_sha256,
        "nl_statement": record.problem,
        "lean_statement": candidate["statement"],
        "definitions": candidate["definitions"],
        "imports": ["Mathlib"],
        "environment": dict(ENVIRONMENT),
        "source": provenance,
    }
    validate_public(packet)
    packet["target_sha256"] = candidate_hash(packet)
    return packet


def _instruction(settings, *, rescue=False):
    text = (ASSETS / "instructions/solver.md").read_text()
    seconds = settings.rescue_seconds if rescue else settings.solver_seconds
    text += (
        f"\nBudget: {seconds} seconds, {settings.cpus} CPUs, "
        f"{settings.output_tokens} cumulative output tokens including reasoning. "
        "Each tool command gets at most 120 seconds. Only /app persists between calls. "
        "Every tool runs in a fresh container with no network.\n"
    )
    if rescue:
        text += (ASSETS / "instructions/rescue.md").read_text()
    return text


def _proof_passes(report, public, checker_identity):
    return (
        report.get("valid") is True
        and report.get("status") == "pass"
        and not report.get("infrastructure_error")
        and report.get("candidate_hash") == candidate_hash(public)
        and report.get("environment") == checker_identity
        and report.get("checks", {}).get("proof", {}).get("kernel_replayed") is True
    )


def solve(
    record,
    public,
    root,
    settings,
    checker,
    reference=None,
    *,
    pi_runner=run_pi,
    proof_checker=check_proof,
    send=authoring.transport,
    key_loader=None,
):
    """First-success bounded Pi attempts, with explicit private rescue only."""
    import tempfile

    attempts = []
    for index in range(settings.solver_attempts + (1 if reference else 0)):
        rescue = index == settings.solver_attempts
        attempt = root / ("rescue" if rescue else f"solve-{index + 1:02d}")
        attempt.mkdir(mode=0o700)
        instructions = _instruction(settings, rescue=rescue)
        # Untrusted files never share an ancestor mount with trusted evidence.
        # Temporary workspaces are removed even on failure; transcripts and
        # bounded submissions survive in the private controller directory.
        with tempfile.TemporaryDirectory(prefix="paper-lean-agent-") as temporary:
            workspace = Path(temporary)
            private_write(workspace / "instance.json", encoded(public))
            private_write(workspace / "helpers.py", (ASSETS / "public/helpers.py").read_bytes())
            private_write(workspace / "instruction.md", instructions.encode())
            if rescue:
                private_write(workspace / "reference.private.txt", reference.encode())
                private_write(attempt / "reference.private.txt", reference.encode())
            pi = pi_runner(
                settings,
                instructions + "\nRead /app/instance.json and solve its fixed goal.",
                workspace,
                attempt / "pi",
                rescue=rescue,
            )
            private_write(attempt / "pi-outcome.json", encoded(pi))
            if pi.get("status") in {"error", "unknown"} or pi.get("controller_error"):
                return {
                    "status": "unknown",
                    "reason": "pi_infrastructure_or_ambiguous_request",
                    "attempts": attempts,
                }
            try:
                submission = read_submission(workspace / "submission.json")
            except ValueError:
                attempts.append({"attempt": attempt.name, "status": "no_valid_submission"})
                continue
            private_write(attempt / "submission.json", encoded(submission))
            with cpu_lease(cpu_ids=sorted(os.sched_getaffinity(0))[: settings.cpus]):
                report = proof_checker(
                    public,
                    submission["lean_proof"],
                    runtime=checker,
                    artifact_dir=attempt / "verification",
                )
            private_write(attempt / "verification.json", encoded(report))
            attempts.append({"attempt": attempt.name, "status": report.get("status", "unknown")})
            if report.get("infrastructure_error") or report.get("status") == "unknown":
                return {
                    "status": "unknown",
                    "reason": "verification_infrastructure",
                    "attempts": attempts,
                }
            if not _proof_passes(report, public, checker.identity):
                continue
            if rescue:
                # Rescue can discover a defective formulation. Kernel validity
                # alone cannot settle that semantic question.
                try:
                    notes_path = workspace / "formulation_issues.json"
                    from .submission import read_json_file

                    notes = read_json_file(notes_path, max_bytes=65536)
                    if (
                        not isinstance(notes, dict)
                        or set(notes) != {"verdict", "explanation"}
                        or not isinstance(notes["verdict"], str)
                        or notes["verdict"]
                        not in {
                            "no_issues",
                            "incomplete_background",
                            "semantic_mismatch",
                            "uncertain",
                        }
                        or not isinstance(notes["explanation"], str)
                    ):
                        raise ValueError("Invalid rescue issue classification")
                    private_write(attempt / "formulation_issues.json", encoded(notes))
                except (OSError, ValueError):
                    return {
                        "status": "needs_review",
                        "reason": "missing_or_invalid_rescue_issues",
                        "attempts": attempts,
                    }
                if notes["verdict"] in {"semantic_mismatch", "uncertain"}:
                    return {
                        "status": "needs_review",
                        "reason": notes["verdict"],
                        "attempts": attempts,
                    }
                review_candidate = {
                    "definitions": public["definitions"],
                    "statement": public["lean_statement"],
                }
                review = authoring.call_model(
                    authoring.build_request(
                        "semantic_review",
                        record,
                        candidate=review_candidate,
                        max_output_tokens=settings.author_max_output_tokens,
                    ),
                    attempt / "fresh_semantic_review",
                    send=send,
                    key_loader=key_loader,
                    timeout_seconds=settings.author_timeout_seconds,
                )
                if not authoring.approved_review(review):
                    return {
                        "status": "needs_review",
                        "reason": "rescue_semantic_review",
                        "attempts": attempts,
                    }
            return {
                "status": "verified",
                "attempt": attempt.name,
                "attempts": attempts,
                "solution": submission,
                "proof_sha256": sha256(submission["lean_proof"].encode()),
                "verification_sha256": sha256(encoded(report)),
                "reference_assisted": rescue,
            }
    return {"status": "unsolved", "attempts": attempts}


def _export(output, records, outcomes):
    admitted, problems, solutions = [], [], []
    for record in records:
        outcome = outcomes.get(record.source_key)
        if not outcome:
            continue
        packet = outcome.get("public")
        if packet:
            admitted.append({**packet, "disposition": outcome["status"]})
        if outcome["status"] == "verified":
            problems.append(packet)
            solved = outcome["solve"]
            solutions.append(
                {
                    "problem_id": record.problem_id,
                    "target_sha256": packet["target_sha256"],
                    **{
                        k: solved[k]
                        for k in (
                            "solution",
                            "proof_sha256",
                            "verification_sha256",
                            "reference_assisted",
                        )
                    },
                }
            )
    for name, rows in (
        ("lean.admitted.public.jsonl", admitted),
        ("lean.problems.public.jsonl", problems),
        ("lean.solutions.private.jsonl", solutions),
    ):
        private_write(output / name, b"".join(encoded(row) for row in rows), replace=True)
    status = {
        "updated_at": now(),
        "total": len(records),
        "finished": len(outcomes),
        "states": dict(Counter(row["status"] for row in outcomes.values())),
        "admitted": len(admitted),
        "verified": len(problems),
    }
    private_write(output / "status.json", encoded(status), replace=True)
    return status


def run(
    problems: Path,
    output: Path,
    settings: LeanSettings,
    *,
    references=None,
    limit=None,
    formalize_only=False,
    resume=False,
    author=authoring.process_source,
    pi_runner=run_pi,
    proof_checker=check_proof,
    assets_preflight=preflight,
    send=authoring.transport,
    key_loader=None,
):
    records, provenance, skipped = load_problems(problems, limit=limit)
    if send is authoring.transport and key_loader is None and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY is required to start a Lean run")
    guidance = load_references(references, records)
    checker, assets = assets_preflight(settings, formalize_only=formalize_only)
    binding = {
        "schema": "paper-lean-run-v1",
        "sources": [asdict(r) for r in records],
        "provenance": provenance,
        "references": {k: sha256(v.encode()) for k, v in guidance.items()},
        "config": settings.model_dump(),
        "assets": assets,
        "implementation_sha256": implementation_identity(),
        "formalize_only": formalize_only,
    }
    output = output.absolute()
    if output.resolve() != output:
        raise ValueError("Output must have no symlinked components")
    previous_umask = os.umask(0o077)
    outcomes = {}
    try:
        with run_directory(output, binding, resume):
            logger.info(
                "Lean run: %s proof-writing problems; skipped %s other tasks", len(records), skipped
            )
            # Authenticate existing outcomes before rewriting summary exports.
            for record in records:
                directory = output / "problems" / record.source_key
                if directory.exists():
                    if not (directory / "seal.json").is_file():
                        raise ValueError(
                            "Interrupted Lean problem: paid stage outcome may be ambiguous. Use a new output directory; no automatic retry."
                        )
                    outcomes[record.source_key] = _verify_seal(directory)
            status = _export(output, records, outcomes)
            for position, record in enumerate(records, 1):
                directory = output / "problems" / record.source_key
                if record.source_key in outcomes:
                    continue
                logger.info(
                    "Formalizing problem %s/%s (%s)", position, len(records), record.problem_id
                )
                directory.mkdir(parents=True, mode=0o700)
                private_write(directory / "source.json", encoded(asdict(record)))
                with cpu_lease(cpu_ids=sorted(os.sched_getaffinity(0))[: settings.cpus]):
                    decision = author(
                        record,
                        directory / "authoring",
                        max_repairs=settings.max_repairs,
                        max_output_tokens=settings.author_max_output_tokens,
                        timeout_seconds=settings.author_timeout_seconds,
                        checker_runtime=checker,
                        expected_runtime_identity=checker.identity,
                        workflow_policy=authoring.COMPILE_FIRST_POLICY,
                        send=send,
                        key_loader=key_loader,
                    )
                outcome = {
                    "problem_id": record.problem_id,
                    "status": decision["status"],
                    "authoring": decision,
                }
                if decision["status"] == "accepted":
                    public = admitted_packet(
                        record,
                        decision,
                        checker.identity,
                        provenance[record.source_key],
                        max_output_tokens=settings.author_max_output_tokens,
                    )
                    private_write(directory / "public.json", encoded(public))
                    outcome.update(public=public, status="formalized")
                    if not formalize_only:
                        solved = solve(
                            record,
                            public,
                            directory,
                            settings,
                            checker,
                            guidance.get(record.source_key),
                            pi_runner=pi_runner,
                            proof_checker=proof_checker,
                            send=send,
                            key_loader=key_loader,
                        )
                        outcome.update(status=solved["status"], solve=solved)
                private_write(directory / "outcome.json", encoded(outcome))
                _seal(directory)
                outcomes[record.source_key] = outcome
                status = _export(output, records, outcomes)
                logger.info(
                    "Problem %s: %s (%s verified)",
                    record.problem_id,
                    outcome["status"],
                    status["verified"],
                )
        return status
    finally:
        os.umask(previous_umask)
