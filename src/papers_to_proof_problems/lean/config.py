"""Explicit assets and bounded budgets for the optional downstream pipeline."""

import shutil
import subprocess
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .runtime import LeanConfig, LeanRuntime
from .sources import sha256_file

ASSETS = Path(__file__).resolve().parent


class LeanSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    checker_image: str
    checker_manifest: str
    solver_image: str
    solver_image_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    pi_directory: str
    node: str = "node"
    runtime: str = "apptainer"
    cpus: int = Field(default=8, ge=1, le=32)
    resource_mode: str = Field(default="cgroup", pattern=r"^(cgroup|watchdog)$")
    author_max_output_tokens: int = Field(default=24576, ge=1024, le=65536)
    author_timeout_seconds: int = Field(default=1800, ge=1, le=3600)
    max_repairs: int = Field(default=2, ge=0, le=2)
    solver_attempts: int = Field(default=3, ge=1, le=3)
    solver_seconds: int = Field(default=900, ge=1, le=3600)
    rescue_seconds: int = Field(default=1800, ge=1, le=3600)
    output_tokens: int = Field(default=256000, ge=1024, le=256000)
    per_request_output_tokens: int = Field(default=32768, ge=1024, le=32768)

    def checker(self):
        return LeanRuntime(
            LeanConfig(
                image=Path(self.checker_image),
                manifest=Path(self.checker_manifest),
                runtime=self.runtime,
                timeout_seconds=180,
                proof_timeout_seconds=600,
                cpu_seconds=180,
            )
        )


def plain_file(value, label):
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"{label} must be a plain absolute file")
    if any(c in str(path) for c in (":", ",", "\n", "\r")):
        raise ValueError(f"{label} path contains container bind delimiters")
    return path


def preflight(settings: LeanSettings, *, formalize_only=False):
    """Validate installed assets before starting any model requests."""
    import os

    if not hasattr(os, "sched_getaffinity") or not hasattr(os, "pidfd_open"):
        raise ValueError("Lean execution requires Linux CPU affinity and pidfd support")
    if settings.cpus > len(os.sched_getaffinity(0)):
        raise ValueError("Requested CPUs exceed the current allocation")
    if not shutil.which(settings.runtime) or not shutil.which("taskset"):
        raise ValueError("Apptainer/Singularity and taskset must be installed")
    checker = settings.checker()
    identity = {"checker": checker.identity}
    if formalize_only:
        identity["controls"] = execution_controls(settings, checker, formalize_only=True)
        return checker, identity
    image = plain_file(settings.solver_image, "solver image")
    if image.suffix != ".sif" or sha256_file(image) != settings.solver_image_sha256:
        raise ValueError("Solver SIF digest does not match the configured asset")
    node = shutil.which(settings.node)
    if node is None:
        raise ValueError("Node >=24 is required by the pinned Pi SDK")
    version = subprocess.run(
        [node, "--version"], capture_output=True, text=True, timeout=10, check=True
    )
    if int(version.stdout.strip().lstrip("v").split(".")[0]) < 24:
        raise ValueError("Node >=24 is required by the pinned Pi SDK")
    from .pi import pi_identity

    identity.update(
        solver_image_sha256=settings.solver_image_sha256,
        node_sha256=sha256_file(Path(node).resolve()),
        pi=pi_identity(Path(settings.pi_directory)),
    )
    identity["controls"] = execution_controls(settings, checker)
    return checker, identity


def execution_controls(settings, checker, *, formalize_only=False):
    """No model calls: verify the checker and public feedback actually execute."""
    import json
    import os
    import tempfile
    import time

    from .resources import cpu_lease
    from .runtime import ENVIRONMENT, check_proof
    from .sandbox import Sandbox
    from .sources import encoded, private_write

    cpus = sorted(os.sched_getaffinity(0))[: settings.cpus]
    public = {
        "lean_statement": "True",
        "definitions": "",
        "imports": ["Mathlib"],
        "environment": dict(ENVIRONMENT),
    }
    with cpu_lease(cpu_ids=cpus):
        positive = check_proof(public, "by exact True.intro", runtime=checker)
        negative = check_proof(public, "by sorry", runtime=checker)
    if (
        positive.get("valid") is not True
        or positive.get("status") != "pass"
        or positive.get("checks", {}).get("proof", {}).get("kernel_replayed") is not True
        or negative.get("valid") is not False
        or negative.get("status") != "fail"
        or negative.get("infrastructure_error")
    ):
        raise ValueError(
            "Lean runtime controls failed: valid proof must replay and sorry must be rejected"
        )
    controls = {"positive_kernel_replay": "pass", "placeholder_rejected": "pass"}
    if formalize_only:
        return controls
    with tempfile.TemporaryDirectory(prefix="paper-lean-control-") as temporary:
        workspace = Path(temporary)
        private_write(workspace / "instance.json", encoded(public))
        private_write(workspace / "proof.lean", b"by exact True.intro\n")
        private_write(workspace / "helpers.py", (ASSETS / "public/helpers.py").read_bytes())
        sandbox = Sandbox(
            Path(settings.solver_image),
            workspace,
            cpus,
            time.monotonic() + 180,
            runtime=settings.runtime,
            cpus_required=settings.cpus,
            resource_mode=settings.resource_mode,
        )
        result = sandbox.execute(
            "bash",
            {
                "command": "python3 /app/helpers.py lean --proof-file /app/proof.lean",
                "timeout": 120,
            },
        )
        text = "".join(block.get("text", "") for block in result.get("content", []))
        try:
            feedback = json.loads(text)
        except ValueError:
            feedback = {}
        if result.get("isError") or feedback.get("feedback") != "elaborated":
            raise ValueError("Solver sandbox/public Lean feedback control failed")
    return {**controls, "public_sandbox_feedback": "pass"}
