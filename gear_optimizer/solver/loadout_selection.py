"""The loadouts a song's Base search hands to the FG stage: the best candidates by Base score, one per effective loadout.

Two loadouts are the same effective loadout when their gears share names and their minis fold to the same signature in
the song's colors (loadout_equivalence), the hash the stored surface dedups by (pipeline.fg._selected_surface), on dense
ids: a gear's name rank and a mini's signature id.
"""

from __future__ import annotations

from typing import Any, NamedTuple

import numpy as np

from gear_optimizer.data.loadout_equivalence import effective_mini_signature
from gear_optimizer.solver.item_registry import MINI_SLOT_INDICES, ItemRegistry


class LoadoutSelection(NamedTuple):
    """The selected Base loadouts. A loadout's `results` are its Base score and gems: [score, FT, FF, PP, CM, FM,
    element]; its `base_stats` its pre-gem [PP, CM, FM, primary, secondary, FT, FF]."""

    best_score: int
    best_genome: np.ndarray
    best_results: np.ndarray
    scores: np.ndarray
    genomes: np.ndarray
    results: np.ndarray
    base_stats: np.ndarray


def effective_tables(registry: ItemRegistry, primary: str, secondary: str) -> tuple[np.ndarray, np.ndarray]:
    """(gear name rank, mini signature id) by item id: equal iff the items are equivalent in this color context, dense
    and ordered by name / signature; id 0 (the empty slot) keeps 0."""
    mini_start, mini_count = int(registry.slot_start[MINI_SLOT_INDICES[0]]), int(registry.slot_count[MINI_SLOT_INDICES[0]])
    items = registry.id_to_item
    rank, sig_id = np.zeros((2, int(registry.n_items)), dtype=np.int32)
    names = {item_id: items[item_id].name for item_id in range(1, mini_start)}
    rank_of_name = {name: index for index, name in enumerate(sorted(set(names.values())), start=1)}
    for item_id, name in names.items():
        rank[item_id] = rank_of_name[name]
    sigs: dict[int, tuple[Any, ...]] = {
        item_id: effective_mini_signature(items[item_id].stats, primary, secondary, primary)
        for item_id in range(mini_start, mini_start + mini_count)
    }
    id_of_sig = {
        sig: index for index, sig in enumerate(sorted(set(sigs.values()), key=lambda sig: "|".join(map(str, sig))), start=1)
    }
    for item_id, sig in sigs.items():
        sig_id[item_id] = id_of_sig[sig]
    return rank, sig_id


def select_top_effective(
    genomes: np.ndarray,
    results: np.ndarray,
    base_stats: np.ndarray,
    gear_rank: np.ndarray,
    mini_sig: np.ndarray,
    limit: int,
) -> LoadoutSelection:
    """Top `limit` distinct effective loadouts by Base score (rows with score <= 0 dropped). Equal effective loadouts
    keep their highest score (earliest on a tie); equal scores rank by item ids descending, then first seen."""
    valid = results[:, 0] > 0
    g, r, b = genomes[valid], results[valid], base_stats[valid]
    scores_arr = r[:, 0]
    order = np.argsort(-scores_arr, kind="stable")
    scores_list = scores_arr.tolist()
    g_list = g.tolist()
    rank_list = gear_rank.tolist()
    sig_list = mini_sig.tolist()

    kept: dict[tuple[int, ...], int] = {}
    cutoff = -1
    for idx in order.tolist():
        sc = scores_list[idx]
        if cutoff >= 0 and sc < cutoff:
            break
        row = g_list[idx]
        key = (
            *sorted((rank_list[row[0]], rank_list[row[1]], rank_list[row[2]], rank_list[row[3]], rank_list[row[4]], rank_list[row[5]])),
            *sorted((sig_list[row[6]], sig_list[row[7]], sig_list[row[8]])),
        )
        if key not in kept:
            kept[key] = idx
            if len(kept) == limit:
                cutoff = sc

    pick = sorted(kept.values(), key=lambda idx: (-scores_list[idx], [-x for x in g_list[idx]], idx))[:limit]
    sg, sr, sb = g[pick], r[pick], b[pick]
    return LoadoutSelection(int(sr[0, 0]), sg[0], sr[0], sr[:, 0], sg, sr, sb)
