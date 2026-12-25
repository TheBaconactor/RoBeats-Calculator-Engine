"""Vulkan suffix reachability for full builds. A lane owns 32 neighboring sums for one residue."""

import numpy as np

from gear_optimizer.gpu.executor import assert_lookup_owner
from gear_optimizer.gpu.runtime import init_taichi, ti

_LEVELS = 9  # six gear slots followed by three selections from the mini pool
_I32 = ti.types.ndarray(dtype=ti.i32)
_U32 = ti.types.ndarray(dtype=ti.u32)


@ti.kernel
def _catalog(values: _I32, starts: _I32, previous: _I32, layers: _U32, shifts: _I32, teams: _U32):
    for e in range(values.shape[0]):
        layers[e, _LEVELS, 0, 0] = 1
    for k in ti.static(range(_LEVELS)):
        for e, r, w in ti.ndrange(values.shape[0], previous.shape[0], layers.shape[3]):
            slot = ti.static(min(_LEVELS - 1 - k, _LEVELS - 3))
            bits = ti.u32(0)
            for i in range(starts[slot], starts[slot + 1]):
                shift = values[e, i]
                word, part = w - (shift >> 5), shift & 31
                before = previous[r, i]
                if word >= 0:
                    bits |= layers[e, _LEVELS - k, before, word] << part
                    if word > 0 and part != 0:
                        bits |= layers[e, _LEVELS - k, before, word - 1] >> (32 - part)
            layers[e, _LEVELS - 1 - k, r, w] = bits
    for e, r, value in teams:
        allowed = ti.u32(0)
        for f in range(shifts.shape[1]):
            left = value - shifts[e, f, 0]
            if 0 <= left < layers.shape[3] * 32:
                word = layers[e, 0, shifts[e, f, r + 1], left >> 5]
                allowed |= ((word >> (left & 31)) & ti.u32(1)) << f
        teams[e, r, value] = allowed


def catalog(values, starts, previous, shifts, words):
    """All gear and mini suffixes, plus a bit per feasible TeamBuff at the root."""
    if shifts.shape[1] > 32:
        raise ValueError("reverse lookup supports at most 32 distinct team rows")
    assert_lookup_owner()
    init_taichi(profile="reverse")
    n, residues = len(values), len(previous)
    layers = np.zeros((n, _LEVELS + 1, residues, 2 * words), dtype=np.uint32)
    teams = np.empty((n, residues, 64 * words + shifts[:, :, 0].max()), dtype=np.uint32)
    _catalog(values.astype(np.int32), starts.astype(np.int32), previous, layers, shifts, teams)
    return layers.view(np.uint64), teams
