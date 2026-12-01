"""Standalone container-only Pi tool worker. No repository imports or host access."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import platform
import resource
import selectors
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

OUTPUT_BYTES = 65536
FILE_BYTES = 1024 * 1024
TOOL_PATH = "/usr/local/bin:/usr/bin:/bin"


def _restrict(limits: dict) -> None:
    """Inherited kernel rlimits, in addition to any external scheduler/cgroup.

    RLIMIT_AS bounds each process's virtual address space, not aggregate RSS.
    RLIMIT_NPROC counts processes for the real user ID, not just this tool/run.
    Watchdog mode additionally has a trusted host process-tree RSS monitor; its
    sampled aggregate limit can overshoot. Explicit cgroup mode supplies a hard
    per-container aggregate cap. Neither RLIMIT_NPROC nor this worker claims a
    process count scoped to this run.
    """
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    for kind, value in (
        (resource.RLIMIT_AS, limits["memory_bytes"]),
        (resource.RLIMIT_NPROC, limits["pids"]),
        (resource.RLIMIT_NOFILE, limits["open_files"]),
        (resource.RLIMIT_FSIZE, limits["file_size_bytes"]),
    ):
        _, maximum = resource.getrlimit(kind)
        value = value if maximum == resource.RLIM_INFINITY else min(value, maximum)
        resource.setrlimit(kind, (value, value))
    os.umask(0o077)
    _seccomp()


def _seccomp() -> None:
    """Lock affinity, namespaces and cgroup reachability for all descendants.

    In cgroup mode the runtime also enforces aggregate memory/PID limits. /sys
    is not mounted in either mode, and these filters prevent remounting it or escaping the CPU affinity with
    sched_setaffinity. clone3 returns ENOSYS so libc can use ordinary clone.
    Unsupported architectures fail closed instead of running without a filter.
    """
    architecture = platform.machine()
    if architecture == "x86_64":
        audit_arch = 0xC000003E
        denied = [101, 165, 166, 155, 246, 248, 249, 250, 272, 298, 303, 304, 308, 321, 203]
        clone = 56
    elif architecture == "aarch64":
        audit_arch = 0xC00000B7
        denied = [117, 40, 39, 41, 104, 217, 218, 219, 97, 241, 264, 265, 268, 280, 122]
        clone = 220
    else:
        raise RuntimeError("unsupported sandbox seccomp architecture")
    # New mount API syscalls could otherwise expose cgroupfs after /sys was hidden.
    denied.extend([428, 429, 430, 431, 432, 442])
    # sock_filter: code, jt, jf, k. BPF checks audit architecture first.
    instructions = [
        (0x20, 0, 0, 4),
        (0x15, 1, 0, audit_arch),
        (0x06, 0, 0, 0x80000000),
        (0x20, 0, 0, 0),
        # Reject x32 ABI and invalid high syscall numbers.
        (0x35, 0, 1, 0x40000000),
        (0x06, 0, 0, 0x00050000 | errno.EPERM),
    ]
    for syscall in denied:
        instructions.extend([(0x15, 0, 1, syscall), (0x06, 0, 0, 0x00050000 | errno.EPERM)])
    instructions.extend(
        [
            (0x15, 0, 1, 435),
            (0x06, 0, 0, 0x00050000 | errno.ENOSYS),
            (0x15, 0, 3, clone),
            (0x20, 0, 0, 16),  # clone flags, low 32 bits
            (0x45, 0, 1, 0x7E020000),  # CLONE_NEW* flags
            (0x06, 0, 0, 0x00050000 | errno.EPERM),
            (0x06, 0, 0, 0x7FFF0000),
        ]
    )

    class Filter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte),
            ("k", ctypes.c_uint),
        ]

    class Program(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]

    filters = (Filter * len(instructions))(*(Filter(*instruction) for instruction in instructions))
    program = Program(len(instructions), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, ctypes.byref(program), 0, 0):
        raise OSError(ctypes.get_errno(), "could not install sandbox seccomp filter")


def _path(value: str, root: Path = Path("/app")) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("path must be a nonempty string")
    root = root.resolve()
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if path == root or root not in path.parents:
        raise ValueError("file paths must stay inside /app")
    return path


def _regular(path: Path, maximum: int = FILE_BYTES) -> None:
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("path must be a regular file")
    if metadata.st_size > maximum:
        raise ValueError("file exceeds the tool size limit; use bash for larger files")


def _text(value: object, field: str, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise ValueError(f"{field} must be a {'nonempty ' if nonempty else ''}string")
    if len(value.encode()) > FILE_BYTES:
        raise ValueError(f"{field} exceeds the tool size limit")
    return value


def _response(text: str, **details) -> dict:
    encoded = text.encode("utf-8", "replace")
    if len(encoded) > OUTPUT_BYTES:
        text = (
            encoded[:OUTPUT_BYTES].decode("utf-8", "replace")
            + "\n[Output truncated at the tool limit.]"
        )
        details["truncated"] = True
    return {"content": [{"type": "text", "text": text}], "details": details}


def _file_tool(tool: str, arguments: dict, root: Path = Path("/app")) -> dict:
    path = _path(arguments.get("path"), root)
    if tool == "read":
        _regular(path, 64 * FILE_BYTES)
        offset, limit = arguments.get("offset", 1), arguments.get("limit", 2000)
        if (
            type(offset) is not int
            or offset < 1
            or offset > 1000000
            or type(limit) is not int
            or limit < 1
            or limit > 1000000
        ):
            raise ValueError("offset and limit must be positive line numbers up to 1000000")
        output = bytearray()
        truncated = False
        with path.open("rb") as stream:
            for _ in range(offset - 1):
                # Count complete lines without allocating an attacker-sized line.
                while True:
                    line = stream.readline(OUTPUT_BYTES)
                    if not line or line.endswith(b"\n"):
                        break
                if not line:
                    break
            for _ in range(limit):
                line = stream.readline(OUTPUT_BYTES + 1 - len(output))
                output.extend(line)
                if len(output) > OUTPUT_BYTES:
                    truncated = True
                    break
                if not line:
                    break
            if stream.read(1):
                truncated = True
        content = bytes(output[:OUTPUT_BYTES])
        if b"\x00" in content:
            raise ValueError("binary files are not supported by read; use bash")
        text = content.decode("utf-8", "replace")
        if truncated:
            text += "\n[Output truncated at the tool limit.]"
        return _response(text, truncated=truncated)
    if tool == "write":
        content = _text(arguments.get("content"), "content")
        path.parent.mkdir(parents=True, exist_ok=True)
        # _path resolved all existing symlinks before creating missing parents.
        if path.exists():
            _regular(path)
        path.write_text(content)
        return _response("Wrote file.", bytes=len(content.encode()))
    _regular(path)
    old = _text(arguments.get("oldText"), "oldText", nonempty=True)
    new = _text(arguments.get("newText"), "newText")
    content = path.read_text()
    if content.count(old) != 1:
        raise ValueError("oldText must match exactly once")
    content = content.replace(old, new, 1)
    if len(content.encode()) > FILE_BYTES:
        raise ValueError("edited file exceeds the tool size limit")
    path.write_text(content)
    return _response("Edited file.")


PR_SET_CHILD_SUBREAPER = 36


def _become_subreaper() -> bool:
    """Adopt orphaned descendants, so the worker reaps (and accounts for) all of them.

    Otherwise orphans go to the container's init, and those still running when
    the worker exits are reaped by the kernel's PID-namespace teardown, which
    discards their CPU time from the launcher's wait4 rusage (measured
    2026-11-05). Failure only loses that measurement.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except OSError:
        return False


def _children() -> list[int]:
    """This worker's live or zombie child PIDs (including adopted orphans)."""
    own, found = os.getpid(), []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as stream:
                fields = stream.read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if len(fields) > 1 and int(fields[1]) == own:
            found.append(int(name))
    return found


def _reap_exited(keep: int) -> None:
    """Reap exited adopted orphans without touching ``keep`` (the shell Popen waits for)."""
    while True:
        try:
            info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return
        if info is None or info.si_pid == keep:
            return
        try:
            os.waitpid(info.si_pid, 0)
        except ChildProcessError:
            return


def _sweep(deadline: float) -> None:
    """Kill and reap every remaining descendant before the worker exits.

    The PID namespace would kill them anyway when the worker exits; doing it
    here lets their CPU time reach the launcher's rusage. Bounded by
    ``deadline``: anything left is still killed by the namespace teardown.
    """
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return  # no children left
        if pid:
            continue
        if time.monotonic() >= deadline:
            return
        for child in _children():
            for kill in (os.killpg, os.kill):
                try:
                    kill(child, signal.SIGKILL)
                except OSError:
                    pass
        time.sleep(0.002)


def _tool_environment() -> dict:
    """The Lean tool shell receives only a fixed, public environment."""
    threads = str(len(os.sched_getaffinity(0)))
    return {
        "PATH": TOOL_PATH,
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
        "OMP_NUM_THREADS": threads,
        "OPENBLAS_NUM_THREADS": threads,
        "MKL_NUM_THREADS": threads,
    }


def _bash(arguments: dict, timeout: float, *, sweep: bool = False) -> dict:
    """Run one shell command. ``sweep`` (the container worker only, never a test
    process with other children) reaps adopted orphans during the call and
    kills and reaps every remaining descendant before returning."""
    command = _text(arguments.get("command"), "command")
    process = subprocess.Popen(
        ["/bin/bash", "--noprofile", "--norc", "-c", command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=_tool_environment(),
    )
    output = bytearray()
    truncated = timed_out = False
    deadline = time.monotonic() + timeout

    def consume(chunk: bytes) -> None:
        nonlocal truncated
        space = max(0, OUTPUT_BYTES - len(output))
        output.extend(chunk[:space])
        truncated |= len(chunk) > space

    def kill() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        with selectors.DefaultSelector() as selector:
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # Timed out only if still running: a program that exits by itself as the limit arrives
                    # (a baseline using its whole budget) is not stopped (live 2026-11-05: such runs were
                    # flagged timed out with exit code 0).
                    timed_out = process.poll() is None
                    break
                for key, _ in selector.select(min(remaining, 0.05)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        consume(chunk)
                if sweep:
                    _reap_exited(process.pid)  # adopted zombies never accumulate
                if process.poll() is not None:
                    kill()
                    while True:
                        try:
                            chunk = os.read(process.stdout.fileno(), 65536)
                        except BlockingIOError:
                            break
                        if not chunk:
                            break
                        consume(chunk)
                    break
            while process.poll() is None and not timed_out:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                if sweep:
                    _reap_exited(process.pid)
                time.sleep(min(remaining, 0.01))
    finally:
        kill()
        process.wait()
        if sweep:
            # Within the controller's 0.15 s margin after the deadline.
            _sweep(min(time.monotonic() + 0.5, max(time.monotonic(), deadline) + 0.02))
        process.stdout.close()
    text = output.decode("utf-8", "replace")
    if truncated:
        text += "\n[Output truncated at 65536 bytes.]"
    if timed_out:
        text += "\n[Tool timed out.]"
    result = _response(text, exit_code=process.returncode, truncated=truncated, timed_out=timed_out)
    result["isError"] = timed_out or process.returncode != 0
    return result


COMMAND_STARTED = "DATAPIPELINES_TOOL_COMMAND_STARTED"


def main() -> None:
    request = json.loads(sys.stdin.buffer.read(2 * FILE_BYTES + 1))
    # A limit/filter failure is infrastructure: fail the worker, not the tool.
    _restrict(request["limits"])
    tool, arguments = request["tool"], request["arguments"]
    if "environment" in request:
        raise RuntimeError("The Lean worker accepts no extra environment")
    try:
        if tool == "bash":
            remaining = request["limits"]["deadline"] - time.monotonic()
            if remaining <= 0:
                result = _response("Tool timed out during container startup.", timed_out=True)
                result["isError"] = True
            else:
                # Marks that the container started and the model's own command is
                # about to run. If that command kills this worker (e.g. "pkill
                # python", "kill -9 -1"), the controller reports a tool error to
                # the model instead of failing the whole rollout as infrastructure.
                sys.stderr.write(COMMAND_STARTED + "\n")
                sys.stderr.flush()
                _become_subreaper()
                result = _bash(arguments, remaining, sweep=True)
        elif tool in {"read", "write", "edit"}:
            result = _file_tool(tool, arguments)
        else:
            raise ValueError("unsupported tool")
    except (OSError, ValueError, UnicodeError) as error:
        # All paths here are container paths; never interpolate host controller paths.
        result = _response(str(error))
        result["isError"] = True
    sys.stdout.write(json.dumps(result, ensure_ascii=True))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
