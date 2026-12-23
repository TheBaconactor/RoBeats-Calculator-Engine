"""Host-side layout shared by local GPU calls and CPU workers. No Taichi runtime required."""

import numpy as np

from gear_optimizer.rules import GEM_BUDGET
from gear_optimizer.solver.fg_scoring import unique_stats
from gear_optimizer.solver.gem_search import decoded_winners

SEED_WAVES = (3, 5, 2)


def unpack_base(packed: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Seven Base result columns followed by seven pre-gem stats."""
    return packed[:, :7], packed[:, 7:]


def fg_inputs(components: np.ndarray, floors: np.ndarray | None) -> tuple[np.ndarray, np.ndarray]:
    stats, required = unique_stats(components, floors)
    if required is None:
        return stats, np.full(len(stats), -1, dtype=np.int32)
    return stats, np.ascontiguousarray(required, dtype=np.int32)


def fg_winners(bundle, rows, stats, floors, budget=GEM_BUDGET):
    hits = decoded_winners(bundle.pool, rows, stats, floors, budget)
    return {key: winner for _, key, winner in hits}


def unpack_fused(bundle, packed: np.ndarray, min_floor: int) -> tuple[np.ndarray, np.ndarray, dict]:
    """The first eight columns encode FG. Each winner must beat its own Base score."""
    base, stats = unpack_base(packed[:, 8:])
    floors = np.maximum(min_floor, base[:, 0] + 1)
    return base, stats, fg_winners(bundle, packed[:, :8], stats, floors)
