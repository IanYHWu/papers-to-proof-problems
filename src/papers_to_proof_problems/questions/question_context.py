"""Build compact, proof-relevant DAG contexts and assess their sufficiency."""

from __future__ import annotations

import json
from pathlib import Path

from papers_to_proof_problems.graph.schemas import DAG, Node
from papers_to_proof_problems.providers.client import fill_template
from papers_to_proof_problems.questions.schemas import ContextSufficiencyAssessment

_PROMPT_PATH = Path(__file__).parent / "prompts" / "context_sufficiency.txt"


def build_proof_context(dag: DAG, target_node_id: str) -> DAG:
    """Return the target's relation-aware proof cone.

    DAG edges point from a result toward prerequisites for ``depends_on`` and
    ``cites``, while proof nodes point toward results for ``proves``.  We
    therefore traverse those relations in opposite directions.  An overview
    node is retained as lightweight paper-level orientation.
    """
    nodes_by_id = {node.id: node for node in dag.nodes}
    if target_node_id not in nodes_by_id:
        raise ValueError(f"Unknown target node: {target_node_id}")

    outgoing: dict[str, list[str]] = {}
    incoming_proves: dict[str, list[str]] = {}
    for edge in dag.edges:
        if edge.relation in {"depends_on", "cites"}:
            outgoing.setdefault(edge.from_, []).append(edge.to)
        elif edge.relation == "proves":
            incoming_proves.setdefault(edge.to, []).append(edge.from_)

    included = {target_node_id}
    frontier = [target_node_id]
    while frontier:
        current = frontier.pop()
        neighbours = outgoing.get(current, []) + incoming_proves.get(current, [])
        for neighbour in neighbours:
            if neighbour in nodes_by_id and neighbour not in included:
                included.add(neighbour)
                frontier.append(neighbour)

    included.update(node.id for node in dag.nodes if node.type == "overview")
    return DAG(
        paper_title=dag.paper_title,
        paper_url=dag.paper_url,
        nodes=[node for node in dag.nodes if node.id in included],
        edges=[edge for edge in dag.edges if edge.from_ in included and edge.to in included],
    )


def deterministic_context_issue(target: Node, context: DAG) -> str | None:
    """Return an obvious insufficiency reason, leaving nuanced cases to an LLM."""
    statement = (target.formal_statement or "").strip()
    if not statement:
        return "target theorem has no formal statement"
    evidence = [
        (node.proof_content or "").strip()
        for node in context.nodes
        if node.id == target.id or node.type in {"lemma", "proposition", "claim", "proof_technique"}
    ]
    evidence.extend(
        (node.source_text_excerpt or "").strip() for node in context.nodes if node.id == target.id
    )
    if not any(len(item) >= 80 for item in evidence):
        return "proof cone contains no substantive proof evidence"
    return None


async def assess_context_sufficiency(
    target: Node,
    context: DAG,
    client,
    *,
    prompt_type: str,
) -> ContextSufficiencyAssessment:
    """Check whether the compact context supports faithful question generation."""
    deterministic_issue = deterministic_context_issue(target, context)
    if deterministic_issue:
        return ContextSufficiencyAssessment(
            target_node_id=target.id,
            prompt_type=prompt_type,
            sufficient=False,
            reason=deterministic_issue,
            missing_information=[deterministic_issue],
        )

    template = _PROMPT_PATH.read_text()
    prompt = fill_template(
        template,
        PROMPT_TYPE=prompt_type,
        TARGET_NODE_JSON=json.dumps(target.model_dump(by_alias=True), indent=2),
        CONTEXT_DAG_JSON=json.dumps(context.model_dump(by_alias=True), indent=2),
    )
    data = await client.call(prompt, schema=ContextSufficiencyAssessment)
    assessment = ContextSufficiencyAssessment.model_validate(data)
    if assessment.target_node_id != target.id:
        return assessment.model_copy(
            update={
                "target_node_id": target.id,
                "sufficient": False,
                "reason": "context assessor returned the wrong target node id",
                "missing_information": ["target identity could not be verified"],
            }
        )
    return assessment
