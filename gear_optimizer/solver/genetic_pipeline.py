"""Solver inputs and 1-swap loadout neighborhood helper."""

from dataclasses import dataclass

import numpy as np

from gear_optimizer.gamedata import StatCurves
from gear_optimizer.solver.ftff_combos import FtffShortlist
from gear_optimizer.solver.timing_envelope import TimedSong


@dataclass
class GaInputs:
    """Song-level item pools, stat curves, color flags, and FT/FF shortlist for exact Base + FG solving."""

    timed_song: TimedSong
    curves: StatCurves
    color_flags: dict[str, int]
    num_runs: int
    item_stats: np.ndarray
    slot_start: np.ndarray
    slot_count: np.ndarray
    base_fixed_stats_arr: np.ndarray
    ftff_shortlist: FtffShortlist


def one_swap_neighborhood(
    incumbent: np.ndarray,
    slot_start: np.ndarray,
    slot_count: np.ndarray,
    n_slots: int,
) -> np.ndarray:
    """All single-slot substitutions of `incumbent` (mini uniqueness preserved).

    Gear slots (0-5) swap to every other item in the slot pool; mini slots (6-8) additionally exclude
    the incumbent's other two minis. Returns `(K, n_slots)` int32.
    """
    inc = np.asarray(incumbent, dtype=np.int32)
    pools = []
    total = 0
    for s in range(n_slots):
        start, count = int(slot_start[s]), int(slot_count[s])
        pool = np.arange(start, start + count, dtype=np.int32)
        if s >= 6:
            mask = np.ones(count, dtype=np.bool_)
            for j in range(6, n_slots):
                pos = int(inc[j]) - start
                if 0 <= pos < count:
                    mask[pos] = False
            pool = pool[mask]
        else:
            pos = int(inc[s]) - start
            if 0 <= pos < count:
                pool = np.delete(pool, pos)
        pools.append(pool)
        total += pool.size
    out = np.empty((total, n_slots), dtype=np.int32)
    out[:] = inc
    cursor = 0
    for s, pool in enumerate(pools):
        n = pool.size
        if n:
            out[cursor : cursor + n, s] = pool
            cursor += n
    return out
