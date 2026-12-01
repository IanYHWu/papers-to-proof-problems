"""Stage 2.5: Proof/derivation enrichment and citation resolution."""

from __future__ import annotations

import asyncio
import json
import logging
import re

from papers_to_proof_problems.graph.schemas import DAG, Bibliography, EnrichResult, Node
from papers_to_proof_problems.ontology import current_domain
from papers_to_proof_problems.providers.client import (
    LLMClient,
    check_paper_length,
    fill_template,
    load_prompt,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 8
MAX_CONCURRENCY = 3


def _needs_enrichment(node: Node) -> bool:
    return node.type in current_domain().enrichable_types()


def _nodes_json(nodes: list[Node]) -> str:
    return json.dumps([n.model_dump(by_alias=True) for n in nodes], indent=2)


# ---------------------------------------------------------------------------
# Bibliography extraction
# ---------------------------------------------------------------------------


async def _extract_bibliography(paper: str, client: LLMClient) -> dict[str, str]:
    """Extract bibliography from paper, return {key: full_reference}."""
    prompt = fill_template(
        load_prompt("bibliography.txt"),
        PAPER_CONTENT=paper,
    )
    data = await client.call(prompt, schema=Bibliography)
    bib = Bibliography.model_validate(data)
    bib_map = {e.key: e.full_reference for e in bib.entries}
    logger.info("Extracted %d bibliography entries.", len(bib_map))
    return bib_map


def _expand_citation_ranges(citation: str) -> str:
    """Expand citation ranges like [9-15] or [9\u201315] into [9,10,11,...,15]."""

    def _expand(m: re.Match) -> str:
        start, end = int(m.group(1)), int(m.group(2))
        if end <= start or end - start > 50:
            return m.group(0)
        return ",".join(str(i) for i in range(start, end + 1))

    # Match N-M or N\u2013M (en-dash) inside brackets
    return re.sub(r"(\d+)\s*[-\u2013]\s*(\d+)", _expand, citation)


def _resolve_citation(citation: str, bib_map: dict[str, str]) -> str | None:
    """Match a citation string like '[Lev97, Theorem 1]' to its full reference."""
    if not citation:
        return None
    # Expand citation ranges (e.g. [9-15] -> [9,10,11,...,15])
    citation = _expand_citation_ranges(citation)
    # Extract the key part — strip brackets and any theorem/lemma specifier
    # e.g. "[Lev97, Theorem 1]" -> "Lev97", "[BW21]" -> "BW21", "[3]" -> "3"
    m = re.match(r"\[([^\],]+)", citation)
    if not m:
        return None
    key = m.group(1).strip()

    # Direct match
    if key in bib_map:
        return bib_map[key]

    # Case-insensitive match
    key_lower = key.lower()
    for bk, bv in bib_map.items():
        if bk.lower() == key_lower:
            return bv

    # Substring match (e.g. key "ALMSS98" in bib might be "ALMSS 98" or "ALMSS1998")
    key_stripped = re.sub(r"[\s\-']", "", key_lower)
    for bk, bv in bib_map.items():
        bk_stripped = re.sub(r"[\s\-']", "", bk.lower())
        if key_stripped == bk_stripped:
            return bv

    logger.warning("Could not resolve citation key '%s'.", key)
    return None


# ---------------------------------------------------------------------------
# Proof enrichment
# ---------------------------------------------------------------------------


async def _enrich_batch(
    batch: list[Node],
    paper: str,
    client: LLMClient,
) -> EnrichResult:
    d = current_domain()
    prompt = fill_template(
        load_prompt("stage2_5_enrich.txt"),
        NODES_JSON=_nodes_json(batch),
        PAPER_CONTENT=paper,
        PERSONA=d.persona,
        PAPER_DESCRIPTOR=d.paper_descriptor,
        ENRICHABLE_TYPES=d.enrichable_types_str(),
    )
    data = await client.call(prompt, schema=EnrichResult)
    return EnrichResult.model_validate(data)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def run(
    dag: DAG,
    paper: str,
    client: LLMClient | None,
    *,
    dry_run: bool = False,
) -> DAG:
    formal_nodes = [n for n in dag.nodes if _needs_enrichment(n)]
    cited_nodes = [n for n in dag.nodes if n.citation]
    logger.info(
        "Stage 2.5: Enriching %d formal nodes, resolving %d citations ...",
        len(formal_nodes),
        len(cited_nodes),
    )

    if dry_run:
        print("=== STAGE 2.5 PROMPT (bibliography) ===")
        bib_prompt = fill_template(
            load_prompt("bibliography.txt"),
            PAPER_CONTENT="[paper content]",
        )
        print(bib_prompt[:1500] + " ..." if len(bib_prompt) > 1500 else bib_prompt)
        if formal_nodes:
            print("\n=== STAGE 2.5 PROMPT (proof enrichment) ===")
            proof_prompt = fill_template(
                load_prompt("stage2_5_enrich.txt"),
                NODES_JSON=_nodes_json(formal_nodes[:3]),
                PAPER_CONTENT="[paper content]",
            )
            print(proof_prompt[:1500] + " ..." if len(proof_prompt) > 1500 else proof_prompt)
            print(f"\n({len(formal_nodes)} formal nodes total, batches of {BATCH_SIZE})")
        return dag

    paper = check_paper_length(paper)

    # --- Run bibliography extraction and proof enrichment concurrently ---
    bib_task = _extract_bibliography(paper, client)  # type: ignore[arg-type]

    proof_tasks = []
    if formal_nodes:
        batches = [
            formal_nodes[i : i + BATCH_SIZE] for i in range(0, len(formal_nodes), BATCH_SIZE)
        ]
        sem = asyncio.Semaphore(MAX_CONCURRENCY)

        async def _limited(batch: list[Node]) -> EnrichResult:
            async with sem:
                return await _enrich_batch(batch, paper, client)  # type: ignore[arg-type]

        proof_tasks = [_limited(b) for b in batches]

    # Gather all — bibliography + proof batches run concurrently
    all_results = await asyncio.gather(bib_task, *proof_tasks)
    bib_map: dict[str, str] = all_results[0]
    proof_results: list[EnrichResult] = all_results[1:]  # type: ignore[assignment]

    # Build lookup: node_id -> (proof_type, proof_content)
    enrichment_map: dict[str, tuple[str, str]] = {}
    for result in proof_results:
        for entry in result.entries:
            enrichment_map[entry.node_id] = (entry.proof_type, entry.proof_content)

    # Apply enrichments + citation resolution to nodes
    enriched_count = 0
    resolved_count = 0
    updated_nodes: list[Node] = []
    for node in dag.nodes:
        updates: dict = {}

        # Proof enrichment
        if node.id in enrichment_map:
            proof_type, proof_content = enrichment_map[node.id]
            updates["proof_type"] = proof_type
            updates["proof_content"] = proof_content
            enriched_count += 1

        # Citation resolution
        if node.citation:
            full = _resolve_citation(node.citation, bib_map)
            if full:
                updates["citation_full"] = full
                resolved_count += 1

        if updates:
            node = node.model_copy(update=updates)
        updated_nodes.append(node)

    logger.info(
        "Stage 2.5 complete: %d/%d proofs enriched, %d/%d citations resolved.",
        enriched_count,
        len(formal_nodes),
        resolved_count,
        len(cited_nodes),
    )
    return DAG(
        paper_title=dag.paper_title,
        paper_url=dag.paper_url,
        nodes=updated_nodes,
        edges=dag.edges,
    )
