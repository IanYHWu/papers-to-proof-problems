"""Manifest-driven orchestration; domain stages remain independent library functions."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections import Counter
from pathlib import Path

from papers_to_proof_problems.figures import extract_figures
from papers_to_proof_problems.graph.pipeline import build_dag
from papers_to_proof_problems.models import Manifest, Paper, PipelineConfig
from papers_to_proof_problems.parsing import parse_pdf
from papers_to_proof_problems.providers.client import LLMClient
from papers_to_proof_problems.questions.pipeline import generate_problems, normalized_problem
from papers_to_proof_problems.sources.retrieve import check_pdf, resolve_source
from papers_to_proof_problems.storage import (
    Checkpoints,
    digest,
    fingerprint,
    implementation_hash,
    now,
    read_json,
    run_directory,
    write_json,
    write_jsonl,
    write_text,
)

logger = logging.getLogger(__name__)
PUBLIC_FIELDS = (
    "problem_id",
    "paper_id",
    "title",
    "conference",
    "year",
    "prompt_type",
    "node_id",
    "problem",
    "difficulty",
    "topic_tags",
    "source_url",
    "pdf_url",
    "accepted_list_url",
    "authors",
    "source_pdf_sha256",
    "source_markdown_sha256",
    "input_dag_hash",
)


def make_client(config):
    return LLMClient(
        backend=config.backend,
        model=config.model,
        max_tokens=config.max_tokens,
        temperature=config.temperature,
        thinking_level=config.effort,
    )


def check_credentials(config: PipelineConfig) -> None:
    for backend in {config.parsing.backend, config.extraction.backend, config.questions.backend}:
        name = {"openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}[backend]
        if not os.environ.get(name, "").strip():
            raise ValueError(f"Set {name} before running model stages")


def export_question(
    question: dict,
    task: str,
    paper: Paper,
    metadata: dict,
    pdf_hash: str,
    markdown_hash: str,
    dag_hash: str,
    config: PipelineConfig,
) -> dict:
    node_id = (
        question["node_id"] if task == "proof_writing" else question["selected_target_node_id"]
    )
    return {
        "problem_id": fingerprint([pdf_hash, dag_hash, node_id, task, question["question"]])[:24],
        "paper_id": paper.paper_id,
        "title": paper.title,
        "authors": paper.authors,
        "conference": paper.conference,
        "year": paper.year,
        "prompt_type": task,
        "node_id": node_id,
        "problem": question["question"],
        "difficulty": question["difficulty"],
        "topic_tags": question["topic_tags"],
        "rubric": question["rubric"],
        "zero_credit_items": question.get("zero_credit_items", []),
        "answer": question["ground_truth_proof"]
        if task == "proof_writing"
        else question["reference_strategy"],
        "proof_source": question.get("proof_source", ""),
        "target_level": question.get("target_level", ""),
        "source_url": metadata["source_url"],
        "pdf_url": metadata.get("pdf_url"),
        "accepted_list_url": paper.accepted_list_url,
        "source_version": metadata.get("source_version"),
        "source_pdf_sha256": pdf_hash,
        "source_markdown_sha256": markdown_hash,
        "input_dag_hash": dag_hash,
        "generation_config": {
            **config.questions.model_dump(mode="json"),
            "seed": config.seed,
            "questions_per_paper": config.questions_per_paper,
            "context_recovery": config.recover_context,
        },
    }


def summarize(output: Path, manifest: Manifest, config: PipelineConfig) -> dict:
    """Aggregate from paper artifacts. This does not invoke models or require credentials."""
    selected, all_rows, reports, duplicates = [], [], [], []
    seen_targets, seen_problems = set(), set()
    selected_counts: Counter = Counter()
    for paper in manifest.papers:
        work = output / "papers" / paper.paper_id
        report = read_json(work / "status.json")
        if report:
            reports.append(report)
        for task in config.tasks:
            for row in read_json(work / task / "problems.json", []):
                key = (row["source_pdf_sha256"], row["node_id"], task)
                text = normalized_problem(row["problem"])
                if key in seen_targets or text in seen_problems:
                    duplicates.append(row["problem_id"])
                    continue
                seen_targets.add(key)
                seen_problems.add(text)
                all_rows.append(row)
                if (
                    config.target_per_conference is None
                    or selected_counts[paper.conference] < config.target_per_conference
                ):
                    selected.append(row)
                    selected_counts[paper.conference] += 1
    write_jsonl(output / "problems.private.jsonl", selected)
    write_jsonl(
        output / "problems.public.jsonl",
        [{key: row[key] for key in PUBLIC_FIELDS} for row in selected],
    )
    write_jsonl(output / "all_audited.private.jsonl", all_rows)
    status = {
        "updated_at": now(),
        "selected": len(selected),
        "all_audited": len(all_rows),
        "target_per_conference": config.target_per_conference,
        "by_conference": {
            c: {
                "selected": selected_counts[c],
                "all_audited": sum(q["conference"] == c for q in all_rows),
            }
            for c in dict.fromkeys(p.conference for p in manifest.papers)
        },
        "papers_started": len(reports),
        "papers_available": len(manifest.papers),
        "paper_states": dict(Counter(p["stage"] for p in reports)),
        "paper_decisions": dict(
            Counter(p.get("paper_screen_decision", "not_screened") for p in reports)
        ),
        "live_papers": [p for p in reports if p["stage"] not in {"complete", "rejected", "failed"}],
        "failures": [p for p in reports if p["stage"] == "failed"],
        "duplicates_excluded": duplicates,
        "lean_topic_filter": config.lean_topic_filter,
        "lean_formalization": False,
    }
    write_json(output / "status.json", status)
    return status


async def run_paper(paper: Paper, config: PipelineConfig, output: Path, progress):
    work = output / "papers" / paper.paper_id
    work.mkdir(parents=True, exist_ok=True)
    report = {
        "paper_id": paper.paper_id,
        "title": paper.title,
        "conference": paper.conference,
        "started_at": now(),
    }

    def state(stage: str, **fields):
        report.update(stage=stage, updated_at=now(), **fields)
        write_json(work / "status.json", report)
        logger.info("%s: %s", paper.paper_id, stage)
        progress()

    source = work / "source"
    source.mkdir(exist_ok=True)
    try:
        state("source")
        frozen_path = source / "frozen.json"
        frozen = read_json(frozen_path)
        if frozen is None:
            if paper.pdf_path:
                await asyncio.to_thread(check_pdf, paper.pdf_path, paper.model_dump(mode="json"))
                shutil.copyfile(paper.pdf_path, source / "paper.pdf")
                write_json(
                    source / "paper.json",
                    {
                        **paper.model_dump(mode="json"),
                        "source_version": "provided_pdf",
                        "downloaded_at": now(),
                    },
                )
            else:
                await asyncio.to_thread(resolve_source, paper.model_dump(mode="json"), source, work)
            frozen = {
                "pdf_sha256": digest((source / "paper.pdf").read_bytes()),
                "metadata_sha256": digest((source / "paper.json").read_bytes()),
            }
            write_json(frozen_path, frozen)
        if (
            digest((source / "paper.pdf").read_bytes()) != frozen["pdf_sha256"]
            or digest((source / "paper.json").read_bytes()) != frozen["metadata_sha256"]
        ):
            raise ValueError("Frozen source PDF or metadata changed")
        metadata = read_json(source / "paper.json")
        cp = Checkpoints(work / "checkpoints")
        state("parsing")

        async def parse():
            if paper.markdown_path:
                markdown = paper.markdown_path.read_text()
                if not markdown.strip():
                    raise ValueError("Provided Markdown is empty")
                return {"markdown": markdown, "complete": True, "provided_by_user": True}
            return await asyncio.to_thread(
                parse_pdf,
                source / "paper.pdf",
                source / "paper.md",
                config.parsing,
                config.max_continuations,
            )

        parsed = await cp.call("parse", frozen, parse)
        markdown = parsed["markdown"]
        write_text(source / "paper.md", markdown)
        if config.lean_topic_filter:
            state("topic_filter")
            from papers_to_proof_problems.screening.review import assess_paper

            assessment, _ = await asyncio.to_thread(
                assess_paper,
                title=paper.title,
                markdown_path=source / "paper.md",
                mathlib_root=config.mathlib_root,
                output=work / "screening" / "decision.json",
                model=config.questions.model,
                effort=config.questions.effort,
            )
            report["paper_screen_decision"] = assessment["assessment"]["decision"]
            if report["paper_screen_decision"] != "accept":
                state("rejected", completed_at=now())
                return
        state("dag")
        figures = await asyncio.to_thread(extract_figures, source / "paper.pdf", source)
        dag = await build_dag(
            markdown,
            metadata["source_url"],
            make_client(config.extraction),
            Checkpoints(work / "dag_stages"),
            config.max_cycle_repair_rounds,
            figures=figures,
        )
        dag_data = dag.model_dump(by_alias=True)
        write_json(work / "dag.json", dag_data)
        dag_hash = fingerprint(dag_data)
        operational_errors = 0
        for task in config.tasks:
            state("questions", task=task)
            destination = work / task

            def save_questions(questions, assessment):
                rows = [
                    export_question(
                        q,
                        task,
                        paper,
                        metadata,
                        frozen["pdf_sha256"],
                        digest(markdown),
                        dag_hash,
                        config,
                    )
                    for q in questions
                ]
                for row in rows:
                    target_report = assessment["targets"][row["node_id"]]
                    recovered = target_report.get("recovery", {}).get("status") == "accepted"
                    admitted = target_report["recovery"] if recovered else target_report
                    row["pipeline_route"] = "context_recovered" if recovered else "ordinary"
                    row["audit"] = admitted.get("audit")
                write_json(destination / "problems.json", rows)
                write_json(destination / "summary.json", assessment)
                progress()

            questions, result = await generate_problems(
                dag,
                markdown,
                task,
                make_client(config.questions),
                destination,
                count=config.questions_per_paper,
                seed=config.seed,
                recover=config.recover_context,
                on_progress=save_questions,
            )
            save_questions(questions, result)
            operational_errors += result["operational_errors"]
        if operational_errors:
            state(
                "failed",
                failed_stage="questions",
                completed_at=now(),
                error=f"{operational_errors} target operations failed; accepted questions are retained; resume to retry",
            )
        else:
            state("complete", completed_at=now())
            artifacts = {
                p.relative_to(work).as_posix(): digest(p.read_bytes())
                for p in sorted(work.rglob("*"))
                if p.is_file() and p.name != "completed-artifacts.json"
            }
            write_json(work / "completed-artifacts.json", artifacts)
    except Exception as exc:
        failed_stage = report.get("stage")
        state(
            "failed",
            failed_stage=failed_stage,
            error=f"{type(exc).__name__}: {exc}",
            completed_at=now(),
        )
        logger.exception("Paper failed: %s", paper.paper_id)


async def run_collection(
    manifest: Manifest, config: PipelineConfig, output: Path, resume: bool = False
) -> dict:
    """Run papers concurrently under one exclusive controller; quota overflow is retained."""
    check_credentials(config)
    if config.lean_topic_filter:
        from papers_to_proof_problems.screening.evidence import verify_mathlib

        verify_mathlib(config.mathlib_root)
        if shutil.which("rg") is None:
            raise ValueError("The Lean topic filter requires ripgrep (rg) on PATH")
        if config.questions.backend != "openai":
            raise ValueError("The topic filter currently uses the OpenAI question model")
    inputs = manifest.model_dump(mode="json")
    local_hashes = {
        str(path): digest(path.read_bytes())
        for paper in manifest.papers
        for path in [paper.pdf_path, paper.markdown_path]
        if path is not None
    }
    binding = {
        "version": 1,
        "manifest": inputs,
        "local_input_sha256": local_hashes,
        "config": config.model_dump(mode="json"),
        "implementation_sha256": implementation_hash(),
    }
    with run_directory(output, binding, resume):
        # Verify completed outputs before aggregation can promote them again on resume.
        for paper in manifest.papers:
            work = output / "papers" / paper.paper_id
            if read_json(work / "status.json", {}).get("stage") == "complete":
                artifacts = read_json(work / "completed-artifacts.json")
                if not artifacts:
                    raise ValueError(f"Missing completed artifact receipt for {paper.paper_id}")
                for relative, expected in artifacts.items():
                    path = (work / relative).resolve()
                    if (
                        not path.is_relative_to(work.resolve())
                        or not path.is_file()
                        or digest(path.read_bytes()) != expected
                    ):
                        raise ValueError(
                            f"Completed paper artifact changed: {paper.paper_id}/{relative}"
                        )

        def progress():
            return summarize(output, manifest, config)

        semaphore = asyncio.Semaphore(config.paper_concurrency)

        async def worker(paper):
            async with semaphore:
                status = progress()
                if (
                    config.target_per_conference is not None
                    and status["by_conference"][paper.conference]["selected"]
                    >= config.target_per_conference
                ):
                    return
                previous = read_json(output / "papers" / paper.paper_id / "status.json", {})
                if previous.get("stage") in {"complete", "rejected"}:
                    return
                await run_paper(paper, config, output, progress)

        await asyncio.gather(*(worker(paper) for paper in manifest.papers))
        status = progress()
        write_json(output / "completion.json", {"completed_at": now(), **status})
        return status
