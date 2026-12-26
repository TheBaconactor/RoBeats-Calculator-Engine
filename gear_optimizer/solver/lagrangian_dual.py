"""Shared Lagrangian pricing for forward proofs and reverse stat-line lookup.

Base prices are nonnegative. Forward proofs include fixed stats in the intercept. Reverse
targets have already subtracted fixed stats and need signed prices on all five axes.
"""

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT

_BOUND_EPS = 1.0e-5


@jit(nopython=True, cache=True)
def points_conjugate(points, price, lo=0, hi=None):
    best, chosen = -1.0e18, lo
    for stat in range(lo, len(points) if hi is None else hi + 1):
        value = points[stat] - price * stat
        if value > best:
            best, chosen = value, stat
    return best, chosen


@jit(inline="always")
def timing_relief(price, ft, ff):
    return -price[3] * ft - price[4] * ff


@jit(inline="always")
def price_stats(stats, prices, initial=0.0):
    for d in range(5):
        initial += prices[d] * stats[d]
    return initial


@jit(inline="always")
def row_worth(row, prices):
    # Forward rows already contain the weighted color. Reverse rows retain both colors.
    color = row[5] if row.shape[0] == 6 else 2 * row[5] + row[6]
    return price_stats(row, prices, float(color))


EMPTY_MINIS = ((-1.0e18, -1.0e18, -1.0e18), (-1, -1, -1))


@jit(inline="always")
def rank_mini(top, value, index):
    """Insert one mini in descending worth order. Earlier indices win ties."""
    (a, b, c), (i, j, k) = top
    if value > a:
        return (value, a, b), (index, i, j)
    if value > b:
        return (a, value, b), (i, index, j)
    if value > c:
        return (a, b, value), (i, j, index)
    return top


@jit()
def priced_items(space, prices, winner_out=None):
    """Take the first best gear per slot and the first three distinct minis in descending worth."""
    items, starts, _, fixed = space
    total = row_worth(fixed, prices)
    for s in range(6):
        best, chosen = -1.0e18, starts[s]
        for i in range(starts[s], starts[s + 1]):
            v = row_worth(items[i], prices)
            if v > best:
                best, chosen = v, i
        total += best
        if winner_out is not None:
            winner_out[s] = chosen
    top = EMPTY_MINIS
    for i in range(starts[6], starts[7]):
        top = rank_mini(top, row_worth(items[i], prices), i)
    (f1, f2, f3), indices = top
    if winner_out is not None:
        winner_out[6], winner_out[7], winner_out[8] = indices
    return total + (f1 + f2 + f3)


@jit(inline="always")
def selected_stats(space, winners, out):
    """Accumulate the five pre-gem stats without a temporary array for each selection."""
    items, _, _, fixed = space
    for d in range(5):
        value = float(fixed[d])
        for s in range(9):
            value += items[winners[s], d]
        out[d] = value


@jit(inline="always")
def gem_maxima(gems, prices):
    """Best (worth, index) overall, excluding element gems, and excluding both PP and element."""
    all_best = stats = non_pp = (0.0, -1)
    for g in range(len(gems)):
        value = row_worth(gems[g], prices)
        if value > all_best[0]:
            all_best = value, g
        if g < 5 and value > stats[0]:
            stats = value, g
        if 1 <= g < 5 and value > non_pp[0]:
            non_pp = value, g
    return all_best, stats, non_pp


@jit(inline="always")
def add_gems(used, gems, index, count):
    if index >= 0 and count:
        for d in range(5):
            used[d] += count * gems[index, d]


@jit()
def eval_vertex(space, points, pp_box, prices, used_out, winner_out, signed=False):
    gems = space[2]
    min_pp, max_pp = pp_box
    total = priced_items(space, prices, winner_out)
    selected_stats(space, winner_out, used_out)
    (gbest, gchosen), _, _ = gem_maxima(gems, prices)
    total += GEM_BUDGET * gbest
    add_gems(used_out, gems, gchosen, GEM_BUDGET)
    pp_best, pp_stat = points_conjugate(points, prices[0], min_pp, max_pp)
    total += pp_best
    used_out[0] -= pp_stat
    return total if signed else total + _BOUND_EPS


@jit()
def price_schedule(gems, dimensions):
    """Start at the opportunity price of a gem. Halve once per sweep
    until a step across the entire stat axis is worth less than one point.
    Every iterate is a valid bound, including the initial one.
    """
    step = gem_price_caps(gems).max()
    sweeps = int(np.ceil(np.log2(max(1.0, step * MAX_STAT))))
    return 1 + dimensions * sweeps, step, 0.5 ** (1.0 / dimensions)


@jit(nopython=True, cache=True)
def optimize_prices(space, points, pp_box, target_stats, init_prices, steps=None, signed=False):
    cur = init_prices.copy() if signed else np.maximum(init_prices, 0.0)
    best_p = cur.copy()
    best_b = best_v = 1.0e18
    used = np.empty(5, dtype=np.float64)
    winner = np.empty(9, dtype=np.int64)
    if steps is None:
        steps, step, decay = price_schedule(space[2], len(cur))
    else:
        step, decay = 1.0, 0.02 ** (1.0 / steps)
    for _ in range(steps):
        v_tot = eval_vertex(space, points, pp_box, cur, used, winner, signed)
        bound = v_tot
        for d in range(0 if signed else 1, 5):
            bound -= cur[d] * target_stats[d]
            used[d] -= target_stats[d]
        if bound < best_b:
            best_b, best_v = bound, v_tot
            best_p[:] = cur
        norm = np.sqrt(used[0] ** 2 + used[1] ** 2 + used[2] ** 2 + used[3] ** 2 + used[4] ** 2)
        if norm == 0.0:
            break
        for d in range(5):
            nxt = cur[d] - step * used[d] / norm
            cur[d] = nxt if signed or nxt > 0.0 else 0.0
        step *= decay
    return (best_b if signed else best_v), best_p


# Reverse targets already account for fixed stats. Both specializations pass an array to Numba.
NO_FIXED_STATS = np.zeros(6, dtype=np.float64)


@jit(nopython=True, cache=True)
def reverse_intercept(items, starts, gems, points, prices):
    return eval_vertex((items, starts, gems, NO_FIXED_STATS), points, (0, len(points) - 1), prices,
                       np.empty(5), np.empty(9, dtype=np.int64), True)


@jit()
def gem_price_caps(gems: np.ndarray) -> np.ndarray:
    """Price of one stat point in element value forgone by spending a gem on it."""
    worth = gems[:, 5] if gems.shape[1] == 6 else 2 * gems[:, 5] + gems[:, 6]
    return np.maximum(0.0, (float(worth[5:].max()) - worth[:5]) / np.diag(gems)[:5])


def peak_target(cm, fm, ft, ff, values, prices):
    """Choose the timing cell with the highest remaining bound and its tightest price vector."""
    stats = np.column_stack((np.full(ft.shape, cm), np.full(ff.shape, fm), ft, ff))
    bounds = (values - stats @ prices[:, 1:].T).min(axis=1)
    target = np.array([0.0, *stats[bounds.argmax()]])
    return target, prices[np.argmin(values - prices[:, 1:] @ target[1:])]
