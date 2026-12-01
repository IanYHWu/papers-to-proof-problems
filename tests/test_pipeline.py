import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from papers_to_proof_problems.models import PipelineConfig
from papers_to_proof_problems.pipeline import PUBLIC_FIELDS, run_collection
from papers_to_proof_problems.storage import read_json, write_json


def test_both_tasks_end_to_end_and_no_cost_resume(tmp_path, local_manifest, client, monkeypatch):
    monkeypatch.setattr("papers_to_proof_problems.pipeline.make_client", lambda config: client)
    config = PipelineConfig(tasks=("proof_writing", "proof_strategy"), questions_per_paper=5)
    output = tmp_path / "run"
    status = asyncio.run(run_collection(local_manifest, config, output))
    assert status["selected"] == 2
    assert status["paper_states"] == {"complete": 1}
    private = [
        json.loads(line) for line in (output / "problems.private.jsonl").read_text().splitlines()
    ]
    public = [
        json.loads(line) for line in (output / "problems.public.jsonl").read_text().splitlines()
    ]
    assert {q["prompt_type"] for q in private} == {"proof_writing", "proof_strategy"}
    assert all(
        q["answer"] and q["rubric"] and q["source_pdf_sha256"] and q["input_dag_hash"]
        for q in private
    )
    assert all(
        set(q) == set(PUBLIC_FIELDS) and "answer" not in q and "rubric" not in q for q in public
    )
    assert all("/home/" not in json.dumps(q) for q in private)
    calls = len(client.calls)
    again = asyncio.run(run_collection(local_manifest, config, output, resume=True))
    assert again["selected"] == 2
    assert len(client.calls) == calls
    assert "topic_filter" not in [schema for schema, _ in client.calls]


def test_rejected_paper_never_builds_dag_or_questions(tmp_path, local_manifest, monkeypatch):
    monkeypatch.setattr(
        "papers_to_proof_problems.screening.evidence.verify_mathlib", lambda root: None
    )

    def gate(**kwargs):
        return ({"assessment": {"decision": "reject"}}, kwargs["output"])

    monkeypatch.setattr("papers_to_proof_problems.screening.review.assess_paper", gate)
    build = AsyncMock(side_effect=AssertionError("Rejected paper reached DAG"))
    monkeypatch.setattr("papers_to_proof_problems.pipeline.build_dag", build)
    config = PipelineConfig(lean_topic_filter=True, mathlib_root=tmp_path)
    result = asyncio.run(run_collection(local_manifest, config, tmp_path / "run"))
    assert result["paper_states"] == {"rejected": 1}
    assert result["selected"] == 0
    build.assert_not_awaited()


def test_resume_refuses_changed_input_config_or_implementation(
    tmp_path, local_manifest, client, monkeypatch
):
    monkeypatch.setattr("papers_to_proof_problems.pipeline.make_client", lambda config: client)
    output = tmp_path / "run"
    config = PipelineConfig()
    asyncio.run(run_collection(local_manifest, config, output))
    with pytest.raises(ValueError, match="Output already exists"):
        asyncio.run(run_collection(local_manifest, config, output))
    with pytest.raises(ValueError, match="changed"):
        asyncio.run(
            run_collection(
                local_manifest, config.model_copy(update={"seed": 1}), output, resume=True
            )
        )
    local_manifest.papers[0].markdown_path.write_text("Changed paper text")
    with pytest.raises(ValueError, match="changed"):
        asyncio.run(run_collection(local_manifest, config, output, resume=True))


def test_failure_is_visible_and_resume_reuses_completed_dag_stages(
    tmp_path, local_manifest, client, monkeypatch
):
    monkeypatch.setattr("papers_to_proof_problems.pipeline.make_client", lambda config: client)
    original = client.call
    failed = False

    async def call(prompt, schema=None, **kwargs):
        nonlocal failed
        if schema.__name__ == "EnrichResult" and not failed:
            failed = True
            raise RuntimeError("Temporary provider failure")
        return await original(prompt, schema=schema, **kwargs)

    monkeypatch.setattr(client, "call", call)
    output = tmp_path / "run"
    config = PipelineConfig()
    status = asyncio.run(run_collection(local_manifest, config, output))
    assert status["paper_states"] == {"failed": 1}
    assert read_json(output / "papers/p/status.json")["failed_stage"] == "dag"
    status = asyncio.run(run_collection(local_manifest, config, output, resume=True))
    assert status["selected"] == 1
    assert sum(name == "DAG" for name, _ in client.calls) == 1


def test_quota_keeps_extras_in_audited_export(tmp_path, local_manifest, client, monkeypatch):
    monkeypatch.setattr("papers_to_proof_problems.pipeline.make_client", lambda config: client)
    config = PipelineConfig(tasks=("proof_writing", "proof_strategy"), target_per_conference=1)
    output = tmp_path / "run"
    result = asyncio.run(run_collection(local_manifest, config, output))
    assert result["selected"] == 1
    assert result["all_audited"] == 2


def test_checkpoint_tampering_is_detected(tmp_path):
    from papers_to_proof_problems.storage import Checkpoints

    cp = Checkpoints(tmp_path)
    operation = AsyncMock(return_value={"value": 1})
    asyncio.run(cp.call("stage", {"input": 1}, operation))
    artifact = read_json(tmp_path / "stage.json")
    artifact["result"]["value"] = 2
    write_json(tmp_path / "stage.json", artifact)
    with pytest.raises(ValueError, match="artifact changed"):
        asyncio.run(cp.call("stage", {"input": 1}, operation))


def test_run_directory_has_one_writer(tmp_path):
    from papers_to_proof_problems.storage import run_directory

    output = tmp_path / "run"
    with run_directory(output, {"same": 1}, resume=False):
        with pytest.raises(ValueError, match="Another controller"):
            with run_directory(output, {"same": 1}, resume=True):
                pass


def test_question_operation_failure_is_retryable_without_losing_dag(
    tmp_path, local_manifest, client, monkeypatch
):
    monkeypatch.setattr("papers_to_proof_problems.pipeline.make_client", lambda config: client)
    original = client.call
    fail = True

    async def call(prompt, schema=None, **kwargs):
        if schema.__name__ == "SyntheticQuestion" and fail:
            raise RuntimeError("Temporary question failure")
        return await original(prompt, schema=schema, **kwargs)

    monkeypatch.setattr(client, "call", call)
    output = tmp_path / "run"
    status = asyncio.run(run_collection(local_manifest, PipelineConfig(), output))
    assert status["paper_states"] == {"failed": 1}
    assert read_json(output / "papers/p/status.json")["failed_stage"] == "questions"
    fail = False
    status = asyncio.run(run_collection(local_manifest, PipelineConfig(), output, resume=True))
    assert status["selected"] == 1 and status["paper_states"] == {"complete": 1}
    assert sum(name == "DAG" for name, _ in client.calls) == 1


def test_completed_output_tampering_cannot_be_reexported(
    tmp_path, local_manifest, client, monkeypatch
):
    monkeypatch.setattr("papers_to_proof_problems.pipeline.make_client", lambda config: client)
    output = tmp_path / "run"
    asyncio.run(run_collection(local_manifest, PipelineConfig(), output))
    path = output / "papers/p/proof_writing/problems.json"
    rows = read_json(path)
    rows[0]["answer"] = "An edited answer"
    write_json(path, rows)
    with pytest.raises(ValueError, match="Completed paper artifact changed"):
        asyncio.run(run_collection(local_manifest, PipelineConfig(), output, resume=True))


def test_missing_credentials_fail_before_creating_a_run(tmp_path, local_manifest, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    output = tmp_path / "run"
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        asyncio.run(run_collection(local_manifest, PipelineConfig(), output))
    assert not output.exists()
