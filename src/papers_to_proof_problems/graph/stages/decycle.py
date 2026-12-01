"""Deterministic cycle detection with bounded, LLM-guided edge repair.

The graph contract uses child -> parent edges.  Every non-overview node must
have exactly one primary parent, primary edges must lead to the single overview
root, and the complete edge set must be acyclic.  The LLM is allowed to propose
only edge edits; deterministic code applies the patch and gates acceptance.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, deque

from papers_to_proof_problems.graph.schemas import DAG, CycleRepairPatch
from papers_to_proof_problems.ontology import current_domain
from papers_to_proof_problems.providers.client import LLMClient, fill_template, load_prompt

logger = logging.getLogger(__name__)


class CycleRepairError(RuntimeError):
    """Raised when a graph cannot be made structurally valid in the budget."""

    def __init__(self, message: str, *, repairs: list[dict] | None = None):
        super().__init__(message)
        self.repairs = repairs or []


def _edge_id(index: int) -> str:
    return f"edge_{index:04d}"


def _annotated_edges(dag: DAG) -> list[dict]:
    return [
        {"edge_id": _edge_id(i), **edge.model_dump(by_alias=True)}
        for i, edge in enumerate(dag.edges)
    ]


def endpoint_issues(dag: DAG) -> list[str]:
    """Return errors for edges whose endpoints are not declared nodes."""
    node_ids = {node.id for node in dag.nodes}
    issues = []
    for i, edge in enumerate(dag.edges):
        if edge.from_ not in node_ids:
            issues.append(f"{_edge_id(i)} has unknown source {edge.from_!r}")
        if edge.to not in node_ids:
            issues.append(f"{_edge_id(i)} has unknown target {edge.to!r}")
    return issues


def node_id_issues(dag: DAG) -> list[str]:
    """Return errors for empty or duplicate node IDs."""
    node_ids = [node.id for node in dag.nodes]
    issues = []
    if any(not node_id for node_id in node_ids):
        issues.append("all nodes must have a non-empty ID")
    duplicates = sorted(node_id for node_id, count in Counter(node_ids).items() if count > 1)
    if duplicates:
        issues.append(f"duplicate node IDs: {duplicates}")
    return issues


def overview_issues(dag: DAG) -> list[str]:
    """Return root-cardinality errors, which edge-only repair cannot fix."""
    count = sum(node.type == "overview" for node in dag.nodes)
    if count != 1:
        return [f"expected exactly one overview root; found {count}"]
    return []


def _adjacency(dag: DAG, *, primary_only: bool = False) -> dict[str, list[str]]:
    node_ids = {node.id for node in dag.nodes}
    adjacency = {node.id: [] for node in dag.nodes}
    for edge in dag.edges:
        if primary_only and not edge.is_primary:
            continue
        if edge.from_ in node_ids and edge.to in node_ids:
            adjacency[edge.from_].append(edge.to)
    return adjacency


def cyclic_components(dag: DAG, *, primary_only: bool = False) -> list[list[str]]:
    """Return cyclic SCCs in deterministic node order using Tarjan's algorithm."""
    adjacency = _adjacency(dag, primary_only=primary_only)
    order = {node.id: i for i, node in enumerate(dag.nodes)}
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def visit(node_id: str) -> None:
        nonlocal index
        indices[node_id] = lowlinks[node_id] = index
        index += 1
        stack.append(node_id)
        on_stack.add(node_id)

        for parent_id in adjacency[node_id]:
            if parent_id not in indices:
                visit(parent_id)
                lowlinks[node_id] = min(lowlinks[node_id], lowlinks[parent_id])
            elif parent_id in on_stack:
                lowlinks[node_id] = min(lowlinks[node_id], indices[parent_id])

        if lowlinks[node_id] != indices[node_id]:
            return
        component = []
        while True:
            member = stack.pop()
            on_stack.remove(member)
            component.append(member)
            if member == node_id:
                break
        is_self_loop = len(component) == 1 and component[0] in adjacency[component[0]]
        if len(component) > 1 or is_self_loop:
            components.append(sorted(component, key=order.__getitem__))

    for node in dag.nodes:
        if node.id not in indices:
            visit(node.id)

    components.sort(key=lambda c: min(order[node_id] for node_id in c))
    return components


def _shortest_cycle_witness(
    dag: DAG,
    component: list[str],
    *,
    primary_only: bool = False,
) -> tuple[list[str], list[str]]:
    """Return one shortest node/edge-ID cycle inside an SCC."""
    members = set(component)
    adjacency: dict[str, list[tuple[str, str]]] = {node_id: [] for node_id in component}
    for i, edge in enumerate(dag.edges):
        if primary_only and not edge.is_primary:
            continue
        if edge.from_ in members and edge.to in members:
            adjacency[edge.from_].append((edge.to, _edge_id(i)))

    best_nodes: list[str] | None = None
    best_edges: list[str] | None = None
    for start in component:
        queue = deque([(start, [start], [])])
        distances = {start: 0}
        while queue:
            node_id, path_nodes, path_edges = queue.popleft()
            for next_id, edge_id in adjacency[node_id]:
                if next_id == start:
                    candidate_nodes = path_nodes + [start]
                    candidate_edges = path_edges + [edge_id]
                    if best_edges is None or len(candidate_edges) < len(best_edges):
                        best_nodes, best_edges = candidate_nodes, candidate_edges
                    continue
                next_distance = len(path_edges) + 1
                if next_id not in distances or next_distance < distances[next_id]:
                    distances[next_id] = next_distance
                    queue.append(
                        (
                            next_id,
                            path_nodes + [next_id],
                            path_edges + [edge_id],
                        )
                    )

    if best_nodes is None or best_edges is None:  # pragma: no cover - SCC invariant
        raise AssertionError(f"No cycle witness found for cyclic SCC {component}")
    return best_nodes, best_edges


def primary_tree_issues(dag: DAG) -> list[str]:
    """Check the child->parent primary-edge spanning-tree contract."""
    overviews = [node.id for node in dag.nodes if node.type == "overview"]
    if len(overviews) != 1:
        return overview_issues(dag)

    root_id = overviews[0]
    parents: dict[str, list[str]] = {node.id: [] for node in dag.nodes}
    for edge in dag.edges:
        if edge.is_primary and edge.from_ in parents and edge.to in parents:
            parents[edge.from_].append(edge.to)

    issues = []
    for node in dag.nodes:
        expected = 0 if node.id == root_id else 1
        actual = len(parents[node.id])
        if actual != expected:
            issues.append(f"node {node.id!r} has {actual} primary parents; expected {expected}")

    # Acyclicity is checked separately.  When parent counts are otherwise
    # well-formed, ensure every chain actually terminates at the overview.
    if not issues and not cyclic_components(dag, primary_only=True):
        for node in dag.nodes:
            current = node.id
            seen = set()
            while current != root_id and current not in seen:
                seen.add(current)
                current = parents[current][0]
            if current != root_id:
                issues.append(f"primary-parent chain from {node.id!r} does not reach {root_id!r}")
    return issues


def structural_issues(dag: DAG) -> list[str]:
    """Return all hard structural failures relevant to cycle repair."""
    issues = node_id_issues(dag) + endpoint_issues(dag)
    all_cycles = cyclic_components(dag)
    if all_cycles:
        issues.append(f"complete graph has {len(all_cycles)} cyclic component(s)")
    primary_cycles = cyclic_components(dag, primary_only=True)
    if primary_cycles:
        issues.append(f"primary-edge graph has {len(primary_cycles)} cyclic component(s)")
    issues.extend(primary_tree_issues(dag))
    return issues


def cycle_report(dag: DAG) -> dict:
    """Build compact SCC context and representative cycles for the repair prompt."""
    edge_rows = _annotated_edges(dag)
    primary_components = cyclic_components(dag, primary_only=True)
    primary_cyclic_nodes = {node_id for component in primary_components for node_id in component}

    def describe_components(
        components: list[list[str]],
        *,
        primary_only: bool,
    ) -> list[dict]:
        described = []
        prefix = "primary_scc" if primary_only else "scc"
        for component_index, component in enumerate(components, 1):
            members = set(component)
            witness_nodes, witness_edges = _shortest_cycle_witness(
                dag,
                component,
                primary_only=primary_only,
            )
            row = {
                "component_id": f"{prefix}_{component_index:03d}",
                "node_ids": component,
                "internal_edge_ids": [
                    edge["edge_id"]
                    for edge in edge_rows
                    if edge["from"] in members
                    and edge["to"] in members
                    and (not primary_only or edge["is_primary"])
                ],
                "representative_shortest_cycle": {
                    "node_ids": witness_nodes,
                    "edge_ids": witness_edges,
                },
            }
            if not primary_only:
                row["contains_primary_cycle"] = bool(members & primary_cyclic_nodes)
            described.append(row)
        return described

    return {
        "edge_direction": "child_to_parent",
        "structural_issues": structural_issues(dag),
        "cyclic_components": describe_components(
            cyclic_components(dag),
            primary_only=False,
        ),
        "primary_cyclic_components": describe_components(
            primary_components,
            primary_only=True,
        ),
    }


def _compact_nodes(dag: DAG) -> list[dict]:
    def trim(value: str | None, limit: int = 1600) -> str | None:
        if value is None or len(value) <= limit:
            return value
        return value[:limit] + " ... [truncated]"

    return [
        {
            "id": node.id,
            "type": node.type,
            "title": node.title,
            "summary": trim(node.summary),
            "formal_statement": trim(node.formal_statement),
            "importance": node.importance,
        }
        for node in dag.nodes
    ]


def _build_prompt(dag: DAG, previous_feedback: str = "") -> str:
    domain = current_domain()
    return fill_template(
        load_prompt("stage2_1_decycle.txt"),
        PERSONA=domain.persona,
        PAPER_DESCRIPTOR=domain.paper_descriptor,
        CYCLE_REPORT_JSON=json.dumps(cycle_report(dag), indent=2),
        ALL_NODES_JSON=json.dumps(_compact_nodes(dag), indent=2),
        ALL_EDGES_JSON=json.dumps(_annotated_edges(dag), indent=2),
        PREVIOUS_FEEDBACK=(previous_feedback or "No previous repair attempt has failed."),
    )


def apply_patch(dag: DAG, patch: CycleRepairPatch) -> DAG:
    """Apply a validated edge-only patch; reject unknown IDs/endpoints."""
    annotated = _annotated_edges(dag)
    by_id = {edge["edge_id"]: i for i, edge in enumerate(annotated)}
    remove_ids = [removal.edge_id for removal in patch.remove_edges]
    unknown = sorted(set(remove_ids) - set(by_id))
    if unknown:
        raise CycleRepairError(f"patch references unknown edge IDs: {unknown}")

    remove_indices = {by_id[edge_id] for edge_id in remove_ids}
    edges = [edge for i, edge in enumerate(dag.edges) if i not in remove_indices]
    node_ids = {node.id for node in dag.nodes}
    for addition in patch.add_edges:
        edge = addition.edge
        if edge.from_ not in node_ids or edge.to not in node_ids:
            raise CycleRepairError(
                f"added edge {edge.from_!r}->{edge.to!r} has an unknown endpoint"
            )
        if edge.from_ == edge.to:
            raise CycleRepairError("patch may not add a self-loop")
        key = (edge.from_, edge.to, edge.relation, edge.is_primary)
        existing = {(e.from_, e.to, e.relation, e.is_primary) for e in edges}
        if key not in existing:
            edges.append(edge)

    if len(edges) == len(dag.edges) and all(a == b for a, b in zip(edges, dag.edges)):
        raise CycleRepairError("patch made no edge changes")

    return DAG(
        paper_title=dag.paper_title,
        paper_url=dag.paper_url,
        nodes=dag.nodes,
        edges=edges,
    )


async def run(
    dag: DAG,
    client: LLMClient | None,
    *,
    max_rounds: int = 3,
    dry_run: bool = False,
) -> tuple[DAG, list[dict]]:
    """Repair cycles and primary-tree violations, or fail closed.

    Returns the repaired DAG and an audit log containing every proposed patch.
    If the input already satisfies the hard invariants, no LLM call is made.
    """
    issues = structural_issues(dag)
    if not issues:
        logger.info("Cycle repair: graph already passes deterministic checks.")
        return dag, []

    unrepairable_issues = node_id_issues(dag) + overview_issues(dag)
    if unrepairable_issues:
        raise CycleRepairError("; ".join(unrepairable_issues))

    if dry_run:
        print("=== CYCLE REPAIR PROMPT ===")
        prompt = _build_prompt(dag)
        print(prompt[:4000] + " ..." if len(prompt) > 4000 else prompt)
        return dag, []

    if client is None:
        raise CycleRepairError("an LLM client is required to repair graph cycles")
    if max_rounds < 1:
        raise CycleRepairError(
            f"graph is structurally invalid and max_rounds={max_rounds}: {issues}"
        )

    repairs: list[dict] = []
    feedback = ""
    current = dag
    for round_index in range(1, max_rounds + 1):
        logger.info(
            "Cycle repair round %d/%d: %s",
            round_index,
            max_rounds,
            "; ".join(structural_issues(current)),
        )
        prompt = _build_prompt(current, feedback)
        try:
            data = await client.call(prompt, schema=CycleRepairPatch)
            patch = CycleRepairPatch.model_validate(data)
        except Exception as exc:
            repairs.append(
                {
                    "round": round_index,
                    "before": cycle_report(current),
                    "call_error": f"{type(exc).__name__}: {exc}",
                }
            )
            raise CycleRepairError(
                f"cycle repair round {round_index} failed before a patch "
                f"could be applied: {type(exc).__name__}: {exc}",
                repairs=repairs,
            ) from exc
        log_entry = {
            "round": round_index,
            "before": cycle_report(current),
            "patch": patch.model_dump(by_alias=True),
        }
        try:
            candidate = apply_patch(current, patch)
        except CycleRepairError as exc:
            feedback = f"Round {round_index} patch was rejected: {exc}"
            log_entry["rejected"] = str(exc)
            repairs.append(log_entry)
            continue

        remaining = structural_issues(candidate)
        log_entry["after_issues"] = remaining
        repairs.append(log_entry)
        current = candidate
        if not remaining:
            logger.info("Cycle repair complete after %d round(s).", round_index)
            return current, repairs
        feedback = f"Round {round_index} left these deterministic failures: " + "; ".join(remaining)

    raise CycleRepairError(
        f"cycle repair exhausted {max_rounds} round(s): " + "; ".join(structural_issues(current)),
        repairs=repairs,
    )
