"""Song inputs for the exact loadout solver."""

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
