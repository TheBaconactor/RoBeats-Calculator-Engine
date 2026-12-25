"""Project FG eligibility onto four pairs of pre-gem stats and a power interval.

A legal Base witness only gives a necessary condition. Surviving loadouts still
go through exact scoring with their original gear identities and tie order.
"""

from typing import NamedTuple

import numpy as np

from gear_optimizer.core.jit_setup import active_parallel_threads, bounded_threads, jit, prange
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
    fm_price: float = 0.0
    clamp_fm: bool = False
    mini_limits: np.ndarray = np.empty((0, 0, 0, 0), dtype=np.float64)


EMPTY = ProjectionGate(
    np.empty((0,) * 4), np.empty((0,) * 6), np.empty((0,) * 6), np.empty(0), 0.0, 0.0, False, np.empty((0,) * 4),
)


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
def _inverse_worker(
    u_start, u_step, eff, great, cells, base, cm, fm, rule, price, min_s, table, need, spans,
):
    floor, margin, cost, ceiling = rule
    min_cm, min_y, min_t, min_f = min_s
    escape = np.empty(2)
    # Hoist all O(L) need-interval writes out of the inner (x, y) loop into O(1) per-(c, ry) accumulators.
    ff_hi = np.empty((L, 3), np.float64)
    ff_lo = np.empty((L, 3), np.float64)
    ft_acc = np.empty((L, 3, 4), np.float64)
    fm_hi = np.empty((L, L), np.float64)
    bs_f_arr = np.empty(L, np.float64)
    bs_n_arr = np.empty(L, np.float64)
    p1 = price[1]
    p2 = price[2]
    step_p2 = 3.0 * p2
    nonneg_p = p1 >= 0.0 and p2 >= 0.0
    n_cells = len(cells)
    for u in range(u_start, n_cells, u_step):
        t, f, mint, minf, x0, y0, x1, y1 = cells[u]
        bs = base[t, f]
        rt, rf = t % 3, f % 3
        c_lo = min_cm
        c_hi = x1
        y_int_hi = min(y1, MAX_STAT - 1)
        for c in range(c_lo, c_hi + 1):
            cmc_u = cm[c]
            bs_f_arr[c] = (bs[0] * cmc_u + bs[2]) * 0.99998
            bs_n_arr[c] = (bs[1] * cmc_u + bs[3]) * 0.99998
            for ry in range(3):
                ff_hi[c, ry] = 1e18
                ff_lo[c, ry] = 1e18
                ft_acc[c, ry, 0] = 1e18
                ft_acc[c, ry, 1] = 1e18
                ft_acc[c, ry, 2] = 1e18
                ft_acc[c, ry, 3] = 1e18
            for y in range(y0, y1 + 1):
                fm_hi[c, y] = 1e18
            if y1 >= MAX_STAT:
                fm_hi[c, MAX_STAT - 3] = 1e18
                fm_hi[c, MAX_STAT - 2] = 1e18
                fm_hi[c, MAX_STAT - 1] = 1e18
                fm_hi[c, MAX_STAT] = 1e18
        threshold_tf = 1e18
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                phi = _shape_value(eff[u], cm[x], fm[y]) * 1.00002
                penalty = _shape_value(great[u], cm[x], fm[y]) * cost * 0.99998
                spend = x * p1 + y * p2 + t * price[3] + f * price[4]
                lo = max(0.0, (floor + penalty - margin) / phi - 0.1)
                hi = ceiling - spend + 0.1
                if hi < lo:
                    continue
                pen_m = penalty - margin
                for c in range(x, c_lo - 1, -2):
                    k = (x - c) // 2
                    cmc = cm[c]
                    bs_f = bs_f_arr[c]
                    bs_n = bs_n_arr[c]
                    j_max = min(k, (MAX_STAT - 1 - y) // 3) if y < MAX_STAT else 0
                    d0 = 2.0 * k * p1
                    beta_hi = bs_f * fm[y + 3 * j_max] + bs_n
                    if not (
                        nonneg_p
                        and phi > beta_hi
                        and beta_hi * (lo + d0) + pen_m <= lo * phi * (1.0 - 1e-12) - 1e-12
                    ):
                        lo, hi = _clip(lo, hi, phi, bs_f * fm[y] + bs_n, d0, pen_m)
                        if hi < lo:
                            break
                        if j_max > 0:
                            lo, hi = _clip(lo, hi, phi, beta_hi, d0 - j_max * step_p2, pen_m)
                            if hi < lo:
                                break
                            if j_max > 1 and not (
                                nonneg_p
                                and phi > beta_hi
                                and beta_hi * max(0.0, lo + d0 - step_p2) + pen_m <= lo * phi * (1.0 - 1e-12) - 1e-12
                            ):
                                for j in range(1, j_max):
                                    beta = bs_f * fm[y + 3 * j] + bs_n
                                    lo, hi = _clip(lo, hi, phi, beta, d0 - j * step_p2, pen_m)
                                    if hi < lo:
                                        break
                                if hi < lo:
                                    break
                    s_lo = spend + lo
                    threshold_tf = min(threshold_tf, s_lo)
                    if y < MAX_STAT:
                        ry = y % 3
                        witness = table[c, rt, rf, ry]
                        cy = y
                        for i in range(2):
                            yy, _, _, beta, _ = witness[i]
                            if beta > 0 and int(yy) < cy:
                                cy = int(yy)
                        if s_lo < ff_hi[c, ry]:
                            ff_hi[c, ry] = s_lo
                        escape[0] = escape[1] = 1e18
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
                                    lower, upper = _clip(lo, hi, phi, beta, spend - bc, pen_m)
                                if (
                                    beta > 0
                                    and yy != pre
                                    and max(0, pre - min_y) + max(0, int(tt) - min_t) + max(0, int(ff) - min_f)
                                    <= 3 * GEM_BUDGET
                                ):
                                    alt = _shape_value(base[int(tt), int(ff)], cmc, fm[pre]) * 0.99998
                                    lower, upper = _clip(
                                        lower, upper, phi, alt, spend - bc + (yy - pre) * p2, pen_m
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
                    else:
                        for ry in range(3):
                            ey = (ry - MAX_STAT) % 3
                            spend_ry = spend + ey * p2
                            hi_ry = ceiling - spend_ry + 0.1
                            if hi_ry < lo:
                                continue
                            y_top = MAX_STAT - 3 + ey
                            witness = table[c, rt, rf, ry]
                            cy = y_top
                            for i in range(2):
                                yy, _, _, beta, _ = witness[i]
                                if beta > 0 and int(yy) < cy:
                                    cy = int(yy)
                            s_lo_ry = spend_ry + lo
                            if s_lo_ry < ff_hi[c, ry]:
                                ff_hi[c, ry] = s_lo_ry
                            escape[0] = escape[1] = 1e18
                            for raised in range(1 + (y_top > cy)):
                                window = spans[c, rt, rf, ry + 3 * raised]
                                window[0, 0] = min(window[0, 0], s_lo_ry)
                                window[0, 1] = max(window[0, 1], spend_ry + hi_ry)
                                low, high = lo, hi_ry
                                for i in range(2):
                                    yy, tt, ff, beta, bc = witness[i]
                                    lower, upper = lo, hi_ry
                                    if raised == 0:
                                        if beta > 0 and yy >= cy:
                                            lower, upper = _clip(lo, hi_ry, phi, beta, spend_ry - bc, pen_m)
                                        if (
                                            beta > 0
                                            and yy != cy
                                            and max(0, cy - min_y) + max(0, int(tt) - min_t) + max(0, int(ff) - min_f)
                                            <= 3 * GEM_BUDGET
                                        ):
                                            alt = _shape_value(base[int(tt), int(ff)], cmc, fm[cy]) * 0.99998
                                            lower, upper = _clip(
                                                lower, upper, phi, alt, spend_ry - bc + (yy - cy) * p2, pen_m
                                            )
                                    else:
                                        if beta > 0 and yy >= y_top:
                                            lower, upper = _clip(lo, hi_ry, phi, beta, spend_ry - bc, pen_m)
                                        min_sy = max(min_y, cy + 3)
                                        if (
                                            beta > 0
                                            and max(0, MAX_STAT + ey - min_sy) + max(0, int(tt) - min_t) + max(0, int(ff) - min_f)
                                            <= 3 * GEM_BUDGET
                                        ):
                                            alt160 = _shape_value(base[int(tt), int(ff)], cmc, fm[MAX_STAT]) * 0.99998
                                            delta160 = (
                                                (x - c) * p1 + (t - tt) * price[3] + (f - ff) * price[4]
                                            )
                                            lower, upper = _clip(lower, upper, phi, alt160, delta160, pen_m)
                                    if lower <= upper:
                                        escape[i] = min(escape[i], lower)
                                        window[i + 1, 0] = min(window[i + 1, 0], spend_ry + lower)
                                        window[i + 1, 1] = max(window[i + 1, 1], spend_ry + upper)
                                    low, high = max(low, lower), min(high, upper)
                                if low <= high:
                                    s_low_ry = spend_ry + low
                                    window[3, 0] = min(window[3, 0], s_low_ry)
                                    window[3, 1] = max(window[3, 1], spend_ry + high)
                                    if raised:
                                        if s_low_ry < fm_hi[c, y_top]:
                                            fm_hi[c, y_top] = s_low_ry
                                    elif s_low_ry < ff_lo[c, ry]:
                                        ff_lo[c, ry] = s_low_ry
                            v0 = s_lo_ry
                            v1 = spend_ry + max(lo, escape[0])
                            v2 = spend_ry + max(lo, escape[1])
                            v3 = spend_ry + max(lo, max(escape[0], escape[1]))
                            if v0 < ft_acc[c, ry, 0]:
                                ft_acc[c, ry, 0] = v0
                            if v1 < ft_acc[c, ry, 1]:
                                ft_acc[c, ry, 1] = v1
                            if v2 < ft_acc[c, ry, 2]:
                                ft_acc[c, ry, 2] = v2
                            if v3 < ft_acc[c, ry, 3]:
                                ft_acc[c, ry, 3] = v3

                        ry_ref = MAX_STAT % 3
                        witness = table[c, rt, rf, ry_ref]
                        window = spans[c, rt, rf, 6]
                        window[0, 0] = min(window[0, 0], s_lo)
                        window[0, 1] = max(window[0, 1], spend + hi)
                        low, high = lo, hi
                        escape[0] = escape[1] = 1e18
                        for i in range(2):
                            _, tt, ff, beta, _ = witness[i]
                            lower, upper = lo, hi
                            if (
                                beta > 0
                                and max(0, int(tt) - min_t) + max(0, int(ff) - min_f) <= 3 * GEM_BUDGET
                            ):
                                alt160 = _shape_value(base[int(tt), int(ff)], cmc, fm[MAX_STAT]) * 0.99998
                                delta160 = (x - c) * p1 + (t - tt) * price[3] + (f - ff) * price[4]
                                lower, upper = _clip(lo, hi, phi, alt160, delta160, pen_m)
                            if lower <= upper:
                                escape[i] = min(escape[i], lower)
                                window[i + 1, 0] = min(window[i + 1, 0], spend + lower)
                                window[i + 1, 1] = max(window[i + 1, 1], spend + upper)
                            low, high = max(low, lower), min(high, upper)
                        if low <= high:
                            s_low = spend + low
                            window[3, 0] = min(window[3, 0], s_low)
                            window[3, 1] = max(window[3, 1], spend + high)
                            if s_low < fm_hi[c, MAX_STAT]:
                                fm_hi[c, MAX_STAT] = s_low
                        if s_lo < ff_hi[c, ry_ref]:
                            ff_hi[c, ry_ref] = s_lo
                        v0 = s_lo
                        v1 = spend + max(lo, escape[0])
                        v2 = spend + max(lo, escape[1])
                        v3 = spend + max(lo, max(escape[0], escape[1]))
                        if v0 < ft_acc[c, ry_ref, 0]:
                            ft_acc[c, ry_ref, 0] = v0
                        if v1 < ft_acc[c, ry_ref, 1]:
                            ft_acc[c, ry_ref, 1] = v1
                        if v2 < ft_acc[c, ry_ref, 2]:
                            ft_acc[c, ry_ref, 2] = v2
                        if v3 < ft_acc[c, ry_ref, 3]:
                            ft_acc[c, ry_ref, 3] = v3
        for c in range(c_lo, c_hi + 1):
            if y1 >= MAX_STAT and fm_hi[c, MAX_STAT] < need[0, c, MAX_STAT]:
                need[0, c, MAX_STAT] = fm_hi[c, MAX_STAT]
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
                y_scan_hi = (MAX_STAT - 3 + ((ry - MAX_STAT) % 3)) if y1 >= MAX_STAT else y_int_hi
                y_last = y_scan_hi - ((y_scan_hi - ry) % 3)
                if y_last >= y0 or y1 >= MAX_STAT:
                    if y_last > wy:
                        cur = 1e18
                        for stat in range(y_last, wy, -3):
                            if (stat >= y0 or stat >= MAX_STAT - 3) and fm_hi[c, stat] < cur:
                                cur = fm_hi[c, stat]
                            if cur < need[0, c, stat]:
                                need[0, c, stat] = cur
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


@jit()
def _inverse_options(eff, cells, base, cm, fm, floor, ceiling, price, min_s):
    _, min_y, min_t, min_f = min_s
    power = ceiling
    for u in range(len(cells)):
        t, f, _, _, x0, y0, x1, y1 = cells[u]
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                spend = x * price[1] + y * price[2] + t * price[3] + f * price[4]
                power = min(power, spend + floor / _shape_value(eff[u], cm[x], fm[y]))
    return _options(cells, base, (cm, fm), price, (power, ceiling), min_y, min_t, min_f)


@jit()
def inverse(shapes, cells, base, curves, rule, price, min_s):
    """Intersect score inequalities in Perfect power. Union the surviving ranges over destinations.

    Supports interior destinations (0 <= x, y, t, f < MAX_STAT) and FM-clamped destinations (y == MAX_STAT)
    when x, t, f < MAX_STAT and pre-gem stats are nonnegative.
    """
    eff, great = shapes
    cm, fm = curves
    floor, _, _, ceiling = rule
    table = _inverse_options(eff, cells, base, cm, fm, floor, ceiling, price, min_s)
    need = np.full((len(_PAIRS), L, L), 1e18)
    spans = np.full((L, 3, 3, 7, 4, 2), 1e18)
    spans[..., 1] = -1e18
    _inverse_worker(0, 1, eff, great, cells, base, cm, fm, rule, price, min_s, table, need, spans)
    return need, table, spans


@jit(parallel=True)
def _inverse_parallel(shapes, cells, base, curves, rule, price, min_s, n_workers):
    """Deterministic parallel `inverse()` splitting cells strided across `n_workers` with associative min/max merge."""
    eff, great = shapes
    cm, fm = curves
    floor, _, _, ceiling = rule
    table = _inverse_options(eff, cells, base, cm, fm, floor, ceiling, price, min_s)
    needs = np.full((n_workers, len(_PAIRS), L, L), 1e18)
    spans_all = np.full((n_workers, L, 3, 3, 7, 4, 2), 1e18)
    spans_all[..., 1] = -1e18
    for w in prange(n_workers):
        _inverse_worker(w, n_workers, eff, great, cells, base, cm, fm, rule, price, min_s, table, needs[w], spans_all[w])
    need = needs[0]
    spans = spans_all[0]
    for w in range(1, n_workers):
        nw = needs[w]
        for a in range(len(_PAIRS)):
            for i in range(L):
                for j in range(L):
                    if nw[a, i, j] < need[a, i, j]:
                        need[a, i, j] = nw[a, i, j]
        sw = spans_all[w]
        for c in range(L):
            for rt in range(3):
                for rf in range(3):
                    for col in range(7):
                        for m in range(4):
                            if sw[c, rt, rf, col, m, 0] < spans[c, rt, rf, col, m, 0]:
                                spans[c, rt, rf, col, m, 0] = sw[c, rt, rf, col, m, 0]
                            if sw[c, rt, rf, col, m, 1] > spans[c, rt, rf, col, m, 1]:
                                spans[c, rt, rf, col, m, 1] = sw[c, rt, rf, col, m, 1]
    return need, table, spans


@jit(inline="always")
def leaf_delta_bounds(gate, stats, loss, pp_price):
    """Return exact `(d_lo, d_hi)` element-shortfall window for a 5-stat leaf group (or `(1.0, -1.0)` if infeasible)."""
    limits, options, spans, points, intercept, fm_price, clamp_fm, _mini = gate
    pp, c, y, t, f = stats
    if c > MAX_STAT or t > MAX_STAT or f > MAX_STAT or (not clamp_fm and y > MAX_STAT):
        return 1.0, -1.0
    y_idx = min(MAX_STAT, y)
    lim_cap = min(
        limits[3, 6, t, f],
        max(limits[0, 6, c, y_idx], limits[1, 6, c, t], limits[2, 6, c, f]),
    )
    d_hi_lim = lim_cap + 1e-6 - loss
    if d_hi_lim < 0.0:
        return 1.0, -1.0
    mask = 0
    if y >= MAX_STAT:
        ry_opt = MAX_STAT % 3
        col = 6
        for j in range(2):
            _, t0, f0, be, _ = options[c, t % 3, f % 3, ry_opt, j]
            if be > 0 and t <= t0 and f <= f0:
                mask += 1 << j
        power = intercept - loss + points[min(MAX_STAT, pp)] - pp_price * pp - fm_price * (y - MAX_STAT)
    else:
        ry = y % 3
        col = ry
        for j in range(2):
            y0, t0, f0, be, _ = options[c, t % 3, f % 3, ry, j]
            if be > 0 and y > y0:
                col = ry + 3
            if be > 0 and t <= t0 and f <= f0:
                mask += 1 << j
        power = intercept - loss + points[min(MAX_STAT, pp)] - pp_price * pp
    lower, upper = spans[c, t % 3, f % 3, col, mask]
    if lower > upper + 2e-5:
        return 1.0, -1.0
    d_lo = max(0.0, power - (upper + 1e-5))
    d_hi = min(d_hi_lim, power - (lower - 1e-5))
    return d_lo, d_hi


@jit(inline="always")
def mini_possible(gate, depth_idx, stats, loss_m):
    """Sound projection check at FG mini depths (`depth_idx = 0` after 1 mini, `depth_idx = 1` after 2 minis)."""
    _limits, _options, _spans, _points, _intercept, _fm_price, clamp_fm, mini_limits = gate
    _pp, c, y, t, f = stats
    if c > MAX_STAT or t > MAX_STAT or f > MAX_STAT or (not clamp_fm and y > MAX_STAT):
        return False
    y_idx = min(MAX_STAT, y)
    if loss_m > mini_limits[3, depth_idx, t, f] + 1e-6:
        return False
    return loss_m <= max(
        mini_limits[0, depth_idx, c, y_idx],
        mini_limits[1, depth_idx, c, t],
        mini_limits[2, depth_idx, c, f],
    ) + 1e-6


@jit(inline="always")
def possible(gate, depth, stats, loss, pp_price):
    limits, _options, _spans, _points, _intercept, _fm_price, clamp_fm, _mini = gate
    _pp, c, y, t, f = stats
    if c > MAX_STAT or t > MAX_STAT or f > MAX_STAT or (not clamp_fm and y > MAX_STAT):
        return False
    y_idx = min(MAX_STAT, y)
    if loss > limits[3, depth, t, f] + 1e-6:
        return False
    if loss > max(limits[0, depth, c, y_idx], limits[1, depth, c, t], limits[2, depth, c, f]) + 1e-6:
        return False
    if depth < 6:
        return True
    d_lo, d_hi = leaf_delta_bounds(gate, stats, loss, pp_price)
    return d_lo <= 0.0 <= d_hi


@jit()
def propagate(need, items, starts, w, top, clamp_fm=False):
    """Write each pair's suffix limits directly into its contiguous block of the final table."""
    limits = np.full((len(_PAIRS), 7, L, L), -1e18)
    for a, (first, second) in enumerate(_PAIRS):
        dp = limits[a]
        dp[6] = top - need[a]
        live_c, live_q = np.nonzero(need[a] < 1e18)
        if not len(live_c):
            continue
        clamp_q = clamp_fm and a == 0
        nc = live_c.max() + 1
        nq = L if clamp_q else live_q.max() + 1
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
                if clamp_q:
                    for c in range(nc - x):
                        for q in range(L):
                            qn = q + y
                            if qn > MAX_STAT:
                                qn = MAX_STAT
                            val = dp[s + 1, c + x, qn] - loss
                            if val > dp[s, c, q]:
                                dp[s, c, q] = val
                else:
                    for c in range(nc - x):
                        for q in range(nq - y):
                            dp[s, c, q] = max(dp[s, c, q], dp[s + 1, c + x, q + y] - loss)
    return limits


@jit()
def propagate_minis(limits, items, starts, w, clamp_fm=False):
    """Propagate depth-0 gear limits back through 1 and 2 remaining distinct minis for FG depths 1 and 2."""
    mini_limits = np.full((len(_PAIRS), 2, L, L), -1e18)
    m0, m1 = starts[6], starts[7]
    for a, (first, second) in enumerate(_PAIRS):
        base_dp = limits[a, 0]
        live_c, live_q = np.nonzero(base_dp > -1e17)
        if not len(live_c):
            continue
        clamp_q = clamp_fm and a == 0
        nc = live_c.max() + 1
        nq = L if clamp_q else live_q.max() + 1
        # Keep the top-2 mini worths per distinct (dx, dy) pair (at most 2 remaining distinct minis needed).
        top1 = {}
        top2 = {}
        for i in range(m0, m1):
            key = (items[i, first], items[i, second])
            val = w[i]
            if key not in top1:
                top1[key] = val
            elif val > top1[key]:
                top2[key] = top1[key]
                top1[key] = val
            elif key not in top2 or val > top2[key]:
                top2[key] = val
        dp1 = mini_limits[a, 0]
        dp2 = mini_limits[a, 1]
        for (x, y), val in top1.items():
            if clamp_q:
                for c in range(nc - x):
                    for q in range(L):
                        qn = q + y
                        if qn > MAX_STAT:
                            qn = MAX_STAT
                        v1 = dp2[c + x, qn] + val
                        if v1 > dp1[c, q]:
                            dp1[c, q] = v1
                        v2 = base_dp[c + x, qn] + val
                        if v2 > dp2[c, q]:
                            dp2[c, q] = v2
            else:
                for c in range(nc - x):
                    for q in range(nq - y):
                        v1 = dp2[c + x, q + y] + val
                        if v1 > dp1[c, q]:
                            dp1[c, q] = v1
                        v2 = base_dp[c + x, q + y] + val
                        if v2 > dp2[c, q]:
                            dp2[c, q] = v2
        for (x, y), val in top2.items():
            if clamp_q:
                for c in range(nc - x):
                    for q in range(L):
                        qn = q + y
                        if qn > MAX_STAT:
                            qn = MAX_STAT
                        v1 = dp2[c + x, qn] + val
                        if v1 > dp1[c, q]:
                            dp1[c, q] = v1
            else:
                for c in range(nc - x):
                    for q in range(nq - y):
                        v1 = dp2[c + x, q + y] + val
                        if v1 > dp1[c, q]:
                            dp1[c, q] = v1
    return mini_limits


def build(region, dual, p, curves, tk):
    """Use interior cells (plus FM == MAX_STAT when CM, FT, FF stay interior) priced at element-replacement cost."""
    eff, great, mm, cells = region
    items, starts, gems, fixed = dual.space
    price = dual.init_prices[0]
    if np.any(items[:, 1:5] < 0) or np.any(fixed[1:5] < 0):
        return EMPTY
    if not len(cells) or not np.array_equal(mm[:, ::2], mm[:, 1::2]):
        return EMPTY
    if not np.array_equal(price[1:], gem_price_caps(gems)[1:]) or np.any(price < 0):
        return EMPTY
    # FT, FF, and CM must stay < MAX_STAT; FM (columns 5, 7) may reach MAX_STAT.
    if (
        not np.all(cells[:, :2] >= 0)
        or not np.all(cells[:, 4:6] >= 0)
        or int(cells[:, :2].max()) >= MAX_STAT
        or int(cells[:, 6].max()) >= MAX_STAT
        or int(cells[:, 7].max()) > MAX_STAT
    ):
        return EMPTY
    clamp_fm = bool(int(cells[:, 7].max()) >= MAX_STAT)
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
    inv_args = (
        (eff, great), grid, _base_shapes(base),
        (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]),
        (tk, float(margin), float(cost), float(top)), price, min_s,
    )
    xy_pts = int(((grid[:, 6] - grid[:, 4] + 1) * (grid[:, 7] - grid[:, 5] + 1)).sum())
    n_w = active_parallel_threads(min(4, len(grid)))
    if n_w > 1 and len(grid) >= 8 and xy_pts >= 20_000:
        with bounded_threads(n_w):
            need, opts, spans = _inverse_parallel(*inv_args, n_w)
    else:
        need, opts, spans = inverse(*inv_args)
    limits = propagate(need, items, starts, w, top, clamp_fm)
    return ProjectionGate(
        limits, opts, spans, points, top - conjugate,
        float(price[2]), clamp_fm, propagate_minis(limits, items, starts, w, clamp_fm),
    )
