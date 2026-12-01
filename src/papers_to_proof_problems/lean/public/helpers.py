"""Public goal inspection and Lean feedback; no private datasets or judge."""

import argparse
import json
import os
import resource
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

MAX_SOURCE_BYTES = 131072


def lean_goal_source(instance):
    """Render the supplied immutable goal for inspection, without any proof."""
    if not isinstance(instance, dict) or instance.get("imports") != ["Mathlib"]:
        raise ValueError("expected the pinned Mathlib public packet")
    statement = instance.get("lean_statement")
    definitions = instance.get("definitions", "")
    if not isinstance(statement, str) or not statement.strip() or not isinstance(definitions, str):
        raise ValueError("invalid public goal")
    return "import Mathlib\n\n" + definitions + "\n\ndef problemGoal : Prop :=\n" + statement + "\n"


def lean_feedback(instance, proof, *, executable=None, timeout_seconds=90):
    """Compile public proof source for feedback inside the agent's sandbox.

    The agent controls this process and its output. It is never an authoritative
    acceptance certificate; the private verifier independently replays the proof.
    """
    if (
        not isinstance(proof, str)
        or not proof.lstrip().startswith("by")
        or len(proof.encode()) > MAX_SOURCE_BYTES
    ):
        raise ValueError("expected a bounded Lean tactic proof term beginning with by")
    command = executable or (
        "/opt/lean/bin/lean" if Path("/opt/lean/bin/lean").is_file() else shutil.which("lean")
    )
    if command is None:
        raise ValueError("the public Lean runtime is not installed")
    with tempfile.TemporaryDirectory(prefix="proof-feedback-", dir="/tmp") as temporary:
        root = Path(temporary)
        source = root / "Main.lean"
        source.write_text(
            lean_goal_source(instance) + "\nexample : problemGoal :=\n" + proof + "\n"
        )

        def limits():
            resource.setrlimit(resource.RLIMIT_CPU, (timeout_seconds, timeout_seconds))
            resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        with (root / "feedback.log").open("wb") as log:
            process = subprocess.Popen(
                [str(command), "--threads=1", str(source)],
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                preexec_fn=limits,
            )
            timed_out = False
            try:
                process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        return {
            "feedback": "timeout"
            if timed_out
            else ("elaborated" if process.returncode == 0 else "rejected"),
            "authoritative": False,
            "returncode": process.returncode,
            "diagnostics": (root / "feedback.log").read_bytes()[:65536].decode(errors="replace"),
        }


def _read_text(path):
    path = Path(path)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise ValueError("expected a bounded regular file")
    return path.read_text()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    lean = commands.add_parser("lean", help="non-authoritative Lean proof feedback")
    lean.add_argument("--instance", default="/app/instance.json")
    lean.add_argument("--proof-file", required=True, help="file containing a by tactic proof term")
    render = commands.add_parser("goal", help="print the frozen goal without a proof")
    render.add_argument("--instance", default="/app/instance.json")
    arguments = parser.parse_args(argv)
    try:
        instance = json.loads(_read_text(arguments.instance))
        if arguments.command == "goal":
            print(lean_goal_source(instance), end="")
        else:
            print(json.dumps(lean_feedback(instance, _read_text(arguments.proof_file))))
    except (ValueError, TypeError, SyntaxError, ArithmeticError, OSError) as error:
        print(json.dumps({"error": str(error)}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
