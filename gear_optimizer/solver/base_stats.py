"""The solver's stat-vector layout (STAT_NAMES order) and its conversions to and from Stats rows."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from struct import iter_unpack

import numpy as np

from ..core.gem_defs import BASE_STAT_KEYS

STAT_NAMES: tuple[str, ...] = BASE_STAT_KEYS

COLOR_TO_STAT_INDEX: dict[str, int] = {"Beat": 5, "Vibe": 6, "Rush": 7, "Flow": 8, "Chill": 9}


def color_weights(flags: Mapping[str, int]) -> np.ndarray:
    """Primary and secondary flags in the item table's Beat, Vibe, Rush, Flow, Chill order."""
    return np.array([[flags[f"is_p_{gem}"], flags[f"is_s_{gem}"]] for gem in ("ft", "ff", "fm", "cm", "pp")], dtype=np.int32)


def build_stats_array(stats: Mapping[str, int]) -> np.ndarray:
    """A Stats row as an int32 vector in STAT_NAMES order."""
    return np.asarray([stats[name] for name in STAT_NAMES], dtype=np.int32)


def loadout_totals(stats: Mapping[str, int], primary_color: str, secondary_color: str) -> tuple[int, ...]:
    """A Stats row as the gem searches read a loadout: (PP, CM, FM, primary, secondary, FT, FF)."""
    return (
        stats["Perfect Points"],
        stats["Combo Multiplier"],
        stats["Fever Multiplier"],
        stats.get(primary_color, 0),
        stats.get(secondary_color, 0),
        stats["Fever Time"],
        stats["Fever Fill Rate"],
    )


def build_stats_dict(values: Sequence[int] | np.ndarray) -> dict[str, int]:
    """A STAT_NAMES-order vector as a Stats row."""
    return {name: int(values[idx]) for idx, name in enumerate(STAT_NAMES)}


def unpack_totals(stats: np.ndarray) -> Iterator[tuple[int, ...]]:
    """Read the seven loadout totals as tuple keys without allocating an intermediate list per row."""
    if stats.ndim != 2 or stats.shape[1] != 7:
        raise ValueError("Expected seven pre-gem totals per loadout")
    return iter_unpack("=7i", np.ascontiguousarray(stats, dtype=np.int32).data)
