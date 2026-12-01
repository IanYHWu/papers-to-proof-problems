"""Explicit trusted setup of pinned Lean/mathlib SIF assets; never model code."""

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import ASSETS, plain_file
from .runtime import ENVIRONMENT
from .sources import encoded, private_write, sha256_file

LEAN_ARCHIVE_SHA256 = "6fe3ce97a58f44e2b3567d455b994eacec5bfe9ae7774f2a573444480ba813fe"


def build_runtime(output: Path, base_image: Path, base_sha256: str, runtime: str):
    """Base SIF must supply Python at /usr/local/bin/python, git, curl and CA certs."""
    base = plain_file(base_image, "base image")
    if re.fullmatch(r"[a-f0-9]{64}", base_sha256) is None or sha256_file(base) != base_sha256:
        raise ValueError("Base image SHA-256 mismatch")
    executable = shutil.which(runtime)
    if executable is None:
        raise ValueError("Apptainer/Singularity is required")
    for tool in ("curl", "tar", "git", "zstd"):
        if shutil.which(tool) is None:
            raise ValueError(f"Trusted runtime setup requires {tool}")
    output = output.absolute()
    if (
        output.exists()
        or output.resolve() != output
        or any(c in str(output) for c in (":", ",", "\n", "\r"))
    ):
        raise ValueError("Runtime output must be a new plain absolute directory")
    output.mkdir(parents=True, mode=0o700)
    bootstrap = output / "bootstrap"
    bootstrap.mkdir(mode=0o700)
    # No provider credentials, implicit bind variables or Python startup hooks.
    environment = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(output / "setup-home"),
        "LANG": "C.UTF-8",
        "APPTAINER_CACHEDIR": str(output / "cache"),
        "SINGULARITY_CACHEDIR": str(output / "cache"),
    }

    def execute(command, **kwargs):
        subprocess.run(command, env=environment, check=True, **kwargs)

    archive = bootstrap / "lean.tar.zst"
    execute(
        [
            "curl",
            "--fail",
            "--location",
            "--retry",
            "3",
            "--output",
            str(archive),
            "https://github.com/leanprover/lean4/releases/download/v4.19.0/lean-4.19.0-linux.tar.zst",
        ]
    )
    if sha256_file(archive) != LEAN_ARCHIVE_SHA256:
        raise ValueError("Lean release archive digest mismatch")
    execute(["tar", "--zstd", "-xf", str(archive), "-C", str(bootstrap)])
    mathlib = bootstrap / "mathlib4"
    execute(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            "v4.19.0",
            "https://github.com/leanprover-community/mathlib4.git",
            str(mathlib),
        ]
    )
    commit = subprocess.check_output(
        ["git", "-C", str(mathlib), "rev-parse", "HEAD"], env=environment, text=True
    ).strip()
    if commit != ENVIRONMENT["mathlib_commit"]:
        raise ValueError("Mathlib revision mismatch")
    prefix = [
        executable,
        "exec",
        "--userns",
        "--cleanenv",
        "--containall",
        "--no-home",
        "--no-mount",
        "hostfs,bind-paths,cwd",
        "--bind",
        f"{bootstrap}:/bootstrap:rw",
    ]
    execute(
        [
            *prefix,
            "--env",
            "PATH=/bootstrap/lean-4.19.0-linux/bin:/usr/local/bin:/usr/bin:/bin",
            "--env",
            "MATHLIB_CACHE_DIR=/bootstrap/cache",
            "--pwd",
            "/bootstrap/mathlib4",
            str(base),
            "/bootstrap/lean-4.19.0-linux/bin/lake",
            "exe",
            "cache",
            "get",
        ]
    )
    drivers = bootstrap / "drivers"
    drivers.mkdir()
    checker_digest = hashlib.sha256()
    for path in sorted((ASSETS / "checker").glob("*.lean")):
        shutil.copyfile(path, drivers / path.name)
        checker_digest.update(path.name.encode() + b"\0" + path.read_bytes())
    lean_paths = ["/bootstrap/drivers", "/bootstrap/mathlib4/.lake/build/lib/lean"]
    lean_paths += [
        "/bootstrap/mathlib4/.lake/packages/" + p.name + "/.lake/build/lib/lean"
        for p in sorted((mathlib / ".lake/packages").iterdir())
        if p.is_dir()
    ]
    for source in ("ExprWire", "Export", "Verify"):
        execute(
            [
                *prefix,
                "--env",
                "LEAN_PATH=" + ":".join(lean_paths),
                "--pwd",
                "/bootstrap/drivers",
                str(base),
                "/bootstrap/lean-4.19.0-linux/bin/lean",
                "--threads=2",
                "-o",
                source + ".olean",
                source + ".lean",
            ]
        )
    image = output / "lean-checker.sif"
    execute(
        [
            executable,
            "build",
            "--fakeroot",
            "--build-arg",
            f"base_image={base}",
            "--build-arg",
            f"asset_root={bootstrap}",
            str(image),
            str(ASSETS / "containers/lean.def"),
        ]
    )
    manifest = {
        "schema": "lean-runtime-v1",
        **ENVIRONMENT,
        "toolchain_base_sha256": base_sha256,
        "lean_archive_sha256": LEAN_ARCHIVE_SHA256,
        "checker_sha256": checker_digest.hexdigest(),
        "image_sha256": sha256_file(image),
    }
    private_write(output / "environment.json", encoded(manifest))
    solver = output / "lean-solver.sif"
    execute(
        [
            executable,
            "build",
            "--fakeroot",
            "--build-arg",
            f"lean_image={image}",
            "--build-arg",
            f"wrapper={ASSETS / 'containers/solver_lean.sh'}",
            str(solver),
            str(ASSETS / "containers/solver.def"),
        ]
    )
    result = {
        "checker_image": str(image),
        "checker_manifest": str(output / "environment.json"),
        "solver_image": str(solver),
        "solver_image_sha256": sha256_file(solver),
    }
    private_write(output / "assets.json", encoded(result))
    return result
