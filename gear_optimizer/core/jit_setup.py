"""Numba JIT with its disk cache in <engine>/bin/numba_cache/nogil, unless NUMBA_CACHE_DIR is set.

Numba's cache key ignores decorator flags such as nogil, so a build cached before the kernels released the GIL would
keep holding it: builds with other flags live elsewhere. The kernels release the GIL (nopython code touches no Python
objects), so a long kernel on one thread does not stall the process's other threads.
"""
from __future__ import annotations

from contextlib import contextmanager
import sys
from typing import Callable, TypeVar

_F = TypeVar("_F", bound=Callable[..., object])

from gear_optimizer.core.cpu_affinity import performance_core_count
from gear_optimizer.settings import numba_cache_dir

_CACHE_DIR = numba_cache_dir()

import numba  # noqa: E402  (reads NUMBA_CACHE_DIR when first imported)

setattr(numba.config, "CACHE_DIR", _CACHE_DIR)  # numba may have been imported before this module


prange = numba.prange
# On Apple Silicon, spreading short parallel=True cut waves across slower E-cores adds OpenMP barrier tail latency.
_PARALLEL_CAP = performance_core_count() if sys.platform == "darwin" else 0


def active_parallel_threads(cap: int) -> int:
    """Return effective Numba parallel threads capped at `cap` (and P-cores on macOS)."""
    target = min(numba.get_num_threads(), cap)
    if _PARALLEL_CAP > 0:
        target = min(target, _PARALLEL_CAP)
    return max(1, target)


@contextmanager
def bounded_threads(count: int):
    """Limit this thread's parallel regions while other GPU leases are active (and stay on P-cores on macOS)."""
    previous = numba.get_num_threads()
    numba.set_num_threads(active_parallel_threads(count))
    try:
        yield
    finally:
        numba.set_num_threads(previous)


def set_num_threads(count: int) -> None:
    """Set Numba's OpenMP/TBB thread count for this process."""
    numba.set_num_threads(count)


def jit(nopython: bool = True, cache: bool = True, nogil: bool = True, inline: str = "never", *, parallel: bool = False) -> Callable[[_F], _F]:
    return numba.jit(nopython=nopython, cache=cache, nogil=nogil, inline=inline, parallel=parallel)


__all__ = ["active_parallel_threads", "bounded_threads", "jit", "prange", "set_num_threads"]
