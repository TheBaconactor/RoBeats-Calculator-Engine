"""Project FG eligibility onto four pairs of pre-gem stats and a power interval.

A legal Base witness only gives a necessary condition. Surviving loadouts still
go through exact scoring with their original gear identities and tie order.
"""

from typing import NamedTuple

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT

from .exact_bnb import great_cost
from .gem_search import _shape_value, _surface_shape
from .lagrangian_dual import gem_price_caps, points_conjugate, priced_items

L = MAX_STAT + 1
_PAIRS = ((1, 2), (1, 3), (1, 4), (3, 4))


@jit()
def _base_shapes(base):
    offsets, counts, bf, bn, heads = base
    shapes = np.zeros((L, L, 4))
    for t, f in np.ndindex(MAX_STAT, MAX_STAT):
        if counts[t, f]:
            i = offsets[t, f]
            h = heads[i]
            shapes[t, f] = _surface_shape(bf[i], bn[i], h[0], h[1], h[2], h[3])
    return shapes


@jit()
def _frontier(shapes, curves, prices, rt, rf):
    """Thin the witness search in ascending price order so every retained point is strictly Pareto-undominated."""
    cm, fm = curves
    edges = ((cm.min(), fm.min()), (cm.min(), fm.max()), (cm.max(), fm.min()), (cm.max(), fm.max()))
    cap = (MAX_STAT // 3 + 1) ** 2
    raw = np.empty((cap, 2), np.int64)
    costs = np.empty(cap, np.float64)
    total = 0
    for t in range(rt, MAX_STAT, 3):
        for f in range(rf, MAX_STAT, 3):
            raw[total, 0], raw[total, 1] = t, f
            costs[total] = prices[3] * t + prices[4] * f
            total += 1
    order = np.argsort(costs[:total])
    pts = np.empty((total, 2), np.int64)
    values = np.empty((total, 4), np.float64)
    n = 0
    for idx in order:
        t, f = raw[idx, 0], raw[idx, 1]
        for j, (x, y) in enumerate(edges):
            values[n, j] = _shape_value(shapes[t, f], x, y)
        for i in range(n):
            for j in range(4):
                if values[i, j] < values[n, j]:
                    break
            else:
                break
        else:
            pts[n, 0], pts[n, 1] = t, f
            n += 1
    return pts[:n]


@jit()
def _witness(shapes, curves, prices, key, power, pts):
    combo, fever = curves
    x, ry, rt, rf = key
    t0, f0, y0 = rt, rf, ry + (MAX_STAT // 6) * 3
    power -= prices[0] * x
    for step in range(2):
        old_t, old_f, best = t0, f0, -1e18
        for t, f in pts:
            value = _shape_value(shapes[t, f], combo[x], fever[y0]) * (
                power - prices[1] * y0 - prices[2] * t - prices[3] * f
            )
            if value > best:
                best, t0, f0 = value, t, f
        # The maximizing multiplier depends only on the selected timing pair.
        if step and t0 == old_t and f0 == old_f:
            break
        previous, best = y0, -1e18
        for y in range(ry, MAX_STAT, 3):
            value = _shape_value(shapes[t0, f0], combo[x], fever[y]) * (
                power - prices[1] * y - prices[2] * t0 - prices[3] * f0
            )
            if value > best:
                best, y0 = value, y
        if y0 == previous:
            break
    return y0, t0, f0


class ProjectionGate(NamedTuple):
    limits: np.ndarray
    options: np.ndarray
    spans: np.ndarray
    points: np.ndarray
    intercept: float


EMPTY = ProjectionGate(np.empty((0,) * 4), np.empty((0,) * 6), np.empty((0,) * 6), np.empty(0), 0.0)


@jit()
def _options(cells, shapes, curves, price, power, min_y, min_t, min_f):
    cm, fm = curves
    table = np.zeros((L, 3, 3, 3, 2, 5))
    ready = np.zeros((3, 3), np.bool_)
    max_cm = cells[:, 6].max()
    for t, f in cells[:, :2]:
        rt, rf = t % 3, f % 3
        if ready[rt, rf]:
            continue
        ready[rt, rf] = True
        pts = _frontier(shapes, curves, price, rt, rf)
        for c in range(max_cm + 1):
            for r in range(3):
                for i in range(2):
                    y0, t0, f0 = _witness(shapes, curves, price[1:], (c, r, rt, rf), power[i], pts)
                    # This destination must fit from the pool's minimum pre-fever stats.
                    if max(0, y0 - min_y) + max(0, t0 - min_t) + max(0, f0 - min_f) > 3 * GEM_BUDGET:
                        continue
                    beta = _shape_value(shapes[t0, f0], cm[c], fm[y0]) * 0.99998
                    cost = price[1] * c + price[2] * y0 + price[3] * t0 + price[4] * f0
                    table[c, rt, rf, r, i] = (float(y0), float(t0), float(f0), beta, cost)
    return table


@jit(inline="always")
def _clip(lo, hi, phi, beta, delta, penalty):
    rhs = beta * delta + penalty
    if phi > beta:
        lo = max(lo, rhs / (phi - beta))
    elif phi < beta:
        hi = min(hi, rhs / (phi - beta))
    elif rhs > 0:
        hi = -1.0
    return lo, hi


@jit()
def inverse(shapes, cells, base, curves, rule, price, min_s):
    """Intersect score inequalities in Perfect power. Union the surviving ranges over destinations."""
    eff, great = shapes
    cm, fm = curves
    floor, margin, cost, ceiling = rule
    min_cm, min_y, min_t, min_f = min_s
    need = np.full((len(_PAIRS), L, L), 1e18)
    power = ceiling
    for u, (t, f, _, _, x0, y0, x1, y1) in enumerate(cells):
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                power = min(power, spend + floor / _shape_value(eff[u], cm[x], fm[y]))
    table = _options(cells, base, curves, price, (power, ceiling), min_y, min_t, min_f)
    spans = np.full((L, 3, 3, 6, 4, 2), 1e18)
    spans[..., 1] = -1e18
    escape = np.empty(2)
    # Hoist all O(L) need-interval writes out of the inner (x, y) loop into O(1) per-(c, ry) accumulators.
    ff_hi = np.empty((L, 3), np.float64)
    ff_lo = np.empty((L, 3), np.float64)
    ft_acc = np.empty((L, 3, 4), np.float64)
    fm_hi = np.empty((L, L), np.float64)
    for u, (t, f, mint, minf, x0, y0, x1, y1) in enumerate(cells):
        bs = base[t, f]
        rt, rf = t % 3, f % 3
        c_lo = min_cm
        c_hi = x1
        for c in range(c_lo, c_hi + 1):
            for ry in range(3):
                ff_hi[c, ry] = 1e18
                ff_lo[c, ry] = 1e18
                ft_acc[c, ry, 0] = 1e18
                ft_acc[c, ry, 1] = 1e18
                ft_acc[c, ry, 2] = 1e18
                ft_acc[c, ry, 3] = 1e18
            for y in range(y0, y1 + 1):
                fm_hi[c, y] = 1e18
        # Both timing coordinates must reach the same cell, even if no Base witness fits.
        threshold_tf = 1e18
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                ry = y % 3
                phi = _shape_value(eff[u], cm[x], fm[y]) * 1.00002
                penalty = _shape_value(great[u], cm[x], fm[y]) * cost * 0.99998
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                lo = max(0.0, (floor + penalty - margin) / phi - 0.1)
                hi = ceiling - spend + 0.1
                if hi < lo:
                    continue
                for c in range(x, c_lo - 1, -2):
                    k = (x - c) // 2
                    # A loadout spending k combo gems can refund any prefix of them.
                    # Keep timing fixed, replacing the refund by fever multiplier and element gems.
                    cmc = cm[c]
                    bs_f = (bs[0] * cmc + bs[2]) * 0.99998
                    bs_n = (bs[1] * cmc + bs[3]) * 0.99998
                    for j in range(min(k, (MAX_STAT - 1 - y) // 3) + 1):
                        beta = bs_f * fm[y + 3 * j] + bs_n
                        lo, hi = _clip(lo, hi, phi, beta, 2 * k * price[1] - 3 * j * price[2], penalty - margin)
                        if hi < lo:
                            break
                    if hi < lo:
                        break
                    s_lo = spend + lo
                    threshold_tf = min(threshold_tf, s_lo)
                    witness = table[c, rt, rf, ry]
                    cy = y
                    for i in range(2):
                        yy, _, _, beta, _ = witness[i]
                        if beta > 0 and int(yy) < cy:
                            cy = int(yy)
                    if s_lo < ff_hi[c, ry]:
                        ff_hi[c, ry] = s_lo
                    escape[0] = escape[1] = 1e18
                    # All matching starts up to cy share one proof. Above it, targeting
                    # y itself works for the entire remaining residue class.
                    for raised in range(1 + (y > cy)):
                        pre = y if raised else cy
                        window = spans[c, rt, rf, ry + 3 * raised]
                        window[0, 0] = min(window[0, 0], s_lo)
                        window[0, 1] = max(window[0, 1], spend + hi)
                        low, high = lo, hi
                        for i in range(2):
                            yy, tt, ff, beta, bc = witness[i]
                            lower, upper = lo, hi
                            if beta > 0 and yy >= pre:
                                lower, upper = _clip(lo, hi, phi, beta, spend - bc, penalty - margin)
                            if (
                                beta > 0
                                and yy != pre
                                and max(0, pre - min_y) + max(0, int(tt) - min_t) + max(0, int(ff) - min_f)
                                <= 3 * GEM_BUDGET
                            ):
                                alt = _shape_value(base[int(tt), int(ff)], cmc, fm[pre]) * 0.99998
                                lower, upper = _clip(
                                    lower, upper, phi, alt, spend - bc + (yy - pre) * price[2], penalty - margin
                                )
                            if lower <= upper:
                                escape[i] = min(escape[i], lower)
                                window[i + 1, 0] = min(window[i + 1, 0], spend + lower)
                                window[i + 1, 1] = max(window[i + 1, 1], spend + upper)
                            low, high = max(low, lower), min(high, upper)
                        if low <= high:
                            s_low = spend + low
                            window[3, 0] = min(window[3, 0], s_low)
                            window[3, 1] = max(window[3, 1], spend + high)
                            if raised:
                                if s_low < fm_hi[c, y]:
                                    fm_hi[c, y] = s_low
                            elif s_low < ff_lo[c, ry]:
                                ff_lo[c, ry] = s_low
                    # Accumulate the four witness-mask cases for FT escape in O(1).
                    v0 = s_lo
                    v1 = spend + max(lo, escape[0])
                    v2 = spend + max(lo, escape[1])
                    v3 = spend + max(lo, max(escape[0], escape[1]))
                    if v0 < ft_acc[c, ry, 0]:
                        ft_acc[c, ry, 0] = v0
                    if v1 < ft_acc[c, ry, 1]:
                        ft_acc[c, ry, 1] = v1
                    if v2 < ft_acc[c, ry, 2]:
                        ft_acc[c, ry, 2] = v2
                    if v3 < ft_acc[c, ry, 3]:
                        ft_acc[c, ry, 3] = v3
        # Flush hoisted interval minima once per (c, ry) in O(L^2) total per surface.
        for c in range(c_lo, c_hi + 1):
            for ry in range(3):
                witness = table[c, rt, rf, ry]
                ct, cf, wy = t, f, MAX_STAT
                for i in range(2):
                    yy, tt, ff, beta, _ = witness[i]
                    if beta > 0:
                        wy = min(wy, int(yy))
                        ct = min(ct, int(tt))
                        cf = min(cf, int(ff))
                vh = ff_hi[c, ry]
                if vh < 1e18:
                    for pre in range(f, max(minf - 1, cf), -3):
                        if vh < need[2, c, pre]:
                            need[2, c, pre] = vh
                vl = ff_lo[c, ry]
                if vl < 1e18:
                    for pre in range(cf, minf - 1, -3):
                        if vl < need[2, c, pre]:
                            need[2, c, pre] = vl
                # Suffix minimum along stride-3 FM coordinates above wy.
                y_last = y1 - ((y1 - ry) % 3)
                if y_last >= y0 and y_last > wy:
                    cur = 1e18
                    for stat in range(y_last, wy, -3):
                        if stat >= y0 and fm_hi[c, stat] < cur:
                            cur = fm_hi[c, stat]
                        if cur < need[0, c, stat]:
                            need[0, c, stat] = cur
                # Flush FT escape across (max(mint - 1, ct), t].
                if ft_acc[c, ry, 0] < 1e18:
                    t0, t1 = witness[0, 1], witness[1, 1]
                    for pre in range(t, max(mint - 1, ct), -3):
                        m = (1 if pre <= t0 else 0) + (2 if pre <= t1 else 0)
                        val = ft_acc[c, ry, m]
                        if val < need[1, c, pre]:
                            need[1, c, pre] = val
        for i in range(t, mint - 1, -3):
            for j in range(f, minf - 1, -3):
                need[3, i, j] = min(need[3, i, j], threshold_tf)
    return need, table, spans


@jit(inline="always")
def possible(gate, depth, stats, loss, pp_price):
    limits, options, spans, points, intercept = gate
    pp, c, y, t, f = stats
    if max(c, y, t, f) > MAX_STAT:
        return False
    if loss > limits[3, depth, t, f] + 1e-6:
        return False
    if loss > max(limits[0, depth, c, y], limits[1, depth, c, t], limits[2, depth, c, f]) + 1e-6:
        return False
    if depth < 6:
        return True
    mask = 0
    col = y % 3
    for j in range(2):
        y0, t0, f0, be, _ = options[c, t % 3, f % 3, y % 3, j]
        if be > 0 and y > y0:
            col = y % 3 + 3
        if be > 0 and t <= t0 and f <= f0:
            mask += 1 << j
    # Undo the linear relaxation on PP once the actual loadout is known.
    power = intercept - loss + points[min(MAX_STAT, pp)] - pp_price * pp
    lower, upper = spans[c, t % 3, f % 3, col, mask]
    return lower - 1e-5 <= power <= upper + 1e-5


@jit()
def propagate(need, items, starts, w, top):
    """Write each pair's suffix limits directly into its contiguous block of the final table."""
    limits = np.full((len(_PAIRS), 7, L, L), -1e18)
    for a, (first, second) in enumerate(_PAIRS):
        dp = limits[a]
        dp[6] = top - need[a]
        live_c, live_q = np.nonzero(need[a] < 1e18)
        if not len(live_c):
            continue
        nc, nq = live_c.max() + 1, live_q.max() + 1
        for s in range(5, -1, -1):
            # Equivalent moves share a successor. Keep the smallest loss in this relaxation only.
            moves = {}
            for i in range(starts[s], starts[s + 1]):
                key = (items[i, first], items[i, second])
                if key not in moves or w[i] > moves[key]:
                    moves[key] = w[i]
            best = w[starts[s] : starts[s + 1]].max()
            for (x, y), value in moves.items():
                loss = best - value
                for c in range(nc - x):
                    for q in range(nq - y):
                        dp[s, c, q] = max(dp[s, c, q], dp[s + 1, c + x, q + y] - loss)
    return limits


def build(region, dual, p, curves, tk):
    """Use only interior, unsaturated cells priced at the cost of replacing element gems."""
    eff, great, mm, cells = region
    items, starts, gems, fixed = dual.space
    price = dual.init_prices[0]
    if np.any(items[:, 1:5] < 0) or np.any(fixed[1:5] < 0):
        return EMPTY
    if not len(cells) or not np.array_equal(mm[:, ::2], mm[:, 1::2]):
        return EMPTY
    if not np.array_equal(price[1:], gem_price_caps(gems)[1:]) or np.any(price < 0):
        return EMPTY
    if not np.all(cells[:, :2] >= 0) or not np.all(cells[:, 4:6] >= 0) or cells.max() >= MAX_STAT:
        return EMPTY
    d = {(q[0], q[1]): q for q in cells}
    grid = np.array([d[t, f] for t, _, f, _ in mm])
    points = curves.f64["Perfect Points"]
    pp = points[int(dual.min_s[0]) :]
    margin = p.grid_head_len.flat[0] + p.grid_count_body_fever.flat[0] + p.grid_count_body_normal.flat[0] + 4
    cost = great_cost(pp[0])
    if cost < 0 or np.max(pp[2:] - pp[:-2], initial=0) > gems[5, 5] - gems[0, 5]:
        return EMPTY
    base = (
        p.grid_frontier_offset[0], p.grid_frontier_count[0],
        p.grid_frontier_body_fever_pool[0], p.grid_frontier_body_normal_pool[0],
        p.grid_frontier_head_coeffs_pool[0],
    )
    if not np.all(base[1][mm[:, 0], mm[:, 2]]):
        return EMPTY
    gain = gems[5, 5]
    if np.max(gems[:, 5] + gems[:, :5] @ price) > gain:
        return EMPTY
    conjugate, _ = points_conjugate(points, price[0], int(dual.min_s[0]))
    top = priced_items(dual.space, price) + GEM_BUDGET * gain + conjugate
    w = items[:, 5] + items[:, :5] @ price
    min_s = (int(dual.min_s[1]), int(dual.min_s[2]), int(dual.min_s[3]), int(dual.min_s[4]))
    need, opts, spans = inverse(
        (eff, great), grid, _base_shapes(base),
        (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]),
        (tk, float(margin), float(cost), float(top)), price, min_s,
    )
    return ProjectionGate(propagate(need, items, starts, w, top), opts, spans, points, top - conjugate)
