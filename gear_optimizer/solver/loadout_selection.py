"""The loadouts a song's Base search hands to the FG stage: the best candidates by Base score, one per effective loadout.

Two loadouts are the same effective loadout when their gears share names and their minis fold to the same signature in
the song's colors (loadout_equivalence), the hash the stored surface dedups by (pipeline.fg._selected_surface), on dense
ids: a gear's name rank and a mini's signature id.
"""

from __future__ import annotations

from typing import Any, NamedTuple, cast

import numpy as np

from gear_optimizer.core.jit_setup import jit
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


def genome_keys(rows: np.ndarray) -> list[bytes]:
    """One opaque key per nine IDs, preserving trailing zeros."""
    if rows.ndim != 2 or rows.shape[1] != 9:
        raise ValueError("Expected six gear IDs and three mini IDs per loadout")
    data = np.ascontiguousarray(rows, dtype=np.int32)
    return cast(list[bytes], data.view(np.dtype((np.void, data.itemsize * 9))).ravel().tolist())


@jit(nopython=True, cache=True)
def _pack_effective_u16(genomes, gear_rank, mini_sig):
    """Canonicalize 6 gear ranks and 3 mini signature IDs into packed uint16 rows in one register pass."""
    n = genomes.shape[0]
    out = np.empty((n, 9), dtype=np.uint16)
    for i in range(n):
        g0 = np.uint16(gear_rank[genomes[i, 0]])
        g1 = np.uint16(gear_rank[genomes[i, 1]])
        g2 = np.uint16(gear_rank[genomes[i, 2]])
        g3 = np.uint16(gear_rank[genomes[i, 3]])
        g4 = np.uint16(gear_rank[genomes[i, 4]])
        g5 = np.uint16(gear_rank[genomes[i, 5]])
        # 6-element optimal Bose-Nelson sorting network (12 compare-swaps, zero branches/allocs).
        if g1 < g0:
            g0, g1 = g1, g0
        if g3 < g2:
            g2, g3 = g3, g2
        if g5 < g4:
            g4, g5 = g5, g4
        if g2 < g0:
            g0, g2 = g2, g0
        if g4 < g2:
            g2, g4 = g4, g2
        if g2 < g0:
            g0, g2 = g2, g0
        if g3 < g1:
            g1, g3 = g3, g1
        if g5 < g3:
            g3, g5 = g5, g3
        if g3 < g1:
            g1, g3 = g3, g1
        if g2 < g1:
            g1, g2 = g2, g1
        if g4 < g3:
            g3, g4 = g4, g3
        if g3 < g2:
            g2, g3 = g3, g2
        out[i, 0], out[i, 1], out[i, 2] = g0, g1, g2
        out[i, 3], out[i, 4], out[i, 5] = g3, g4, g5
        m0 = np.uint16(mini_sig[genomes[i, 6]])
        m1 = np.uint16(mini_sig[genomes[i, 7]])
        m2 = np.uint16(mini_sig[genomes[i, 8]])
        if m1 < m0:
            m0, m1 = m1, m0
        if m2 < m1:
            m1, m2 = m2, m1
        if m1 < m0:
            m0, m1 = m1, m0
        out[i, 6], out[i, 7], out[i, 8] = m0, m1, m2
    return out


def effective_keys(genomes: np.ndarray, gear_rank: np.ndarray, mini_sig: np.ndarray) -> list[bytes]:
    """Canonicalize gear names and mini signatures independently for both leaderboards."""
    if genomes.shape[0] == 0:
        return []
    if gear_rank.shape[0] < 65536 and mini_sig.shape[0] < 65536:
        packed = _pack_effective_u16(genomes, gear_rank, mini_sig)
        return cast(list[bytes], packed.view(np.dtype((np.void, 18))).ravel().tolist())
    gear = np.sort(gear_rank[genomes[:, :6]], axis=1)
    minis = np.sort(mini_sig[genomes[:, 6:]], axis=1)
    return genome_keys(np.column_stack((gear, minis)))


def claim_fresh(keys: list[bytes], seen: set[bytes]) -> list[int]:
    """Take the first occurrence of each unseen loadout in submission order."""
    indices = []
    for i, key in enumerate(keys):
        if key not in seen:
            seen.add(key)
            indices.append(i)
    return indices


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
    scores = results[:, 0]
    valid = np.flatnonzero(scores > 0)
    order = valid[np.argsort(-scores[valid], kind="stable")]
    # Include the whole tie at each boundary. Only expand the prefix when duplicates cost a place.
    ranked = -scores[order]
    kept: dict[bytes, int] = {}
    start, size = 0, limit
    while start < len(order) and len(kept) < limit:
        boundary = ranked[min(start + size, len(order)) - 1]
        stop = int(ranked.searchsorted(boundary, side="right"))
        batch = order[start:stop]
        for key, idx in zip(effective_keys(genomes[batch], gear_rank, mini_sig), batch.tolist(), strict=True):
            kept.setdefault(key, idx)
        start, size = stop, 2 * size

    unique = np.fromiter(kept.values(), dtype=np.intp)
    rank = np.lexsort((*genomes[unique, ::-1].T, scores[unique]))
    pick = unique[rank[::-1][:limit]]
    sg, sr, sb = genomes[pick], results[pick], base_stats[pick]
    return LoadoutSelection(int(sr[0, 0]), sg[0], sr[0], sr[:, 0], sg, sr, sb)
