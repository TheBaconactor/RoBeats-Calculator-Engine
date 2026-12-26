"""Index the two halves of a partial build by the stat remainders ++ gems cannot change.

For each choice of zero to three ranked minis, join only complementary triples. Empty slots
supply neither stats nor gem capacity. Suffix bitsets recover actual mini levels for a fit.
With N choices per slot the join takes O(N^3 + K) per rank choice for K bucket matches
(up to N^6), with O(N^3) index space. The search stops at its work or exact-fit limit.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations, product

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.data.game_export import Catalog
from gear_optimizer.gamedata import ASCENSION_LEVEL, ASCENSION_PERFECT_POINTS, MINI_FIRST_CAP, MINI_LEVEL_STEP, MINI_RANKS, ascension_element_bonus, mini_level_cap, mini_level_scale
from gear_optimizer.rules import GEM_BUDGET

from .loadouts import GEAR_SLOTS, PRIMARY, SECONDARY, LoadoutSpace, holds_bit

_LEVELS = mini_level_cap(MINI_RANKS)
_ASCENSIONS = ASCENSION_LEVEL + 1
_ASCENSION_POINTS = ASCENSION_PERFECT_POINTS // ASCENSION_LEVEL
_SOCKETS = GEM_BUDGET // len(GEAR_SLOTS)
_SUM_WORDS = 48  # level sums of three minis' elements fit 3,072 points
# Shortlists (minis, gear items per slot, from the weakest up), widest last, and the exact fits a pass weighs.
_WIDTHS = ((8, 3, 0), (16, 6, 0), (16, 6, 1))
_FITS = 16
# A guess as a row of ints: 6 gear rows (-1 a slot left empty), 3 mini rows, their ranks, levels and ascensions, the 5 stat gem
# counts (Perfect Points, CM, FM, FT, FF), the element gem count, its gem row and the TeamBuff row.
_MINIS, _RANKS, _LEVEL, _ASCENSION, _GEMS = 6, 9, 12, 15, 18
_ELEMENT_GEMS, _ELEMENT_ROW, _FIXED = 23, 24, 25
_WIDTH = 26
GEAR, MINIS, RANKS, LEVELS, ASCENSIONS = slice(0, _MINIS), slice(_MINIS, _RANKS), slice(_RANKS, _LEVEL), slice(_LEVEL, _ASCENSION), slice(_ASCENSION, _GEMS)
GEMS, ELEMENT_GEMS, ELEMENT_ROW, FIXED = slice(_GEMS, _ELEMENT_GEMS), _ELEMENT_GEMS, _ELEMENT_ROW, _FIXED


@dataclass(frozen=True, slots=True, eq=False)
class PartialSpace:
    """Per-song gear joins, mini stats by rank, element contributions by level and ascension, buffs and gems."""

    joins: tuple[tuple[np.ndarray, ...], ...]
    names: tuple[str, ...]
    mini_names: tuple[str, ...]
    mini_perf: np.ndarray
    mini_elements: np.ndarray
    mini_ascension: np.ndarray
    fixed: np.ndarray
    gems: np.ndarray


def _join(space: LoadoutSpace, width: tuple[int, int, int]) -> tuple:
    count, size, weakest = width
    # Triple columns: five stats, weighted color, socket count, then the three catalog indices.
    slots = []
    for start, end in zip(space.starts[:6], space.starts[1:7]):
        choices = range(start, end)
        slots.append([*(choices[::-1] if weakest else choices)[:size], -1])

    def triples(group):
        ids = np.asarray(list(product(*group)), dtype=np.int64)
        stats = np.where((ids >= 0)[:, :, None], space.items[ids], 0).sum(axis=1)
        stats[:, PRIMARY] = 2 * stats[:, PRIMARY] + stats[:, SECONDARY]
        stats[:, SECONDARY] = (ids >= 0).sum(axis=1) * _SOCKETS
        return np.column_stack((stats, ids))

    left, right = triples(slots[:3]), triples(slots[3:])
    gains = space.gems.diagonal()[1:5]
    keys = np.ravel_multi_index(tuple((right[:, 1:5] % gains).T), tuple(gains))
    starts = np.r_[0, np.bincount(keys, minlength=int(gains.prod())).cumsum()]
    pool = range(len(space.names) - space.starts[6])
    pool = (pool[::-1] if weakest else pool)[:count]
    minis = [(*ids, *([-1] * (3 - n)), n) for n in range(3, -1, -1) for ids in combinations(pool, n)]
    return left, right[keys.argsort(kind="stable")], starts, np.asarray(minis, dtype=np.int64)


def partial_space(catalog: Catalog, space: LoadoutSpace, fixed_rows: np.ndarray, song_name: str) -> PartialSpace:
    gear_end = int(space.starts[len(GEAR_SLOTS)])
    mini_names = space.names[gear_end:]
    primary, secondary = space.primary, space.secondary

    perf = np.zeros((len(mini_names), 4), dtype=np.int64)
    elements = np.zeros((len(mini_names), _LEVELS + 1), dtype=np.int64)
    ascension = np.zeros((len(mini_names), _ASCENSIONS), dtype=np.int64)
    for m, name in enumerate(mini_names):
        mini = catalog.minis[name]
        perf[m] = [mini.stats[stat] for stat in ("Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate")]
        first, second = mini.level1_elements.get(primary, 0), mini.level1_elements.get(secondary, 0)
        for level in range(1, _LEVELS + 1):
            line = mini_level_scale(level)
            elements[m, level] = 2 * int(first * line) + int(second * line)
        if song_name in mini.song_targets:
            for a in range(_ASCENSIONS):
                bonus = ascension_element_bonus(mini, primary, secondary, a)
                ascension[m, a] = 2 * bonus.get(primary, 0) + bonus.get(secondary, 0)
    return PartialSpace(tuple(_join(space, width) for width in _WIDTHS), space.names, mini_names, perf, elements, ascension, fixed_rows, space.gems)


@jit(nopython=True, cache=True)
def _level_sums(elements, minis, caps, bits):
    """Row m holds all element totals attainable with minis m onward, including the empty suffix."""
    n = len(minis)
    bits[:] = 0
    bits[n, 0] = 1
    for m in range(n - 1, -1, -1):
        for level in range(1, caps[m] + 1):
            value = elements[minis[m], level]
            whole, part = value >> 6, value & 63
            for w in range(_SUM_WORDS - whole):
                word = bits[m + 1, w]
                if word:
                    bits[m, w + whole] |= word << np.uint64(part)
                    if part and w + whole + 1 < _SUM_WORDS:
                        bits[m, w + whole + 1] |= word >> np.uint64(64 - part)


@jit(nopython=True, cache=True)
def _settled(target, sums, remaining, gems, fixed, bonuses, group, out):
    """Settle the matched gear's remaining points and color with ascension, gem slots and levels."""
    gains, colors = gems
    minis, ranks, caps, bits, elements, levels, ascensions = group
    best = -1.0
    slots = sums[6]
    color = sums[5]
    for d in range(1, 5):
        deficit = remaining[d - 1] - sums[d]
        if deficit < 0:
            return best
        count = deficit // gains[d]
        out[_GEMS + d] = count
        slots -= count
        color += count * colors[d]
    if slots < 0:
        return best
    highest = slots * colors[PRIMARY]
    for m in range(len(minis)):
        highest += elements[minis[m], caps[m]]
    for f in range(len(fixed)):
        points = target[0] - fixed[f, 0] - sums[0]
        if points < 0 or points % _ASCENSION_POINTS:
            continue
        ascended = min(points // _ASCENSION_POINTS, len(minis) * ASCENSION_LEVEL)
        point_gems = (points - ascended * _ASCENSION_POINTS) // gains[0]
        if point_gems > slots:
            continue
        need = target[5] - color - 2 * fixed[f, PRIMARY] - fixed[f, SECONDARY] - point_gems * colors[0]
        for m in range(len(minis)):
            ascensions[m] = min(ASCENSION_LEVEL, max(0, ascended - m * ASCENSION_LEVEL))
            need -= bonuses[minis[m], ascensions[m]]
        if need + point_gems * colors[PRIMARY] > highest:
            continue
        for row in (PRIMARY, SECONDARY):
            if row == SECONDARY and colors[row] == colors[PRIMARY]:
                continue
            for count in range(min(slots - point_gems, need // colors[row]), -1, -1):
                rest = need - count * colors[row]
                if not holds_bit(bits[0], rest):
                    continue
                progress = (sums[6] - slots + point_gems + count) / GEM_BUDGET
                for m in range(len(minis)):
                    for level in range(caps[m], 0, -1):
                        value = elements[minis[m], level]
                        if holds_bit(bits[m + 1], rest - value):
                            levels[m] = level
                            rest -= value
                            progress += level / caps[m] + ranks[m] / MINI_RANKS
                            break
                if progress > best:
                    best = progress
                    out[_GEMS], out[_ELEMENT_GEMS], out[_ELEMENT_ROW], out[_FIXED] = point_gems, count, row, f
                    out[_LEVEL:_LEVEL + len(minis)] = levels[:len(minis)]
                    out[_ASCENSION:_ASCENSION + len(minis)] = ascensions[:len(minis)]
    return best


@jit(nopython=True, cache=True)
def _guess(space, target, join, budget, out):
    perf, elements, bonuses, fixed, gems = space
    left, right, starts, choices = join
    gains = np.array([gems[d, d] for d in range(5)])
    gem_data = gains, 2 * gems[:, PRIMARY] + gems[:, SECONDARY]
    bits = np.empty((4, _SUM_WORDS), dtype=np.uint64)
    ranks, caps = np.empty(3, dtype=np.int64), np.empty(3, dtype=np.int64)
    levels, ascensions = np.empty_like(ranks), np.empty_like(ranks)
    remaining, sums = np.empty(4, dtype=np.int64), np.empty(7, dtype=np.int64)
    trial = np.zeros_like(out)
    buff = (2 * fixed[:, PRIMARY] + fixed[:, SECONDARY]).max()
    best = -1.0
    work = fits = 0
    for choice in choices:
        n = choice[3]
        minis = choice[:n]
        group = minis, ranks, caps, bits, elements, levels, ascensions
        for code in range(MINI_RANKS**n):
            remaining[:] = target[1:5]
            digit = code
            for m in range(n - 1, -1, -1):
                ranks[m] = MINI_RANKS - digit % MINI_RANKS
                digit //= MINI_RANKS
                caps[m] = MINI_FIRST_CAP + MINI_LEVEL_STEP * (ranks[m] - 1)
                for d in range(4):
                    remaining[d] -= perf[minis[m], d] // MINI_RANKS * ranks[m]
            if remaining.min() < 0:
                continue
            # Even the highest levels, buff and ascensions must leave enough gem slots for the missing color.
            color_needed = target[5] - buff
            for m in range(n):
                color_needed -= elements[minis[m], caps[m]] + bonuses[minis[m]].max()
            ready = False
            for a in left:
                work += 1
                if work > budget:
                    return best >= 0, budget
                key = 0
                for d in range(1, 5):
                    delta = remaining[d - 1] - a[d]
                    if delta < 0:
                        break
                    key = key * gains[d] + delta % gains[d]
                else:
                    for j in range(starts[key], starts[key + 1]):
                        if work >= budget:
                            return best >= 0, budget
                        work += 1
                        b = right[j]
                        if a[5] + b[5] + (a[6] + b[6]) * gem_data[1][PRIMARY] < color_needed:
                            continue
                        for d in range(7):
                            sums[d] = a[d] + b[d]
                        if not ready:
                            _level_sums(elements, minis, caps, bits)
                            ready = True
                        progress = _settled(target, sums, remaining, gem_data, fixed, bonuses, group, trial)
                        if progress < 0:
                            continue
                        fits += 1
                        if progress > best:
                            best = progress
                            out[:] = trial
                            out[:3], out[3:6] = a[7:], b[7:]
                            out[_MINIS:_RANKS] = choice[:3]
                            out[_RANKS:_RANKS + n] = ranks[:n]
                        if fits >= _FITS:
                            return True, work
    return best >= 0, work


def guess_set(space: PartialSpace, target: np.ndarray, budget: int) -> tuple[np.ndarray | None, int]:
    """Return a witness for (PP, CM, FM, FT, FF, weighted color) and the number of probes and pairs examined."""
    arrays = space.mini_perf, space.mini_elements, space.mini_ascension, space.fixed, space.gems
    out = np.zeros(_WIDTH, dtype=np.int64)
    used = 0
    for join in space.joins:
        found, work = _guess(arrays, target, join, budget - used, out)
        used += work
        if found:
            return out, used
        if used >= budget:
            break
    return None, used
