"""Bounded local Linux CPU affinity and aggregate process-tree admission.

The caller chooses CPUs from its existing allocation. This module neither
submits jobs nor expands scheduler affinity. Nested checks share a memory
watchdog; containers remain responsible for hard isolation and deadlines.
"""

import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from .process_resources import ProcessTreeBudget


class CPUPoolError(RuntimeError):
    pass


class CPUQueueTimeout(CPUPoolError):
    pass


_CPUS = ContextVar("lean_cpus", default=None)
_BUDGET = ContextVar("lean_process_budget", default=None)


def current_cpu_ids():
    return _CPUS.get()


def current_process_budget():
    budget = _BUDGET.get()
    if budget is None:
        raise CPUPoolError("No active Lean process budget")
    return budget


@contextmanager
def cpu_lease(*, deadline=None, memory_bytes=8 * 1024**3, cpu_ids=None):
    if deadline is not None and time.monotonic() >= deadline:
        raise CPUQueueTimeout("CPU deadline exhausted")
    if _BUDGET.get() is not None:
        yield current_cpu_ids()
        return
    available = os.sched_getaffinity(0)
    selected = tuple(cpu_ids or sorted(available)[:8])
    if not selected or not set(selected) <= available:
        raise CPUPoolError("CPUs must be inside the current allocation")
    budget = ProcessTreeBudget(memory_bytes)
    cpu_token = _CPUS.set(selected)
    budget_token = _BUDGET.set(budget)
    try:
        os.sched_setaffinity(0, selected)
        yield selected
    finally:
        try:
            budget.close()
        finally:
            os.sched_setaffinity(0, available)
            _BUDGET.reset(budget_token)
            _CPUS.reset(cpu_token)


def pooled_cpu(function):
    @wraps(function)
    def bounded(*args, **kwargs):
        with cpu_lease():
            return function(*args, **kwargs)

    return bounded
