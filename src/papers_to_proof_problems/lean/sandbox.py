"""Host-side, provider-independent execution of Pi tools in disposable containers.

Only this controller sees host paths. Model file operations and shell commands
are interpreted by the standalone worker inside a fresh PID/network namespace.
Image provenance and safe submission collection belong to the caller.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import math
import os
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .process_resources import ProcessResourceError, ProcessTreeBudget
from .resources import (
    CPUPoolError,
    CPUQueueTimeout,
    cpu_lease,
    current_cpu_ids,
    current_process_budget,
)

# ProcessTreeBudget's error for a tree over its RSS limit (process_resources is
# Lean-pinned, so its text is restated here). Its other error, "trusted
# process-tree memory monitor failed", is the watchdog's own failure.
RSS_BUDGET_EXCEEDED = "aggregate process-tree RSS memory budget exceeded"
# How long a memory-killed command's processes may take to exit after SIGKILL.
MEMORY_KILL_EXIT_SECONDS = 5.0
MAX_CANDIDATE_BYTES = 1024 * 1024


def read_candidate(workspace: Path, filename: str) -> str:
    """Collect bounded UTF-8 artifact text using no-follow directory handles."""
    if not isinstance(filename, str) or not filename or "\\" in filename or "\x00" in filename:
        raise ValueError("Candidate must be a UTF-8 submission file under /app")
    relative = filename.removeprefix("/app/")
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts) or relative.startswith("/"):
        raise ValueError("Candidate must be a UTF-8 submission file under /app")
    descriptors = []
    try:
        parent = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(parent)
        for part in parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            descriptors.append(parent)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        descriptors.append(fd)
        properties = os.fstat(fd)
        if (
            not stat.S_ISREG(properties.st_mode)
            or not 0 <= properties.st_size <= MAX_CANDIDATE_BYTES
        ):
            raise ValueError("Candidate must be a bounded regular UTF-8 file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_CANDIDATE_BYTES + 1)
        if len(data) > MAX_CANDIDATE_BYTES:
            raise ValueError("Candidate exceeds the size limit")
        return data.decode("utf-8")
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise ValueError("Candidate must be a bounded regular UTF-8 file under /app") from None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


ENVIRONMENT_INSTRUCTIONS = """Execution environment contract:
Keep persistent code, checkpoints, logs and submissions under /app. Only file
and directory changes under /app persist between tool calls. The read, write and edit tools access
only /app; relative paths start there.
Every bash call starts a fresh shell with a fresh /tmp. Shell variables and the
current working directory reset for each call. All child processes,
including nohup, disowned and background jobs, stop when that call returns.
Run searches in the foreground in chunks within the per-command time limit,
and save checkpoints to /app before each chunk ends.\n\n"""


class SandboxError(RuntimeError):
    """Infrastructure or exhausted-run-budget failure, rather than a tool error."""


# CPU measurement --------------------------------------------------------------
#
# Concurrent samples run in threads of one controller process, so the
# process-wide getrusage(RUSAGE_CHILDREN) total cannot be attributed to any of
# them. Each container launcher (taskset exec'ing singularity's starter) is
# reaped with os.wait4 on its own PID instead, which returns that child's
# rusage: its own CPU time plus that of every descendant reaped beneath it. The
# chain is starter -> sinit (PID 1 of the container's namespace) -> payload;
# sinit reaps orphans while it runs. Measured 2026-11-05 on the production
# spawn path (core/docs/private-evaluation.md, CPU measurement):
# - included: the payload, children it reaps, orphans sinit reaps;
# - not included: processes still running when the payload exits. The dying
#   namespace init auto-reaps them (zap_pid_ns_processes sets its SIGCHLD to
#   SIG_IGN), which discards their CPU time. The tool worker therefore adopts
#   orphans and kills and reaps every leftover before it exits (sandbox_worker);
# - not included: a launcher killed by SIGKILL (the controller's hard deadline
#   or cancellation, a persistent judge's escalated close, or a payload killed
#   by the model) dies before reaping its container. These are counted as
#   ``incomplete_processes``, as is a tool command that killed its own worker.


class CpuMeter:
    """Thread-safe sum of the rusage of the child processes reaped for one purpose."""

    def __init__(self):
        self._lock = threading.Lock()
        self._user = self._system = 0.0
        self._launched = self._measured = self._incomplete = 0

    def launched(self) -> None:
        with self._lock:
            self._launched += 1

    def add(self, usage) -> None:
        with self._lock:
            self._user += usage.ru_utime
            self._system += usage.ru_stime
            self._measured += 1

    def incomplete(self) -> None:
        """A launch whose container processes may not all be included."""
        with self._lock:
            self._incomplete += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "cpu_seconds": self._user + self._system,
                "user_seconds": self._user,
                "system_seconds": self._system,
                "processes": self._launched,
                "unmeasured_processes": self._launched - self._measured,
                "incomplete_processes": self._incomplete,
            }


_CPU_METER: contextvars.ContextVar = contextvars.ContextVar("datapipelines_cpu_meter", default=None)


@contextlib.contextmanager
def cpu_metering(meter: CpuMeter | None):
    """Charge containers that ``_capture`` launches in this thread (and context) to ``meter``.

    A context variable rather than a parameter, so the grader indirection
    (``final_grades(grader=...)``) needs no new argument. New threads start
    without it, so a sample's meter never leaks into another sample's thread.
    """
    token = _CPU_METER.set(meter)
    try:
        yield meter
    finally:
        _CPU_METER.reset(token)


class MeteredPopen(subprocess.Popen):
    """``subprocess.Popen`` whose ``poll``/``wait`` reap with ``os.wait4`` and charge a meter.

    Only the public ``poll``, ``wait``, ``pid``, ``args`` and ``returncode`` are
    used, because Popen's private reaping helpers differ between the test
    image's Python 3.11 and the controller's 3.14. ``send_signal``,
    ``communicate`` and ``__exit__`` reach the child through ``poll``/``wait``.
    Popen's own ``_waitpid_lock`` (a private lock of long standing; a local
    lock otherwise) serializes reaping, so the child is reaped exactly once.
    Only an object discarded unreaped falls back to Popen's ``__del__``
    reaping, unmeasured. A child that died by SIGKILL could not reap its own
    descendants, so it counts as incomplete. Without a meter this is an
    ordinary Popen.

    Once reaped, ``cpu_seconds`` is this launch's own CPU time (user + system,
    descendants reaped beneath it included) and ``cpu_complete`` whether that
    includes all of them (not killed by SIGKILL); both stay None for a child
    reaped without rusage.
    """

    cpu_seconds: float | None = None
    cpu_complete: bool | None = None

    def __init__(self, *args, cpu_meter: CpuMeter | None = None, **kwargs):
        self._cpu_meter = cpu_meter
        self._reap_lock = threading.Lock()
        super().__init__(*args, **kwargs)
        if cpu_meter is not None:
            cpu_meter.launched()

    def _reap(self, block: bool):
        if self.returncode is not None:
            return self.returncode
        lock = getattr(self, "_waitpid_lock", None) or self._reap_lock
        if not lock.acquire(block):
            return None  # another thread is reaping it
        try:
            if self.returncode is None:
                try:
                    pid, status, usage = os.wait4(self.pid, 0 if block else os.WNOHANG)
                except ChildProcessError:
                    # Reaped elsewhere or SIGCHLD ignored: no status or usage
                    # remains (as in Popen; an unmeasured process).
                    self.returncode = 0
                else:
                    if pid == self.pid:
                        killed = os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
                        self.cpu_seconds, self.cpu_complete = (
                            usage.ru_utime + usage.ru_stime,
                            not killed,
                        )
                        if self._cpu_meter is not None:
                            self._cpu_meter.add(usage)
                            if killed:
                                self._cpu_meter.incomplete()
                        self.returncode = os.waitstatus_to_exitcode(status)
        finally:
            lock.release()
        return self.returncode

    def poll(self):
        return self._reap(block=False)

    def wait(self, timeout=None):
        if timeout is None:
            while self._reap(block=True) is None:
                pass
            return self.returncode
        end, delay = time.monotonic() + timeout, 0.0005
        while self._reap(block=False) is None:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(self.args, timeout)
            delay = min(delay * 2, remaining, 0.05)
            time.sleep(delay)
        return self.returncode


def cpu_usage_record(meter: CpuMeter | dict | None, wall_seconds: float, cpus: int) -> dict:
    """One measured interval: CPU seconds, wall seconds, allotted CPUs and utilization.

    utilization = cpu_seconds / (wall_seconds x cpus); null without a positive
    interval or when no launched process was measured (none launched is zero).
    """
    snapshot = (
        meter.snapshot() if isinstance(meter, CpuMeter) else dict(meter or CpuMeter().snapshot())
    )
    wall = float(wall_seconds)
    measured = (
        snapshot["processes"] == 0 or snapshot["unmeasured_processes"] < snapshot["processes"]
    )
    utilization = (
        snapshot["cpu_seconds"] / (wall * cpus) if wall > 0 and cpus > 0 and measured else None
    )
    return {"cpus": cpus, "wall_seconds": wall, **snapshot, "utilization": utilization}


def _kill_group(process: subprocess.Popen, signum: int = signal.SIGKILL) -> None:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def _memory_text(memory_bytes: int) -> str:
    gib = memory_bytes / 1024**3
    return f"{gib:g} GiB" if gib >= 1 else f"{memory_bytes // 1024**2} MiB"


def _enclosing_budget() -> ProcessTreeBudget | None:
    try:
        return current_process_budget()
    except CPUPoolError:
        return None


def _exited(pid: int, start: int) -> bool:
    """Gone, dead (a zombie holds no memory) or a reused PID (another start time)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return fields[0] in {"Z", "X", "x"} or int(fields[19]) != start


def _tree_exited(budget: ProcessTreeBudget, seconds: float = MEMORY_KILL_EXIT_SECONDS) -> bool:
    """Wait until every process the watchdog saw in a killed tree has exited.

    The watchdog SIGKILLs its registered roots and every descendant it observed,
    once when it trips and again when the lease closes; the container's PID
    namespace dies with its init, one of them. SIGKILL is asynchronous, so this
    waits for them. Its record of the tree (PID to start time) is private:
    process_resources is Lean-pinned and has no public accessor.
    """
    with budget._lock:
        tree = list(budget._known.items())
    deadline = time.monotonic() + seconds
    while not all(_exited(pid, start) for pid, start in tree):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def _capture(
    command: list[str],
    *,
    payload: bytes,
    environment: dict[str, str],
    timeout: float,
    output_limit: int = 524288,
    stdin_directory: Path | None = None,
    memory_bytes: int = 8 * 1024**3,
    aggregate_budget: ProcessTreeBudget | None = None,
    cancel_event=None,
    cpu_meter: CpuMeter | None = None,
    terminate_grace: float = 0.0,
) -> tuple[int, bytes, bytes, bool]:
    """Drain both pipes continuously, with bounded memory and a hard deadline.

    A temporary stdin file avoids blocking on a full input pipe during container
    startup. Every subprocess is in a new process group. The container's PID
    namespace additionally tears down descendants that create new sessions.
    The child's CPU time is charged to ``cpu_meter``, else to the meter of an
    enclosing ``cpu_metering`` block, if any.

    A child still running at the deadline (or cancellation) is killed with
    SIGKILL, which loses its container's CPU time (``incomplete_processes``).
    With ``terminate_grace`` it first gets SIGTERM and that many seconds to
    exit, the persistent judge worker's close: a launcher that exits by itself
    is reaped with its whole container's CPU time (the private judges, so a
    timed-out judge's CPU use is measured).
    """
    deadline = time.monotonic() + timeout
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    timed_out = False
    meter = cpu_meter if cpu_meter is not None else _CPU_METER.get()
    with tempfile.TemporaryFile(dir=stdin_directory or "/tmp") as stdin:
        stdin.write(payload)
        stdin.seek(0)
        process = MeteredPopen(
            command,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            cwd="/tmp",
            start_new_session=True,
            cpu_meter=meter,
        )
        own_budget = aggregate_budget is None or memory_bytes < aggregate_budget.memory_bytes
        budget = ProcessTreeBudget(memory_bytes) if own_budget else aggregate_budget
        try:
            with ExitStack() as stack, selectors.DefaultSelector() as selector:
                stack.enter_context(budget.process(process))
                if own_budget and aggregate_budget is not None:
                    stack.enter_context(aggregate_budget.process(process))
                for name in buffers:
                    stream = getattr(process, name)
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                        timed_out = (
                            process.poll() is None
                        )  # one that already exited was not stopped
                        break
                    for key, _ in selector.select(min(remaining, 0.1)):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        else:
                            buffer = buffers[key.data]
                            buffer.extend(chunk[: max(0, output_limit - len(buffer))])
                    if process.poll() is not None:
                        # A descendant may hold a pipe open after its parent exits.
                        # Never wait for that descendant to voluntarily finish.
                        _kill_group(process)
                        for key in list(selector.get_map().values()):
                            while True:
                                try:
                                    chunk = os.read(key.fd, 65536)
                                except BlockingIOError:
                                    break
                                if not chunk:
                                    break
                                buffer = buffers[key.data]
                                buffer.extend(chunk[: max(0, output_limit - len(buffer))])
                        break
                remaining = deadline - time.monotonic()
                if not timed_out and process.poll() is None:
                    while process.poll() is None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                            timed_out = True
                            break
                        try:
                            process.wait(timeout=min(0.1, remaining))
                        except subprocess.TimeoutExpired:
                            pass
        finally:
            if terminate_grace > 0 and process.poll() is None:
                _kill_group(process, signal.SIGTERM)
                try:
                    process.wait(timeout=terminate_grace)
                except subprocess.TimeoutExpired:
                    pass
            _kill_group(process)
            process.wait()
            process.stdout.close()
            process.stderr.close()
            if own_budget:
                budget.close()
    return process.returncode, bytes(buffers["stdout"]), bytes(buffers["stderr"]), timed_out


class Sandbox:
    """Model tools in a pinned SIF, with only their public workspace mounted.

    CPU affinity is fixed inside the caller's allocation. Default cgroups give
    hard memory/PID limits; explicit watchdog mode uses rlimits plus sampled
    aggregate RSS admission and has no hard per-container aggregate ceiling.
    Every tool is network-isolated and bounded by the attempt's deadline.
    agent_memory_errors turns a cleanly terminated model bash memory failure
    into recoverable tool feedback; controller/infrastructure failures stop.
    """

    def __init__(
        self,
        image: Path,
        workspace: Path,
        cpu_ids: list[int],
        wall_deadline: float,
        runtime: str = "singularity",
        tool_max_seconds: float = 120,
        memory_bytes: int = 8 * 1024**3,
        pids_limit: int = 256,
        file_size_bytes: int = 64 * 1024**2,
        open_files: int = 256,
        resource_mode: str = "cgroup",
        worker_path: Path | None = None,
        cpus_required: int = 8,
        cancel_event=None,
        cpu_meter: CpuMeter | None = None,
        agent_memory_errors: bool = False,
    ):
        if resource_mode not in {"cgroup", "watchdog"}:
            raise ValueError("resource_mode must be cgroup or watchdog")
        if type(agent_memory_errors) is not bool:
            raise ValueError("agent_memory_errors must be a boolean")
        self.agent_memory_errors = agent_memory_errors
        self.resource_mode = resource_mode
        if type(cpus_required) is not int or not 1 <= cpus_required <= 32:
            raise ValueError("CPU allocation must request between one and 32 CPUs")
        if (
            len(cpu_ids) != cpus_required
            or len(set(cpu_ids)) != cpus_required
            or any(type(cpu) is not int or cpu < 0 for cpu in cpu_ids)
        ):
            raise ValueError(f"exactly {cpus_required} distinct nonnegative CPU IDs are required")
        if not set(cpu_ids) <= os.sched_getaffinity(0):
            raise ValueError("CPU IDs must be available in the controller allocation")
        for value in (wall_deadline, tool_max_seconds):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError("time limits must be finite numbers")
        if tool_max_seconds <= 0:
            raise ValueError("tool timeout must be positive")
        for value in (memory_bytes, pids_limit, file_size_bytes, open_files):
            if type(value) is not int or value <= 0:
                raise ValueError("resource limits must be positive integers")
        self.image = Path(image).resolve(strict=True)
        self.workspace = Path(workspace).resolve(strict=True)
        if self.image.suffix != ".sif" or not stat.S_ISREG(self.image.stat().st_mode):
            raise ValueError("a local regular SIF image is required")
        if not self.workspace.is_dir() or self.workspace in self.image.parents:
            raise ValueError("workspace must be a directory separate from the immutable image")
        worker_input = (
            Path(worker_path)
            if worker_path is not None
            else Path(__file__).with_name("sandbox_worker.py")
        )
        worker_input = Path(os.path.abspath(worker_input))
        self.worker = worker_input.resolve(strict=True)
        if worker_input != self.worker or not stat.S_ISREG(self.worker.lstat().st_mode):
            raise ValueError("Worker must be a regular file without symlink components")
        if self.workspace in self.worker.parents:
            raise ValueError("the worker must be outside the model workspace")
        self.request_directory = self.worker.parent if worker_path is not None else Path("/tmp")
        for path in (self.image, self.workspace, self.worker):
            if path is None:
                continue
            if any(character in str(path) for character in (":", ",", "\n", "\r")):
                raise ValueError("host paths cannot contain bind-specification delimiters")
        found = shutil.which(runtime)
        taskset = shutil.which("taskset")
        if not found or not taskset:
            raise SandboxError("Singularity/Apptainer and taskset must be installed")
        self.runtime = found
        self.taskset = taskset
        self.cpu_ids = sorted(cpu_ids)
        self.wall_deadline = float(wall_deadline)
        self.tool_max_seconds = float(tool_max_seconds)
        self.memory_bytes = memory_bytes
        self.pids_limit = pids_limit
        self.file_size_bytes = file_size_bytes
        self.open_files = open_files
        self.cancel_event = cancel_event
        self.cpu_meter = cpu_meter if cpu_meter is not None else CpuMeter()

    def _environment(self) -> dict[str, str]:
        # Do not inherit SINGULARITY_{BIND,ENV,...}, APPTAINER_*, provider keys,
        # LD_PRELOAD, Python startup hooks, SSH sockets, or the shared account HOME.
        environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/tmp",
            "LANG": "C.UTF-8",
            "TMPDIR": "/tmp",
        }
        if self.resource_mode == "cgroup":
            runtime_directory = f"/run/user/{os.getuid()}"
            environment.update(
                {
                    "XDG_RUNTIME_DIR": runtime_directory,
                    "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_directory}/bus",
                }
            )
        return environment

    def command(self) -> list[str]:
        """Return the exact launch arguments (useful for isolation evidence)."""
        command = [
            self.taskset,
            "--cpu-list",
            ",".join(map(str, current_cpu_ids() or self.cpu_ids)),
            self.runtime,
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
        ]
        if self.resource_mode == "cgroup":
            command.extend(
                [
                    "--memory",
                    str(self.memory_bytes),
                    "--memory-swap",
                    str(self.memory_bytes),
                    "--pids-limit",
                    str(self.pids_limit),
                ]
            )
        command.extend(
            [
                "--bind",
                f"{self.workspace}:/app:rw",
                "--bind",
                f"{self.worker}:/opt/datapipelines-tool-worker.py:ro",
            ]
        )
        command.extend(
            [
                "--pwd",
                "/app",
                str(self.image),
                "python3",
                "-I",
                "/opt/datapipelines-tool-worker.py",
            ]
        )
        return command

    def execute(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise SandboxError("tool cancelled by coordinator")
        # A lease nested in a caller's own lease shares that caller's budget,
        # which an exceeded limit poisons for the rest of the caller's lease.
        enclosing = _enclosing_budget()
        budget = started = None
        try:
            with cpu_lease(
                deadline=self.wall_deadline, memory_bytes=self.memory_bytes, cpu_ids=self.cpu_ids
            ):
                budget, started = current_process_budget(), time.monotonic()
                return self._execute(tool, arguments)
        except CPUQueueTimeout as error:
            raise SandboxError(
                "run wall-time budget exhausted while waiting for CPU pool"
            ) from error
        except ProcessResourceError as error:
            # Raised by the capture (the call's budget tripped) or by the
            # lease's close, which re-checks its budget after killing the tree
            # (cpu_pool, Lean-pinned): both reach this handler.
            if (
                self.agent_memory_errors
                and tool == "bash"
                and str(error) == RSS_BUDGET_EXCEEDED
                and budget is not None
                and budget is not enclosing
            ):
                return self._memory_exceeded(budget, started)
            raise SandboxError("isolated tool aggregate resource budget exhausted") from error

    def _memory_exceeded(self, budget: ProcessTreeBudget, started: float) -> dict[str, Any]:
        """The agent's failed call after its own command's tree exceeded the call's RSS budget.

        Only bash runs agent code: file tools are bounded far below the limit.
        The budget is this call's lease's, never reused (cpu_lease makes one
        per outermost lease, pool or not), so the next call starts afresh.
        A smaller sandbox limit than the pool slot's has its own budget inside
        the capture, whose peak is not kept: then the peak is null.
        """
        if not _tree_exited(budget):
            raise SandboxError("memory-killed tool processes did not exit after SIGKILL")
        limit = min(self.memory_bytes, budget.memory_bytes)
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Command killed: its processes exceeded the tool memory limit ({_memory_text(limit)} RSS). "
                    "Use less memory (smaller arrays, chunking, streaming) and try again.",
                }
            ],
            "isError": True,
            "details": {
                "memory_exceeded": True,
                "memory_limit_bytes": limit,
                "peak_rss_bytes": budget.peak_rss_bytes
                if budget.error == RSS_BUDGET_EXCEEDED
                else None,
                "duration_seconds": time.monotonic() - started,
            },
        }

    def _execute(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if current_cpu_ids() is not None:
            # Retain the last actual slice for launch-argument evidence emitted
            # after the lease ends. Concurrent calls use their own context.
            self.cpu_ids = list(current_cpu_ids())
        if tool not in {"read", "write", "edit", "bash"}:
            raise ValueError("unsupported tool")
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object")
        requested = (
            arguments.get("timeout", self.tool_max_seconds)
            if tool == "bash"
            else self.tool_max_seconds
        )
        if (
            isinstance(requested, bool)
            or not isinstance(requested, (int, float))
            or not math.isfinite(requested)
            or requested <= 0
        ):
            raise ValueError("timeout must be a positive finite number of seconds")
        remaining = self.wall_deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("run wall-time budget exhausted")
        timeout = min(float(requested), self.tool_max_seconds, remaining)
        request = {"tool": tool, "arguments": arguments}
        payload = json.dumps(
            {
                **request,
                "limits": {
                    "memory_bytes": self.memory_bytes,
                    "pids": self.pids_limit,
                    "file_size_bytes": self.file_size_bytes,
                    "open_files": self.open_files,
                    "timeout": timeout,
                    # Leave time to serialize partial shell output
                    # before the controller's hard deadline.
                    "deadline": time.monotonic() + timeout - 0.15,
                },
            },
            allow_nan=False,
        ).encode()
        if len(payload) > 2 * 1024**2:
            raise ValueError("tool arguments exceed the request size limit")
        started = time.monotonic()
        try:
            returncode, stdout, stderr, expired = _capture(
                self.command(),
                payload=payload,
                environment=self._environment(),
                timeout=timeout,
                stdin_directory=self.request_directory,
                memory_bytes=self.memory_bytes,
                aggregate_budget=current_process_budget(),
                cancel_event=self.cancel_event,
                cpu_meter=self.cpu_meter,
            )
        # A ProcessResourceError propagates to execute(), which classifies it.
        except OSError as error:
            raise SandboxError("could not start isolated tool container") from error
        if expired:
            return {
                "content": [
                    {"type": "text", "text": "Tool timed out; its container was terminated."}
                ],
                "isError": True,
                "details": {"timed_out": True, "duration_seconds": time.monotonic() - started},
            }
        if (
            tool == "bash"
            and returncode in {-9, -15, 137, 143}
            and b"DATAPIPELINES_TOOL_COMMAND_STARTED" in stderr
        ):
            # The isolated container started and the model's own command then
            # killed the per-call worker (e.g. "pkill python", "kill -9 -1").
            # That is an ordinary tool failure; trusted diagnostics stay in
            # details, which the transcript records but the model never sees.
            # Its descendants were not reaped by the worker: CPU may be missing
            # (a SIGKILLed launcher was already counted when it was reaped).
            if returncode != -9:
                self.cpu_meter.incomplete()
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "The command terminated its own tool environment (for example by killing "
                        f"all processes); no output was captured. Exit status {returncode}.",
                    }
                ],
                "isError": True,
                "details": {
                    "tool_environment_terminated": True,
                    "exit_code": returncode,
                    "worker_stderr_tail": stderr.decode("utf-8", "replace")[-2048:],
                    "duration_seconds": time.monotonic() - started,
                },
            }
        if returncode != 0:
            # Runtime diagnostics stay with the trusted caller, outside model tool output.
            diagnostic = stderr.decode("utf-8", "replace")[-8192:]
            raise SandboxError(
                f"isolated tool startup/worker failed (exit {returncode}): {diagnostic}"
            )
        try:
            result = json.loads(stdout)
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("content"), list)
                or not isinstance(result.get("details"), dict)
            ):
                raise ValueError("invalid worker response")
        except (ValueError, UnicodeError) as error:
            raise SandboxError("isolated tool returned an invalid response") from error
        result["details"]["duration_seconds"] = time.monotonic() - started
        return result
