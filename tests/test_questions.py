import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from conftest import mathematical_dag, writing_question

from papers_to_proof_problems.questions.pipeline import (
    audit_passes,
    audit_payload,
    generate_problems,
    sample_targets,
    target_is_bound,
)
from papers_to_proof_problems.questions.schemas import ContextSufficiencyAssessment


def test_sampling_binding_and_source_only_judge_payload():
    dag = mathematical_dag()
    assert [n.id for n in sample_targets(dag, "proof_writing", 7)] == ["t"]
    assert not target_is_bound(
        {"original_target_node_id": "t", "selected_target_node_id": "other"}, "t", "proof_strategy"
    )
    payload = audit_payload(writing_question(), "proof_writing", dag.nodes[1], dag)
    assert set(payload) == {
        "question",
        "ground_truth_proof",
        "source_target_node",
        "source_context_dag",
    }
    assert "rubric" not in payload and "difficulty" not in payload


def test_inconsistent_pass_verdict_never_admits_a_question():
    assert not audit_passes({"verdict": "pass", "checks": {"source_faithful": False}})
    assert not audit_passes(
        {"verdict": "pass", "checks": {"source_faithful": True, "self_contained": False}}
    )
    assert not audit_passes(
        {
            "verdict": "pass",
            "checks": {"source_faithful": True, "depends_on_hidden_source_knowledge": True},
        }
    )


def test_context_recovery_rechecks_same_target_before_generation(tmp_path, monkeypatch):
    dag = mathematical_dag()
    original = dag.model_dump()
    calls = []

    async def assess(target, context, client, *, prompt_type):
        calls.append(target.id)
        return ContextSufficiencyAssessment(
            target_node_id=target.id,
            prompt_type=prompt_type,
            sufficient=False,
            reason="Missing source definition",
        )

    recovery = AsyncMock(
        return_value=(
            type("Plan", (), {"model_dump": lambda self: {"target_node_id": "t"}})(),
            dag,
            [],
        )
    )
    generate = AsyncMock(
        side_effect=AssertionError("Still-insufficient recovery reached generation")
    )
    monkeypatch.setattr(
        "papers_to_proof_problems.questions.pipeline.assess_context_sufficiency", assess
    )
    monkeypatch.setattr("papers_to_proof_problems.questions.pipeline.recover_context", recovery)
    monkeypatch.setattr("papers_to_proof_problems.questions.pipeline.generate_target", generate)
    questions, report = asyncio.run(
        generate_problems(dag, "Full paper", "proof_writing", object(), tmp_path)
    )
    assert not questions and calls == ["t", "t"]
    assert report["targets"]["t"]["recovery"]["status"] == "insufficient_context"
    assert dag.model_dump() == original
    generate.assert_not_awaited()


def test_insufficient_context_backfills_a_distinct_theorem(tmp_path, monkeypatch):
    dag = mathematical_dag()
    dag.nodes += [dag.nodes[1].model_copy(update={"id": "t2"})]
    checked = []

    async def assess(target, context, client, *, prompt_type):
        checked.append(target.id)
        return ContextSufficiencyAssessment(
            target_node_id=target.id,
            prompt_type=prompt_type,
            sufficient=len(checked) > 1,
            reason="Source evidence",
        )

    async def generate(target, *args):
        return writing_question(target.id), {"status": "accepted"}

    monkeypatch.setattr(
        "papers_to_proof_problems.questions.pipeline.assess_context_sufficiency", assess
    )
    monkeypatch.setattr("papers_to_proof_problems.questions.pipeline.generate_target", generate)
    questions, report = asyncio.run(
        generate_problems(
            dag, "Full paper", "proof_writing", object(), tmp_path, count=1, recover=False
        )
    )
    assert len(questions) == 1 and len(set(checked)) == 2
    assert report["targets_attempted"] == 2


def test_target_checkpoints_reuse_paid_calls_on_resume(tmp_path, client):
    dag = mathematical_dag()
    questions, _ = asyncio.run(
        generate_problems(dag, "Full paper", "proof_writing", client, tmp_path)
    )
    assert len(questions) == 1
    calls = len(client.calls)
    repeated, _ = asyncio.run(
        generate_problems(dag, "Full paper", "proof_writing", client, tmp_path)
    )
    assert repeated == questions and len(client.calls) == calls
    artifacts = list(tmp_path.rglob("audit.json"))
    assert len(artifacts) == 1
    assert json.loads(artifacts[0].read_text())["result"]["verdict"] == "pass"


@pytest.mark.parametrize(
    "task",
    ["find_lemma", "standalone_hard", "standalone_easy", "final_answer", "auto", "hidden_moves"],
)
def test_removed_tasks_are_rejected(task, tmp_path):
    with pytest.raises(ValueError, match="Unsupported task"):
        asyncio.run(generate_problems(mathematical_dag(), "paper", task, object(), tmp_path))
