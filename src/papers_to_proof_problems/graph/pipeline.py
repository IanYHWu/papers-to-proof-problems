"""The maintained extract → deduplicate → wire → enrich → validate DAG builder."""

from __future__ import annotations

from papers_to_proof_problems.graph.schemas import DAG, DedupResult, Edge
from papers_to_proof_problems.graph.stages import decycle, dedup, enrich, extract, validate, wire
from papers_to_proof_problems.storage import Checkpoints


async def build_dag(
    paper: str,
    source_url: str,
    client,
    checkpoints: Checkpoints,
    max_cycle_repair_rounds: int = 3,
    figures: list[dict] | None = None,
) -> DAG:
    async def extracted():
        result = await extract.run(paper, client, figures=figures)
        return result.model_copy(update={"paper_url": source_url}).model_dump(by_alias=True)

    dag = DAG.model_validate(
        await checkpoints.call("extract", [paper, source_url, figures], extracted)
    )

    async def deduplicated():
        return (await dedup.run(dag, client)).model_dump(by_alias=True)

    result = DedupResult.model_validate(
        await checkpoints.call("deduplicate", dag.model_dump(by_alias=True), deduplicated)
    )
    dag = DAG(
        paper_title=result.paper_title, paper_url=source_url, nodes=result.nodes, edges=result.edges
    )

    async def wired():
        return [e.model_dump(by_alias=True) for e in await wire.run(dag.nodes, "auto", client)]

    edges = await checkpoints.call("wire", dag.model_dump(by_alias=True), wired)
    dag.edges = [Edge.model_validate(edge) for edge in edges]

    async def repaired():
        result, repairs = await decycle.run(dag, client, max_rounds=max_cycle_repair_rounds)
        return {"dag": result.model_dump(by_alias=True), "repairs": repairs}

    result = await checkpoints.call("repair_structure", dag.model_dump(by_alias=True), repaired)
    dag = DAG.model_validate(result["dag"])

    async def enriched():
        return (await enrich.run(dag, paper, client)).model_dump(by_alias=True)

    dag = DAG.model_validate(
        await checkpoints.call("enrich", dag.model_dump(by_alias=True), enriched)
    )

    async def validated():
        result, assessment, repairs = await validate.run_with_cycle_repair(
            dag, paper, client, max_cycle_repair_rounds=max_cycle_repair_rounds
        )
        return {
            "dag": result.model_dump(by_alias=True),
            "validation": assessment.model_dump(),
            "repairs": repairs,
        }

    result = await checkpoints.call("validate", dag.model_dump(by_alias=True), validated)
    dag = DAG.model_validate(result["dag"])
    issues = decycle.structural_issues(dag)
    if issues:
        raise decycle.CycleRepairError("; ".join(issues))
    return dag
