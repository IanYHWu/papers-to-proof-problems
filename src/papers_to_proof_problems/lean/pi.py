"""Trusted Pi controller; every model tool request crosses the container bridge."""

from __future__ import annotations

import json
import os
import selectors
import shutil
import signal
import subprocess
import time
from pathlib import Path

from .config import ASSETS
from .sandbox import Sandbox, SandboxError
from .sources import encoded, private_write, sha256, sha256_file

PI_FILES = ("driver.mjs", "test_driver.mjs", "package.json", "package-lock.json")
MAX_FRAME = 8 * 1024**2
MAX_TRANSCRIPT = 128 * 1024**2


def install_pi(destination: Path, *, npm="npm"):
    """Explicit trusted setup. No lifecycle scripts or credentials are used."""
    destination = destination.absolute()
    if destination.exists():
        raise ValueError("Pi installation output already exists")
    if not shutil.which(npm):
        raise ValueError("Install Node >=24 and npm before setting up Pi")
    destination.mkdir(parents=True, mode=0o700)
    for name in PI_FILES:
        private_write(destination / name, (ASSETS / "pi" / name).read_bytes())
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(destination / ".npm-home"),
        "LANG": "C.UTF-8",
    }
    # npm's cache stays outside the SDK directory's identity tree.
    environment["npm_config_cache"] = str(destination.parent / (destination.name + "-npm-cache"))
    subprocess.run(
        [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=destination,
        env=environment,
        check=True,
        timeout=600,
    )
    identity = pi_identity(destination)
    private_write(destination / "installation.json", encoded(identity))
    return identity


def pi_identity(directory: Path):
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("Pi directory must be a plain absolute directory")
    for name in PI_FILES:
        if sha256_file(directory / name) != sha256_file(ASSETS / "pi" / name):
            raise ValueError("Pi controller differs from the packaged pinned implementation")
    expected = {
        "@earendil-works/pi-ai": "1.4.0",
        "@earendil-works/pi-coding-agent": "1.4.0",
        "typebox": "1.3.27",
    }
    modules = directory / "node_modules"
    if modules.resolve(strict=True) != modules:
        raise ValueError("Pi node_modules must have no symlink components")
    for package, version in expected.items():
        info = json.loads((modules / package / "package.json").read_text())
        if info.get("version") != version:
            raise ValueError("Installed Pi dependency version mismatch; run lean setup-pi")
    # Bind resume to the actual installed code, including transitive packages.
    files = {}
    for path in sorted(modules.rglob("*")):
        if path.is_symlink():
            target = path.resolve(strict=True)
            # npm's .bin file links are safe only because the target's bytes
            # are also visited in this tree. Directory links are not traversed
            # by rglob and could otherwise hide changes to executable SDK code.
            if target.is_dir() or not target.is_relative_to(modules):
                raise ValueError("Pi SDK symlink escapes the hashed file tree or names a directory")
            files[path.relative_to(directory).as_posix()] = {"link": os.readlink(path)}
        elif path.is_file():
            files[path.relative_to(directory).as_posix()] = sha256_file(path)
    return {
        "pi_version": "1.4.0",
        "controller_sha256": sha256_file(directory / "driver.mjs"),
        "lock_sha256": sha256_file(directory / "package-lock.json"),
        "installed_tree_sha256": sha256(encoded(files)),
    }


def driver_config(settings, prompt, directory, *, rescue=False):
    model = "gpt-6.1-sol" if rescue else "gpt-6-luna"
    reasoning = "xhigh" if rescue else "high"
    return {
        "provider": "openai",
        "model": model,
        "api": "openai-responses",
        "base_url": "https://api.openai.com/v1",
        "reasoning": reasoning,
        "thinking_level_map": {reasoning: reasoning},
        "api_key_env": "OPENAI_API_KEY",
        "authoring": False,
        "private_evaluation": False,
        "prompt": prompt,
        "session_dir": str(directory / "session"),
        "budget": {
            "wall_seconds": settings.rescue_seconds if rescue else settings.solver_seconds,
            "output_tokens": settings.output_tokens,
            "per_request_output_tokens": min(
                settings.per_request_output_tokens, settings.output_tokens
            ),
        },
    }


def run_pi(
    settings,
    prompt: str,
    workspace: Path,
    directory: Path,
    *,
    rescue=False,
    sandbox_factory=Sandbox,
):
    """One paid attempt, never automatically resumed after an ambiguous outcome.

    Node is trusted controller code. Only the sandbox worker executes model
    commands. Node receives the API key; tool containers receive no credentials.
    """
    if directory.exists():
        raise ValueError("Pi attempt already exists; incomplete attempts require a new run")
    key = os.environ.get("OPENAI_API_KEY", "")
    if not key or any(c in key for c in "\r\n"):
        raise ValueError("OPENAI_API_KEY is required")
    directory.mkdir(parents=True, mode=0o700)
    config = driver_config(settings, prompt, directory, rescue=rescue)
    private_write(directory / "request.json", encoded(config))
    deadline = time.monotonic() + config["budget"]["wall_seconds"]
    cpus = sorted(os.sched_getaffinity(0))[: settings.cpus]
    sandbox = sandbox_factory(
        Path(settings.solver_image),
        workspace,
        cpus,
        deadline,
        runtime=settings.runtime,
        cpus_required=settings.cpus,
        resource_mode=settings.resource_mode,
        agent_memory_errors=True,
    )
    home = directory / "controller-home"
    home.mkdir(mode=0o700)
    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "OPENAI_API_KEY": key,
    }
    node = shutil.which(settings.node)
    if node is None:
        raise ValueError("Node is unavailable")
    driver = Path(settings.pi_directory) / "driver.mjs"
    process = subprocess.Popen(
        [node, str(driver), str(directory / "request.json")],
        cwd=directory,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
    )
    # The SDK gets a short grace period to account for a deadline-aborted request.
    # Sandbox commands retain the original deadline throughout.
    final, reason = _bridge(process, sandbox, directory, deadline + 10, key)
    result = {
        "schema": "pi-attempt-v1",
        "result": final,
        "status": final.get("status", "error") if final is not None else "unknown",
        "controller_error": reason,
        "cpu": sandbox.cpu_meter.snapshot(),
    }
    private_write(directory / "result.json", encoded(result))
    return result


def _bridge(process, sandbox, directory, deadline, key):
    """Bounded JSONL protocol, including interleaved requests and partial reads."""
    selector = selectors.DefaultSelector()
    for stream, label in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ, label)
    os.set_blocking(process.stdin.fileno(), False)
    stdout = bytearray()
    pending = bytearray()
    final = None
    seen = set()
    transcript_size = 0
    stderr_buffer = bytearray()
    stderr_truncated = False
    reason = None
    key_bytes = key.encode()
    with (
        (directory / "transcript.jsonl").open("wb") as transcript,
        (directory / "stderr.log").open("wb") as errors,
    ):
        os.chmod(transcript.name, 0o600)
        os.chmod(errors.name, 0o600)
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reason = "controller_wall_deadline"
                    break
                for event, _ in selector.select(min(remaining, 0.2)):
                    if event.data == "stdin":
                        try:
                            written = os.write(event.fd, pending)
                        except BrokenPipeError:
                            selector.unregister(event.fileobj)
                            pending.clear()
                            continue
                        del pending[:written]
                        if not pending:
                            selector.unregister(event.fileobj)
                        continue
                    chunk = os.read(event.fd, 65536)
                    if not chunk:
                        selector.unregister(event.fileobj)
                        continue
                    if event.data == "stderr":
                        # Redact after assembling reads, so a credential split
                        # across pipe chunks cannot leak into the private log.
                        if len(stderr_buffer) + len(chunk) > MAX_FRAME:
                            stderr_truncated = True
                        elif not stderr_truncated:
                            stderr_buffer.extend(chunk)
                        continue
                    stdout.extend(chunk)
                    if len(stdout) > MAX_FRAME and b"\n" not in stdout:
                        raise RuntimeError("Pi protocol frame exceeded the limit")
                    while b"\n" in stdout:
                        line, _, rest = stdout.partition(b"\n")
                        stdout = bytearray(rest)
                        transcript_size += len(line)
                        if len(line) > MAX_FRAME or transcript_size > MAX_TRANSCRIPT:
                            raise RuntimeError("Pi transcript exceeded the limit")
                        message = json.loads(line)
                        if not isinstance(message, dict):
                            raise ValueError("Pi protocol requires object frames")
                        # Complete frames avoid secrets split across stdout reads.
                        transcript.write(line.replace(key_bytes, b"[REDACTED]") + b"\n")
                        kind = message.get("kind")
                        if kind == "result":
                            if final is not None:
                                raise ValueError("Duplicate Pi result")
                            final = message
                        elif kind == "tool_request":
                            if final is not None:
                                raise ValueError("Tool requested after final Pi result")
                            identifier = message.get("id")
                            if not isinstance(identifier, str) or identifier in seen:
                                raise ValueError("Invalid or duplicate Pi tool call ID")
                            seen.add(identifier)
                            if not isinstance(message.get("tool"), str) or message["tool"] not in {
                                "read",
                                "write",
                                "edit",
                                "bash",
                            }:
                                raise ValueError("Pi requested a tool outside the Lean contract")
                            try:
                                tool_result = sandbox.execute(
                                    message["tool"], message.get("arguments")
                                )
                            except ValueError:
                                tool_result = {
                                    "content": [{"type": "text", "text": "Invalid tool arguments"}],
                                    "details": {},
                                    "isError": True,
                                }
                            reply = {
                                "kind": "tool_result",
                                "id": identifier,
                                "result": tool_result,
                                "isError": bool(tool_result.get("isError", False)),
                            }
                            pending.extend(encoded(reply))
                            if len(pending) > 2 * MAX_FRAME:
                                raise ValueError("Pi tool reply queue exceeded the limit")
                            if process.stdin not in [
                                k.fileobj for k in selector.get_map().values()
                            ]:
                                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                        elif kind != "event":
                            raise ValueError("Unknown Pi protocol frame")
            if stdout.strip() or pending or final is None:
                reason = reason or "incomplete_pi_protocol"
        except (OSError, ValueError, RuntimeError, SandboxError):
            reason = "pi_controller_or_sandbox_failure"
        finally:
            if stderr_truncated:
                errors.write(b"[Pi stderr exceeded its bounded diagnostic limit]\n")
            else:
                errors.write(bytes(stderr_buffer).replace(key_bytes, b"[REDACTED]")[:262144])
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)
            selector.close()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
    if reason:
        return None, reason
    # A driver error carries no acceptance authority, even if it saved a file.
    return final, None
