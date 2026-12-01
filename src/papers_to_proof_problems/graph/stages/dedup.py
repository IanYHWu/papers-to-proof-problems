"""Stage 1.5: Deduplication & merging of extracted nodes."""

from __future__ import annotations

import json
import logging

from papers_to_proof_problems.graph.schemas import DAG, DedupResult
from papers_to_proof_problems.ontology import current_domain
from papers_to_proof_problems.providers.client import LLMClient, fill_template, load_prompt

logger = logging.getLogger(__name__)


async def run(dag: DAG, client: LLMClient | None, *, dry_run: bool = False) -> DedupResult:
    logger.info("Stage 1.5: Deduplicating %d nodes ...", len(dag.nodes))
    nodes_json = json.dumps(dag.model_dump(by_alias=True), indent=2)
    d = current_domain()
    prompt = fill_template(
        load_prompt("stage1_5_dedup.txt"),
        NODES_JSON=nodes_json,
        PERSONA=d.persona,
        PAPER_DESCRIPTOR=d.paper_descriptor,
    )

    if dry_run:
        print("=== STAGE 1.5 PROMPT ===")
        print(prompt[:2000] + " ..." if len(prompt) > 2000 else prompt)
        return DedupResult(paper_title=dag.paper_title, nodes=dag.nodes)

    data = await client.call(prompt, schema=DedupResult)  # type: ignore[union-attr]
    result = DedupResult.model_validate(data)
    merged = len(dag.nodes) - len(result.nodes)
    logger.info("Stage 1.5 complete: %d nodes (%d merged).", len(result.nodes), merged)
    for entry in result.merge_log:
        logger.info("  Merged %s -> %s: %s", entry.merged_ids, entry.survivor_id, entry.reason)
    return result
