"""Trusted, sampled aggregate RSS admission for explicitly registered process trees.

This is a watchdog, not a kernel memory controller: RSS can overshoot between
samples and shared resident pages are conservatively counted more than once.
Use a cgroup for a hard byte ceiling. The scheduler still supplies the node's
hard aggregate ceiling; this guard stops an individual slot growing unchecked.
Only registered children and their observed descendants are ever signalled.
"""

from __future__ import annotations

import errno
import os
import signal
import threading
from contextlib import contextmanager
from pathlib import Path

SLOT_MEMORY_BYTES = 8 * 1024**3
RSS_SAMPLE_SECONDS = 0.025


class ProcessResourceError(RuntimeError):
    """Trusted resource exhaustion/monitor failure, never a mathematical verdict."""


def _snapshot(pid: int) -> tuple[int, int, int] | None:
    try:
        # comm may contain whitespace and parentheses. Fields after its final
        # closing parenthesis begin with state (field 3).
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[19]), int(fields[21]) * os.sysconf("SC_PAGE_SIZE"), int(fields[1])
    except (FileNotFoundError, ProcessLookupError):
        return None


def _children(pid: int) -> set[int]:
    result = set()
    try:
        tasks = list(Path(f"/proc/{pid}/task").iterdir())
    except (FileNotFoundError, ProcessLookupError):
        return result
    for task in tasks:
        try:
            result.update(map(int, (task / "children").read_text().split()))
        except (FileNotFoundError, ProcessLookupError):
            pass
    return result


class ProcessTreeBudget:
    """Share one RSS budget across concurrent subprocess roots in a CPU lease.

    PID start times and pidfds prevent signalling reused PIDs. Linux pidfd
    support is required rather than falling back to racy PID-only signals.
    Observed descendants remain
    tracked after reparenting/setsid. A newly daemonized descendant that exits
    its parent between samples can escape observation; execution containers must
    also retain their disposable PID namespace and hard wall deadline.
    """

    def __init__(self, memory_bytes=SLOT_MEMORY_BYTES):
        if type(memory_bytes) is not int or memory_bytes <= 0:
            raise ValueError("aggregate memory budget must be a positive integer")
        self.memory_bytes = memory_bytes
        self.peak_rss_bytes = 0
        self.error: str | None = None
        self._known: dict[int, int] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _kill(self):
        for pid, identity in list(self._known.items()):
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            except OSError as error:
                # Linux 5.14 can retain a reaped leader's numeric PID object
                # for surviving process-group/session members after detaching
                # PIDTYPE_TGID, producing EINVAL instead of ESRCH. The same
                # errno denotes a live nonleader TID, which remains an error.
                # Ignore only a freshly confirmed vanished or replaced tracked
                # identity; never fall back to kill(pid).
                if error.errno == errno.EINVAL:
                    current = _snapshot(pid)
                    if current is None or current[0] != identity:
                        continue
                raise
            try:
                current = _snapshot(pid)
                if current is not None and current[0] == identity:
                    try:
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                os.close(descriptor)

    def _sample(self):
        with self._lock:
            pending, visited, total = list(self._known.items()), set(), 0
            while pending:
                pid, identity = pending.pop()
                if pid in visited:
                    continue
                visited.add(pid)
                current = _snapshot(pid)
                if current is None or current[0] != identity:
                    self._known.pop(pid, None)
                    continue
                total += current[1]
                for child in _children(pid):
                    snapshot = _snapshot(child)
                    if snapshot is not None:
                        self._known[child] = snapshot[0]
                        pending.append((child, snapshot[0]))
            self.peak_rss_bytes = max(self.peak_rss_bytes, total)
            if total > self.memory_bytes:
                self.error = "aggregate process-tree RSS memory budget exceeded"
            if self.error:
                self._kill()

    def _watch(self):
        while not self._stop.wait(RSS_SAMPLE_SECONDS):
            try:
                self._sample()
            except Exception:
                with self._lock:
                    self.error = "trusted process-tree memory monitor failed"
                    self._kill()
                return

    def check(self):
        if self.error:
            raise ProcessResourceError(self.error)

    @contextmanager
    def process(self, process):
        """Register immediately after Popen; the caller owns wait/pipe cleanup."""
        with self._lock:
            self.check()
            snapshot = _snapshot(process.pid)
            if snapshot is not None and snapshot[2] == os.getpid():
                self._known[process.pid] = snapshot[0]
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._watch, name="process-rss-budget", daemon=True
                )
                self._thread.start()
        try:
            self._sample()
            yield self
        finally:
            self._sample()
        self.check()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        with self._lock:
            self._kill()
        self.check()
