"""The released loadouts of one song as a search space: the upper bound of what they reach, and the loadouts themselves.

A target is a final (CM, FM, FT, FF) and base value. Pricing those four stats and Perfect Points relaxes the loadout's
choices apart: each slot takes its item worth most at the prices and every gem the gem worth most, so the sum, less the
target at the same prices, bounds the base value of every loadout that reaches the target (a Lagrangian dual). At its
lowest the bound sits a few points over the true best (stored rows: 2,148 vs 2,144 and 1,935.6 vs 1,935).

The GPU builds packed suffix sums and a root mask of feasible team bonuses for every residue and value.
Each element and Perfect Points choice needs one lookup plus the matching teams. The CPU walks the surviving
openings in order of item shortfall and verifies gem spending and distinct minis within the search budget.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import prod
from typing import NamedTuple

import numpy as np
from numba.cpython.unsafe.numbers import trailing_zeros

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.core.team_buff import TEAM_BUFF_TIER_EFFECTS
from gear_optimizer.data.game_export import Catalog
from gear_optimizer.gamedata import ELEMENTS, Gear, song_minis
from gear_optimizer.rules import (
    ELEMENT_GEM_GAIN,
    GEM_BUDGET,
    MAX_STAT,
    STAT_GEM_ELEMENT_GAIN,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_NORMAL,
)
from gear_optimizer.stats import STAT_GEMS

from .gpu_loadouts import catalog as gpu_catalog

# An item row: stats in PRICED order, then the song's primary and secondary element (a one-color song's in both).
PRICED = ("Perfect Points", "Combo Multiplier", "Fever Multiplier", "Fever Time", "Fever Fill Rate")
PRIMARY, SECONDARY = len(PRICED), len(PRICED) + 1
_ROW = len(PRICED) + 2
GEAR_SLOTS = ("Hat", "Neck", "Face", "Shirt", "Back", "Pants")
# What a selected element gem adds: to the primary, to the secondary, to neither.
_ELEMENT_ROWS = 3
_GEM_ROWS = len(STAT_GEMS) + _ELEMENT_ROWS
_LAST_STEP = 0.02
# Over a bound's float sum: a loadout can sit exactly on the bound, and every test against it keeps that loadout.
BOUND_ROUNDING = 1.0e-6


@dataclass(frozen=True, slots=True, eq=False)
class LoadoutSpace:
    """A song's items: items[starts[s] : starts[s + 1]] per gear slot, then the minis, each sorted by element value.
    gems: what one gem of each kind adds (PRICED's stat gems, then the element gem on each color choice)."""

    items: np.ndarray
    starts: np.ndarray
    names: tuple[str, ...]
    color_cost: np.ndarray  # log rank by color bonus within the slot, equal bonuses share a rank
    gems: np.ndarray
    primary: str
    secondary: str


@dataclass(frozen=True, slots=True)
class FixedStats:
    """A TeamBuff tier on one team color, as the stats every loadout starts from."""

    tier: str
    team_color: str
    row: np.ndarray


def _item_row(stats: Mapping[str, int], primary: str, secondary: str) -> list[int]:
    return [stats[stat] for stat in PRICED] + [stats[primary], stats[secondary]]


def _gem_table(primary: str, secondary: str) -> np.ndarray:
    gems = np.zeros((_GEM_ROWS, _ROW), dtype=np.int64)
    gains = {"Perfect Points": STAT_GEM_GAIN_NORMAL, "Combo Multiplier": STAT_GEM_GAIN_NORMAL}
    for row, stat in enumerate(PRICED):
        element = STAT_GEMS[stat][1]
        gems[row, row] = gains.get(stat, STAT_GEM_GAIN_FEVER)
        gems[row, PRIMARY] = STAT_GEM_ELEMENT_GAIN * (element == primary)
        gems[row, SECONDARY] = STAT_GEM_ELEMENT_GAIN * (element == secondary)
    offset = len(PRICED)
    gems[offset, PRIMARY] = ELEMENT_GEM_GAIN
    gems[offset, SECONDARY] = ELEMENT_GEM_GAIN * (primary == secondary)
    gems[offset + 1, SECONDARY] = ELEMENT_GEM_GAIN
    gems[offset + 1, PRIMARY] = ELEMENT_GEM_GAIN * (primary == secondary)
    return gems


def loadout_space(catalog: Catalog, song_name: str, primary: str, secondary: str) -> LoadoutSpace:
    rows: list[np.ndarray] = []
    names: list[str] = []
    starts = [0]
    ranks = []

    def add(items: Sequence[tuple[str, Mapping[str, int]]]) -> None:
        table = np.asarray([_item_row(stats, primary, secondary) for _name, stats in items], dtype=np.int64)
        value = 2 * table[:, PRIMARY] + table[:, SECONDARY]
        order = np.argsort(-value, kind="stable")
        higher = np.r_[True, np.diff(value[order]) != 0]
        ranks.append(np.maximum.accumulate(higher * np.arange(len(order))))
        rows.append(table[order])
        names.extend(items[index][0] for index in order.tolist())
        starts.append(starts[-1] + len(items))

    gears: Sequence[Gear] = list(catalog.gears.values())
    for slot in GEAR_SLOTS:
        add([(gear.name, gear.stats) for gear in gears if gear.slot == slot])
    add([(mini.name, mini.stats) for mini in song_minis(catalog.minis.values(), song_name, primary, secondary)])
    return LoadoutSpace(
        np.concatenate(rows), np.asarray(starts, dtype=np.int64), tuple(names), np.log1p(np.concatenate(ranks)),
        _gem_table(primary, secondary), primary, secondary,
    )


def fixed_stats(space: LoadoutSpace, tiers: Sequence[str]) -> list[FixedStats]:
    """Each tier on the team colors that differ for this song: the primary, the secondary, any other."""
    other = next(color for color in ELEMENTS if color not in (space.primary, space.secondary))
    out = []
    for tier in tiers:
        effect = TEAM_BUFF_TIER_EFFECTS[tier]
        for color in dict.fromkeys((space.primary, space.secondary, other)):
            row = np.zeros(_ROW, dtype=np.int64)
            row[0] = effect["PP"]
            row[PRIMARY] = effect["Elem"] * (color == space.primary)
            row[SECONDARY] = effect["Elem"] * (color == space.secondary)
            out.append(FixedStats(tier, color, row))
    return out


@jit(nopython=True, cache=True)
def _row_value(row, prices):
    return float(2 * row[5] + row[6]) + prices[0] * row[0] + prices[1] * row[1] + prices[2] * row[2] + prices[3] * row[3] + prices[4] * row[4]


@jit(nopython=True, cache=True)
def relaxed_best(items, starts, gems, prices, used):
    """The best of each choice at these prices, every choice alone: its value, and into `used` the stats it spends."""
    used[:] = 0.0
    total = 0.0
    mini_slot = starts.shape[0] - 2
    for slot in range(mini_slot):
        best, chosen = -1.0e18, -1
        for i in range(starts[slot], starts[slot + 1]):
            value = _row_value(items[i], prices)
            if value > best:
                best, chosen = value, i
        total += best
        used += items[chosen, :5]
    first = second = third = -1.0e18
    first_i = second_i = third_i = -1
    for i in range(starts[mini_slot], starts[mini_slot + 1]):
        value = _row_value(items[i], prices)
        if value > first:
            third, third_i, second, second_i = second, second_i, first, first_i
            first, first_i = value, i
        elif value > second:
            third, third_i = second, second_i
            second, second_i = value, i
        elif value > third:
            third, third_i = value, i
    total += first + second + third
    used += items[first_i, :5] + items[second_i, :5] + items[third_i, :5]
    best, chosen = 0.0, -1
    for g in range(gems.shape[0]):
        value = _row_value(gems[g], prices)
        if value > best:
            best, chosen = value, g
    total += GEM_BUDGET * best
    if chosen >= 0:
        used += GEM_BUDGET * gems[chosen, :5]
    return total


@jit(nopython=True, cache=True)
def points_conjugate(points, price):
    """The most Perfect Points' points exceed price x the stat, and the stat there."""
    best, chosen = -1.0e18, 0
    for stat in range(points.shape[0]):
        value = points[stat] - price * stat
        if value > best:
            best, chosen = value, stat
    return best, chosen


@jit(nopython=True, cache=True)
def _price_bound(items, starts, gems, points, target, prices, used):
    """The bound at these prices on the base value of a target (place 0: minus the fixed Perfect Points; 1..4: CM, FM,
    FT, FF), before the fixed elements; `used` gets its subgradient."""
    conjugate, stat = points_conjugate(points, prices[0])
    value = relaxed_best(items, starts, gems, prices, used) + conjugate
    used[0] -= stat
    for d in range(5):
        value -= prices[d] * target[d]
        used[d] -= target[d]
    return value


@jit(nopython=True, cache=True)
def lowest_bound(items, starts, gems, points, target, prices, steps):
    """The lowest bound subgradient steps find from these prices (changed in place to the best found), and it."""
    best = 1.0e18
    best_prices = prices.copy()
    current = prices.copy()
    used = np.zeros(5)
    step = 1.0
    decay = _LAST_STEP ** (1.0 / steps)
    for _ in range(steps):
        value = _price_bound(items, starts, gems, points, target, current, used)
        if value < best:
            best = value
            best_prices[:] = current
        norm = np.sqrt(np.sum(used * used))
        if norm < 1.0e-9:
            break
        current -= step * used / norm
        step *= decay
    prices[:] = best_prices
    return best


class ValueTables(NamedTuple):
    """What a loadout's items are worth once its gems are accounted, per choice of element gem.

    A gem bought for a stat is an element gem not bought, so at a target's final stats the element value of the whole
    loadout is linear in its items: 2 x primary + secondary + each stat x what a point of it saves, in halves. Exact
    loadouts are then a subset sum over the slots, carried per residue of the five stats modulo their gem gains (only a
    matching residue leaves whole gems): layers[e, k, r] holds, as a bit set, the sums of levels k.. (the gear slots, then
    three minis) at residue r."""

    element_rows: np.ndarray
    values: np.ndarray  # per element row and item, its value in halves over its slot's lowest
    floors: np.ndarray  # per element row, minimum item and team value plus the all-element gem budget
    layers: np.ndarray
    prices: np.ndarray  # per element row, in halves per point, PRICED's five
    previous: np.ndarray  # residue after removing one item
    teams: np.ndarray  # root TeamBuff choices by residue and value
    lows: np.ndarray  # per level and stat, the least levels k.. add
    highs: np.ndarray
    shifts: np.ndarray  # fixed team contribution over the minimum for each element row

_GAINS = (STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_FEVER)
_RESIDUES = prod(_GAINS)


@jit(nopython=True, cache=True)
def _residue(stats):
    """A row's five stats modulo their gem gains, as one number."""
    residue = 0
    for d in range(5):
        residue = residue * _GAINS[d] + stats[d] % _GAINS[d]
    return residue


_DIGITS = np.array(np.unravel_index(np.arange(_RESIDUES), _GAINS))


def _previous(rows: np.ndarray) -> np.ndarray:
    """Subtract each item's five stat digits independently, wrapping at the corresponding gem gain."""
    return np.ravel_multi_index(_DIGITS[:, :, None] - rows[:, :5].T[:, None, :], _GAINS, mode="wrap").astype(np.int32)


def value_tables(space: LoadoutSpace, fixed: np.ndarray) -> ValueTables:
    worth = 2 * space.gems[:, PRIMARY] + space.gems[:, SECONDARY]
    element_rows = np.asarray(list(dict.fromkeys((PRIMARY, SECONDARY if space.primary != space.secondary else PRIMARY, SECONDARY + 1))))
    prices = np.asarray([[2 * (worth[row] - worth[d]) // space.gems[d, d] for d in range(len(PRICED))] for row in element_rows])
    items, starts = space.items, space.starts
    raw = (2 * (2 * items[:, PRIMARY] + items[:, SECONDARY]))[None, :] + prices @ items[:, : len(PRICED)].T
    slots = len(starts) - 1
    level_slots = [*range(slots), slots - 1, slots - 1]
    lows = np.zeros((len(level_slots) + 1, len(PRICED)), dtype=np.int64)
    highs = lows.copy()
    values = raw.copy()
    floors = np.zeros(len(element_rows), dtype=np.int64)
    tops = np.zeros(len(element_rows), dtype=np.int64)
    for level in range(len(level_slots) - 1, -1, -1):
        span = slice(starts[level_slots[level]], starts[level_slots[level] + 1])
        lows[level] = lows[level + 1] + items[span, : len(PRICED)].min(axis=0)
        highs[level] = highs[level + 1] + items[span, : len(PRICED)].max(axis=0)
        lowest = raw[:, span].min(axis=1)
        values[:, span] = raw[:, span] - lowest[:, None]
        floors += lowest
        tops += values[:, span].max(axis=1)
    previous = _previous(items)
    # An opening's fixed stats translate the root in both the sum and the residue.
    shift = prices @ fixed[:, :5].T + 2 * (2 * fixed[:, PRIMARY] + fixed[:, SECONDARY])
    minimum = shift.min(axis=1)
    floors += minimum + 2 * GEM_BUDGET * worth[element_rows]
    shift -= minimum[:, None]
    offsets = np.empty((*shift.shape, _RESIDUES + 1), np.int32)
    offsets[:, :, 0] = shift
    offsets[:, :, 1:] = _previous(fixed).T
    layers, teams = gpu_catalog(values, starts, previous, offsets, int(tops.max()) // 64 + 1)
    return ValueTables(element_rows, values, floors, layers, prices, previous, teams, lows, highs, shift)


@jit(nopython=True, cache=True)
def holds_bit(words, value):
    """Whether a bit set (64-bit words) holds a value."""
    return value >= 0 and (value >> 6) < words.shape[0] and bool((words[value >> 6] >> np.uint64(value & 63)) & np.uint64(1))


@jit(nopython=True, cache=True)
def shortfalls(items, starts, prices, fixed, points):
    """What each item gives up at these prices against the bound (its slot's best, for a mini the third best), and the
    items of each slot in that order."""
    short = np.empty(items.shape[0])
    order = np.empty(items.shape[0], dtype=np.int64)
    for slot in range(starts.shape[0] - 1):
        first = starts[slot]
        values = np.empty(starts[slot + 1] - first)
        for i in range(values.shape[0]):
            values[i] = _row_value(items[first + i], prices)
        ranked = np.sort(values)
        reference = ranked[ranked.shape[0] - (3 if slot == starts.shape[0] - 2 else 1)]
        short[first : starts[slot + 1]] = np.maximum(reference - values, 0.0)
        order[first : starts[slot + 1]] = first + np.argsort(-values)
    return short, order, _gift(fixed, prices[0]), points_conjugate(points, prices[0])[0]


_SHORT_EPS = 1.0e-4  # Rounding slack for float32 shortfall lower bounds.


@jit(nopython=True, cache=True)
def _build_shortfall_bounds(values, starts, previous, short, min_val, min_res):
    """Per-level admissible lower bounds on remaining item shortfall by sum value (min_val) and by gem residue (min_res)."""
    levels, max_val, mini_slot = min_res.shape[0] - 1, min_val.shape[2], starts.shape[0] - 2
    inf = np.float32(1.0e30)
    min_res[:], min_val[:] = inf, inf
    min_res[levels, 0] = np.float32(0.0)
    best_r, rep_item = np.empty(_RESIDUES, dtype=np.float32), np.empty(_RESIDUES, dtype=np.int64)
    for lv in range(levels - 1, -1, -1):
        sl = min(lv, mini_slot)
        best_r[:], rep_item[:] = inf, -1
        for i in range(starts[sl], starts[sl + 1]):
            r0, si = previous[0, i], np.float32(short[i])
            if si < best_r[r0]:
                best_r[r0], rep_item[r0] = si, i
        for r0 in range(_RESIDUES):
            i = rep_item[r0]
            if i >= 0:
                si = best_r[r0]
                for r in range(_RESIDUES):
                    min_res[lv, r] = min(min_res[lv, r], min_res[lv + 1, previous[r, i]] + si)
    best_v, seen_v = np.empty(max_val, dtype=np.float32), np.empty(max_val, dtype=np.int64)
    for e in range(values.shape[0]):
        ve = values[e]
        min_val[e, levels, 0] = np.float32(0.0)
        v_hi = 0
        for lv in range(levels - 1, -1, -1):
            sl = min(lv, mini_slot)
            best_v[:], n_uniq = inf, 0
            for i in range(starts[sl], starts[sl + 1]):
                vi, si = ve[i], np.float32(short[i])
                if best_v[vi] >= inf:
                    seen_v[n_uniq] = vi
                    n_uniq += 1
                best_v[vi] = min(best_v[vi], si)
            next_hi = 0
            for u in range(n_uniq):
                vi = seen_v[u]
                si = best_v[vi]
                next_hi = max(next_hi, min(v_hi + vi, max_val - 1))
                for v in range(min(v_hi + 1, max_val - vi)):
                    min_val[e, lv, v + vi] = min(min_val[e, lv, v + vi], min_val[e, lv + 1, v] + si)
            v_hi = next_hi


@jit(nopython=True, cache=True)
def _walk_exact(space, arrays, query, scratch, found, budget):
    """The loadouts of one opening whose items give up more than `least` and at most `most`, into found (rows: 9 item
    indices, 7 gem values); returns (rows, items tried, whether the walk reached its end: found full or the budget spent ends
    it early). query: (final stats, fixed row, value left, shortfalls and their item order, least, most). A walk never enters a
    sum the layers do not hold, prunes by admissible suffix shortfall bounds, and keeps every stat within gem capacity."""
    items, starts, gems = space
    values, previous, layers, lows, highs, element_row, min_val, min_res = arrays
    target, fixed, value, short, order, least, most = query
    positions, partial, left, mods, given, chosen = scratch
    levels = layers.shape[0] - 1
    mini_level = starts.shape[0] - 2
    partial[0] = target - fixed[:5]
    left[0] = value
    mods[0] = _residue(partial[0])
    given[0] = 0.0
    positions[0] = starts[0]
    most_eps = most + _SHORT_EPS
    if value < 0 or value >= min_val.shape[1] or min_val[0, value] > most_eps or min_res[0, mods[0]] > most_eps:
        return 0, 0, True
    tried = written = depth = 0
    while True:
        if depth == levels:
            if given[depth] > least:
                if written == found.shape[0]:
                    return written, tried, False
                row = found[written]
                row[:levels] = chosen
                spent = 0
                for d in range(5):
                    row[levels + d] = partial[depth, d] // gems[d, d]
                    spent += row[levels + d]
                row[levels + 5] = GEM_BUDGET - spent
                row[levels + 6] = element_row
                written += 1
            depth -= 1
            continue
        end = starts[min(depth, mini_level) + 1]
        remaining, residue, cost = left[depth], mods[depth], given[depth]
        child = depth + 1
        for at in range(positions[depth], end):
            i = order[at]
            nc = cost + short[i]
            if nc > most:
                break
            tried += 1
            if tried > budget:
                return written, tried, False
            rest = remaining - values[i]
            if rest < 0:
                continue
            after = previous[residue, i]
            if not (layers[child, after, rest >> 6] >> np.uint64(rest & 63)) & np.uint64(1):
                continue
            if nc + min_val[child, rest] > most_eps or nc + min_res[child, after] > most_eps:
                continue
            need = 0
            for d in range(5):
                room = partial[depth, d] - items[i, d]
                if room < lows[child, d]:
                    need = GEM_BUDGET + 1
                    break
                partial[child, d] = room
                extra = room - highs[child, d]
                if extra > 0:
                    need += (extra + _GAINS[d] - 1) // _GAINS[d]
            if need > GEM_BUDGET:
                continue
            positions[depth], chosen[depth] = at + 1, i
            left[child], mods[child], given[child] = rest, after, nc
            positions[child] = starts[child] if child <= mini_level else at + 1
            depth = child
            break
        if depth != child:
            if not depth:
                return written, tried, True
            depth -= 1


@jit(nopython=True, cache=True)
def _gift(fixed, price):
    """The most a TeamBuff gives at this Perfect Points price."""
    best = -1.0e18
    for f in range(fixed.shape[0]):
        best = max(best, 2.0 * fixed[f, 5] + fixed[f, 6] + price * fixed[f, 0])
    return best


@jit(nopython=True, cache=True)
def lowest_at(space, fixed, points, stats, prices, steps):
    """The lowest bound subgradient steps find on the base value at final stats (CM, FM, FT, FF at places 1..4), from these
    prices (changed in place to the best found), over every TeamBuff."""
    items, starts, gems = space
    top = np.max(fixed[:, 0])
    stats[0] = -top
    bound = lowest_bound(items, starts, gems, points, stats, prices, steps)
    return bound + _gift(fixed, prices[0]) - prices[0] * top + BOUND_ROUNDING


@jit(nopython=True, cache=True)
def _search_scratch(levels, capacity, n_fixed):
    """Reusable buffers for target openings, O(H + F) team scatter, and _walk_exact's stack."""
    return (
        np.zeros(5, dtype=np.int64),
        np.empty((capacity, 4), dtype=np.int64), np.empty(capacity),
        np.empty((capacity, 4), dtype=np.int64), np.empty(capacity),
        np.empty(n_fixed, dtype=np.int64),
        (
            np.empty(levels + 1, dtype=np.int64), np.empty((levels + 1, 5), dtype=np.int64), np.empty(levels + 1, dtype=np.int64),
            np.empty(levels + 1, dtype=np.int64), np.empty(levels + 1), np.empty(levels, dtype=np.int64),
        ),
    )


@jit(nopython=True, cache=True)
def _scatter_by_team(saved_ints, saved_rooms, seg_start, seg_end, n_fixed, counts, tmp_ints, tmp_rooms):
    """Reorder one element segment from (stat, f) to (f, stat) in O(H + F) using a counting bucket scatter."""
    for f in range(n_fixed):
        counts[f] = 0
    for k in range(seg_start, seg_end):
        counts[saved_ints[k, 1]] += 1
    at = seg_start
    for f in range(n_fixed):
        c = counts[f]
        counts[f] = at
        at += c
    for k in range(seg_start, seg_end):
        dst = counts[saved_ints[k, 1]]
        counts[saved_ints[k, 1]] = dst + 1
        tmp_ints[dst, 0], tmp_ints[dst, 1], tmp_ints[dst, 2], tmp_ints[dst, 3] = saved_ints[k, 0], saved_ints[k, 1], saved_ints[k, 2], saved_ints[k, 3]
        tmp_rooms[dst] = saved_rooms[k]
    for k in range(seg_start, seg_end):
        saved_ints[k, 0], saved_ints[k, 1], saved_ints[k, 2], saved_ints[k, 3] = tmp_ints[k, 0], tmp_ints[k, 1], tmp_ints[k, 2], tmp_ints[k, 3]
        saved_rooms[k] = tmp_rooms[k]


@jit()
def _target_loadouts(space, tables, fixed, points, vertices, query, scratch, found):
    """Walk the feasible openings in widening bands of item shortfall. An infinite first band
    searches all openings in order. A truncated walk spends the rest of the target budget."""
    element_rows, values, floors, layers, table_prices, previous, teams, lows, highs, shifts = tables
    vertex_values, vertex_prices, shortfalls_by_vertex, orders, gifts, maxima, min_vals, min_ress, built = vertices
    target, step, allowed = query
    final, saved_ints, saved_rooms, tmp_ints, tmp_rooms, counts, walk = scratch
    v = target[6]
    if not built[v]:
        _build_shortfall_bounds(values, space[1], previous, shortfalls_by_vertex[v], min_vals[v], min_ress[v])
        built[v] = 1
    mv_v, mr_v = min_vals[v], min_ress[v]
    max_val = mv_v.shape[2]
    base = target[5]
    prices = vertex_prices[v]
    bound = vertex_values[v]
    for d in range(1, 5):
        final[d] = target[d]
        bound -= prices[d] * target[d]
    first_stat, last_stat = (0, points.shape[0] - 1) if target[7] < 0 else (target[7], target[7])
    gift, best_points = gifts[v], maxima[v]
    n_open = 0
    reach = -1.0
    for e in range(len(element_rows)):
        seg_start = n_open
        start = 2 * base - floors[e]
        for d in range(1, 5):
            start += table_prices[e, d] * final[d]
        for stat in range(first_stat, last_stat + 1):
            final[0] = stat
            value = start + table_prices[e, 0] * stat - 2 * int(points[stat])
            if 0 <= value < teams.shape[2]:
                mask = teams[e, _residue(final), value]
                while mask:
                    f = np.int64(trailing_zeros(mask))
                    mask &= mask - np.uint32(1)
                    slack = bound - gift + 2.0 * fixed[f, 5] + fixed[f, 6] + prices[0] * fixed[f, 0] - base
                    room = slack - best_points + points[stat] - prices[0] * stat
                    val_o = value - shifts[e, f]
                    if slack >= 0 and room >= 0 and val_o < max_val and mv_v[e, 0, val_o] <= room + _SHORT_EPS:
                        saved_ints[n_open, 0], saved_ints[n_open, 1] = e, f
                        saved_ints[n_open, 2], saved_ints[n_open, 3] = stat, val_o
                        saved_rooms[n_open] = room
                        reach = max(reach, room)
                        n_open += 1
        if first_stat != last_stat and n_open > seg_start:
            _scatter_by_team(saved_ints, saved_rooms, seg_start, n_open, len(fixed), counts, tmp_ints, tmp_rooms)
    if not n_open:
        return 0, 0, False
    short, order = shortfalls_by_vertex[v], orders[v]
    least, most = -1.0, step
    written = tried = 0
    while True:
        for idx in range(n_open):
            room = saved_rooms[idx]
            if room <= least:
                continue
            e, f, stat, value = saved_ints[idx, 0], saved_ints[idx, 1], saved_ints[idx, 2], saved_ints[idx, 3]
            arrays = values[e], previous, layers[e], lows, highs, element_rows[e], mv_v[e], mr_v
            final[0] = stat
            bounds = final, fixed[f], value, short, order, least, min(room, most)
            rows, used, done = _walk_exact(space, arrays, bounds, walk, found[written:], allowed - tried)
            found[written : written + rows, 17] = f
            written += rows
            if not done:
                return written, allowed + 1, True
            tried += used
        if most >= reach or written == len(found):
            return written, tried, True
        least, most = most, most * 2.0


@jit()
def search_targets(space, tables, fixed, points, vertices, query, found):
    """Search targets in order until the item budget or the number of lines with sets is exhausted.
    Each result holds nine items, seven gem values, the target index and the fixed row."""
    targets, power, budget, per_target, setup, per_line, step = query
    capacity = len(tables[0]) * len(fixed) * (len(points) if power < 0 else 1)
    scratch = _search_scratch(tables[3].shape[1] - 1, capacity, len(fixed))
    minimum_pp = tables[7][0, 0] + fixed[:, 0].min()
    work = written = held = 0
    complete = True
    for t, target in enumerate(targets):
        if held * per_line >= len(found) or work > budget:
            return written, t, False
        # A full build has a minimum Perfect Points total even before gems.
        if power >= 0 and (target[7] < minimum_pp or 5 * (target[7] + target[1:5].sum()) + 2 * (target[5] - int(points[target[7]])) != power):
            continue
        batch = found[written : written + per_line]
        rows, tried, opened = _target_loadouts(space, tables, fixed, points, vertices, (target, step, per_target), scratch, batch)
        batch[:rows, 16] = t
        written += rows
        complete = complete and tried <= per_target
        work += setup * opened + tried
        held += rows > 0
    return written, len(targets), complete


@jit(nopython=True, cache=True)
def _plain_score(stats, line_shape, combo, fever, points):
    """About a stat row's all-Perfect score at chart time: its base value x the bound shape of its cell's timeline."""
    cell = min(max(stats[3], 0), MAX_STAT) * (MAX_STAT + 1) + min(max(stats[4], 0), MAX_STAT)
    a, e, f, g = line_shape[cell, 0], line_shape[cell, 1], line_shape[cell, 2], line_shape[cell, 3]
    cm, fm = min(max(stats[1], 0), MAX_STAT), min(max(stats[2], 0), MAX_STAT)
    base = float(2 * stats[5] + stats[6]) + points[min(max(stats[0], 0), MAX_STAT)]
    return base * (combo[cm] * (a * fever[fm] + e) + f * fever[fm] + g)


@jit(nopython=True, cache=True)
def _gem_gap(stats, gems, held, element_row, trial, tables):
    """The share of a stat row's plain score the best move of one gem would add: a gem of a kind it holds (held[kind] > 0) to
    any stat or to its element row. tables: (per cell the (A, E, F, G) of its chart-time timeline, combo, fever, points per
    Perfect Points stat); trial: a row to work in."""
    line_shape, combo, fever, points = tables
    plain = _plain_score(stats, line_shape, combo, fever, points)
    best = plain
    for kind in range(gems.shape[0]):
        if held[kind] == 0:
            continue
        for other in range(gems.shape[0]):
            if other != kind and (other < 5 or other == element_row):
                for d in range(7):
                    trial[d] = stats[d] - gems[kind, d] + gems[other, d]
                best = max(best, _plain_score(trial, line_shape, combo, fever, points))
    return (best - plain) / plain


@jit(nopython=True, cache=True)
def gem_gaps(found, space, fixed, tables, single_color, gaps, greats):
    """Into gaps, per found loadout, _gem_gap at its own gems: players place their gems, so the set behind a play is one a
    move barely helps; and into greats its Great points. tables: _gem_gap's."""
    items, gems = space
    stats = np.empty(7, dtype=np.int64)
    trial = np.empty(7, dtype=np.int64)
    counts = np.empty(gems.shape[0], dtype=np.int64)
    memo_k1 = np.full(64, -1, dtype=np.int64)
    memo_k2 = np.full(64, -1, dtype=np.int64)
    memo_val = np.empty(64, dtype=np.float64)
    for r in range(found.shape[0]):
        row = found[r]
        stats[:] = fixed[row[17]][:7]
        for level in range(9):
            stats += items[row[level]][:7]
        counts[:] = 0
        counts[:5] = row[9:14]
        counts[row[15]] = row[14]
        held_mask = 0
        for kind in range(gems.shape[0]):
            if counts[kind] != 0:
                stats += counts[kind] * gems[kind][:7]
                held_mask |= 1 << kind
        greats[r] = 2 * stats[5] + 150 if single_color else (4 * stats[5]) // 3 + (2 * stats[6]) // 3 + 150
        k1 = (
            ((stats[0] & 255) << 40)
            | ((stats[1] & 255) << 32)
            | ((stats[2] & 255) << 24)
            | ((stats[3] & 255) << 16)
            | ((stats[4] & 255) << 8)
            | (row[15] & 255)
        )
        k2 = ((2 * stats[5] + stats[6]) << 16) | held_mask
        slot = int(((k1 ^ (k2 * 0x517CC1B727220A95)) >> 58) & 63)
        if memo_k1[slot] == k1 and memo_k2[slot] == k2:
            gaps[r] = memo_val[slot]
        else:
            val = _gem_gap(stats, gems, counts, row[15], trial, tables)
            memo_k1[slot], memo_k2[slot], memo_val[slot] = k1, k2, val
            gaps[r] = val


def time_gem_losses(space: LoadoutSpace, prices: np.ndarray) -> np.ndarray:
    """Per price vector, what a gem that buys Perfect Time gives up against the gem worth most: PerfectTime+ (+1 with +1
    Chill, -1 Perfect Points) and PerfectTime++ (+2 with +3 Chill, -2 Combo Multiplier), EquipmentUpgradesSet1.lua:355-417."""
    time_gems = np.zeros((2, _ROW))
    time_gems[0, 0], time_gems[1, 1] = -1.0, -2.0
    for column, color in ((PRIMARY, space.primary), (SECONDARY, space.secondary)):
        if color == "Chill":
            time_gems[:, column] = (1.0, 3.0)

    def worth(rows: np.ndarray) -> np.ndarray:
        return prices @ rows[:, : len(PRICED)].T + 2.0 * rows[:, PRIMARY] + rows[:, SECONDARY]

    return np.maximum(worth(space.gems.astype(np.float64)).max(axis=1), 0.0) - worth(time_gems).max(axis=1)


def prices_at_gems(space: LoadoutSpace) -> np.ndarray:
    """The prices a stat cannot pass while a gem buys it: what the best element gem gives up for one point of it."""
    element = 2 * space.gems[len(PRICED):, PRIMARY] + space.gems[len(PRICED):, SECONDARY]
    best = float(element.max())
    prices = np.zeros(5)
    for d in range(5):
        prices[d] = max(0.0, (best - float(2 * space.gems[d, PRIMARY] + space.gems[d, SECONDARY])) / float(space.gems[d, d]))
    return prices
