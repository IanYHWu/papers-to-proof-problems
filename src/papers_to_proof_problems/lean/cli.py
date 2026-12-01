"""Explicit CLI for optional Lean runtime setup, formalization and Pi search."""

import json
from pathlib import Path


def add_parser(commands):
    lean = commands.add_parser(
        "lean", help="Optional Lean formalization, Pi solving and kernel verification."
    )
    actions = lean.add_subparsers(dest="lean_command", required=True)
    setup = actions.add_parser(
        "setup-pi", help="Install the pinned Pi SDK using npm ci (networked trusted setup)."
    )
    setup.add_argument("--output", type=Path, required=True)
    setup.add_argument("--npm", default="npm")
    build = actions.add_parser(
        "build-runtime", help="Build pinned checker and solver SIFs (trusted networked setup)."
    )
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--base-image", type=Path, required=True)
    build.add_argument("--base-sha256", required=True)
    build.add_argument("--runtime", default="apptainer")
    check = actions.add_parser("check", help="Check runtime assets without paid model calls.")
    check.add_argument("--config", type=Path, required=True)
    check.add_argument("--formalize-only", action="store_true")
    run = actions.add_parser(
        "run", help="Formalize exported NL proof-writing problems, then solve with Pi."
    )
    run.add_argument("--problems", type=Path, required=True)
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument(
        "--references",
        type=Path,
        help="Opt in to private Sol rescue using matching NL reference answers.",
    )
    run.add_argument(
        "--formalize-only",
        action="store_true",
        help="Stop after compile, semantic review and diagnostics.",
    )
    run.add_argument("--limit", type=int)
    run.add_argument("--resume", action="store_true")
    status = actions.add_parser(
        "status", help="Read Lean run status without loading model SDKs or runtimes."
    )
    status.add_argument("output", type=Path)


def main(args):
    if args.lean_command == "status":
        print(json.dumps(json.loads((args.output / "status.json").read_text()), indent=2))
        return 0
    if args.lean_command == "setup-pi":
        from .pi import install_pi

        print(json.dumps(install_pi(args.output, npm=args.npm), indent=2))
        return 0
    if args.lean_command == "build-runtime":
        from .build import build_runtime

        print(
            json.dumps(
                build_runtime(args.output, args.base_image, args.base_sha256, args.runtime),
                indent=2,
            )
        )
        return 0
    from .config import LeanSettings, preflight

    settings = LeanSettings.model_validate_json(args.config.read_text())
    if args.lean_command == "check":
        _, identity = preflight(settings, formalize_only=args.formalize_only)
        print(json.dumps(identity, indent=2))
        return 0
    from .pipeline import run

    status = run(
        args.problems,
        args.output,
        settings,
        references=args.references,
        limit=args.limit,
        formalize_only=args.formalize_only,
        resume=args.resume,
    )
    print(json.dumps(status, indent=2))
    return 1 if any(status["states"].get(key, 0) for key in ("error", "unknown")) else 0
