"""Stage 3: Validation & enrichment of the assembled DAG."""

from __future__ import annotations

import json
import logging
import re
import sys

from papers_to_proof_problems.graph.schemas import DAG, ValidationResult
from papers_to_proof_problems.graph.stages import decycle
from papers_to_proof_problems.ontology import current_domain
from papers_to_proof_problems.providers.client import (
    LLMClient,
    check_paper_length,
    fill_template,
    load_prompt,
)

logger = logging.getLogger(__name__)


def _domain_vars() -> dict[str, str]:
    d = current_domain()
    return {
        "PERSONA": d.persona,
        "PAPER_DESCRIPTOR": d.paper_descriptor,
    }


async def _validate_once(dag: DAG, paper: str, client: LLMClient) -> ValidationResult:
    paper = check_paper_length(paper)
    prompt = fill_template(
        load_prompt("stage3_validate.txt"),
        PAPER_CONTENT=paper,
        FULL_DAG_JSON=json.dumps(dag.model_dump(by_alias=True), indent=2),
        **_domain_vars(),
    )
    data = await client.call(prompt, schema=ValidationResult)
    return ValidationResult.model_validate(data)


def _apply_fixes(dag: DAG, result: ValidationResult) -> DAG:
    """Apply auto-fixable suggestions (new nodes, new edges, removals)."""
    nodes = list(dag.nodes)
    edges = list(dag.edges)

    for node in result.suggested_new_nodes:
        if not any(n.id == node.id for n in nodes):
            nodes.append(node)
            logger.info("  Auto-added node: %s (%s)", node.id, node.title)

    removals = set(result.suggested_removals)
    if removals:
        node_removals = {item for item in removals if not item.startswith("edge:")}
        edge_removals: set[tuple[str, str, str, bool | None]] = set()
        for item in removals - node_removals:
            match = re.fullmatch(
                r"edge:(.+?)->(.+?):([^:]+?)(?::primary=(true|false))?",
                item,
            )
            if match:
                from_id, to_id, relation, primary = match.groups()
                edge_removals.add(
                    (
                        from_id,
                        to_id,
                        relation,
                        None if primary is None else primary == "true",
                    )
                )

        nodes = [n for n in nodes if n.id not in node_removals]
        edges = [
            e
            for e in edges
            if e.from_ not in node_removals
            and e.to not in node_removals
            and not any(
                e.from_ == from_id
                and e.to == to_id
                and e.relation == relation
                and (primary is None or e.is_primary == primary)
                for from_id, to_id, relation, primary in edge_removals
            )
        ]
        logger.info(
            "  Removed %d node(s) and %d edge selector(s).",
            len(node_removals),
            len(edge_removals),
        )

    # Apply additions after removals: a requested replacement edge may be safe
    # only after the old edge is gone. Never auto-add an edge that closes a
    # directed path back to its source. Otherwise validation can repeatedly
    # reintroduce the same cycle after the deterministic repair gate removes it.
    node_ids = {node.id for node in nodes}
    for edge in result.suggested_new_edges:
        if any(e.from_ == edge.from_ and e.to == edge.to for e in edges):
            continue
        if edge.from_ not in node_ids or edge.to not in node_ids:
            logger.warning(
                "  Skipped auto-edge with unknown endpoint: %s -> %s",
                edge.from_,
                edge.to,
            )
            continue
        if _has_directed_path(edges, edge.to, edge.from_):
            logger.warning(
                "  Skipped cycle-creating auto-edge: %s -> %s",
                edge.from_,
                edge.to,
            )
            continue
        edges.append(edge)
        logger.info("  Auto-added edge: %s -> %s (%s)", edge.from_, edge.to, edge.relation)

    return DAG(
        paper_title=dag.paper_title,
        paper_url=dag.paper_url,
        nodes=nodes,
        edges=edges,
    )


def _has_directed_path(edges: list, start: str, goal: str) -> bool:
    """Whether the child-to-parent edge set already connects start to goal."""
    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge.from_, []).append(edge.to)
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(adjacency.get(node, []))
    return False


async def run(
    dag: DAG,
    paper: str,
    client: LLMClient | None,
    *,
    dry_run: bool = False,
) -> tuple[DAG, ValidationResult]:
    logger.info(
        "Stage 3: Validating DAG (%d nodes, %d edges) ...",
        len(dag.nodes),
        len(dag.edges),
    )

    if dry_run:
        print("=== STAGE 3 PROMPT ===")
        prompt = fill_template(
            load_prompt("stage3_validate.txt"),
            PAPER_CONTENT="[paper content]",
            FULL_DAG_JSON=json.dumps(dag.model_dump(by_alias=True), indent=2),
            **_domain_vars(),
        )
        print(prompt[:2000] + " ..." if len(prompt) > 2000 else prompt)
        return dag, ValidationResult(is_valid=True)

    result = await _validate_once(dag, paper, client)  # type: ignore[arg-type]

    # Apply auto-fixable issues and re-validate once
    has_fixes = (
        result.suggested_new_nodes or result.suggested_new_edges or result.suggested_removals
    )
    if has_fixes:
        n_fixes = (
            len(result.suggested_new_nodes)
            + len(result.suggested_new_edges)
            + len(result.suggested_removals)
        )
        logger.info("Stage 3: Applying %d auto-fixes, re-validating ...", n_fixes)
        dag = _apply_fixes(dag, result)
        result = await _validate_once(dag, paper, client)  # type: ignore[arg-type]

    # Print remaining issues to stderr
    for issue in result.issues:
        print(
            f"[{issue.severity.upper()}] Check {issue.check_number}: {issue.description}",
            file=sys.stderr,
        )

    logger.info(
        "Stage 3 complete: valid=%s, %d remaining issues.",
        result.is_valid,
        len(result.issues),
    )
    return dag, result


async def run_with_cycle_repair(
    dag: DAG,
    paper: str,
    client: LLMClient | None,
    *,
    max_cycle_repair_rounds: int = 3,
    max_validation_rounds: int = 3,
    dry_run: bool = False,
) -> tuple[DAG, ValidationResult, list[dict]]:
    """Validate and repair until the same edge set passes both gates.

    Validation may add or remove edges, while cycle repair may redirect them.
    Repeating the pair ensures the final published graph—not its predecessor—is
    the graph most recently reviewed by the content validator.
    """
    if max_validation_rounds < 1:
        raise ValueError("max_validation_rounds must be at least 1")

    current = dag
    all_repairs: list[dict] = []
    for validation_round in range(1, max_validation_rounds + 1):
        try:
            current, result = await run(
                current,
                paper,
                client,
                dry_run=dry_run,
            )
        except Exception as exc:
            all_repairs.append(
                {
                    "validation_round": validation_round,
                    "validation_error": f"{type(exc).__name__}: {exc}",
                }
            )
            raise decycle.CycleRepairError(
                f"validation round {validation_round} failed: {type(exc).__name__}: {exc}",
                repairs=all_repairs,
            ) from exc
        try:
            repaired, repairs = await decycle.run(
                current,
                client,
                max_rounds=max_cycle_repair_rounds,
                dry_run=dry_run,
            )
        except decycle.CycleRepairError as exc:
            all_repairs.extend(
                {"validation_round": validation_round, **entry} for entry in exc.repairs
            )
            raise decycle.CycleRepairError(
                str(exc),
                repairs=all_repairs,
            ) from exc

        all_repairs.extend({"validation_round": validation_round, **entry} for entry in repairs)
        if not repairs:
            return repaired, result, all_repairs
        current = repaired

    raise decycle.CycleRepairError(
        "validation/cycle repair did not stabilize after "
        f"{max_validation_rounds} validation round(s)",
        repairs=all_repairs,
    )
