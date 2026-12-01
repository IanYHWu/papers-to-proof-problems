"""Pinned Lean elaboration and data-only, independent kernel replay.

Only isolated exporter processes execute user tactics. Their output is an
untrusted expression packet, replayed by a fresh fixed verifier against a
separately elaborated target. Stdout is never an acceptance certificate.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any

from .check_reuse import CandidateCheckCache
from .resources import current_process_budget, pooled_cpu
from .sources import sha256_file

ENVIRONMENT = {
    "lean_version": "4.19.0",
    "mathlib_commit": "c44e0c8ee63ca166450922a373c7409c5d26b00b",
    "imports": ["Mathlib"],
}
MAX_SOURCE_BYTES = 131072
DEFINITIONS_V2_HEADER = "-- datapipelines-definitions-v2\n"
MAX_DEFINITION_COMMANDS = 32
MAX_PACKET_BYTES = 16777216
MAX_PACKET_INTEGER_DIGITS = 8192
_DECIMAL_CHUNK_DIGITS = 9
_DECIMAL_RADIX = 10**_DECIMAL_CHUNK_DIGITS
_INTEGER_MAGNITUDE_BOUND = 10**MAX_PACKET_INTEGER_DIGITS
_PROOF_DEADLINE: ContextVar[float | None] = ContextVar("lean_proof_deadline", default=None)
# Optional diagnostic timing sink (callable taking one JSON-safe dict). Timing
# rows go to run logs only; they never enter check reports or sealed evidence.
TIMING_SINK: ContextVar[Any] = ContextVar("lean_timing_sink", default=None)
# Each obligation may consume the entire slot's 8-GiB process budget. Keep
# them serial within that slot; separate problem leases still run independently.
# The full CPU slice and every individual proof/check limit remain unchanged.
MAX_OBLIGATION_WORKERS = 1
_LEAN_STARTED = b"\x00lean-launch-v1:started\n"
_LEAN_EXEC_FAILED = b"\x00lean-launch-v1:exec-failed\n"
_LEAN_RUNNER = """import os, resource, runpy, sys
memory, cpu, output = map(int, sys.argv[1:])
guard = runpy.run_path('/input/resource_guard.py')
guard['_restrict']({'memory_bytes': memory, 'pids': 256,
                    'open_files': 256, 'file_size_bytes': output})
resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
# Unlink the FIFO before any candidate executes. Neither Lean nor the container
# init inherits this descriptor, so /proc ancestor FDs cannot forge status.
status = os.open('/launch-status/channel', os.O_WRONLY | os.O_CLOEXEC)
os.unlink('/launch-status/channel')
os.set_inheritable(status, False)
with open('/output/process.log', 'wb') as log:
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)
os.write(status, b'\\x00lean-launch-v1:started\\n')
try:
    os.execv('/opt/lean/bin/lean', ['/opt/lean/bin/lean', '--threads=1', '/input/Main.lean'])
except OSError:
    os.write(status, b'\\x00lean-launch-v1:exec-failed\\n')
    raise
"""


def _integer_limit_error() -> ValueError:
    return ValueError(f"Lean JSON transport integer digit limit ({MAX_PACKET_INTEGER_DIGITS})")


def _parse_lean_integer(text: str) -> int:
    negative = text.startswith("-")
    digits = text[1:] if negative else text
    if len(digits) > MAX_PACKET_INTEGER_DIGITS:
        raise _integer_limit_error()
    # Each conversion stays well below Python's process-wide decimal guard.
    # The finite per-token bound precedes every conversion and arithmetic step.
    value = 0
    for start in range(0, len(digits), _DECIMAL_CHUNK_DIGITS):
        chunk = digits[start : start + _DECIMAL_CHUNK_DIGITS]
        value = value * (10 ** len(chunk)) + int(chunk)
    return -value if negative else value


def _format_lean_integer(value: int) -> str:
    # Reject oversized Python integers before decimal conversion or division.
    if int.bit_length(value) > _INTEGER_MAGNITUDE_BOUND.bit_length():
        raise _integer_limit_error()
    if value >= _INTEGER_MAGNITUDE_BOUND or value <= -_INTEGER_MAGNITUDE_BOUND:
        raise _integer_limit_error()
    negative = value < 0
    remaining = -value if negative else value
    if remaining < _DECIMAL_RADIX:
        return ("-" if negative else "") + str(remaining)
    chunks = []
    while remaining:
        remaining, chunk = divmod(remaining, _DECIMAL_RADIX)
        chunks.append(chunk)
    return (
        ("-" if negative else "")
        + str(chunks.pop())
        + "".join(f"{chunk:09d}" for chunk in reversed(chunks))
    )


class _LeanJsonEncoder(json.JSONEncoder):
    def iterencode(self, value, _one_shot=False):
        # Keep the pinned Python standard encoder's escaping, ordering, numeric
        # keys and cycle checks. Only its integer-to-decimal hook is replaced;
        # the C fast path would otherwise reapply the process-wide digit guard.
        encoder = (
            json.encoder.encode_basestring_ascii
            if self.ensure_ascii
            else json.encoder.encode_basestring
        )

        def string(text):
            if len(text) > MAX_PACKET_BYTES:
                raise ValueError("Lean JSON transport byte limit")
            return encoder(text)

        def floating(number):
            if not math.isfinite(number):
                raise ValueError("nonfinite Lean JSON number")
            return float.__repr__(number)

        indent = (
            self.indent
            if self.indent is None or isinstance(self.indent, str)
            else " " * self.indent
        )
        encode = json.encoder._make_iterencode(
            {} if self.check_circular else None,
            self.default,
            string,
            indent,
            floating,
            self.key_separator,
            self.item_separator,
            self.sort_keys,
            self.skipkeys,
            False,
            _intstr=_format_lean_integer,
        )
        return encode(value, 0)


def lean_json_dumps(value: Any, *, indent=None, sort_keys=True, ensure_ascii=False) -> str:
    """Exact JSON with finite integer/UTF-8 bounds and no global guard changes."""
    options = {
        "indent": indent,
        "sort_keys": sort_keys,
        "ensure_ascii": ensure_ascii,
        "allow_nan": False,
    }
    if indent is None:
        options["separators"] = (",", ":")
    total, chunks = 0, []
    for chunk in _LeanJsonEncoder(**options).iterencode(value):
        total += len(chunk.encode("utf-8"))
        if total > MAX_PACKET_BYTES:
            raise ValueError("Lean JSON transport byte limit")
        chunks.append(chunk)
    return "".join(chunks)


def lean_json_loads(data: bytes | str):
    """Read one bounded JSON value, preserving large integer literals exactly."""
    if not isinstance(data, (bytes, str)):
        raise TypeError("Lean JSON transport requires UTF-8 bytes or text")
    if len(data) > MAX_PACKET_BYTES or (
        isinstance(data, str) and len(data.encode("utf-8")) > MAX_PACKET_BYTES
    ):
        raise ValueError("Lean JSON transport byte limit")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate Lean JSON field")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("nonfinite Lean JSON number")

    def floating(text):
        number = float(text)
        if not math.isfinite(number):
            raise ValueError("nonfinite Lean JSON number")
        return number

    return json.loads(
        data,
        parse_int=_parse_lean_integer,
        parse_float=floating,
        parse_constant=constant,
        object_pairs_hook=unique,
    )


def write_lean_json(
    path: Path, value: Any, *, private=True, indent=None, sort_keys=True, ensure_ascii=True
) -> None:
    """Atomically retain a wire-derived report with the same bounded codec."""
    path = Path(path)
    encoded = lean_json_dumps(
        value, indent=indent, sort_keys=sort_keys, ensure_ascii=ensure_ascii
    ).encode("utf-8")
    if len(encoded) + 1 > MAX_PACKET_BYTES:
        raise ValueError("Lean JSON transport byte limit")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700 if private else 0o750)
    descriptor, temporary = tempfile.mkstemp(prefix=".lean-json-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600 if private else 0o640)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded + b"\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _canonical(value: Any) -> bytes:
    return lean_json_dumps(value).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _statement(candidate: dict) -> str:
    if (
        "statement" in candidate
        and "lean_statement" in candidate
        and candidate["statement"] != candidate["lean_statement"]
    ):
        raise ValueError("statement and lean_statement aliases conflict")
    value = candidate.get("lean_statement", candidate.get("statement"))
    if not isinstance(value, str) or not value.strip():
        raise ValueError("statement must be a nonempty Lean Prop expression")
    return value


def _source_text(value: Any, label: str, *, empty: bool = True) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError(f"{label} must be a string")
    if len(value.encode()) > MAX_SOURCE_BYTES or "\x00" in value:
        raise ValueError(f"{label} exceeds the source limit or contains NUL")
    return value


def validate_public(public: dict) -> None:
    """Validate the stable public target without requiring an installed runtime.

    Envelope keys are deliberately accepted; the dataset owns its full schema.
    Unmarked definitions retain one ordinary def/abbrev declaration. Versioned
    definitions support up to 32 bounded ordinary declarations. Statements
    and definitions may not execute elaborator programs. Proof tactics execute
    only in the isolated exporter and have no such lexical trust requirement.
    """
    if not isinstance(public, dict):
        raise ValueError("public input must be an object")
    statement = _source_text(_statement(public), "statement", empty=False)
    definitions = _source_text(public.get("definitions", ""), "definitions")
    if public.get("imports", ["Mathlib"]) != ["Mathlib"]:
        raise ValueError("only the fixed Mathlib import is supported")
    environment = public.get("environment", ENVIRONMENT)
    if not isinstance(environment, dict) or any(
        environment.get(k) != v for k, v in ENVIRONMENT.items()
    ):
        raise ValueError("public environment does not match the pinned Lean/mathlib environment")
    # This restriction makes the independent target elaboration non-programmatic.
    # Full terms are subsequently parsed by Lean, not concatenated into source.
    forbidden = r"\b(?:by|run_tac|run_elab|elab|macro|syntax|axiom|sorry|admit|unsafe|partial|initialize|import|set_option|native_decide|Lean|IO)\b|[#`]|«|»"
    for label, source in (("statement", statement), ("definitions", definitions)):
        if re.search(forbidden, source):
            raise ValueError(f"{label} uses unsupported metaprogramming or command syntax")
    if re.search(r"\b(?:problemGoal|pipelineProof)\b", definitions):
        raise ValueError("definitions may not declare reserved checker names")
    if definitions.strip() and not re.match(
        r"\s*(?:noncomputable\s+)?(?:def|abbrev)\s+", definitions
    ):
        if not definitions.startswith(DEFINITIONS_V2_HEADER):
            raise ValueError("definitions must be one def or abbrev declaration")
    definition_commands(definitions)


def definition_commands(definitions: str) -> list[str] | None:
    """V2 transport commands; None preserves the historical single-command path.

    This is a restrictive splitter, not a Lean parser: the isolated exporter
    independently parses each complete command and validates its syntax kind.
    Comments/strings are excluded from V2 so headers cannot hide in literals.
    """
    _source_text(definitions, "definitions")
    if not definitions.startswith(DEFINITIONS_V2_HEADER):
        return None
    source = definitions[len(DEFINITIONS_V2_HEADER) :]
    if any(token in source for token in ("--", "/-", "-/", '"')):
        raise ValueError("versioned declarations do not support comments or string literals")
    forbidden = r"\b(?:theorem|lemma|example|structure|inductive|instance|class|namespace|section|end|open|export|attribute|variable|universe|notation|opaque|mutual|where|termination_by|decreasing_by|private|protected|nonrec|scoped|sorryAx)\b|@\["
    if re.search(forbidden, source):
        raise ValueError("versioned declarations support only ordinary def/abbrev commands")
    header = re.compile(r"(?m)^(?:noncomputable[ \t]+)?(?:def|abbrev)[ \t]+([^\W\d][\w'.]*)")
    matches = list(header.finditer(source))
    if not source.strip():
        return []
    if (
        not matches
        or source[: matches[0].start()].strip()
        or len(matches) > MAX_DEFINITION_COMMANDS
    ):
        raise ValueError(
            "versioned definitions require at most 32 top-level def/abbrev declarations"
        )
    names = [match.group(1) for match in matches]
    if len(set(names)) != len(names) or any(name == "_" for name in names):
        raise ValueError("duplicate or anonymous definition name")
    return [
        source[
            match.start() : matches[index + 1].start() if index + 1 < len(matches) else len(source)
        ].strip()
        for index, match in enumerate(matches)
    ]


def candidate_hash(candidate: dict) -> str:
    return _digest(
        {
            "statement": _statement(candidate),
            "definitions": candidate.get("definitions", ""),
            "environment": ENVIRONMENT,
        }
    )


def _runtime_file(value: Any, label: str) -> Path:
    """Selected runtime artifacts are plain regular files under permitted roots."""
    try:
        if not isinstance(value, (str, Path)):
            raise ValueError("invalid path type")
        path = Path(value)
        if (
            not path.is_absolute()
            or path.resolve(strict=True) != path
            or not stat.S_ISREG(path.lstat().st_mode)
        ):
            raise ValueError("unsafe runtime path")
    except (OSError, TypeError, ValueError):
        raise RuntimeError(f"{label} must be a plain permitted regular file") from None
    return path


def _runtime_json(path: Path, label: str) -> dict:
    path = _runtime_file(path, label)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 65536:
            raise RuntimeError(f"{label} must be bounded JSON")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(65537)
    finally:
        os.close(descriptor)

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result

    def constant(_):
        raise ValueError("nonfinite JSON constant")

    try:
        if len(data) > 65536:
            raise ValueError("oversized JSON")
        result = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=constant)
        if not isinstance(result, dict):
            raise ValueError("object required")
    except (UnicodeError, ValueError, RecursionError):
        raise RuntimeError(f"{label} must be bounded strict JSON") from None
    return result


def _runtime_digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise RuntimeError(f"{label} must be a SHA-256 digest")
    return value


def _runtime_file_digest(path: Path) -> str:
    return sha256_file(path, cache=True)


@dataclass(frozen=True)
class LeanConfig:
    image: Path | None = None
    manifest: Path | None = None
    runtime: str = "singularity"
    timeout_seconds: int = 90
    proof_timeout_seconds: int = 300
    memory_mb: int = 8192
    cpu_seconds: int = 90
    defer_target_replay: bool = True

    def __post_init__(self):
        if type(self.defer_target_replay) is not bool:
            raise ValueError("defer_target_replay must be a boolean")
        if self.image is None or self.manifest is None:
            raise ValueError(
                "Lean checker image and environment manifest must be configured explicitly"
            )
        for field in ("image", "manifest"):
            object.__setattr__(self, field, _runtime_file(getattr(self, field), field))
        for value in (
            self.timeout_seconds,
            self.proof_timeout_seconds,
            self.memory_mb,
            self.cpu_seconds,
        ):
            if type(value) is not int or value <= 0:
                raise ValueError("Lean resource limits must be positive integers")


class LeanRuntime:
    def __init__(self, config: LeanConfig | dict | None = None):
        if isinstance(config, dict):
            config = LeanConfig(**config)
        self.config = config or LeanConfig()
        self._identity: dict | None = None
        self._asset_identity = None

    def _runtime_image(self) -> Path:
        return Path(self.config.image)

    @property
    def identity(self) -> dict:
        # A cached digest must never hide replacement of the selected assets.
        def signature(path):
            info = Path(path).lstat()
            return (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        asset_identity = (signature(self.config.image), signature(self.config.manifest))
        if self._asset_identity is not None and self._asset_identity != asset_identity:
            raise RuntimeError("Lean runtime assets changed during this run")
        checker = hashlib.sha256()
        sources = sorted((Path(__file__).resolve().parent / "checker").glob("*.lean"))
        if len(sources) != 3:
            raise RuntimeError("trusted Lean checker sources are missing")
        for path in sources:
            checker.update(path.name.encode() + b"\0" + path.read_bytes())
        if self._identity is None:
            image = Path(self.config.image)
            manifest = _runtime_json(Path(self.config.manifest), "Lean environment manifest")
            for k, value in ENVIRONMENT.items():
                if manifest.get(k) != value:
                    raise RuntimeError(f"runtime manifest has incorrect {k}")
            if not image.is_file() or image.is_symlink():
                raise RuntimeError("runtime image must be a regular immutable SIF")
            image_hash = sha256_file(image, cache=True)
            if image_hash != manifest.get("image_sha256"):
                raise RuntimeError("runtime image digest mismatch")
            identity = {
                **ENVIRONMENT,
                "image_sha256": image_hash,
                "checker_sha256": manifest.get("checker_sha256"),
                "trust_boundary": "isolated-elaboration-independent-kernel-replay-v1",
            }
            if "toolchain_base_sha256" in manifest:
                identity["toolchain_base_sha256"] = _runtime_digest(
                    manifest["toolchain_base_sha256"], "runtime toolchain base"
                )
            self._identity = identity
            self._asset_identity = asset_identity
        if self._identity.get("checker_sha256") != checker.hexdigest():
            raise RuntimeError("runtime checker sources changed; rebuild the pinned SIF")
        return {
            **self._identity,
            "launcher_sha256": hashlib.sha256(_LEAN_RUNNER.encode()).hexdigest(),
            "resource_guard_sha256": sha256_file(Path(__file__).with_name("sandbox_worker.py")),
        }

    @pooled_cpu
    def _run(self, source: str, inputs: dict[str, bytes]) -> tuple[dict | None, dict]:
        """Run fixed source with a readonly input directory and an empty output."""
        _ = self.identity
        deadline = _PROOF_DEADLINE.get()
        remaining = (
            deadline - time.monotonic() if deadline is not None else self.config.timeout_seconds
        )
        if remaining <= 0:
            return None, {
                "returncode": None,
                "timeout": True,
                "log": "End-to-end proof deadline exhausted.",
            }
        stage_timeout = min(self.config.timeout_seconds, remaining)
        executable = shutil.which(self.config.runtime)
        if executable is None:
            raise RuntimeError("Singularity/Apptainer is unavailable")
        with tempfile.TemporaryDirectory(prefix="ian-lean-", dir="/tmp") as tmp:
            root = Path(tmp)
            incoming, outgoing, launch_status = (
                root / "input",
                root / "output",
                root / "launch-status",
            )
            incoming.mkdir(mode=0o700)
            outgoing.mkdir(mode=0o700)
            launch_status.mkdir(mode=0o700)
            os.mkfifo(launch_status / "channel", mode=0o600)
            for name, content in {
                **inputs,
                "Main.lean": source.encode(),
                "runner.py": _LEAN_RUNNER.encode(),
                "resource_guard.py": Path(__file__).with_name("sandbox_worker.py").read_bytes(),
            }.items():
                if Path(name).name != name:
                    raise ValueError("invalid runtime input basename")
                (incoming / name).write_bytes(content)
            cmd = [
                executable,
                "exec",
                "--userns",
                "--containall",
                "--cleanenv",
                "--net",
                "--network",
                "none",
                "--no-home",
                "--no-eval",
                "--drop-caps",
                "ALL",
                "--no-mount",
                "hostfs,bind-paths,cwd,sys",
                "--bind",
                f"{incoming}:/input:ro,{outgoing}:/output:rw,{launch_status}:/launch-status:rw",
                "--pwd",
                "/input",
                str(self._runtime_image()),
                "/usr/local/bin/python",
                "/input/runner.py",
                str(self.config.memory_mb * 1024**2),
                str(min(self.config.cpu_seconds, max(1, math.ceil(stage_timeout)))),
                str(MAX_PACKET_BYTES),
            ]

            # Launcher status is drained separately from the candidate's bounded
            # regular log. Neither candidate log text nor its exit status can
            # identify a trusted startup failure. No inherited credentials,
            # runtime bind variables, SSH sockets or loader variables.
            started_unix, started = time.time(), time.monotonic()
            status_descriptor = os.open(
                launch_status / "channel", os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
            )
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                    close_fds=True,
                    start_new_session=True,
                )
            except BaseException:
                os.close(status_descriptor)
                raise
            launcher_log = bytearray()
            launcher_state = {"started": False, "exec_failed": False, "drain_error": False}
            drain_done = threading.Event()

            def drain_launcher():
                stdout_descriptor = process.stdout.fileno()
                os.set_blocking(stdout_descriptor, False)
                tail = b""
                while True:
                    received = False
                    for descriptor in (stdout_descriptor, status_descriptor):
                        try:
                            data = os.read(descriptor, 8192)
                        except BlockingIOError:
                            continue
                        except OSError:
                            launcher_state["drain_error"] = True
                            return
                        if not data:
                            continue  # FIFO EOF is normal before its writer opens.
                        received = True
                        launcher_log.extend(data[: max(0, 32768 - len(launcher_log))])
                        if descriptor == status_descriptor:
                            status = tail + data
                            launcher_state["started"] |= _LEAN_STARTED in status
                            launcher_state["exec_failed"] |= _LEAN_EXEC_FAILED in status
                            tail = status[-max(len(_LEAN_STARTED), len(_LEAN_EXEC_FAILED)) :]
                    if not received:
                        if drain_done.is_set():
                            return
                        drain_done.wait(0.01)

            reader = threading.Thread(target=drain_launcher, daemon=True)
            try:
                timed_out = False
                try:
                    reader.start()
                    with current_process_budget().process(process):
                        try:
                            process.wait(timeout=stage_timeout)
                        except subprocess.TimeoutExpired:
                            timed_out = True
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
            finally:
                drain_done.set()
                if reader.ident is not None:
                    reader.join()
                process.stdout.close()
                os.close(status_descriptor)
            emit_timing(
                {
                    "kind": "lean_process",
                    "program": "verify" if source.startswith("import Verify") else "export",
                    "started_unix": started_unix,
                    "seconds": time.monotonic() - started,
                    "returncode": process.returncode,
                    "timeout": timed_out,
                }
            )
            trusted_log = launcher_log.decode(errors="replace")
            if not timed_out and (
                not launcher_state["started"]
                or launcher_state["exec_failed"]
                or launcher_state["drain_error"]
            ):
                raise RuntimeError("Lean container transport/setup failed: " + trusted_log[-4000:])
            try:
                descriptor = os.open(
                    outgoing / "process.log", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                )
                with os.fdopen(descriptor, "rb") as log:
                    candidate_log = (
                        log.read(32768).decode(errors="replace")
                        if stat.S_ISREG(os.fstat(descriptor).st_mode)
                        else "Candidate log is not a regular file."
                    )
            except OSError:
                candidate_log = "Candidate log unavailable."
            diagnostics = {
                "returncode": process.returncode,
                "timeout": timed_out,
                "log": candidate_log,
            }
            path = outgoing / "result.json"
            if process.returncode != 0 or timed_out:
                return None, diagnostics
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    mode = os.fstat(stream.fileno())
                    if not stat.S_ISREG(mode.st_mode) or mode.st_size > MAX_PACKET_BYTES:
                        raise ValueError("invalid expression packet output")
                    packet = lean_json_loads(stream.read(MAX_PACKET_BYTES + 1))
                if not isinstance(packet, dict):
                    raise ValueError("expression packet must be an object")
                return packet, diagnostics
            except (OSError, ValueError, RecursionError) as exc:
                diagnostics["output_error"] = str(exc)
                return None, diagnostics

    def elaborate(
        self, statement: str, definitions: str = "", proof: str | None = None
    ) -> tuple[dict | None, dict]:
        _source_text(statement, "statement", empty=False)
        _source_text(definitions, "definitions")
        payload = {"statement": statement, "definitions": definitions}
        commands = definition_commands(definitions)
        if commands is not None:
            payload.update(
                declaration_policy="bounded-definitions-v2", definition_commands=commands
            )
        if proof is not None:
            _source_text(proof, "proof", empty=False)
            # The trusted exporter adds problemGoal directly to the kernel;
            # exposing the frozen Prop as the local expected type also lets
            # reducible-only typeclass synthesis (e.g. decide) see its domain.
            # This is still a single parsed term, never a command splice.
            payload["proof"] = f"show ({statement}) from ({proof})"
            if len(payload["proof"].encode()) > 2 * MAX_SOURCE_BYTES + 64:
                raise ValueError("internal proof wrapper exceeds the bounded source limit")
        packet, diagnostics = self._run(
            'import Export\n#pipeline_export "/input/payload.json" "/output/result.json"\n',
            {"payload.json": _canonical(payload)},
        )
        if commands is not None and (
            packet is None or packet.get("declaration_policy") != "bounded-definitions-v2"
        ):
            diagnostics = {
                **diagnostics,
                "required_capability": "bounded-definitions-v2",
                "log": "Versioned declarations require a registered bounded-definitions-v2 checker.\n"
                + diagnostics.get("log", ""),
            }
            return None, diagnostics
        return packet, diagnostics

    def lookup_symbols(self, queries: list[str]) -> tuple[dict | None, dict]:
        if (
            not isinstance(queries, list)
            or len(queries) > 32
            or any(
                not isinstance(name, str)
                or len(name) > 128
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_'.]*", name)
                for name in queries
            )
        ):
            raise ValueError("symbol lookup requires at most 32 bounded identifier queries")
        return self._run(
            'import Export\n#pipeline_symbols "/input/payload.json" "/output/result.json"\n',
            {"payload.json": _canonical({"queries": queries})},
        )

    def replay(self, goal: dict, proof: dict | None = None) -> tuple[dict | None, dict]:
        inputs = {"goal.json": _canonical(goal)}
        proof_path = ""
        if proof is not None:
            inputs["proof.json"] = _canonical(proof)
            proof_path = "/input/proof.json"
        return self._run(
            'import Verify\n#pipeline_verify "/input/goal.json" '
            + json.dumps(proof_path)
            + ' "/output/result.json"\n',
            inputs,
        )

    def validate_target(self, public: dict, *, measure=True) -> tuple[dict | None, dict]:
        """Validate only the fixed target; no submitted proof is inspected.

        A standalone call has the same end-to-end deadline as a proof check;
        a call inside check_proof keeps that check's remaining deadline.
        """
        config = getattr(self, "config", None)
        token = None
        if _PROOF_DEADLINE.get() is None:
            token = _PROOF_DEADLINE.set(
                time.monotonic() + getattr(config, "proof_timeout_seconds", 300)
            )
        try:
            validate_public(public)
            return _validate_target(self, public, measure=measure)
        finally:
            if token is not None:
                _PROOF_DEADLINE.reset(token)


def _validate_target(engine, public, *, measure):
    started = time.monotonic()
    goal, diag = engine.elaborate(_statement(public), public.get("definitions", ""))
    evidence = {"status": "pass", "cache_enabled": False, "fresh_kernel_replayed": False}
    if goal is None:
        evidence.update(
            status="unknown" if diag.get("timeout") else "fail",
            failure_stage="target_elaboration",
            diagnostics=diag,
        )
    else:
        checked, diag = engine.replay(lean_json_loads(_canonical(goal)))
        if (
            not checked
            or checked.get("verified") is not True
            or checked.get("kernel_replayed") is not True
        ):
            evidence.update(
                status="unknown" if diag.get("timeout") else "fail",
                failure_stage="target_replay",
                diagnostics=diag,
            )
            goal = None
        else:
            evidence["fresh_kernel_replayed"] = True
    if measure:
        evidence["timing"] = {"elapsed_seconds": time.monotonic() - started}
    return goal, evidence


def emit_timing(row: dict) -> None:
    """Best-effort diagnostic timing; a failing sink never changes a verdict."""
    sink = TIMING_SINK.get()
    if sink is not None:
        try:
            sink(row)
        except Exception:
            pass


def _obligation_workers(count: int) -> int:
    """Bound verifier fanout by both CPU affinity and aggregate slot memory.

    A process may use the whole slot memory allowance. New proof deadlines start
    when their callable executes, so serial queueing does not eat proof time.
    """
    try:
        width = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        width = 1
    return max(1, min(count, width, MAX_OBLIGATION_WORKERS))


def _ordered_results(thunks):
    """Run independent thunks concurrently; yield results in submission order.

    The first exception in submission order propagates exactly as in a serial
    loop (later results are discarded and unstarted work is cancelled).
    """
    workers = _obligation_workers(len(thunks))
    if workers <= 1:
        for thunk in thunks:
            yield thunk()
        return
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lean-obligation") as pool:
        futures = [pool.submit(contextvars.copy_context().run, thunk) for thunk in thunks]
        try:
            for future in futures:
                yield future.result()
        finally:
            for future in futures:
                future.cancel()


def _timed(name, function):
    def run():
        started_unix, started = time.time(), time.monotonic()
        status = "error"
        try:
            result = function()
            status = result.get("status", "unknown") if isinstance(result, dict) else "unknown"
            return result
        finally:
            emit_timing(
                {
                    "kind": "lean_obligation",
                    "obligation": name,
                    "started_unix": started_unix,
                    "seconds": time.monotonic() - started,
                    "status": status,
                }
            )

    return run


def _runtime(runtime: LeanRuntime | LeanConfig | dict | None) -> LeanRuntime:
    return runtime if isinstance(runtime, LeanRuntime) else LeanRuntime(runtime)


def _check(status: str, reason: str, **evidence: Any) -> dict:
    return {"status": status, "reason": reason, **evidence}


def _failure(diag: dict, reason: str) -> dict:
    return _check("unknown" if diag.get("timeout") else "fail", reason, diagnostics=diag)


def _obligation_result(result: dict) -> dict:
    """Never substitute a passed target check for a missing proof check."""
    checks = result.get("checks", {})
    wellformed = checks.get("wellformed")
    if wellformed and wellformed.get("status") != "pass":
        # Unlike frozen family targets, these are author-supplied diagnostic
        # obligations: a malformed one is a genuine failed diagnostic.
        return wellformed
    if result.get("infrastructure_error"):
        raise RuntimeError(result.get("error", "diagnostic proof infrastructure failed"))
    if "proof" in checks:
        return checks["proof"]
    return _check("unknown", "No proof verification result was produced.")


def _semantic_report(packet: dict) -> dict:
    constants = packet.get("constants", [])
    lints = []
    for names, message in [
        (("Nat.sub", "Nat.instSub", "instSubNat"), "Natural subtraction truncates at zero."),
        (("Nat.div", "Nat.instDiv", "instDivNat"), "Natural division is integer division."),
        (("Int.ediv", "Int.div"), "Integer division is discrete Euclidean division."),
    ]:
        if any(any(name in c for name in names) for c in constants):
            lints.append({"code": names[0], "message": message})
    if "Nat" in constants:
        for operation, code, message in (
            (
                "HSub.hSub",
                "nat_subtraction_possible",
                "Subtraction occurs with natural-number constants; check truncation and inferred operand domains.",
            ),
            (
                "HDiv.hDiv",
                "nat_division_possible",
                "Division occurs with natural-number constants; check whether this denotes discrete division.",
            ),
        ):
            if operation in constants:
                lints.append({"code": code, "message": message})

    # Inspect the elaborated expression, not textual binder names. A bound value
    # is absent when no de Bruijn reference to it occurs in the body.
    def used(node: Any, depth: int = 0) -> bool:
        if not isinstance(node, list) or not node:
            return False
        tag = node[0]
        if tag == "b":
            return node[1] == depth
        if tag in ("l", "f"):
            return used(node[2], depth) or used(node[3], depth + 1)
        if tag == "e":
            return used(node[2], depth) or used(node[3], depth) or used(node[4], depth + 1)
        return any(used(v, depth) for v in node[1:] if isinstance(v, list))

    def visit(node: Any) -> None:
        if not isinstance(node, list) or not node:
            return
        if node[0] == "f" and not used(node[3]):
            # Anonymous implication binders commonly do not occur in the result.
            lints.append(
                {
                    "code": "unused_forall_binder",
                    "binder": node[1],
                    "message": "A universal/implication binder is absent from its body; inspect its domain and role.",
                }
            )
        for child in node[1:]:
            if isinstance(child, list):
                visit(child)

    visit(packet.get("goal"))
    return _check(
        "pass",
        "Elaborated expression inspected; lints require semantic review, not automatic acceptance.",
        elaborated_goal=packet.get("elaborated_goal"),
        constants=constants,
        lints=lints,
    )


def _record(report: dict, artifact_dir: str | Path | None) -> dict:
    if artifact_dir is not None:
        path = Path(artifact_dir).resolve()
        path.mkdir(parents=True, exist_ok=True)
        out = path / f"lean-{report['source_sha256'][:20]}.json"
        write_lean_json(out, report, indent=2, sort_keys=False, ensure_ascii=False)
        report["report_path"] = str(out)
    return report


def _bounded_proof(function):
    @wraps(function)
    def bounded(public, proof, *, runtime=None, artifact_dir=None):
        engine = _runtime(runtime)
        config = getattr(engine, "config", None)
        if config is None:
            config = LeanConfig()
        token = _PROOF_DEADLINE.set(time.monotonic() + config.proof_timeout_seconds)
        try:
            return function(public, proof, runtime=engine, artifact_dir=artifact_dir)
        finally:
            _PROOF_DEADLINE.reset(token)

    return bounded


def _deadline_expired():
    deadline = _PROOF_DEADLINE.get()
    return deadline is not None and time.monotonic() >= deadline


def _deferred_proof(public, proof, engine, report):
    """Defer the target-only replay to the existing combined kernel verifier.

    Verify replays the independent goal packet and checks problemGoal : Prop
    before replaying pipelineProof. Its axiom traversal covers theorem types as
    well as values, so a successful combined result also audits target axioms.
    A failed combined result cannot establish which input failed; classify the
    proof only after a separate bounded target-only fallback succeeds.
    """
    evidence = {
        "mode": "deferred",
        "status": "unknown",
        "cache_enabled": False,
        "cache_hit": False,
        "fresh_kernel_replayed": False,
        "verified_by": None,
        "stage_order": ["target_elaboration"],
        "fallback": None,
    }
    report["target_validation"] = evidence

    def target_failure(diagnostics, reason, error):
        report["checks"]["wellformed"] = _failure(diagnostics, reason)
        report.update(status="unknown", infrastructure_error=True, error=error)
        return report

    goal, diagnostics = engine.elaborate(_statement(public), public.get("definitions", ""))
    if goal is None:
        return target_failure(
            diagnostics,
            "Public target did not elaborate.",
            "Trusted public target failed elaboration",
        )
    # Preserve the independently exported target before any untrusted proof
    # process runs. Both combined replay and fallback use fresh decodes of it.
    encoded_goal = _canonical(goal)
    evidence["target_packet_sha256"] = hashlib.sha256(encoded_goal).hexdigest()
    evidence["stage_order"].append("proof_elaboration")
    packet, proof_diagnostics = engine.elaborate(
        _statement(public), public.get("definitions", ""), proof
    )
    if packet is None:
        proof_reason = "Submitted proof did not elaborate or used unsupported new declarations."
        fallback_reason = "proof_elaboration_failed"
    else:
        evidence["stage_order"].append("combined_replay")
        checked, proof_diagnostics = engine.replay(lean_json_loads(encoded_goal), packet)
        if checked and checked.get("verified") is True and checked.get("kernel_replayed") is True:
            evidence.update(
                status="pass", fresh_kernel_replayed=True, verified_by="combined_replay"
            )
            report["checks"]["wellformed"] = _check(
                "pass",
                "Fixed target is a closed Prop independently kernel-replayed in the combined target/proof verifier.",
            )
            report["checks"]["proof"] = _check(
                "pass",
                "Exact fixed target and transitive axioms checked by independent kernel replay.",
                axioms=checked.get("axioms", []),
                kernel_replayed=True,
            )
            report.update(status="pass", valid=True)
            return report
        proof_reason = "Independent kernel replay or transitive axiom audit rejected the proof."
        fallback_reason = "combined_replay_failed"

    # Preserve the original proof diagnostics. A successful target fallback must
    # not replace a proof timeout/rejection with the target process's exit code.
    report["checks"]["proof"] = _check(
        "unknown",
        "Proof verdict awaits independent target validation.",
        diagnostics=proof_diagnostics,
    )
    evidence["fallback"] = {"reason": fallback_reason, "attempted": False, "status": "unknown"}
    if _deadline_expired():
        diagnostics = {
            "returncode": None,
            "timeout": True,
            "log": "End-to-end proof deadline exhausted before deferred target fallback.",
        }
        return target_failure(
            diagnostics,
            "Independent target replay was unavailable within the remaining proof deadline.",
            "Trusted public target validity remains unresolved after proof failure",
        )
    evidence["stage_order"].append("target_fallback_replay")
    evidence["fallback"]["attempted"] = True
    target_checked, diagnostics = engine.replay(lean_json_loads(encoded_goal))
    if _deadline_expired():
        diagnostics = {
            **diagnostics,
            "timeout": True,
            "log": "End-to-end proof deadline exhausted during deferred target fallback.",
        }
    if (
        not target_checked
        or target_checked.get("verified") is not True
        or target_checked.get("kernel_replayed") is not True
        or diagnostics.get("timeout") is True
    ):
        evidence["fallback"]["status"] = "unknown" if diagnostics.get("timeout") else "fail"
        return target_failure(
            diagnostics,
            "Independent target kernel replay failed or remained unresolved in the fallback.",
            "Trusted public target validity remains unresolved after proof failure",
        )
    evidence.update(status="pass", fresh_kernel_replayed=True, verified_by="standalone_fallback")
    evidence["fallback"]["status"] = "pass"
    report["checks"]["wellformed"] = _check(
        "pass",
        "Target is a closed Prop independently replayed by the kernel in the proof-failure fallback.",
    )
    report["checks"]["proof"] = _failure(proof_diagnostics, proof_reason)
    report["status"] = report["checks"]["proof"]["status"]
    return report


@pooled_cpu
@_bounded_proof
def check_proof(
    public: dict,
    proof: str,
    *,
    runtime: LeanRuntime | LeanConfig | dict | None = None,
    artifact_dir: str | Path | None = None,
) -> dict:
    """Check a proof against an independently reconstructed fixed public target."""
    report = {"schema": "lean-check-v1", "status": "fail", "valid": False, "checks": {}}
    try:
        validate_public(public)
        proof = _source_text(proof, "proof", empty=False)
        report.update(
            candidate_hash=candidate_hash(public),
            source_sha256=_digest({"target": public, "proof": proof}),
        )
    except (ValueError, TypeError) as exc:
        report.update(source_sha256=_digest({"invalid": str(exc)}))
        report["checks"]["proof"] = _check("fail", str(exc))
        return _record(report, artifact_dir)
    engine = _runtime(runtime)
    try:
        report["environment"] = engine.identity
        if getattr(getattr(engine, "config", None), "defer_target_replay", False):
            return _record(_deferred_proof(public, proof, engine, report), artifact_dir)
        goal, validation = engine.validate_target(public, measure=False)
        if validation["cache_enabled"]:
            report["target_validation"] = validation
        if goal is None:
            replay = validation["failure_stage"] == "target_replay"
            report["checks"]["wellformed"] = _failure(
                validation["diagnostics"],
                "Independent target kernel replay failed."
                if replay
                else "Public target did not elaborate.",
            )
            report.update(
                status="unknown",
                infrastructure_error=True,
                error="Trusted public target failed kernel replay"
                if replay
                else "Trusted public target failed elaboration",
            )
            return _record(report, artifact_dir)
        reason = "Target is a closed Prop independently replayed by the kernel."
        report["checks"]["wellformed"] = _check("pass", reason)
        packet, diag = engine.elaborate(_statement(public), public.get("definitions", ""), proof)
        if packet is None:
            report["checks"]["proof"] = _failure(
                diag, "Submitted proof did not elaborate or used unsupported new declarations."
            )
            report["status"] = report["checks"]["proof"]["status"]
            return _record(report, artifact_dir)
        checked, diag = engine.replay(goal, packet)
        if (
            not checked
            or checked.get("verified") is not True
            or checked.get("kernel_replayed") is not True
        ):
            report["checks"]["proof"] = _failure(
                diag, "Independent kernel replay or transitive axiom audit rejected the proof."
            )
            report["status"] = report["checks"]["proof"]["status"]
            return _record(report, artifact_dir)
        report["checks"]["proof"] = _check(
            "pass",
            "Exact fixed target and transitive axioms checked by independent kernel replay.",
            axioms=checked.get("axioms", []),
            kernel_replayed=True,
        )
        report.update(status="pass", valid=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report.update(status="unknown", infrastructure_error=True, error=str(exc))
    return _record(report, artifact_dir)


def _record_obligations(
    checks, candidate, results, *, reference, obligation, witness_proof, tests, valid_tests
):
    """Consume ordered obligation results exactly as the former serial loop did."""
    if reference:
        checks["reference_proof"] = next(results)
    else:
        checks["reference_proof"] = _check(
            "unknown", "No private reference proof supplied; provability is not established."
        )
    if obligation and witness_proof:
        checks["hypothesis_witness"] = next(results)
        checks["hypothesis_witness"].update(
            obligation=obligation, relationship_to_target="requires_independent_review"
        )
    else:
        checks["hypothesis_witness"] = _check(
            "unknown",
            "No checked witness for the actual hypotheses; vacuity remains a review obligation.",
        )
    if not valid_tests:
        checks["bounded_tests"] = _check(
            "fail", "bounded_tests must be a list of at most 32 declarative tests"
        )
    elif not tests:
        checks["bounded_tests"] = _check(
            "unsupported", "No closed decidable bounded tests supplied.", tests=[]
        )
    else:
        rows = []
        for test in tests:
            if (
                not isinstance(test, dict)
                or not isinstance(test.get("expected"), bool)
                or not isinstance(test.get("proposition"), str)
            ):
                rows.append(_check("fail", "test requires proposition string and expected boolean"))
                continue
            row = next(results)
            # Failed instance synthesis means the domain is unsupported by
            # exact decision, rather than evidence against the proposition.
            log = row.get("diagnostics", {}).get("log", "")
            if row["status"] == "fail" and ("Decidable" in log and "failed to synthesize" in log):
                row["status"] = "unsupported"
            rows.append(
                {
                    **row,
                    "name": test.get("name", ""),
                    "proposition": test["proposition"],
                    "expected": test["expected"],
                }
            )
        statuses = {row["status"] for row in rows}
        status = (
            "fail"
            if "fail" in statuses
            else (
                "unknown"
                if "unknown" in statuses
                else ("unsupported" if "unsupported" in statuses else "pass")
            )
        )
        checks["bounded_tests"] = _check(
            status,
            "Exact declared closed cases only; relationship and coverage require independent review.",
            tests=rows,
        )


@pooled_cpu
def check_candidate(
    candidate: dict,
    *,
    runtime: LeanRuntime | LeanConfig | dict | None = None,
    artifact_dir: str | Path | None = None,
    reuse: CandidateCheckCache | None = None,
    phase: str = "full",
) -> dict:
    """Record separate claims; missing diagnostics remain unknown/unsupported.

    Satisfiability is an explicit author-provided obligation whose correspondence
    to the theorem's actual hypotheses must be independently reviewed. No target
    proof is ever supplied to witness or bounded-test elaboration.
    """
    report = {"schema": "lean-check-v1", "status": "unknown", "valid": False, "checks": {}}
    if phase not in {"compile", "full"}:
        raise ValueError("candidate check phase must be compile or full")
    checks = report["checks"]
    try:
        validate_public(candidate)
        report.update(candidate_hash=candidate_hash(candidate), source_sha256=_digest(candidate))
    except (ValueError, TypeError) as exc:
        report.update(status="fail", source_sha256=_digest({"invalid": str(exc)}))
        checks["wellformed"] = _check("fail", str(exc))
        return _record(report, artifact_dir)
    engine = _runtime(runtime)
    try:
        report["environment"] = engine.identity
        binding = reuse.binding(engine, candidate) if reuse is not None else None
        events = []
        if reuse is not None:
            report["authoring_reuse"] = {
                "schema": "lean-authoring-reuse-v1",
                "binding": binding,
                "obligations": events,
            }

        def target_check():
            packet, diag = engine.elaborate(_statement(candidate), candidate.get("definitions", ""))
            if packet is None:
                row = _failure(diag, "Statement failed elaboration without assuming its target.")
                return {"status": row["status"], "checks": {"wellformed": row}}
            verified, diag = engine.replay(packet)
            if (
                not verified
                or verified.get("verified") is not True
                or verified.get("kernel_replayed") is not True
            ):
                row = _failure(diag, "Independent statement kernel replay failed.")
                return {"status": row["status"], "checks": {"wellformed": row}}
            return {
                "status": "pass",
                "kernel_certificate": verified,
                "checks": {
                    "wellformed": _check(
                        "pass",
                        "Statement is a closed Prop; target was not assumed.",
                        axioms=verified.get("axioms", []),
                        kernel_replayed=True,
                    ),
                    "semantic_lints": _semantic_report(packet),
                },
            }

        def run_obligation(name, function):
            if reuse is None:
                return function()
            result, event = reuse.run(candidate, name, binding, function)
            # append is atomic under the interpreter; sort into declared order
            # after all concurrent obligations have joined below.
            events.append(event)
            return result

        target = run_obligation("target", target_check)
        checks.update(target["checks"])
        if target["status"] != "pass":
            report["status"] = target["status"]
            return _record(report, artifact_dir)
        if phase == "compile":
            report.update(status="pass", phase="compile")
            return _record(report, artifact_dir)
        # Reference, witness and bounded-test obligations are independent of
        # each other: check them concurrently, then record results in the fixed
        # serial order (a raised infrastructure error still fails the report).
        definitions = candidate.get("definitions", "")
        obligations = []
        reference = candidate.get("reference_proof")
        if reference:
            obligations.append(
                (
                    "reference_proof",
                    lambda: _obligation_result(
                        run_obligation(
                            "reference_proof",
                            lambda: check_proof(candidate, reference, runtime=engine),
                        )
                    ),
                )
            )
        witness = candidate.get("hypothesis_witness", {})
        obligation = candidate.get("witness_obligation") or (
            witness.get("statement") if isinstance(witness, dict) else None
        )
        witness_proof = candidate.get("witness_proof") or (
            witness.get("proof") if isinstance(witness, dict) else None
        )
        if obligation and witness_proof:
            obligations.append(
                (
                    "hypothesis_witness",
                    lambda: _obligation_result(
                        run_obligation(
                            "hypothesis_witness",
                            lambda: check_proof(
                                {"statement": obligation, "definitions": definitions},
                                witness_proof,
                                runtime=engine,
                            ),
                        )
                    ),
                )
            )
        tests = candidate.get("bounded_tests", [])
        valid_tests = isinstance(tests, list) and len(tests) <= 32
        if valid_tests:
            for index, test in enumerate(tests):
                if (
                    not isinstance(test, dict)
                    or not isinstance(test.get("expected"), bool)
                    or not isinstance(test.get("proposition"), str)
                ):
                    continue
                proposition = (
                    test["proposition"] if test["expected"] else f"¬ ({test['proposition']})"
                )
                name = f"bounded_tests[{index}]"
                obligations.append(
                    (
                        name,
                        lambda proposition=proposition, name=name: _obligation_result(
                            run_obligation(
                                name,
                                lambda: check_proof(
                                    {"statement": proposition, "definitions": definitions},
                                    "by decide",
                                    runtime=engine,
                                ),
                            )
                        ),
                    )
                )
        results = _ordered_results([_timed(name, thunk) for name, thunk in obligations])
        try:
            _record_obligations(
                checks,
                candidate,
                results,
                reference=reference,
                obligation=obligation,
                witness_proof=witness_proof,
                tests=tests,
                valid_tests=valid_tests,
            )
        finally:
            results.close()
            order = {
                name: index
                for index, name in enumerate(["target"] + [name for name, _ in obligations])
            }
            events.sort(key=lambda event: order[event["name"]])
        checks["contradiction_search"] = _check(
            "unsupported", "No automatic general contradiction search is implemented."
        )
        statuses = {value["status"] for value in checks.values()}
        report["status"] = (
            "fail"
            if "fail" in statuses
            else (
                "unknown"
                if "unknown" in statuses
                else ("unsupported" if "unsupported" in statuses else "pass")
            )
        )
        # A diagnostic report alone never certifies NL semantic correspondence.
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report.update(status="unknown", infrastructure_error=True, error=str(exc))
    return _record(report, artifact_dir)


check_statement = check_candidate


def lookup_candidate_symbols(
    candidate: dict, compiler_report: dict, artifact_dir=None, *, runtime=None
) -> dict:
    """Bounded data-only identifier lookup against the pinned checker environment."""
    # A compile rejection may itself be a lexical/source-policy failure. No
    # candidate source is executed here, so do not reject it again before the
    # author can receive the bounded compiler findings and make a repair.
    diagnostics = compiler_report.get("checks", {}).get("wellformed", {}).get("diagnostics", {})
    log = str(diagnostics.get("log", ""))[:65536]
    names = []
    for name in re.findall(
        r"(?:unknown (?:constant|identifier)|does not contain) ['\"]([A-Za-z_][A-Za-z0-9_'.]*)['\"]",
        log,
    ):
        if len(name) <= 128 and name not in names:
            names.append(name)
        if len(names) == 32:
            break
    engine = _runtime(runtime)
    result = {
        "schema": "lean-symbol-lookup-v1",
        "queries": names,
        "status": "unknown",
        "matches": [],
        "qualification": "Pinned environment names/types only; no generated definitions or proof execution.",
    }
    if names:
        packet, diag = engine.lookup_symbols(names)
        if packet is None:
            result["diagnostics"] = diag
        elif (
            packet.get("schema") != "lean-symbol-lookup-v1"
            or packet.get("queries") != names
            or not isinstance(packet.get("matches"), list)
            or len(packet["matches"]) > 128
            or any(
                not isinstance(row, dict)
                or set(row) != {"query", "name", "type"}
                or row.get("query") not in names
                or not isinstance(row.get("name"), str)
                or len(row["name"]) > 512
                or not isinstance(row.get("type"), str)
                or len(row["type"]) > 512
                for row in packet.get("matches", [])
            )
            or len(_canonical(packet)) > 131072
        ):
            raise ValueError("invalid bounded symbol lookup response")
        else:
            result.update(
                status="available", matches=packet["matches"], environment=engine.identity
            )
    else:
        result.update(status="no_identifier_queries")
    if artifact_dir is not None:
        directory = Path(artifact_dir)
        directory.mkdir(parents=True, exist_ok=True)
        write_lean_json(directory / "symbol_lookup.json", result)
    return result
