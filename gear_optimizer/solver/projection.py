"""Project FG eligibility onto four pairs of pre-gem stats and a power interval.

A legal Base witness only gives a necessary condition. Surviving loadouts still
go through exact scoring with their original gear identities and tie order.
"""

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER

from .exact_bnb import great_cost
from .gem_search import _shape_value, _surface_shape
from .lagrangian_dual import gem_price_caps, points_conjugate, priced_items

# Widen float32 score bounds in opposite directions for possible FG gains
# and guaranteed Base alternatives. Power is measured before multiplication.
_SHAPE_MARGIN = 2e-5
SHAPE_UPPER, SHAPE_LOWER = 1 + _SHAPE_MARGIN, 1 - _SHAPE_MARGIN
POWER_MARGIN = 0.1
_LOSS_EPS, _POWER_EPS = 1e-6, 1e-5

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
def _frontier(shapes, curves, price, rt, rf):
    """In ascending cost order, a cheaper witness ahead at both combo
    endpoints covers every combo. Fever gains scale with multiplier minus one.
    """
    cm, fm = curves
    times, fills = np.arange(rt, MAX_STAT, 3), np.arange(rf, MAX_STAT, 3)
    costs = times[:, None] * price[3] + fills * price[4]
    pts = np.empty((costs.size, 2), np.int64)
    lo = hi = -np.inf
    n = 0
    for index in np.argsort(costs.ravel(), kind="mergesort"):
        t, f = times[index // len(fills)], fills[index % len(fills)]
        left = _shape_value(shapes[t, f], cm[0], fm[0])
        right = _shape_value(shapes[t, f], cm[-1], fm[0])
        if left > lo or right > hi:
            pts[n, 0], pts[n, 1] = t, f
            n += 1
            lo, hi = left, right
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


EMPTY = (np.empty((0,) * 4), np.empty((0,) * 6), np.empty((0,) * 6), np.empty(0), 0.0, 0.0)


@jit()
def _options(cells, shapes, curves, price, power):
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
                    # This destination must fit even when all pre-fever stats are zero.
                    if y0 + t0 + f0 > 3 * GEM_BUDGET:
                        continue
                    beta = _shape_value(shapes[t0, f0], cm[c], fm[y0]) * SHAPE_LOWER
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
def inverse(shapes, cells, base, curves, rule, price):
    """Intersect score inequalities in Perfect power. Union the surviving ranges over destinations."""
    eff, great = shapes
    cm, fm = curves
    floor, margin, cost, ceiling = rule
    need = np.full((len(_PAIRS), L, L), 1e18)
    power = ceiling
    for u, (t, f, _, _, x0, y0, x1, y1) in enumerate(cells):
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                power = min(power, spend + floor / _shape_value(eff[u], cm[x], fm[y]))
    table = _options(cells, base, curves, price, (power, ceiling))
    # A +3 gem can reach the same capped multiplier from all three residues.
    # Keep the raw destination for pricing, parity and refunds. Clamp only the curve lookup.
    fm = np.append(fm, np.full(STAT_GEM_GAIN_FEVER - 1, fm[MAX_STAT]))
    spans = np.full((L, 3, 3, 6, 4, 2), 1e18)
    spans[..., 1] = -1e18
    # For a given y and pre-combo c all x share the same stat ranges.
    # Union their bounds first, then write each range only once.
    active = np.empty(L, np.int64)
    refunds = np.full(L, 1e18)
    single = np.empty((L, 2))
    joint = np.empty((L, 2))
    for u, (t, f, mint, minf, x0, y0, x1, y1) in enumerate(cells):
        bs = base[t, f]
        if y1 == MAX_STAT:
            y1 += STAT_GEM_GAIN_FEVER - 1
        # Both timing coordinates must reach the same cell, even if no Base witness fits.
        threshold_tf = 1e18
        for y in range(y0, y1 + 1):
            count = 0
            for x in range(x0, x1 + 1):
                phi = _shape_value(eff[u], cm[x], fm[y]) * SHAPE_UPPER
                penalty = _shape_value(great[u], cm[x], fm[y]) * cost * SHAPE_LOWER
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                lo = max(0.0, (floor + penalty - margin) / phi - POWER_MARGIN)
                hi = ceiling - spend + POWER_MARGIN
                if hi < lo:
                    continue
                for c in range(x, -1, -2):
                    k = (x - c) // 2
                    # Both endpoints are legal Base witnesses. An interior split
                    # can only tighten this necessary bound. Exact scoring checks it.
                    last = min(k, max(0, (MAX_STAT - 1 - y) // 3))
                    for j in range(0, last + 1, max(1, last)):
                        beta = _shape_value(bs, cm[c], fm[y + 3 * j]) * SHAPE_LOWER
                        lo, hi = _clip(lo, hi, phi, beta, 2 * k * price[1] - 3 * j * price[2], penalty - margin)
                    if hi < lo:
                        break
                    threshold_tf = min(threshold_tf, spend + lo)
                    witness = table[c, t % 3, f % 3, y % 3]
                    if refunds[c] == 1e18:
                        active[count] = c
                        count += 1
                        single[c, 0] = single[c, 1] = joint[c, 0] = joint[c, 1] = 1e18
                    refunds[c] = min(refunds[c], spend + lo)
                    cy = y
                    for yy, _, _, beta, _ in witness:
                        if beta > 0:
                            cy = min(cy, int(yy))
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
                                alt = _shape_value(base[int(tt), int(ff)], cm[c], fm[pre]) * SHAPE_LOWER
                                lower, upper = _clip(
                                    lower, upper, phi, alt, spend - bc + (yy - pre) * price[2], penalty - margin
                                )
                            if lower <= upper:
                                single[c, i] = min(single[c, i], spend + lower)
                                window[i + 1, 0] = min(window[i + 1, 0], spend + lower)
                                window[i + 1, 1] = max(window[i + 1, 1], spend + upper)
                            low, high = max(low, lower), min(high, upper)
                        if low <= high:
                            window[3, 0] = min(window[3, 0], spend + low)
                            window[3, 1] = max(window[3, 1], spend + high)
                            joint[c, raised] = min(joint[c, raised], spend + low)
            for c in active[:count]:
                witness = table[c, t % 3, f % 3, y % 3]
                cy, ct, cf = y, t, f
                for yy, tt, ff, beta, _ in witness:
                    if beta > 0:
                        cy, ct, cf = min(cy, int(yy)), min(ct, int(tt)), min(cf, int(ff))
                for pre in range(y, cy, -3):
                    if pre <= MAX_STAT:
                        need[0, c, pre] = min(need[0, c, pre], joint[c, 1])
                for pre in range(t, max(mint - 1, ct), -3):
                    threshold = refunds[c]
                    for i in range(2):
                        if pre <= witness[i, 1]:
                            threshold = max(threshold, single[c, i])
                    need[1, c, pre] = min(need[1, c, pre], threshold)
                for pre in range(f, minf - 1, -3):
                    threshold = refunds[c] if pre > cf else joint[c, 0]
                    need[2, c, pre] = min(need[2, c, pre], threshold)
                refunds[c] = 1e18
        for i in range(t, mint - 1, -3):
            for j in range(f, minf - 1, -3):
                need[3, i, j] = min(need[3, i, j], threshold_tf)
    return need, table, spans


@jit(inline="always")
def possible(gate, depth, stats, loss, pp_price):
    limits, options, spans, points, intercept, fm_price = gate
    pp, c, y, t, f = stats
    overflow = max(0, y - MAX_STAT)
    y = min(y, MAX_STAT)
    if max(c, t, f) > MAX_STAT:
        return False
    if loss > limits[3, depth, t, f] + _LOSS_EPS:
        return False
    if loss > max(limits[0, depth, c, y], limits[1, depth, c, t], limits[2, depth, c, f]) + _LOSS_EPS:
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
    power = intercept - loss + points[min(MAX_STAT, pp)] - pp_price * pp - fm_price * overflow
    lower, upper = spans[c, t % 3, f % 3, col, mask]
    return lower - _POWER_EPS <= power <= upper + _POWER_EPS


@jit()
def propagate(need, items, starts, w, top, capped_fm=False):
    """Write each pair's suffix limits directly into its contiguous block of the final table."""
    limits = np.full((len(_PAIRS), 7, L, L), -1e18)
    for a, (first, second) in enumerate(_PAIRS):
        dp = limits[a]
        dp[6] = top - need[a]
        live_c, live_q = np.nonzero(need[a] < 1e18)
        if not len(live_c):
            continue
        nc, nq = live_c.max() + 1, live_q.max() + 1
        capped = capped_fm and second == 2 and nq == L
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
                    for q in range(nq if capped else nq - y):
                        dp[s, c, q] = max(dp[s, c, q], dp[s + 1, c + x, min(MAX_STAT, q + y)] - loss)
    return limits


def build(region, dual, p, curves, tk):
    """Project nonnegative gear with interior timing and combo cells at element opportunity prices."""
    eff, great, mm, cells = region
    items, starts, gems, fixed = dual.space
    price = dual.init_prices[0]
    if np.any(items[:, 1:5] < 0) or np.any(fixed[1:5] < 0):
        return EMPTY
    if not len(cells) or not np.array_equal(mm[:, ::2], mm[:, 1::2]):
        return EMPTY
    if not np.array_equal(price[1:], gem_price_caps(gems)[1:]) or np.any(price < 0):
        return EMPTY
    if np.any(cells[:, :2] <= 0) or np.any(cells[:, 4:6] <= 0):
        return EMPTY
    if cells[:, :2].max() >= MAX_STAT or cells[:, 6].max() >= MAX_STAT:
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
    need, opts, spans = inverse(
        (eff, great), grid, _base_shapes(base),
        (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]),
        (tk, float(margin), float(cost), float(top)), price,
    )
    limits = propagate(need, items, starts, w, top, np.any(grid[:, 7] == MAX_STAT))
    return limits, opts, spans, points, top - conjugate, float(price[2])
