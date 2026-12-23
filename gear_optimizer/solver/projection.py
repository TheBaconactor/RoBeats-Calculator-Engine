"""Project FG eligibility onto four pairs of pre-gem stats and a power interval.

A legal Base witness only gives a necessary condition. Surviving loadouts still
go through exact scoring with their original gear identities and tie order.
"""

import numpy as np
from gear_optimizer.core.jit_setup import jit
from gear_optimizer.solver.gem_search import _shape_value, _surface_shape
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT
from gear_optimizer.solver.lagrangian_dual import points_conjugate, priced_items

L = MAX_STAT + 1


@jit(nopython=True, cache=True)
def _base_shapes(base):
    offsets, counts, bf, bn, heads = base
    shapes = np.zeros((L, L, 4))
    for t in range(MAX_STAT):
        for f in range(MAX_STAT):
            if counts[t, f]:
                i = offsets[t, f]
                h = heads[i]
                shapes[t, f] = _surface_shape(bf[i], bn[i], h[0], h[1], h[2], h[3])
    return shapes


@jit(nopython=True, cache=True)
def _frontier(shapes, curves, prices, rt, rf):
    """Thin the witness search. A cheaper shape ahead at all four corners wins throughout the rectangle."""
    cm, fm = curves
    edges = ((cm.min(), fm.min()), (cm.min(), fm.max()), (cm.max(), fm.min()), (cm.max(), fm.max()))
    pts = np.empty(((MAX_STAT // 3 + 1) ** 2, 2), np.int64)
    values = np.empty((len(pts), 4))
    n = 0
    for t in range(rt, MAX_STAT, 3):
        for f in range(rf, MAX_STAT, 3):
            for j, (x, y) in enumerate(edges):
                values[n, j] = _shape_value(shapes[t, f], x, y)
            for i in range(n):
                if prices[3] * (t - pts[i, 0]) + prices[4] * (f - pts[i, 1]) < 0:
                    continue
                for j in range(4):
                    if values[i, j] < values[n, j]:
                        break
                else:
                    break
            else:
                pts[n, 0], pts[n, 1] = t, f
                n += 1
    return pts[:n]


@jit(nopython=True, cache=True)
def _witness(shapes, curves, prices, key, power, pts):
    combo, fever = curves
    x, ry, rt, rf = key
    t0, f0, y0 = rt, rf, ry + (MAX_STAT // 6) * 3
    for _ in range(2):
        best = -1e18
        for t, f in pts:
            value = _shape_value(shapes[t, f], combo[x], fever[y0]) * (
                power - prices[0] * x - prices[1] * y0 - prices[2] * t - prices[3] * f
            )
            if value > best:
                best, t0, f0 = value, t, f
        best = -1e18
        for y in range(ry, MAX_STAT, 3):
            value = _shape_value(shapes[t0, f0], combo[x], fever[y]) * (
                power - prices[0] * x - prices[1] * y - prices[2] * t0 - prices[3] * f0
            )
            if value > best:
                best, y0 = value, y
    return y0, t0, f0


EMPTY = (np.empty((0,) * 4), np.empty((0,) * 6), np.empty((0,) * 6), np.empty(0), 0.0)


@jit(nopython=True, cache=True)
def _options(cells, shapes, curves, price, power):
    cm, fm = curves
    table = np.zeros((L, 3, 3, 3, 2, 5))
    ready = np.zeros((3, 3), np.bool_)
    for t, f, _, _, _, _, _, _ in cells:
        rt, rf = t % 3, f % 3
        if ready[rt, rf]:
            continue
        ready[rt, rf] = True
        pts = _frontier(shapes, curves, price, rt, rf)
        for c in range(cells[:, 6].max() + 1):
            for r in range(3):
                for i in range(2):
                    y0, t0, f0 = _witness(shapes, curves, price[1:], (c, r, rt, rf), power[i], pts)
                    # This destination must fit even when all pre-fever stats are zero.
                    if y0 + t0 + f0 > 3 * GEM_BUDGET:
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


@jit(nopython=True, cache=True)
def inverse(shapes, cells, base, curves, rule, price):
    """Intersect score inequalities in Perfect power. Union the surviving ranges over destinations."""
    eff, great = shapes
    cm, fm = curves
    floor, margin, cost, ceiling = rule
    need = np.full((4, L, L), 1e18)
    power = ceiling
    for u in range(len(cells)):
        t, f, _, _, x0, y0, x1, y1 = cells[u]
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                power = min(power, spend + floor / _shape_value(eff[u], cm[x], fm[y]))
    table = _options(cells, base, curves, price, (power, ceiling))
    spans = np.full((L, 3, 3, 6, 4, 2), 1e18)
    spans[:, :, :, :, :, 1] = -1e18
    for u in range(len(cells)):
        t, f, mint, minf, x0, y0, x1, y1 = cells[u]
        bs = base[t, f]
        # Both timing coordinates must reach the same cell, even if no Base witness fits.
        threshold_tf = 1e18
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                phi = _shape_value(eff[u], cm[x], fm[y]) * 1.00002
                penalty = _shape_value(great[u], cm[x], fm[y]) * cost * 0.99998
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                lo = max(0.0, (floor + penalty - margin) / phi - 0.1)
                hi = ceiling - spend + 0.1
                for c in range(x, -1, -2):
                    if hi < lo:
                        break
                    k = (x - c) // 2
                    # A loadout spending k combo gems can refund any prefix of them.
                    # Keep timing fixed, replacing the refund by fever multiplier and element gems.
                    for j in range(min(k, (MAX_STAT - 1 - y) // 3) + 1):
                        beta = _shape_value(bs, cm[c], fm[y + 3 * j]) * 0.99998
                        lo, hi = _clip(lo, hi, phi, beta, 2 * k * price[1] - 3 * j * price[2], penalty - margin)
                        if hi < lo:
                            break
                    if hi < lo:
                        break
                    threshold_tf = min(threshold_tf, spend + lo)
                    witness = table[c, t % 3, f % 3, y % 3]
                    ct, cf, cy = t, f, y
                    for i in range(2):
                        yy, tt, ff, beta, _ = witness[i]
                        if beta > 0:
                            cy, ct, cf = min(cy, int(yy)), min(ct, int(tt)), min(cf, int(ff))
                    # Above the fill cap we only know the refund bound.
                    for pre in range(f, max(minf - 1, cf), -3):
                        need[2, c, pre] = min(need[2, c, pre], spend + lo)
                    esc0, esc1 = 1e18, 1e18
                    # All matching starts up to cy share one proof. Above it, targeting
                    # y itself works for the entire remaining residue class.
                    for raised in range(1 + (y > cy)):
                        pre = y if raised else cy
                        window = spans[c, t % 3, f % 3, y % 3 + 3 * raised]
                        window[0, 0] = min(window[0, 0], spend + lo)
                        window[0, 1] = max(window[0, 1], spend + hi)
                        low, high = lo, hi
                        for i in range(2):
                            yy, tt, ff, beta, bc = witness[i]
                            lower, upper = lo, hi
                            if beta > 0 and yy >= pre:
                                lower, upper = _clip(lo, hi, phi, beta, spend - bc, penalty - margin)
                            if beta > 0 and yy != pre and pre + tt + ff <= 3 * GEM_BUDGET:
                                alt = _shape_value(base[int(tt), int(ff)], cm[c], fm[pre]) * 0.99998
                                lower, upper = _clip(
                                    lower, upper, phi, alt, spend - bc + (yy - pre) * price[2], penalty - margin
                                )
                            if lower <= upper:
                                if i == 0:
                                    esc0 = min(esc0, lower)
                                else:
                                    esc1 = min(esc1, lower)
                                window[i + 1, 0] = min(window[i + 1, 0], spend + lower)
                                window[i + 1, 1] = max(window[i + 1, 1], spend + upper)
                            low, high = max(low, lower), min(high, upper)
                        if low <= high:
                            window[3, 0] = min(window[3, 0], spend + low)
                            window[3, 1] = max(window[3, 1], spend + high)
                            if raised:
                                for start in range(y, cy, -3):
                                    need[0, c, start] = min(need[0, c, start], spend + low)
                            else:
                                for start in range(cf, minf - 1, -3):
                                    need[2, c, start] = min(need[2, c, start], spend + low)
                    # Escaping the time cap can leave one comparison feasible.
                    for pre in range(t, max(mint - 1, ct), -3):
                        threshold = lo
                        if pre <= witness[0, 1]:
                            threshold = max(threshold, esc0)
                        if pre <= witness[1, 1]:
                            threshold = max(threshold, esc1)
                        need[1, c, pre] = min(need[1, c, pre], spend + threshold)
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
    if loss > limits[depth, t, f, 3] + 1e-6:
        return False
    if loss > max(limits[depth, c, y, 0], limits[depth, c, t, 1], limits[depth, c, f, 2]) + 1e-6:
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


@jit(nopython=True, cache=True)
def propagate(need, items, starts, w, axes, top):
    """Maximum prefix loss admitting some completion, indexed by slot and two pre-gem stats."""
    dp = np.full((7, L, L), -1e18)
    dp[6] = top - need
    live_c, live_q = np.nonzero(need < 1e18)
    if not len(live_c):
        return dp
    nc, nq = live_c.max() + 1, live_q.max() + 1
    for s in range(5, -1, -1):
        # Equivalent moves share a successor. Keep the smallest loss in this relaxation only.
        moves = {}
        for i in range(starts[s], starts[s + 1]):
            key = (items[i, axes[0]], items[i, axes[1]])
            if key not in moves or w[i] > moves[key]:
                moves[key] = w[i]
        best = w[starts[s] : starts[s + 1]].max()
        for (x, y), value in moves.items():
            loss = best - value
            for c in range(nc - x):
                for q in range(nq - y):
                    dp[s, c, q] = max(dp[s, c, q], dp[s + 1, c + x, q + y] - loss)
    return dp


def build(region, dual, p, curves, tk):
    """Use only interior, unsaturated cells priced at the cost of replacing element gems."""
    eff, great, mm, cells = region
    items, starts, gems, fixed = dual.space
    price = dual.init_prices[0]
    if np.any(items[:, 1:5] < 0) or np.any(fixed[1:5] < 0):
        return EMPTY
    if not len(cells) or not np.all(mm[:, 0] == mm[:, 1]) or not np.all(mm[:, 2] == mm[:, 3]):
        return EMPTY
    if not np.array_equal(price[1:], (gems[5, 5] - gems[1:5, 5]) / np.diag(gems)[1:5]) or np.any(price < 0):
        return EMPTY
    if not np.all(cells[:, :2] > 0) or not np.all(cells[:, 4:6] > 0) or cells.max() >= MAX_STAT:
        return EMPTY
    d = {(q[0], q[1]): q for q in cells}
    grid = np.array([d[t, f] for t, _, f, _ in mm])
    points = curves.f64["Perfect Points"]
    pp = points[int(dual.min_s[0]) :]
    margin = p.grid_head_len.flat[0] + p.grid_count_body_fever.flat[0] + p.grid_count_body_normal.flat[0] + 4
    cost = 2 * pp[0] / 3 - 150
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
    need, opts, spans = inverse(
        (eff, great), grid, _base_shapes(base),
        (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]),
        (tk, float(margin), float(cost), float(top)), price,
    )
    pairs = ((1, 2), (1, 3), (1, 4), (3, 4))
    limits = np.stack([propagate(row, items, starts, w, pair, top) for row, pair in zip(need, pairs, strict=True)], axis=-1)
    return limits, opts, spans, points, top - conjugate
