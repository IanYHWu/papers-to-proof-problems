"""Stage 1: Node extraction from paper markdown."""

from __future__ import annotations

import logging

from papers_to_proof_problems.graph.schemas import DAG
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
        "NODE_TYPE_DOCS": d.node_type_docs(),
        "EDGE_RELATION_DOCS": d.edge_relation_docs(),
    }


def _format_figure_section(figures: list[dict]) -> str:
    """Format figure metadata for injection into the extract prompt."""
    if not figures:
        return ""
    lines = [
        "\n## Figures in this paper\n",
        "For each node, populate `figure_refs` with the IDs of any figures that are "
        "load-bearing for that node (e.g., a mathematical diagram defining an object, a construction "
        "supporting a claim). Only include figures that carry content "
        "essential to the node — not merely illustrative ones. Use an empty list `[]` "
        'if no figures are relevant. Also add `"figure_refs": [...]` to each node '
        "in the output JSON.\n",
    ]
    for fig in figures:
        fid = fig.get("id", "unknown")
        caption = fig.get("caption", "").strip()
        section = fig.get("section_ref", "")
        context_before = fig.get("context_before", "").strip()
        context_after = fig.get("context_after", "").strip()
        lines.append(f"- **{fid}**" + (f" ({section})" if section else ""))
        if caption:
            lines.append(f"  Caption: {caption}")
        description = fig.get("description", "").strip()
        if description:
            lines.append(f"  Description: {description}")
        elif context_before:
            lines.append(f"  Context: ...{context_before}... [FIGURE] ...{context_after}...")
    return "\n".join(lines)


async def run(
    paper: str,
    client: LLMClient | None,
    *,
    figures: list[dict] | None = None,
    dry_run: bool = False,
) -> DAG:
    logger.info("Stage 1: Extracting nodes ...")
    paper = check_paper_length(paper)

    prompt = fill_template(
        load_prompt("stage1_extract.txt"),
        PAPER_CONTENT=paper,
        FIGURE_SECTION=_format_figure_section(figures or []),
        **_domain_vars(),
    )

    if dry_run:
        print("=== STAGE 1 PROMPT ===")
        print(prompt[:2000] + " ..." if len(prompt) > 2000 else prompt)
        return DAG(paper_title="[dry-run]", nodes=[], edges=[])

    data = await client.call(prompt, schema=DAG)  # type: ignore[union-attr]
    dag = DAG.model_validate(data)
    logger.info("Stage 1 complete: %d nodes extracted.", len(dag.nodes))
    return dag
