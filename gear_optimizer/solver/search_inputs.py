"""Song inputs for the exact loadout solver."""

from dataclasses import dataclass
from typing import Any

import numpy as np

from gear_optimizer.gamedata import StatCurves
from gear_optimizer.solver.ftff_combos import FtffShortlist
from gear_optimizer.domain.timing_envelope import TimedSong


@dataclass
class SearchInputs:
    """Song-level item pools, stat curves, color flags, and FT/FF shortlist for exact Base + FG solving."""

    timed_song: TimedSong
    curves: StatCurves
    color_flags: dict[str, int]
    item_stats: np.ndarray
    slot_start: np.ndarray
    slot_count: np.ndarray
    base_fixed_stats_arr: np.ndarray
    ftff_shortlist: FtffShortlist
    pool_token: tuple[Any, ...] | None = None
    shortlist_token: tuple[Any, ...] | None = None
    cached_dual: tuple[Any, ...] | None = None
