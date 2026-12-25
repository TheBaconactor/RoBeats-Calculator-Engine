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
# Exact float64 Base shapes have <= 1e-13 relative error; float32 FG eff shapes have <= 5e-7 relative + 1e-5*cm*fm error.
_BASE_LO = 1.0 - 1.0e-11
_EFF_HI_REL = 1.0 + 2.0e-6
_EFF_HI_ABS = 1.0e-4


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
def _frontier(shapes, curves, prices, rt, rf, t_lo=0, f_lo=0):
    """Thin the witness search in ascending price order so every retained point is strictly Pareto-undominated."""
    cm, fm = curves
    edges = ((cm.min(), fm.min()), (cm.min(), fm.max()), (cm.max(), fm.min()), (cm.max(), fm.max()))
    cap = (MAX_STAT // 3 + 1) ** 2
    raw = np.empty((cap, 2), np.int64)
    costs = np.empty(cap, np.float64)
    t_start = rt if t_lo <= rt else t_lo + ((rt - t_lo) % 3)
    f_start = rf if f_lo <= rf else f_lo + ((rf - f_lo) % 3)
    total = 0
    for t in range(t_start, MAX_STAT, 3):
        for f in range(f_start, MAX_STAT, 3):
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
    if len(pts) > 0:
        t0, f0 = pts[0, 0], pts[0, 1]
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
    t_lo = max(min_t, int(cells[:, 2].min()))
    f_lo = max(min_f, int(cells[:, 3].min()))
    max_cm = cells[:, 6].max()
    for t, f in cells[:, :2]:
        rt, rf = t % 3, f % 3
        if ready[rt, rf]:
            continue
        ready[rt, rf] = True
        pts = _frontier(shapes, curves, price, rt, rf, t_lo, f_lo)
        for c in range(max_cm + 1):
            for r in range(3):
                for i in range(2):
                    y0, t0, f0 = _witness(shapes, curves, price[1:], (c, r, rt, rf), power[i], pts)
                    if max(0, y0 - min_y) + max(0, t0 - t_lo) + max(0, f0 - f_lo) > 3 * GEM_BUDGET:
                        continue
                    beta = _shape_value(shapes[t0, f0], cm[c], fm[y0]) * _BASE_LO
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


_STEP_UP_MAX = 6
_STEP_UP_CAP = (_STEP_UP_MAX * (_STEP_UP_MAX + 3)) // 2  # 27


@jit()
def _collect_step_ups(
    base, bs, t, f, cm, fm, c_lo, x1, y0, y1, p1, p3, p4,
    su_shapes, su_dt, su_dk, su_s, step_off, su_c4,
):
    """Collect 4-corner-undominated Base Step-Up cells `(t + 3a, f + 3b)` for `1 <= a + b <= _STEP_UP_MAX`."""
    cm0, cm1 = cm[c_lo], cm[x1]
    fm0, fm1 = fm[y0], fm[y1]
    b00 = _shape_value(bs, cm0, fm0)
    b01 = _shape_value(bs, cm0, fm1)
    b10 = _shape_value(bs, cm1, fm0)
    b11 = _shape_value(bs, cm1, fm1)
    n_su = 0
    step_off[0] = 0
    for s in range(1, _STEP_UP_MAX + 1):
        step_off[s] = n_su
        for a in range(s + 1):
            b = s - a
            t2 = t + 3 * a
            f2 = f + 3 * b
            if t2 >= MAX_STAT or f2 >= MAX_STAT:
                continue
            sh = base[t2, f2]
            v11 = _shape_value(sh, cm1, fm1)
            if v11 <= 0.0:
                continue
            v00 = _shape_value(sh, cm0, fm0)
            v01 = _shape_value(sh, cm0, fm1)
            v10 = _shape_value(sh, cm1, fm0)
            if v00 <= b00 and v01 <= b01 and v10 <= b10 and v11 <= b11:
                continue
            dk = -3.0 * a * p3 - 3.0 * b * p4
            dominated = False
            for q in range(step_off[s], n_su):
                if (
                    su_dk[q] >= dk
                    and su_c4[q, 0] >= v00
                    and su_c4[q, 1] >= v01
                    and su_c4[q, 2] >= v10
                    and su_c4[q, 3] >= v11
                ):
                    dominated = True
                    break
            if dominated:
                continue
            for j in range(4):
                su_shapes[n_su, j] = sh[j] * _BASE_LO
            su_dt[n_su] = 2.0 * s * p1 + dk
            su_dk[n_su] = dk
            su_s[n_su] = s
            su_c4[n_su, 0] = v00
            su_c4[n_su, 1] = v01
            su_c4[n_su, 2] = v10
            su_c4[n_su, 3] = v11
            n_su += 1
    step_off[_STEP_UP_MAX + 1] = n_su
    return n_su


@jit()
def _precompute_cell_cm_witnesses(
    table, rt, rf, c_lo, c_hi, bs_f_arr, bs_n_arr, cm, fm,
    su_shapes, su_dk, su_s, n_su,
    min_y, gt_t, gf_f, p1, p2, t, f, p3, p4, p_lo_est, ceiling,
    w_cy_arr, w_up_arr, down_b, down_d, up_b, up_d,
):
    """Precompute O(1) best cell-own `(t + 3a, f + 3b)` witnesses at `(c, w_cy)` and `(c, w_up)` once per `(c, ry)`."""
    for c in range(c_lo, c_hi + 1):
        cmc = cm[c]
        bs_f = bs_f_arr[c]
        bs_n = bs_n_arr[c]
        base_cost = c * p1 + t * p3 + f * p4
        for ry in range(3):
            witness = table[c, rt, rf, ry]
            w_cy = MAX_STAT
            w_up = -1
            for i in range(2):
                yy, _, _, beta, _ = witness[i]
                if beta > 0.0:
                    iyy = int(yy)
                    if iyy < w_cy:
                        w_cy = iyy
                    if iyy > w_up:
                        w_up = iyy
            w_cy_arr[c, ry] = w_cy
            w_up_arr[c, ry] = w_up
            down_b[c, ry, 0] = 0.0
            down_b[c, ry, 1] = 0.0
            up_b[c, ry, 0] = 0.0
            up_b[c, ry, 1] = 0.0
            if w_cy < MAX_STAT:
                rem = GEM_BUDGET - (max(0, w_cy - min_y) // 3 + gt_t + gf_f)
                if rem >= 0:
                    fm_v = fm[w_cy]
                    p_hi = max(p_lo_est, ceiling - (base_cost + w_cy * p2))
                    b0 = bs_f * fm_v + bs_n
                    best0 = b0 * p_lo_est
                    best1 = b0 * p_hi
                    bb0, dd0 = b0, 0.0
                    bb1, dd1 = b0, 0.0
                    for m in range(n_su):
                        if su_s[m] <= rem:
                            bm = (su_shapes[m, 0] * cmc + su_shapes[m, 2]) * fm_v + (
                                su_shapes[m, 1] * cmc + su_shapes[m, 3]
                            )
                            dk = su_dk[m]
                            v0 = bm * (p_lo_est + dk)
                            if v0 > best0:
                                best0, bb0, dd0 = v0, bm, dk
                            v1 = bm * (p_hi + dk)
                            if v1 > best1:
                                best1, bb1, dd1 = v1, bm, dk
                    down_b[c, ry, 0], down_d[c, ry, 0] = bb0, dd0
                    if bb1 != bb0 or dd1 != dd0:
                        down_b[c, ry, 1], down_d[c, ry, 1] = bb1, dd1
            if w_up >= 0:
                rem = GEM_BUDGET - (max(0, w_up - min_y) // 3 + gt_t + gf_f)
                if rem >= 0:
                    fm_v = fm[w_up]
                    p_hi = max(p_lo_est, ceiling - (base_cost + w_up * p2))
                    b0 = bs_f * fm_v + bs_n
                    best0 = b0 * p_lo_est
                    best1 = b0 * p_hi
                    bb0, dd0 = b0, 0.0
                    bb1, dd1 = b0, 0.0
                    for m in range(n_su):
                        if su_s[m] <= rem:
                            bm = (su_shapes[m, 0] * cmc + su_shapes[m, 2]) * fm_v + (
                                su_shapes[m, 1] * cmc + su_shapes[m, 3]
                            )
                            dk = su_dk[m]
                            v0 = bm * (p_lo_est + dk)
                            if v0 > best0:
                                best0, bb0, dd0 = v0, bm, dk
                            v1 = bm * (p_hi + dk)
                            if v1 > best1:
                                best1, bb1, dd1 = v1, bm, dk
                    up_b[c, ry, 0], up_d[c, ry, 0] = bb0, dd0
                    if bb1 != bb0 or dd1 != dd0:
                        up_b[c, ry, 1], up_d[c, ry, 1] = bb1, dd1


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
    w_cy_arr = np.empty((L, 3), np.int64)
    w_up_arr = np.empty((L, 3), np.int64)
    down_b = np.empty((L, 3, 2), np.float64)
    down_d = np.empty((L, 3, 2), np.float64)
    up_b = np.empty((L, 3, 2), np.float64)
    up_d = np.empty((L, 3, 2), np.float64)
    p1 = price[1]
    p2 = price[2]
    p3 = price[3]
    p4 = price[4]
    step_p2 = 3.0 * p2
    nonneg_p = p1 >= 0.0 and p2 >= 0.0
    wx_lo = np.empty(6 + _STEP_UP_CAP, np.float64)
    wx_hi = np.empty(6 + _STEP_UP_CAP, np.float64)
    wx_km = np.empty(6 + _STEP_UP_CAP, np.int64)
    wx160_lo = np.empty(2 + _STEP_UP_CAP, np.float64)
    wx160_hi = np.empty(2 + _STEP_UP_CAP, np.float64)
    wx160_km = np.empty(2 + _STEP_UP_CAP, np.int64)
    su_shapes = np.empty((_STEP_UP_CAP, 4), np.float64)
    su_dt = np.empty(_STEP_UP_CAP, np.float64)
    su_dk = np.empty(_STEP_UP_CAP, np.float64)
    su_s = np.empty(_STEP_UP_CAP, np.int64)
    step_off = np.empty(_STEP_UP_MAX + 2, np.int64)
    su_c4 = np.empty((_STEP_UP_CAP, 4), np.float64)
    n_cells = len(cells)
    for u in range(u_start, n_cells, u_step):
        t, f, mint, minf, x0, y0, x1, y1 = cells[u]
        eff_min_t = max(min_t, mint)
        eff_min_f = max(min_f, minf)
        bs = base[t, f]
        rt, rf = t % 3, f % 3
        c_lo = min_cm
        c_hi = x1
        y_int_hi = min(y1, MAX_STAT - 1)
        n_su = (
            _collect_step_ups(
                base, bs, t, f, cm, fm, c_lo, x1, y0, y1, p1, p3, p4,
                su_shapes, su_dt, su_dk, su_s, step_off, su_c4,
            )
            if x1 >= c_lo
            else 0
        )
        for c in range(c_lo, c_hi + 1):
            cmc_u = cm[c]
            bs_f_arr[c] = (bs[0] * cmc_u + bs[2]) * _BASE_LO
            bs_n_arr[c] = (bs[1] * cmc_u + bs[3]) * _BASE_LO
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
        gt_t_u = max(0, t - eff_min_t) // 3
        gf_f_u = max(0, f - eff_min_f) // 3
        if c_hi >= c_lo:
            p_lo_est = max(100.0, floor / max(1.0, _shape_value(eff[u], cm[x1], fm[y1])))
            _precompute_cell_cm_witnesses(
                table, rt, rf, c_lo, c_hi, bs_f_arr, bs_n_arr, cm, fm,
                su_shapes, su_dk, su_s, n_su,
                min_y, gt_t_u, gf_f_u, p1, p2, t, f, p3, p4, p_lo_est, ceiling,
                w_cy_arr, w_up_arr, down_b, down_d, up_b, up_d,
            )
        threshold_tf = 1e18
        x_start = max(x0, c_lo)
        for x in range(x_start, x1 + 1):
            cmx = cm[x]
            k_full = (x - c_lo) // 2
            for y in range(y0, y1 + 1):
                if y < MAX_STAT and y < min_y:
                    continue
                fmy = fm[y]
                phi = _shape_value(eff[u], cmx, fmy) * _EFF_HI_REL + _EFF_HI_ABS * cmx * fmy
                penalty = max(0.0, _shape_value(great[u], cmx, fmy) * 0.99998 - _EFF_HI_ABS * cmx * fmy) * cost
                spend = x * p1 + y * p2 + t * p3 + f * p4
                lo = max(0.0, (floor + penalty - 1.0) / phi - 1.0e-4)
                hi = ceiling - spend + 1.0e-4
                if hi < lo:
                    continue
                pen_m = penalty - margin
                n_wx = 0
                n_wx160 = 0
                if y < MAX_STAT:
                    ry_y = y % 3
                    wx = table[x, rt, rf, ry_y]
                    gy_y = max(0, y - min_y) // 3
                    gt_t = max(0, t - eff_min_t) // 3
                    gf_f = max(0, f - eff_min_f) // 3
                    for wi in range(2):
                        wy, wt, wf, wbeta, _ = wx[wi]
                        if wbeta <= 0.0:
                            continue
                        iy = int(wy)
                        it = int(wt)
                        iff = int(wf)
                        yy_c = iy if iy > y else y
                        tt_c = it if it > t else t
                        ff_c = iff if iff > f else f
                        up_y = yy_c > y
                        up_tf = tt_c > t or ff_c > f
                        if not (up_y or up_tf):
                            continue
                        # 1) Full clamped cm=x Base witness (x, yy_c, tt_c, ff_c).
                        km1 = GEM_BUDGET - (
                            max(0, yy_c - min_y) // 3
                            + max(0, tt_c - eff_min_t) // 3
                            + max(0, ff_c - eff_min_f) // 3
                        )
                        if km1 >= 0:
                            b1 = _shape_value(base[tt_c, ff_c], cmx, fm[yy_c]) * _BASE_LO
                            if b1 > 0.0:
                                d1 = (y - yy_c) * p2 + (t - tt_c) * p3 + (f - ff_c) * p4
                                if km1 >= k_full:
                                    lo, hi = _clip(lo, hi, phi, b1, d1, pen_m)
                                    if hi < lo:
                                        break
                                else:
                                    l1, h1 = _clip(lo, hi, phi, b1, d1, pen_m)
                                    if l1 > lo or h1 < hi:
                                        wx_lo[n_wx] = l1
                                        wx_hi[n_wx] = h1
                                        wx_km[n_wx] = km1
                                        n_wx += 1
                        if up_y and up_tf:
                            # 2) Same-FM witness (x, y, tt_c, ff_c): strictly larger k_max.
                            km2 = GEM_BUDGET - (
                                gy_y
                                + max(0, tt_c - eff_min_t) // 3
                                + max(0, ff_c - eff_min_f) // 3
                            )
                            if km2 >= 0:
                                b2 = _shape_value(base[tt_c, ff_c], cmx, fmy) * _BASE_LO
                                if b2 > 0.0:
                                    d2 = (t - tt_c) * p3 + (f - ff_c) * p4
                                    if km2 >= k_full:
                                        lo, hi = _clip(lo, hi, phi, b2, d2, pen_m)
                                        if hi < lo:
                                            break
                                    else:
                                        l2, h2 = _clip(lo, hi, phi, b2, d2, pen_m)
                                        if l2 > lo or h2 < hi:
                                            wx_lo[n_wx] = l2
                                            wx_hi[n_wx] = h2
                                            wx_km[n_wx] = km2
                                            n_wx += 1
                            # 3) Same-timing FM step-up witness (x, yy_c, t, f): strictly larger k_max.
                            km3 = GEM_BUDGET - (max(0, yy_c - min_y) // 3 + gt_t + gf_f)
                            if km3 >= 0:
                                b3 = _shape_value(bs, cmx, fm[yy_c]) * _BASE_LO
                                if b3 > 0.0:
                                    d3 = (y - yy_c) * p2
                                    if km3 >= k_full:
                                        lo, hi = _clip(lo, hi, phi, b3, d3, pen_m)
                                        if hi < lo:
                                            break
                                    else:
                                        l3, h3 = _clip(lo, hi, phi, b3, d3, pen_m)
                                        if l3 > lo or h3 < hi:
                                            wx_lo[n_wx] = l3
                                            wx_hi[n_wx] = h3
                                            wx_km[n_wx] = km3
                                            n_wx += 1
                    if hi < lo:
                        continue
                    if n_su > 0:
                        spare_base = GEM_BUDGET - (gy_y + gt_t + gf_f)
                        for m_su in range(n_su):
                            km_su = spare_base - su_s[m_su]
                            if km_su < 0:
                                continue
                            b_su = (
                                (su_shapes[m_su, 0] * cmx + su_shapes[m_su, 2]) * fmy
                                + (su_shapes[m_su, 1] * cmx + su_shapes[m_su, 3])
                            )
                            if km_su >= k_full:
                                lo, hi = _clip(lo, hi, phi, b_su, su_dk[m_su], pen_m)
                                if hi < lo:
                                    break
                            else:
                                ls, hs = _clip(lo, hi, phi, b_su, su_dk[m_su], pen_m)
                                if ls > lo or hs < hi:
                                    wx_lo[n_wx] = ls
                                    wx_hi[n_wx] = hs
                                    wx_km[n_wx] = km_su
                                    n_wx += 1
                        if hi < lo:
                            continue
                else:
                    wx = table[x, rt, rf, MAX_STAT % 3]
                    for wi in range(2):
                        _, wt, wf, wbeta, _ = wx[wi]
                        if wbeta <= 0.0:
                            continue
                        it = int(wt)
                        iff = int(wf)
                        tt_c = it if it > t else t
                        ff_c = iff if iff > f else f
                        if tt_c == t and ff_c == f:
                            continue
                        km_tf = GEM_BUDGET - (
                            max(0, tt_c - eff_min_t) // 3 + max(0, ff_c - eff_min_f) // 3
                        )
                        if km_tf >= 0:
                            b160 = _shape_value(base[tt_c, ff_c], cmx, fm[MAX_STAT]) * _BASE_LO
                            if b160 > 0.0:
                                d160 = (t - tt_c) * p3 + (f - ff_c) * p4
                                l0, h0 = _clip(0.0, 1e18, phi, b160, d160, pen_m)
                                if l0 > 0.0 or h0 < 1e18:
                                    wx160_lo[n_wx160] = l0
                                    wx160_hi[n_wx160] = h0
                                    wx160_km[n_wx160] = km_tf
                                    n_wx160 += 1
                    if n_su > 0:
                        spare_tf = GEM_BUDGET - (
                            max(0, t - eff_min_t) // 3 + max(0, f - eff_min_f) // 3
                        )
                        for m_su in range(n_su):
                            km_tf = spare_tf - su_s[m_su]
                            if km_tf < 0:
                                continue
                            b160 = (
                                (su_shapes[m_su, 0] * cmx + su_shapes[m_su, 2]) * fmy
                                + (su_shapes[m_su, 1] * cmx + su_shapes[m_su, 3])
                            )
                            l0, h0 = _clip(0.0, 1e18, phi, b160, su_dk[m_su], pen_m)
                            if l0 > 0.0 or h0 < 1e18:
                                wx160_lo[n_wx160] = l0
                                wx160_hi[n_wx160] = h0
                                wx160_km[n_wx160] = km_tf
                                n_wx160 += 1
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
                        lo, hi = _clip(lo, hi, phi, bs_f * fmy + bs_n, d0, pen_m)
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
                    if n_su > 0 and 1 <= k <= _STEP_UP_MAX:
                        for m_su in range(step_off[k], step_off[k + 1]):
                            b_su = (
                                (su_shapes[m_su, 0] * cmc + su_shapes[m_su, 2]) * fmy
                                + (su_shapes[m_su, 1] * cmc + su_shapes[m_su, 3])
                            )
                            lo, hi = _clip(lo, hi, phi, b_su, su_dt[m_su], pen_m)
                            if hi < lo:
                                break
                        if hi < lo:
                            break
                    if y < MAX_STAT:
                        lo_u, hi_u = lo, hi
                        for m_wx in range(n_wx):
                            if k <= wx_km[m_wx]:
                                if wx_lo[m_wx] > lo_u:
                                    lo_u = wx_lo[m_wx]
                                if wx_hi[m_wx] < hi_u:
                                    hi_u = wx_hi[m_wx]
                        if hi_u < lo_u:
                            continue
                        ry = y % 3
                        witness = table[c, rt, rf, ry]
                        w_cy = w_cy_arr[c, ry]
                        w_up = w_up_arr[c, ry]
                        cy = w_cy if w_cy < y else y
                        # O(1) hoisted cell-own FM step-up witness at (c, w_up) (valid for all y_pre <= y).
                        if w_up > y:
                            ub0 = up_b[c, ry, 0]
                            if ub0 > 0.0:
                                d_up = d0 + (y - w_up) * p2
                                lo_u, hi_u = _clip(lo_u, hi_u, phi, ub0, d_up + up_d[c, ry, 0], pen_m)
                                if hi_u < lo_u:
                                    continue
                                ub1 = up_b[c, ry, 1]
                                if ub1 > 0.0:
                                    lo_u, hi_u = _clip(lo_u, hi_u, phi, ub1, d_up + up_d[c, ry, 1], pen_m)
                                    if hi_u < lo_u:
                                        continue
                        escape[0] = escape[1] = 1e18
                        lo_any = 1e18
                        for raised in range(1 + (y > cy)):
                            pre = y if raised else cy
                            lo_r, hi_r = lo_u, hi_u
                            if pre < y:
                                db0 = down_b[c, ry, 0]
                                if db0 > 0.0:
                                    d_pre = d0 + (y - pre) * p2
                                    lo_r, hi_r = _clip(lo_r, hi_r, phi, db0, d_pre + down_d[c, ry, 0], pen_m)
                                    if hi_r < lo_r:
                                        continue
                                    db1 = down_b[c, ry, 1]
                                    if db1 > 0.0:
                                        lo_r, hi_r = _clip(lo_r, hi_r, phi, db1, d_pre + down_d[c, ry, 1], pen_m)
                                        if hi_r < lo_r:
                                            continue
                            if lo_r < lo_any:
                                lo_any = lo_r
                            s_lo_r = spend + lo_r
                            window = spans[c, rt, rf, ry + 3 * raised]
                            window[0, 0] = min(window[0, 0], s_lo_r)
                            window[0, 1] = max(window[0, 1], spend + hi_r)
                            low, high = lo_r, hi_r
                            for i in range(2):
                                yy, tt, ff, beta, bc = witness[i]
                                lower, upper = lo_r, hi_r
                                if beta > 0 and yy >= pre:
                                    lower, upper = _clip(lo_r, hi_r, phi, beta, spend - bc, pen_m)
                                if (
                                    beta > 0
                                    and yy != pre
                                    and max(0, pre - min_y) + max(0, int(tt) - eff_min_t) + max(0, int(ff) - eff_min_f)
                                    <= 3 * GEM_BUDGET
                                ):
                                    alt = _shape_value(base[int(tt), int(ff)], cmc, fm[pre]) * _BASE_LO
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
                        if lo_any < 1e18:
                            s_lo_any = spend + lo_any
                            threshold_tf = min(threshold_tf, s_lo_any)
                            if s_lo_any < ff_hi[c, ry]:
                                ff_hi[c, ry] = s_lo_any
                            v0 = s_lo_any
                            v1 = spend + max(lo_any, escape[0])
                            v2 = spend + max(lo_any, escape[1])
                            v3 = spend + max(lo_any, max(escape[0], escape[1]))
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
                            hi_ry = ceiling - spend_ry + 1.0e-4
                            lo_ry = lo
                            if n_wx160 > 0:
                                gy_ry = max(0, MAX_STAT + ey - min_y) // 3
                                for m_wx in range(n_wx160):
                                    if k + gy_ry <= wx160_km[m_wx]:
                                        if wx160_lo[m_wx] > lo_ry:
                                            lo_ry = wx160_lo[m_wx]
                                        if wx160_hi[m_wx] < hi_ry:
                                            hi_ry = wx160_hi[m_wx]
                            if hi_ry < lo_ry:
                                continue
                            y_top = MAX_STAT - 3 + ey
                            witness = table[c, rt, rf, ry]
                            cy = y_top
                            for i in range(2):
                                yy, _, _, beta, _ = witness[i]
                                if beta > 0 and int(yy) < cy:
                                    cy = int(yy)
                            s_lo_ry = spend_ry + lo_ry
                            threshold_tf = min(threshold_tf, s_lo_ry)
                            if s_lo_ry < ff_hi[c, ry]:
                                ff_hi[c, ry] = s_lo_ry
                            escape[0] = escape[1] = 1e18
                            for raised in range(1 + (y_top > cy)):
                                window = spans[c, rt, rf, ry + 3 * raised]
                                window[0, 0] = min(window[0, 0], s_lo_ry)
                                window[0, 1] = max(window[0, 1], spend_ry + hi_ry)
                                low, high = lo_ry, hi_ry
                                for i in range(2):
                                    yy, tt, ff, beta, bc = witness[i]
                                    lower, upper = lo_ry, hi_ry
                                    if raised == 0:
                                        if beta > 0 and yy >= cy:
                                            lower, upper = _clip(lo_ry, hi_ry, phi, beta, spend_ry - bc, pen_m)
                                        if (
                                            beta > 0
                                            and yy != cy
                                            and max(0, cy - min_y) + max(0, int(tt) - eff_min_t) + max(0, int(ff) - eff_min_f)
                                            <= 3 * GEM_BUDGET
                                        ):
                                            alt = _shape_value(base[int(tt), int(ff)], cmc, fm[cy]) * _BASE_LO
                                            lower, upper = _clip(
                                                lower, upper, phi, alt, spend_ry - bc + (yy - cy) * p2, pen_m
                                            )
                                    else:
                                        if beta > 0 and yy >= y_top:
                                            lower, upper = _clip(lo_ry, hi_ry, phi, beta, spend_ry - bc, pen_m)
                                        min_sy = max(min_y, cy + 3)
                                        if (
                                            beta > 0
                                            and max(0, MAX_STAT + ey - min_sy) + max(0, int(tt) - eff_min_t) + max(0, int(ff) - eff_min_f)
                                            <= 3 * GEM_BUDGET
                                        ):
                                            alt160 = _shape_value(base[int(tt), int(ff)], cmc, fm[MAX_STAT]) * _BASE_LO
                                            delta160 = (
                                                (x - c) * p1 + (t - tt) * p3 + (f - ff) * p4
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
                            v1 = spend_ry + max(lo_ry, escape[0])
                            v2 = spend_ry + max(lo_ry, escape[1])
                            v3 = spend_ry + max(lo_ry, max(escape[0], escape[1]))
                            if v0 < ft_acc[c, ry, 0]:
                                ft_acc[c, ry, 0] = v0
                            if v1 < ft_acc[c, ry, 1]:
                                ft_acc[c, ry, 1] = v1
                            if v2 < ft_acc[c, ry, 2]:
                                ft_acc[c, ry, 2] = v2
                            if v3 < ft_acc[c, ry, 3]:
                                ft_acc[c, ry, 3] = v3

                        lo_top, hi_top = lo, hi
                        for m_wx in range(n_wx160):
                            if k <= wx160_km[m_wx]:
                                if wx160_lo[m_wx] > lo_top:
                                    lo_top = wx160_lo[m_wx]
                                if wx160_hi[m_wx] < hi_top:
                                    hi_top = wx160_hi[m_wx]
                        if hi_top < lo_top:
                            continue
                        s_lo_top = spend + lo_top
                        threshold_tf = min(threshold_tf, s_lo_top)
                        ry_ref = MAX_STAT % 3
                        witness = table[c, rt, rf, ry_ref]
                        window = spans[c, rt, rf, 6]
                        window[0, 0] = min(window[0, 0], s_lo_top)
                        window[0, 1] = max(window[0, 1], spend + hi_top)
                        low, high = lo_top, hi_top
                        escape[0] = escape[1] = 1e18
                        for i in range(2):
                            _, tt, ff, beta, _ = witness[i]
                            lower, upper = lo_top, hi_top
                            if (
                                beta > 0
                                and max(0, int(tt) - eff_min_t) + max(0, int(ff) - eff_min_f) <= 3 * GEM_BUDGET
                            ):
                                alt160 = _shape_value(base[int(tt), int(ff)], cmc, fm[MAX_STAT]) * _BASE_LO
                                delta160 = (x - c) * p1 + (t - tt) * p3 + (f - ff) * p4
                                lower, upper = _clip(lo_top, hi_top, phi, alt160, delta160, pen_m)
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
                        if s_lo_top < ff_hi[c, ry_ref]:
                            ff_hi[c, ry_ref] = s_lo_top
                        v0 = s_lo_top
                        v1 = spend + max(lo_top, escape[0])
                        v2 = spend + max(lo_top, escape[1])
                        v3 = spend + max(lo_top, max(escape[0], escape[1]))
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
