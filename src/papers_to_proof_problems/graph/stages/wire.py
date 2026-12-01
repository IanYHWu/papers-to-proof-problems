"""Stage 2: Wiring (edge extraction) with all-at-once or per-node strategies."""

from __future__ import annotations

import asyncio
import json
import logging

from pydantic import BaseModel

from papers_to_proof_problems.graph.schemas import Edge, Node
from papers_to_proof_problems.ontology import current_domain
from papers_to_proof_problems.providers.client import LLMClient, fill_template, load_prompt


class _EdgesResponse(BaseModel):
    """Wrapper for schema validation of wiring responses."""

    edges: list[Edge]


logger = logging.getLogger(__name__)

BATCH_SIZE = 4
MAX_CONCURRENCY = 5


def _domain_vars() -> dict[str, str]:
    d = current_domain()
    return {
        "PERSONA": d.persona,
        "PAPER_DESCRIPTOR": d.paper_descriptor,
        "EDGE_RELATION_DOCS": d.edge_relation_docs(),
    }


# ---------------------------------------------------------------------------
# Batch prompt template (used when batching >1 node per LLM call)
# ---------------------------------------------------------------------------
_BATCH_PROMPT = """\
You are given a set of target nodes and a list of all nodes extracted from a {{PAPER_DESCRIPTOR}}. Your task is to identify the relationships FROM each target node TO other nodes.

## Edge Semantics

Each edge goes FROM a child node TO a parent node. The parent is "higher-level" — it provides context, states a more general result, or is logically upstream.

{{EDGE_RELATION_DOCS}}

## Acyclicity Is a Hard Constraint

Conceptually assign the `overview` hierarchy rank 0 and place all other nodes
below their parents. Every returned edge must point from a larger rank to a
strictly smaller rank, toward the overview.

- Never emit a self-loop, duplicate edge, or reciprocal pair `A -> B` and
  `B -> A`, even with different relation labels.
- Never encode the same conceptual relationship in both directions. For
  example, use `proof -> theorem` with `proves`; do not also add
  `theorem -> proof` with `depends_on`.
- For theorem/lemma relationships, choose one hierarchy-consistent direction,
  never both directions under different labels.
- Secondary edges are optional. Omit uncertain or speculative cross-links.

## Instructions

For each target node:
1. Identify its PRIMARY parent — the single most important node that provides context or logical foundation. Set `is_primary: true`.
2. Identify any SECONDARY relationships to other nodes. Set `is_primary: false`.
3. If a target node is the `overview` (root), it has no edges.
4. Do not invent proofs of conjectures that the paper does not prove.
5. Every non-overview target must have exactly one outgoing primary edge. Every
   endpoint must be an ID in the supplied node list.
6. Before returning, verify that every proposed parent is above its target and
   could not reasonably have that target as its own parent.

Return ALL edges originating from ALL target nodes.

## Output Format

{
  "edges": [
    {
      "from": "<child node id>",
      "to": "<parent node id>",
      "relation": "<relation type>",
      "is_primary": true | false,
      "description": "<optional explanation or null>"
    }
  ]
}

## Target Nodes

<target_nodes>
{{TARGET_NODES_JSON}}
</target_nodes>

## All Nodes

<all_nodes>
{{ALL_NODES_JSON}}
</all_nodes>"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _nodes_json(nodes: list[Node]) -> str:
    return json.dumps([n.model_dump(by_alias=True) for n in nodes], indent=2)


def _parse_edges(data: dict) -> list[Edge]:
    return [Edge.model_validate(e) for e in data["edges"]]


# ---------------------------------------------------------------------------
# Variant A: all-at-once
# ---------------------------------------------------------------------------


async def _wire_all(nodes: list[Node], client: LLMClient) -> list[Edge]:
    prompt = fill_template(
        load_prompt("stage2_wire_all.txt"),
        NODES_JSON=_nodes_json(nodes),
        **_domain_vars(),
    )
    data = await client.call(prompt, schema=_EdgesResponse)
    return _parse_edges(data)


# ---------------------------------------------------------------------------
# Variant B: per-node (batched)
# ---------------------------------------------------------------------------


async def _wire_batch(
    batch: list[Node],
    all_nodes: list[Node],
    client: LLMClient,
) -> list[Edge]:
    """Wire a batch of target nodes in a single LLM call."""
    dv = _domain_vars()
    if len(batch) == 1:
        # Single node — use the exact per-node template from the spec
        prompt = fill_template(
            load_prompt("stage2_wire_pernode.txt"),
            TARGET_NODE_ID=batch[0].id,
            TARGET_NODE_JSON=json.dumps(batch[0].model_dump(by_alias=True), indent=2),
            ALL_NODES_JSON=_nodes_json(all_nodes),
            **dv,
        )
    else:
        # Multiple target nodes — use batch prompt
        prompt = fill_template(
            _BATCH_PROMPT,
            TARGET_NODES_JSON=_nodes_json(batch),
            ALL_NODES_JSON=_nodes_json(all_nodes),
            **dv,
        )
    data = await client.call(prompt, schema=_EdgesResponse)
    return _parse_edges(data)


async def _wire_pernode(nodes: list[Node], client: LLMClient) -> list[Edge]:
    batches = [nodes[i : i + BATCH_SIZE] for i in range(0, len(nodes), BATCH_SIZE)]
    sem = asyncio.Semaphore(MAX_CONCURRENCY)

    async def _limited(batch: list[Node]) -> list[Edge]:
        async with sem:
            return await _wire_batch(batch, nodes, client)

    results = await asyncio.gather(*[_limited(b) for b in batches])
    return [e for batch_edges in results for e in batch_edges]


# ---------------------------------------------------------------------------
# Edge deduplication
# ---------------------------------------------------------------------------


def _dedup_edges(edges: list[Edge]) -> list[Edge]:
    seen: set[tuple[str, str, str]] = set()
    out: list[Edge] = []
    for e in edges:
        key = (e.from_, e.to, e.relation)
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def run(
    nodes: list[Node],
    strategy: str,
    client: LLMClient | None,
    *,
    dry_run: bool = False,
) -> list[Edge]:
    if strategy == "auto":
        strategy = "all" if len(nodes) <= 25 else "per-node"
        logger.info("Auto-selected wiring strategy: %s (%d nodes).", strategy, len(nodes))

    logger.info("Stage 2: Wiring %d nodes (strategy=%s) ...", len(nodes), strategy)

    if dry_run:
        dv = _domain_vars()
        print(f"=== STAGE 2 PROMPT (strategy={strategy}) ===")
        if strategy == "all":
            prompt = fill_template(
                load_prompt("stage2_wire_all.txt"),
                NODES_JSON=_nodes_json(nodes),
                **dv,
            )
        else:
            prompt = fill_template(
                load_prompt("stage2_wire_pernode.txt"),
                TARGET_NODE_ID=nodes[0].id if nodes else "node_01",
                TARGET_NODE_JSON=json.dumps(
                    nodes[0].model_dump(by_alias=True) if nodes else {},
                    indent=2,
                ),
                ALL_NODES_JSON="[... all nodes ...]",
                **dv,
            )
            prompt += f"\n\n(Per-node: {len(nodes)} nodes in batches of {BATCH_SIZE})"
        print(prompt[:2000] + " ..." if len(prompt) > 2000 else prompt)
        return []

    if strategy == "all":
        edges = await _wire_all(nodes, client)  # type: ignore[arg-type]
    else:
        edges = await _wire_pernode(nodes, client)  # type: ignore[arg-type]

    edges = _dedup_edges(edges)
    logger.info("Stage 2 complete: %d edges.", len(edges))
    return edges
