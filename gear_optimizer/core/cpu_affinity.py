"""Windows process affinity and cross-platform worker sizing.

On hybrid CPUs, solve workers use separate performance and efficiency cores.
Cold frontier workers share the full set except one CPU reserved for the OS.
"""
from __future__ import annotations

import logging
import os
import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

logger = logging.getLogger(__name__)


def _windows_logical_cpu_efficiency_classes() -> list[tuple[int, int]] | None:
    """(logical_processor_index, EfficiencyClass) from Windows CpuSet information."""
    if sys.platform != "win32":
        return None
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    get_info = k.GetSystemCpuSetInformation
    get_info.restype = wintypes.BOOL
    get_info.argtypes = [
        ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG), wintypes.HANDLE, wintypes.ULONG,
    ]
    k.GetCurrentProcess.restype = wintypes.HANDLE
    hproc = k.GetCurrentProcess()
    length = wintypes.ULONG(0)
    get_info(None, 0, ctypes.byref(length), hproc, 0)
    if length.value == 0:
        return None
    buf = (ctypes.c_byte * length.value)()
    if not get_info(buf, length.value, ctypes.byref(length), hproc, 0):
        return None
    raw = bytes(buf)
    # SYSTEM_CPU_SET_INFORMATION: Size(u32)@0, Type(u32)@4, CpuSet{ ... LogicalProcessorIndex(u8)@14,
    # EfficiencyClass(u8)@18 }. Type==0 is a CpuSet. Walk by Size.
    core_eff_by_logical: dict[int, int] = {}
    off = 0
    while off + 8 <= len(raw):
        size = int.from_bytes(raw[off:off + 4], "little")
        typ = int.from_bytes(raw[off + 4:off + 8], "little")
        if size <= 0:
            break
        if typ == 0 and off + 19 <= len(raw):
            logical = int(raw[off + 14])
            efficiency = int(raw[off + 18])
            core_eff_by_logical[logical] = max(efficiency, core_eff_by_logical.get(logical, efficiency))
        off += size
    return sorted(core_eff_by_logical.items()) or None


def _performance_core_mask(cores=None) -> tuple[int, list[int]] | None:
    """(affinity_mask, p_core_logical_indices) for the highest-EfficiencyClass cores, or None if not
    a hybrid CPU / detection failed."""
    if cores is None:
        cores = _windows_logical_cpu_efficiency_classes()
    if not cores:
        return None
    max_eff = max(eff for _, eff in cores)
    if all(eff == max_eff for _, eff in cores):
        return None  # uniform cores -> not hybrid, nothing to do
    p_logical = sorted({lp for lp, eff in cores if eff == max_eff})
    return sum(1 << lp for lp in p_logical), p_logical


def _apply_affinity_mask(mask: int) -> None:
    """Pin the process, lift priority and disable EcoQoS throttling."""
    if sys.platform != "win32":
        raise OSError("Process affinity masks require Windows")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.GetCurrentProcess.argtypes = []
    hproc = k.GetCurrentProcess()
    k.SetProcessAffinityMask.restype = wintypes.BOOL
    k.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    if not k.SetProcessAffinityMask(hproc, int(mask)):
        raise ctypes.WinError(ctypes.get_last_error())
    # ABOVE_NORMAL signals "not background", so the scheduler keeps the process on the fast cores.
    k.SetPriorityClass.restype = wintypes.BOOL
    k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    if not k.SetPriorityClass(hproc, 0x00008000):
        raise ctypes.WinError(ctypes.get_last_error())

    # Clear EcoQoS EXECUTION_SPEED throttling (StateMask=0) so the masked cores boost, not eco-park.
    class _PowerThrottle(ctypes.Structure):
        _fields_ = [("Version", wintypes.DWORD), ("ControlMask", wintypes.DWORD), ("StateMask", wintypes.DWORD)]

    st = _PowerThrottle(1, 0x1, 0)  # version=1, control=EXECUTION_SPEED, state=0(off)
    k.SetProcessInformation.restype = wintypes.BOOL
    k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    process_power_throttling = 4
    if not k.SetProcessInformation(hproc, process_power_throttling, ctypes.byref(st), ctypes.sizeof(st)):
        raise ctypes.WinError(ctypes.get_last_error())


def pin_to_performance_cores() -> None:
    """Pin the coordinator to performance cores on hybrid systems."""
    try:
        found = _performance_core_mask()
        if found is None:
            return
        mask, p_logical = found
        _apply_affinity_mask(mask)
        logger.info("CPU: pinned to %d performance cores %s, EcoQoS throttling off.", len(p_logical), p_logical)
    except Exception:  # Windows API boundary: pinning is an optimization and never blocks startup
        logger.warning("CPU: P-core pinning failed; running unpinned", exc_info=True)


def solve_worker_count() -> int:
    """One worker per logical performance core, or a quarter of all cores on uniform machines."""
    found = _performance_core_mask()
    if found is not None:
        return len(found[1])
    return max(1, logical_core_count() // 4)


def pin_solve_worker(index: int, workers: int) -> None:
    """Best-effort: on a Windows hybrid CPU put solve worker `index` of `workers` on the P-cores when it is among the
    first three quarters, else on the E-cores (each at full clock); elsewhere the OS places it."""
    try:
        cores = _windows_logical_cpu_efficiency_classes() or ()
        found = _performance_core_mask(cores)
        if found is None:
            return
        p_mask = found[0]
        all_mask = sum(1 << lp for lp, _ in cores)
        _apply_affinity_mask(p_mask if index < -(-3 * workers // 4) else all_mask & ~p_mask)
    except Exception:  # Windows API boundary: pinning is an optimization and never blocks a worker
        logger.warning("CPU: pinning solve worker %d failed; running unpinned", index, exc_info=True)


def usable_core_count() -> int:
    """Logical processors this process may run on: on Windows the affinity mask's CPUs (the P-cores after
    pin_to_performance_cores), elsewhere all of them. Read by tools/dev/verify_pcore_pin.py."""
    if sys.platform == "win32":
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.GetProcessAffinityMask.restype = wintypes.BOOL
        k.GetProcessAffinityMask.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t),
        ]
        pm = ctypes.c_size_t(0)
        sm = ctypes.c_size_t(0)
        if k.GetProcessAffinityMask(k.GetCurrentProcess(), ctypes.byref(pm), ctypes.byref(sm)) and pm.value:
            return pm.value.bit_count()
    return logical_core_count()


def logical_core_count() -> int:
    """Total logical processors on the machine (all P + E), regardless of the current affinity mask."""
    return os.cpu_count() or 1


FRONTIER_PREBUILD_RESERVED_CPU_COUNT = 1


def _frontier_prebuild_cpu_indices_from_efficiency(
    cores: list[tuple[int, int]] | None,
    ncpu: int,
) -> list[int]:
    """Logical CPU indices available to frontier prebuild after reserving one weakest CPU.

    Windows exposes per-logical-CPU EfficiencyClass; lower values are weaker. On platforms without
    comparable affinity metadata, reserve the highest logical index as the stable spare CPU.
    """
    if ncpu <= FRONTIER_PREBUILD_RESERVED_CPU_COUNT:
        return list(range(ncpu))
    valid = {cpu: efficiency for cpu, efficiency in cores or () if 0 <= cpu < ncpu}
    if len(valid) > 1:
        reserved = min(valid, key=lambda cpu: (valid[cpu], -cpu))
        return sorted(valid.keys() - {reserved})
    return list(range(ncpu - FRONTIER_PREBUILD_RESERVED_CPU_COUNT))


def frontier_prebuild_logical_cpu_indices() -> list[int]:
    """Logical CPU indices used by frontier prebuild, reserving one weakest CPU for the OS/UI."""
    try:
        cores = _windows_logical_cpu_efficiency_classes()
    except (OSError, AttributeError):
        logger.warning("CPU: reading efficiency classes failed; reserving the highest CPU", exc_info=True)
        cores = None
    return _frontier_prebuild_cpu_indices_from_efficiency(cores, logical_core_count())


def frontier_prebuild_cpu_count() -> int:
    """Total frontier prebuild CPU budget: all logical CPUs except one reserved weakest CPU."""
    return max(1, len(frontier_prebuild_logical_cpu_indices()))


def pin_frontier_prebuild_worker() -> None:
    """Let all prebuild workers share the CPU budget as their concurrency varies."""
    if sys.platform != "win32":
        return
    try:
        cpus = frontier_prebuild_logical_cpu_indices()
        # A Windows affinity mask addresses a single processor group.
        if not cpus or max(cpus) >= 64:
            return
        _apply_affinity_mask(sum(1 << cpu for cpu in cpus))
        logger.debug("CPU: frontier worker pinned to full frontier CPU set (%d CPUs), EcoQoS off.", len(cpus))
    except Exception:  # Windows API boundary: pinning is an optimization and never blocks the build
        logger.warning("CPU: frontier worker pinning failed; running unpinned", exc_info=True)


# Per-worker available-RAM budget for the timeline cold build, whose per-song builds peak modestly
# and uniformly (~1.5 GB/worker), plus a system reserve: sizing by every available byte let late heavy
# charts fail allocations on a 64 GB host without a pagefile. The FG response-frontier cold build is
# not sized this way (its per-song peak spans ~1.7-8 GB): its memory-weighted admission scheduler in
# fg_prebuild.py sizes it per song.
TIMELINE_PREBUILD_GB_PER_WORKER = 1.75
TIMELINE_PREBUILD_SYSTEM_RESERVE_GB = 8.0


def frontier_prebuild_worker_count() -> int:
    """Cross-song process-pool workers for timeline/FG frontier cold builds."""
    return frontier_prebuild_cpu_count()


def frontier_prebuild_intra_worker_threads(worker_count: int) -> int:
    """Reducer / pair-build threads owned by each frontier prebuild worker."""
    return max(1, frontier_prebuild_cpu_count() // worker_count)


def timeline_prebuild_worker_count() -> int:
    """Timeline workers: the frontier CPU budget, capped to what fits in the available RAM after the system reserve
    at the measured per-worker peak (at least one)."""
    import psutil

    budget_gb = max(0.0, psutil.virtual_memory().available / 1e9 - TIMELINE_PREBUILD_SYSTEM_RESERVE_GB)
    return min(frontier_prebuild_worker_count(), max(1, int(budget_gb / TIMELINE_PREBUILD_GB_PER_WORKER)))
