"""Fail-closed process protection for dedicated share-index workloads."""
from __future__ import annotations

import ctypes
import os
import sys

_protected_pid: int | None = None


def protect_process() -> None:
    """Set up before reading credentials or originals; independent of host swap policy."""
    global _protected_pid
    if sys.platform != "linux":
        raise OSError("isolated share memory protection requires Linux")
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    # RLIMIT_CORE alone does not protect against piped core collectors.
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), "cannot disable process dumps")
    if libc.mlockall(1 | 2) != 0:  # MCL_CURRENT | MCL_FUTURE
        raise OSError(ctypes.get_errno(), "cannot lock process memory")
    if libc.prctl(3, 0, 0, 0, 0) != 0:  # PR_GET_DUMPABLE
        raise OSError("process is dumpable")
    _protected_pid = os.getpid()


def require_protected_process() -> None:
    """Check state of a process already initialized before opening a listener."""
    if sys.platform != "linux":
        raise OSError("isolated share memory protection requires Linux")
    if _protected_pid != os.getpid():
        raise OSError("share workload memory protection was not initialized")
    import resource

    libc = ctypes.CDLL(None, use_errno=True)
    with open("/proc/self/status", encoding="ascii") as status:
        locked = any(line.startswith("VmLck:") and int(line.split()[1]) > 0 for line in status)
    if not locked or libc.prctl(3, 0, 0, 0, 0) != 0 or resource.getrlimit(resource.RLIMIT_CORE) != (0, 0):
        raise OSError("share workload memory protection not active")
