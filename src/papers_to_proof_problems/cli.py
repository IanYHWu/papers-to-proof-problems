"""Public command-line interface; imports of provider SDKs remain lazy."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path

from papers_to_proof_problems.models import Manifest, ModelConfig, PipelineConfig
from papers_to_proof_problems.storage import read_json, write_json


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proof-problems", description="Research papers to audited proof problems."
    )
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser(
        "discover", help="Create a paper manifest from a conference catalog (no model calls)."
    )
    discover.add_argument(
        "--conference", choices=["ISSAC", "FPSAC", "FOCS", "STOC", "SODA", "ANTS"], required=True
    )
    discover.add_argument("--year", type=int, required=True)
    discover.add_argument("--accepted-url")
    discover.add_argument("--limit", type=int, default=500)
    discover.add_argument("--output", type=Path, required=True)

    run = commands.add_parser(
        "run", help="Parse, optionally filter, build DAGs, and generate proof problems."
    )
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument(
        "--task", choices=["proof_writing", "proof_strategy", "both"], default="proof_writing"
    )
    run.add_argument(
        "--questions-per-paper",
        type=int,
        default=5,
        help="Maximum accepted questions per paper per task.",
    )
    run.add_argument(
        "--target-per-conference",
        type=int,
        help="Stop starting papers once this many selected questions are available.",
    )
    run.add_argument("--paper-concurrency", type=int, default=2)
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--extract-backend", choices=["gemini", "openai"], default="gemini")
    run.add_argument("--extract-model", default="gemini-3.8-flash")
    run.add_argument("--extract-effort", default="medium")
    run.add_argument("--question-backend", choices=["gemini", "openai"], default="openai")
    run.add_argument("--question-model", default="gpt-6.1-sol")
    run.add_argument("--question-effort", default="high")
    run.add_argument("--max-tokens", type=int, default=65536)
    run.add_argument("--max-continuations", type=int, default=5)
    run.add_argument("--max-cycle-repair-rounds", type=int, default=3)
    run.add_argument("--no-context-recovery", action="store_true")
    run.add_argument(
        "--lean-topic-filter",
        action="store_true",
        help="Reject papers with unsuitable broad mathlib coverage before DAG generation.",
    )
    run.add_argument("--mathlib-root", type=Path)
    run.add_argument("--resume", action="store_true")

    screen = commands.add_parser(
        "screen", help="Assess one complete Markdown paper against pinned mathlib sources."
    )
    screen.add_argument("--markdown", type=Path, required=True)
    screen.add_argument("--title", required=True)
    screen.add_argument("--mathlib-root", type=Path, required=True)
    screen.add_argument("--output", type=Path, required=True)
    screen.add_argument("--model", default="gpt-6.1-sol")
    screen.add_argument("--effort", default="high")

    status = commands.add_parser("status", help="Read status without model calls or credentials.")
    status.add_argument("output", type=Path)
    from papers_to_proof_problems.lean.cli import add_parser as add_lean_parser

    add_lean_parser(commands)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        if args.command == "lean":
            from papers_to_proof_problems.lean.cli import main as lean_main

            return lean_main(args)
        if args.command == "discover":
            if args.limit < 1:
                raise ValueError("--limit must be positive")
            if args.output.exists():
                raise ValueError("Manifest output already exists; choose a new path")
            from papers_to_proof_problems.sources.catalog import discover

            manifest = discover(args.conference, args.year, args.accepted_url, args.limit)
            write_json(args.output, manifest.model_dump(mode="json", exclude_none=True))
            print(f"Wrote {len(manifest.papers)} papers to {args.output}")
            return 0
        if args.command == "status":
            status = read_json(args.output / "status.json")
            if status is None:
                raise ValueError("No status.json in this run")
            print(json.dumps(status, indent=2))
            return 0
        if args.command == "screen":
            from papers_to_proof_problems.screening.evidence import verify_mathlib
            from papers_to_proof_problems.screening.review import assess_paper

            verify_mathlib(args.mathlib_root)
            result, _ = assess_paper(
                title=args.title,
                markdown_path=args.markdown,
                mathlib_root=args.mathlib_root,
                output=args.output,
                model=args.model,
                effort=args.effort,
            )
            print(json.dumps(result["assessment"], indent=2))
            return 0
        from papers_to_proof_problems.pipeline import run_collection

        config = PipelineConfig(
            tasks=("proof_writing", "proof_strategy") if args.task == "both" else (args.task,),
            questions_per_paper=args.questions_per_paper,
            target_per_conference=args.target_per_conference,
            paper_concurrency=args.paper_concurrency,
            seed=args.seed,
            max_continuations=args.max_continuations,
            max_cycle_repair_rounds=args.max_cycle_repair_rounds,
            recover_context=not args.no_context_recovery,
            lean_topic_filter=args.lean_topic_filter,
            mathlib_root=args.mathlib_root.resolve() if args.mathlib_root else None,
            parsing=ModelConfig(
                backend=args.extract_backend,
                model=args.extract_model,
                effort=args.extract_effort,
                max_tokens=args.max_tokens,
            ),
            questions=ModelConfig(
                backend=args.question_backend,
                model=args.question_model,
                effort=args.question_effort,
                max_tokens=args.max_tokens,
            ),
            extraction=ModelConfig(
                backend=args.extract_backend,
                model=args.extract_model,
                effort=args.extract_effort,
                max_tokens=args.max_tokens,
                temperature=0.0,
            ),
        )
        status = asyncio.run(
            run_collection(Manifest.load(args.manifest), config, args.output, args.resume)
        )
        print(json.dumps(status, indent=2))
        return 1 if status["paper_states"].get("failed", 0) else 0
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
