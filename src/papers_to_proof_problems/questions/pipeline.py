"""Generate distinct theorem problems; refine and audit each before admission."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

from papers_to_proof_problems.graph.schemas import DAG, Node
from papers_to_proof_problems.ontology import current_domain
from papers_to_proof_problems.providers.client import fill_template
from papers_to_proof_problems.questions.context_recovery import recover_context
from papers_to_proof_problems.questions.question_context import (
    assess_context_sufficiency,
    build_proof_context,
)
from papers_to_proof_problems.questions.schemas import (
    AUDIT_SCHEMA,
    PROMPT_TYPE_SCHEMA,
    REFINEMENT_SCHEMA,
    ContextSufficiencyAssessment,
    canonical_prompt_type,
)
from papers_to_proof_problems.storage import Checkpoints, digest, now, write_json

RESOURCES = Path(__file__).parent


def normalized_problem(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def is_duplicate(question: dict, accepted: list[dict]) -> bool:
    text = normalized_problem(question["question"])
    words = set(text.split())
    if not words:
        return True
    for other in accepted:
        previous = normalized_problem(other["question"])
        union = words | set(previous.split())
        if text == previous or len(words & set(previous.split())) / len(union) >= 0.9:
            return True
    return False


def sample_targets(dag: DAG, task: str, seed: int) -> list[Node]:
    """Match the production sampler: each theorem once, without difficulty steering."""
    material = f"{seed}\0{task}\0{dag.paper_title}\0{dag.paper_url or ''}"
    stable_seed = int.from_bytes(bytes.fromhex(digest(material))[:8], "big")
    targets = [n for n in dag.nodes if n.type == "theorem"]
    random.Random(stable_seed).shuffle(targets)
    return targets


def target_is_bound(question: dict, target: str, task: str) -> bool:
    if task == "proof_strategy":
        return (
            question.get("original_target_node_id")
            == target
            == question.get("selected_target_node_id")
        )
    return question.get("node_id") == target


def audit_payload(question: dict, task: str, target: Node, context: DAG) -> dict:
    """Hide difficulty and rubric from the judge; include source evidence."""
    reference = "ground_truth_proof" if task == "proof_writing" else "reference_strategy"
    return {
        "question": question["question"],
        reference: question[reference],
        "source_target_node": target.model_dump(by_alias=True),
        "source_context_dag": context.model_dump(by_alias=True),
    }


def audit_passes(audit: dict) -> bool:
    if audit["verdict"] != "pass" or audit["checks"].get("source_faithful") is not True:
        return False
    return all(
        value is (False if key == "depends_on_hidden_source_knowledge" else True)
        for key, value in audit["checks"].items()
    )


def valid_question(question: dict, task: str, target: str, context: DAG) -> bool:
    if not target_is_bound(question, target, task) or not question["question"].strip():
        return False
    if not question["rubric"] or sum(r["points"] for r in question["rubric"]) <= 0:
        return False
    if any(r["points"] < 0 or not r["criterion"].strip() for r in question["rubric"]):
        return False
    if any(
        node not in {n.id for n in context.nodes} for node in question.get("depends_on_nodes", [])
    ):
        return False
    if task == "proof_writing":
        return bool(question["ground_truth_proof"].strip())
    return bool(question["reference_strategy"]["main_obstacle"].strip())


async def generate_target(
    target: Node, context: DAG, task: str, client, checkpoints: Checkpoints
) -> tuple[dict | None, dict]:
    """The same target and source context survive generation, refinement, and audit."""
    ontology = current_domain()
    prompt = fill_template(
        (RESOURCES / "prompts" / f"{task}.txt").read_text(),
        TARGET_NODE_JSON=target.model_dump_json(by_alias=True),
        DAG_JSON=context.model_dump_json(by_alias=True),
        PERSONA=ontology.persona,
        PAPER_DESCRIPTOR=ontology.paper_descriptor,
    )

    async def generate():
        data = await client.call(prompt, schema=PROMPT_TYPE_SCHEMA[task])
        return PROMPT_TYPE_SCHEMA[task].model_validate(data).model_dump()

    question = await checkpoints.call("generation", prompt, generate)
    if not valid_question(question, task, target.id, context):
        return None, {"status": "invalid_generation"}
    refinement_prompt = fill_template(
        (RESOURCES / "refinement" / f"refine_{task}.txt").read_text(),
        QUESTION_JSON=json.dumps(question, ensure_ascii=False),
    )

    async def refine():
        data = await client.call(refinement_prompt, schema=REFINEMENT_SCHEMA[task])
        return REFINEMENT_SCHEMA[task].model_validate(data).model_dump()

    refinement = await checkpoints.call("refinement", refinement_prompt, refine)
    id_field = "node_id" if task == "proof_writing" else "selected_target_node_id"
    if (
        refinement[id_field] != target.id
        or refinement["original_question"] != question["question"]
        or not refinement["refined_question"].strip()
    ):
        return None, {"status": "refinement_mismatch", "refinement": refinement}
    question = {**question, "question": refinement["refined_question"]}
    payload = audit_payload(question, task, target, context)
    audit_prompt = fill_template(
        (RESOURCES / "audit" / f"audit_{task}.txt").read_text(),
        QUESTION_JSON=json.dumps(payload, ensure_ascii=False),
    )

    async def audit():
        data = await client.call(audit_prompt, schema=AUDIT_SCHEMA[task])
        return AUDIT_SCHEMA[task].model_validate(data).model_dump()

    assessment = await checkpoints.call("audit", audit_prompt, audit)
    report = {
        "status": "accepted" if audit_passes(assessment) else "audit_rejected",
        "audit": assessment,
        "refinement": refinement,
    }
    return (question if audit_passes(assessment) else None), report


async def generate_problems(
    dag: DAG,
    paper: str,
    task: str,
    client,
    output: Path,
    count: int = 5,
    seed: int = 0,
    recover: bool = True,
    on_progress=None,
) -> tuple[list[dict], dict]:
    canonical_prompt_type(task)
    accepted: list[dict] = []
    reports: dict[str, dict] = {}
    rejected_contexts: list[tuple[Node, dict]] = []

    def save():
        operational_errors = sum(
            report.get("status") == "operational_error"
            or report.get("recovery", {}).get("status") == "operational_error"
            for report in reports.values()
        )
        report = {
            "task": task,
            "requested": count,
            "accepted": len(accepted),
            "targets_attempted": len(reports),
            "targets": reports,
            "operational_errors": operational_errors,
            "updated_at": now(),
        }
        write_json(output / "progress.json", {"questions": accepted, **report})
        if on_progress:
            on_progress(accepted, report)
        return report

    async def attempt(target, context, phase):
        cp = Checkpoints(output / digest(target.id) / phase)

        async def assess():
            return (
                await assess_context_sufficiency(target, context, client, prompt_type=task)
            ).model_dump()

        assessment = ContextSufficiencyAssessment.model_validate(
            await cp.call("context", context.model_dump(by_alias=True), assess)
        ).model_dump()
        if not assessment["sufficient"]:
            return None, {"status": "insufficient_context", "context_assessment": assessment}
        question, report = await generate_target(target, context, task, client, cp)
        return question, {**report, "context_assessment": assessment}

    for target in sample_targets(dag, task, seed):
        if len(accepted) >= count:
            break
        try:
            question, report = await attempt(
                target, build_proof_context(dag, target.id), "ordinary"
            )
            if report["status"] == "insufficient_context" and target.formal_statement:
                rejected_contexts.append((target, report["context_assessment"]))
            if question is not None:
                if is_duplicate(question, accepted):
                    report["status"] = "duplicate"
                else:
                    accepted.append(question)
            reports[target.id] = report
        except Exception as exc:
            reports[target.id] = {
                "status": "operational_error",
                "error": f"{type(exc).__name__}: {exc}",
            }
        save()

    if recover:
        for target, assessment in rejected_contexts:
            if len(accepted) >= count:
                break
            cp = Checkpoints(output / digest(target.id) / "recovery")
            try:

                async def retrieve():
                    plan, context, receipts = await recover_context(
                        dag, target, paper, assessment, client
                    )
                    return {
                        "plan": plan.model_dump(),
                        "context": context.model_dump(by_alias=True) if context else None,
                        "source_spans": receipts,
                    }

                recovery = await cp.call(
                    "source_context", [dag.model_dump(by_alias=True), paper, assessment], retrieve
                )
                if recovery["context"] is None:
                    reports[target.id]["recovery"] = {"status": "unrecoverable", **recovery}
                else:
                    question, report = await attempt(
                        target, DAG.model_validate(recovery["context"]), "recovered"
                    )
                    reports[target.id]["recovery"] = {
                        **report,
                        "plan": recovery["plan"],
                        "source_spans": recovery["source_spans"],
                    }
                    if question is not None:
                        if is_duplicate(question, accepted):
                            reports[target.id]["recovery"]["status"] = "duplicate"
                        else:
                            accepted.append(question)
            except Exception as exc:
                reports[target.id]["recovery"] = {
                    "status": "operational_error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            save()
    return accepted, save()
