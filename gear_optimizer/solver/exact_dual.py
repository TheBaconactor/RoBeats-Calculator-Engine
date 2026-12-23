"""Surface extraction and 5-price / 10-price gem-capped Lagrangian dual machinery for exact Base and FG BnB.

Every dual bound is 100% sound for arbitrary item stats (including > 160 custom gear) because:
- Post-gem prices `lam >= 0` relax clamped post-gem stats `S_d + gain_d * g_d >= target_d`.
- Pre-gem prices `mu >= 0` (applied to items only, zero on gems) enforce exact pre-gem lower bounds `S_d >= pre_min_d`
  proved by FG Step-Down + Reallocate Base dominance.
- Gem-capped vertex values `V_elem(lam, mu, k)` and `V_free(lam, mu, k)` enforce exact `g_ov <= k` and `g_pp + g_ov <= k`
  caps proved by FG Step-Up Base dominance.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import (
    ELEMENT_GEM_GAIN,
    GEM_BUDGET,
    MAX_STAT,
    STAT_GEM_ELEMENT_GAIN,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_NORMAL,
)

from .base_stats import color_weights
from .gem_search import _surface_shape
from .lagrangian_dual import (
    _BOUND_EPS,
    add_gems,
    eval_vertex,
    gem_maxima,
    gem_price_caps,
    optimize_prices,
    peak_target,
    points_conjugate,
    priced_items,
    selected_stats,
    timing_relief,
)
from .search_inputs import SearchInputs

_INIT_SHARPEN = 4
_SUBGRAD_STEPS = 50
_PINCER_SUBGRAD_STEPS = 90
_PINCER_K_MAX = 12
_STAT_GAINS = (STAT_GEM_GAIN_NORMAL,) * 2 + (STAT_GEM_GAIN_FEVER,) * 3


@jit()
def _base_pool(body_fever, body_normal, heads):
    """Index each first occurrence once, keeping stable surface order for equal slopes."""
    ids = np.empty(len(heads), np.int32)
    shapes = np.empty((len(heads), 4))
    capacity = 1
    while capacity < 4 * len(heads):
        capacity *= 2
    first = np.full(capacity, -1, np.int32)
    u = 0
    for i in range(len(heads)):
        a, b, c, d = heads[i]
        bucket = hash((body_fever[i], a, b, c, d)) & (capacity - 1)
        while first[bucket] != -1:
            k = first[bucket]
            if (body_fever[k] == body_fever[i] and heads[k, 0] == a and heads[k, 1] == b
                    and heads[k, 2] == c and heads[k, 3] == d):
                ids[i] = ids[k]
                break
            bucket = (bucket + 1) & (capacity - 1)
        else:
            first[bucket], ids[i] = i, u
            shapes[u] = _surface_shape(body_fever[i], body_normal[i], a, b, c, d)
            u += 1
    return ids, shapes[:u]


@jit(nopython=True, cache=True)
def _extract_base_surfaces(grid_offset, grid_count, pool_arrays, ftff_box):
    """Deduplicate reachable Base surfaces and keep only non-dominated lower-left Pareto (ft, ff) cells."""
    min_ft, max_ft, min_ff, max_ff = ftff_box
    pool_to_u, shapes = _base_pool(*pool_arrays)
    n_u = shapes.shape[0]
    # Only the previous FT row and the preceding FF column can extend this prefix.
    prefix = np.full((3, MAX_STAT + 1), -1.0)
    min_ff_seen = np.full(n_u, MAX_STAT + 1, np.int32)
    counts = np.zeros(n_u, np.int32)
    cells = []

    for ft in range(min_ft, max_ft + 1):
        c_max_a = c_bf = c_ba = -1.0
        for ff in range(min_ff, max_ff + 1):
            pa = max(prefix[0, ff], c_max_a)
            bf_v, ba = prefix[1, ff], prefix[2, ff]
            if (c_bf, c_ba) > (bf_v, ba):
                bf_v, ba = c_bf, c_ba
            off, cnt = grid_offset[ft, ff], grid_count[ft, ff]
            c_max_a, c_ba, c_bf = pa, ba, bf_v
            for k in range(off, off + cnt):
                u = pool_to_u[k]
                au, fu = shapes[u, 0], shapes[u, 2]
                c_max_a = max(c_max_a, au)
                if (fu, au) > (c_bf, c_ba):
                    c_bf, c_ba = fu, au
            for k in range(off, off + cnt):
                u = pool_to_u[k]
                if ff >= min_ff_seen[u]:
                    continue
                au, fu = shapes[u, 0], shapes[u, 2]
                if (fu <= 1e-12 and (pa >= au - 1e-12 or c_max_a > au + 1e-12)) or (ba >= au - 1e-12 and bf_v >= fu - 1e-12):
                    continue
                min_ff_seen[u] = ff
                counts[u] += 1
                cells.append((u, ft, ff))
            prefix[0, ff], prefix[1, ff], prefix[2, ff] = c_max_a, c_bf, c_ba

    active = np.flatnonzero(counts)
    order = active[np.argsort(-shapes[active, 0])]
    starts = np.zeros(len(order) + 1, np.int32)
    cursor = np.empty(n_u, np.int32)
    for i, u in enumerate(order):
        cursor[u] = starts[i]
        starts[i + 1] = starts[i] + counts[u]
    ft_out, ff_out = np.empty(len(cells), np.int32), np.empty(len(cells), np.int32)
    for u, ft, ff in cells:
        ft_out[cursor[u]], ff_out[cursor[u]] = ft, ff
        cursor[u] += 1
    return shapes[order], starts, ft_out, ff_out


def stat_bounds(space):
    """Pre-PP and reachable axis bounds for a full or region-restricted pool."""
    items, starts, _, fixed = space
    gear = items[:starts[6], :5]
    minis = np.sort(items[starts[6]:, :5], axis=0)
    lo = fixed[:5] + np.minimum.reduceat(gear, starts[:6]).sum(axis=0) + minis[:3].sum(axis=0)
    hi = fixed[:5] + np.maximum.reduceat(gear, starts[:6]).sum(axis=0) + minis[-3:].sum(axis=0)
    return lo.clip(0, MAX_STAT), (hi + GEM_BUDGET * np.asarray(_STAT_GAINS)).clip(0, MAX_STAT), int(hi[0])


def _build_priced_space_arrays(
    cf: dict[str, int],
    item_stats: np.ndarray,
    slot_start: np.ndarray,
    slot_count: np.ndarray,
    base_fixed_stats_arr: np.ndarray,
):
    """Build compact `(space, orig_ids, min_clamped, max_gem, max_pre_pp)` in `[PP, CM, FM, FT, FF, elem]`."""
    elem_w = color_weights(cf) @ np.array([2, 1], dtype=np.int64)

    def to_row6(arr: np.ndarray) -> np.ndarray:
        out = np.empty((*arr.shape[:-1], 6), dtype=np.int64)
        out[..., :5] = arr[..., :5]
        out[..., 5] = arr[..., 5:10].astype(np.int64) @ elem_w
        return out

    fixed6 = to_row6(base_fixed_stats_arr)
    slot_ids = []
    for start, count in zip(slot_start[:7], slot_count[:7], strict=True):
        # ID zero represents a missing gear slot.
        slot_ids.append(np.arange(start, start + count, dtype=np.int32) if count else np.zeros(1, dtype=np.int32))
    if len(slot_ids[6]) < 3:
        raise ValueError("Exact search requires at least three distinct minis")
    orig_ids = np.concatenate(slot_ids)
    starts_arr = np.cumsum([0, *map(len, slot_ids)], dtype=np.int64)
    items6 = to_row6(item_stats[orig_ids])
    # Lossless stat clamping: when no item or fixed base is negative in stat d, points above MAX_STAT can never change
    # clamped post-gem stats, pre-gem lower bounds (<= MAX_STAT), or hard upper bounds (< MAX_STAT).
    for d in range(5):
        if fixed6[d] >= 0 and items6[:, d].min() >= 0:
            fixed6[d] = min(fixed6[d], MAX_STAT)
            np.minimum(items6[:, d], MAX_STAT, out=items6[:, d])

    gems6 = np.diag([*_STAT_GAINS, 0]).astype(np.int64)
    for d, kind in enumerate(("pp", "cm", "fm", "ft", "ff", "ov")):
        gain = ELEMENT_GEM_GAIN if kind == "ov" else STAT_GEM_ELEMENT_GAIN
        gems6[d, 5] = gain * (2 * cf[f"is_p_{kind}"] + cf[f"is_s_{kind}"])

    space = items6, starts_arr, gems6, fixed6
    return space, orig_ids, *stat_bounds(space)


def _build_priced_space(inputs: SearchInputs):
    """Build compact `(space, orig_ids, min_clamped, max_gem, max_pre_pp)` in `[PP, CM, FM, FT, FF, elem]`."""
    return _build_priced_space_arrays(
        inputs.color_flags, inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr
    )


class DualPool(NamedTuple):
    space: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]
    orig_ids: np.ndarray

    @property
    def neighbors(self) -> tuple[np.ndarray, np.ndarray]:
        return self.space[1].astype(np.int32), self.orig_ids


@jit(nopython=True, cache=True)
def _nonnegative_frontier(rows, capacity):
    """Keep enough better rows in each slot to replace one gear or three distinct minis."""
    keep = np.ones(rows.shape[0], dtype=np.bool_)
    for i in range(rows.shape[0]):
        equal = 0
        dominated_by = 0
        for j in range(rows.shape[0]):
            if not keep[j] or j == i:
                continue
            strict = False
            for d in range(6):
                if rows[j, d] < rows[i, d]:
                    break
                strict |= rows[j, d] > rows[i, d]
            else:
                if strict:
                    dominated_by += 1
                elif j < i:
                    equal += 1
                if equal == capacity or dominated_by == capacity:
                    keep[i] = False
                    break
    return np.flatnonzero(keep)


def _signed_frontier(rows: np.ndarray, capacity: int) -> np.ndarray:
    order = np.lexsort((-rows[:, 5], *rows[:, :5].T))
    keys = rows[order, :5]
    group = np.empty(len(order), dtype=np.int64)
    group[0] = 0
    group[1:] = np.where(np.any(keys[1:] != keys[:-1], axis=1), np.arange(1, len(order)), 0)
    np.maximum.accumulate(group, out=group)
    return np.sort(order[np.arange(len(order)) - group < capacity])


def _reduce_dual_space(space: tuple, orig_ids: np.ndarray, *, signed: bool) -> DualPool:
    items, starts, gems, fixed = space
    select = _signed_frontier if signed else _nonnegative_frontier
    spans = []
    for s in range(7):
        start, end = starts[s], starts[s + 1]
        spans.append(start + select(items[start:end], 3 if s == 6 else 1))
    take = np.concatenate(spans)
    reduced_starts = np.empty_like(starts)
    reduced_starts[0] = 0
    np.cumsum([len(span) for span in spans], out=reduced_starts[1:])
    return DualPool((items[take], reduced_starts, gems, fixed), orig_ids[take])


@jit(nopython=True, cache=True)
def _precompute_pincer_costs(points, min_pp, gems6, k_max):
    """Exact 2D `(a FT, b FF)` + pure CM/FM worst-case `(pp+elem)` swap costs for Step-Up Base dominance.

    Rows `0..k_max`: exact `a` FT + `b` FF gems (`a + b <= k_max`); row `k_max + 1`: pure CM; row `k_max + 2`: pure FM.
    """
    w_pp, w_cm, w_fm, w_ft, w_ff, w_ov = gems6[:, 5].astype(np.float64)
    w_ov_m_ft, w_ov_m_ff = w_ov - w_ft, w_ov - w_ff
    c_ft, c_ff = max(0.0, w_ov_m_ft), max(0.0, w_ov_m_ff)

    # For a given gem count the worst loss is independent of the replacement gems.
    pp_loss = np.zeros(k_max + 1)
    free_loss = np.zeros(k_max + 1)
    for k in range(1, k_max + 1):
        for s in range(min_pp, MAX_STAT + 1):
            lower = max(min_pp, s - STAT_GEM_GAIN_NORMAL * k)
            pp_loss[k] = max(pp_loss[k], points[s] - points[lower])
        for j in range(k + 1):
            free_loss[k] = max(free_loss[k], pp_loss[j] + j * w_pp + (k - j) * w_ov)

    cost_e = np.zeros((k_max + 3, k_max + 1))
    cost_f = np.zeros_like(cost_e)
    for k in range(1, k_max + 1):
        for a in range(k + 1):
            b = k - a
            cost_e[a, b] = a * c_ft + b * c_ff
            cost_f[a, b] = max(0.0, free_loss[k] - (a * w_ft + b * w_ff))
        for row, worth in enumerate((w_cm, w_fm), k_max + 1):
            cost_e[row, k] = k * max(0.0, w_ov - worth)
            cost_f[row, k] = max(0.0, free_loss[k] - k * worth)
    return cost_e, cost_f, w_ov_m_ff, w_ov_m_ft


@jit(nopython=True, cache=True)
def _eval_10p_caps_batch(space, points, pp_box, max_pre_pp, lams, mus):
    """Exact gem-capped vertex values `v_elem[j, k]` (`g_ov <= k`) and `v_free[j, k]` (`g_pp+g_ov <= k`)."""
    min_pp, max_pp = pp_box
    n_j = lams.shape[0]
    v_elem = np.empty((n_j, GEM_BUDGET + 1), dtype=np.float64)
    v_free = np.empty((n_j, GEM_BUDGET + 1), dtype=np.float64)
    item_prices = np.empty(5)
    pp_prefix = np.empty(max_pp - min_pp + 1, dtype=np.float64)
    for j in range(n_j):
        lam = lams[j]
        np.add(lam, mus[j], item_prices)
        v_items = priced_items(space, item_prices)
        (b_all, _), (b_ne, _), (b_s4, _) = gem_maxima(space[2], lam)

        pp_all = -1.0e18
        for s in range(min_pp, max_pp + 1):
            v = points[s] - lam[0] * s
            if v > pp_all:
                pp_all = v
            pp_prefix[s - min_pp] = pp_all

        for k in range(GEM_BUDGET + 1):
            v_elem[j, k] = v_items + pp_all + k * b_all + (GEM_BUDGET - k) * b_ne + _BOUND_EPS
            pp_hi = min(max_pp, max(min_pp, max_pre_pp + STAT_GEM_GAIN_NORMAL * k))
            v_free[j, k] = v_items + pp_prefix[pp_hi - min_pp] + k * b_all + (GEM_BUDGET - k) * b_s4 + _BOUND_EPS
    return v_elem, v_free


@jit(nopython=True, cache=True)
def _optimize_10p_at(space, points, pp_box, max_pre_pp, target_post, pre_lo, k_caps, init_lam):
    """Subgradient optimization over signed `(lam, mu >= 0)` under exact `(ke, kf)` gem caps; returns `(lam, mu, win)`.

    Allows `lam[d] < 0` for `d in 1..4` whenever `0 < target_post[d] < MAX_STAT` (exact equality `S_d + gain_d g_d = t_d`).
    """
    gems = space[2]
    min_pp, max_pp = pp_box
    ke, kf = int(k_caps[0]), int(k_caps[1])
    pp_hi_f = min(max_pp, max(min_pp, max_pre_pp + STAT_GEM_GAIN_NORMAL * kf))
    lam = init_lam.copy()
    free_sign = np.empty(5, dtype=np.bool_)
    for d in range(5):
        free_sign[d] = d > 0 and 0.0 < target_post[d] < MAX_STAT
        if not free_sign[d]:
            lam[d] = max(0.0, lam[d])
    mu = np.zeros(5, dtype=np.float64)
    best_lam, best_mu = lam.copy(), mu.copy()
    best_win = np.empty(9, dtype=np.int64)
    win = np.empty(9, dtype=np.int64)
    best_b = 1.0e18
    item_prices = np.empty(5)
    g_lam, g_mu = np.empty(5), np.empty(5)
    steps = _PINCER_SUBGRAD_STEPS
    step, decay = 3.0, 0.005 ** (1.0 / steps)

    for _ in range(steps):
        np.add(lam, mu, item_prices)
        v_items = priced_items(space, item_prices, win)
        selected_stats(space, win, g_mu)
        g_lam[:] = g_mu
        (b_all, g_all), (b_ne, g_ne), (b_s4, g_s4) = gem_maxima(gems, lam)
        pp_f, s_f = points_conjugate(points, lam[0], min_pp, pp_hi_f)
        pp_all, s_all = points_conjugate(points, lam[0], pp_hi_f + 1, max_pp)
        if pp_f >= pp_all:
            pp_all, s_all = pp_f, s_f
        val_e = pp_all + ke * b_all + (GEM_BUDGET - ke) * b_ne
        val_f = pp_f + kf * b_all + (GEM_BUDGET - kf) * b_s4
        if val_e <= val_f:
            value, cap, other, stat = val_e, ke, g_ne, s_all
        else:
            value, cap, other, stat = val_f, kf, g_s4, s_f
        add_gems(g_lam, gems, g_all, cap)
        add_gems(g_lam, gems, other, GEM_BUDGET - cap)
        g_lam[0] -= stat

        bound = v_items + (value + _BOUND_EPS)
        for d in range(1, 5):
            bound -= lam[d] * target_post[d]
            g_lam[d] -= target_post[d]
        for d in range(5):
            if pre_lo[d] > 0.0:
                bound -= mu[d] * pre_lo[d]
                g_mu[d] -= pre_lo[d]
            else:
                g_mu[d] = 0.0
        if bound < best_b:
            best_b = bound
            best_lam[:], best_mu[:], best_win[:] = lam, mu, win
        n2 = 0.0
        for d in range(5):
            n2 += g_lam[d] * g_lam[d] + g_mu[d] * g_mu[d]
        norm = np.sqrt(n2)
        if norm < 1.0e-9:
            break
        for d in range(5):
            nl = lam[d] - step * g_lam[d] / norm
            lam[d] = nl if free_sign[d] else max(0.0, nl)
            mu[d] = max(0.0, mu[d] - step * g_mu[d] / norm)
        step *= decay
    return best_lam, best_mu, best_win


@jit(nopython=True, cache=True)
def _cell_relief(cells_ft, cells_ff, prices, relief=None):
    """Keep the same reachable timing pair across all price vectors in a proof row."""
    if relief is None:
        relief = np.empty((len(cells_ft), len(prices)))
    for k in range(len(cells_ft)):
        for j in range(len(prices)):
            relief[k, j] = timing_relief(prices[j], cells_ft[k], cells_ff[k])
    return relief


@jit(inline="always")
def _all_ge_req(v_plus_r, prices, cm, fm, req):
    for j in range(v_plus_r.shape[0]):
        if v_plus_r[j] - prices[j, 1] * cm - prices[j, 2] * fm <= req:
            return False
    return True


@jit(nopython=True, cache=True)
def _ceiling_peak(shapes, cell_start, multipliers, cmfm_box, dual):
    """Fast coarse-grid peak finder for placing initial Base dual cutting planes (any target is sound)."""
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm = cmfm_box
    values, prices, relief = dual
    n_u, n_j = shapes.shape[0], values.shape[0]
    best, bu, bcm, bfm = 0.0, 0, min_cm, min_fm
    v_plus_r = np.empty(n_j, dtype=np.float64)
    c_max, f_max = combo[max_cm], fever[max_fm]
    step_u = 4 if n_u >= 64 else 1
    for pass_i in range(2):
        stride_u = 16 if (pass_i == 0 and n_u >= 64) else step_u
        for u in range(0, n_u, stride_u):
            if pass_i == 1 and n_u >= 64 and (u & 15) == 0:
                continue
            a, e, f, g = shapes[u, 0], shapes[u, 1], shapes[u, 2], shapes[u, 3]
            # Seed placement samples shapes and can relax each price over all their cells.
            lo, hi = cell_start[u], cell_start[u + 1]
            for j in range(n_j):
                v_plus_r[j] = values[j] + np.max(relief[lo:hi, j])
            if not _all_ge_req(v_plus_r, prices, min_cm, min_fm, best / ((a * c_max + f) * f_max + (e * c_max + g))):
                continue
            for cc0 in range(min_cm, max_cm + 1, 32):
                cc1 = min(cc0 + 31, max_cm)
                ac_top, bc_top = a * combo[cc1] + f, e * combo[cc1] + g
                for cf0 in range(min_fm, max_fm + 1, 32):
                    cf1 = min(cf0 + 31, max_fm)
                    f_cf1 = fever[cf1]
                    if not _all_ge_req(v_plus_r, prices, cc0, cf0, best / (ac_top * f_cf1 + bc_top)):
                        continue
                    for cm in range(cc0, cc1 + 1, 2):
                        al, be = a * combo[cm] + f, e * combo[cm] + g
                        if not _all_ge_req(v_plus_r, prices, cm, cf0, best / (al * f_cf1 + be)):
                            continue
                        for fm in range(cf0, cf1 + 1, 2):
                            sh = al * fever[fm] + be
                            req = best / sh
                            bm = 1.0e18
                            for j in range(n_j):
                                bv = v_plus_r[j] - prices[j, 1] * cm - prices[j, 2] * fm
                                if bv <= req:
                                    bm = -1.0
                                    break
                                if bv < bm:
                                    bm = bv
                            if bm > 0.0:
                                best, bu, bcm, bfm = bm * sh, u, cm, fm
    return best, bu, bcm, bfm


@jit(nopython=True, cache=True)
def _tighten_box_2d(vr_max, prices, max_shape, multipliers, box4, num_floor):
    """Exact 4-sided 2D upper-bound bounding box over [min_cm..max_cm] x [min_fm..max_fm]."""
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm = box4
    a_m, e_m, f_m, g_m = max_shape
    n_j = vr_max.shape[0]
    lo_cm, hi_cm, lo_fm, hi_fm = MAX_STAT, -1, MAX_STAT, -1
    thresh = num_floor - 1.0
    for cm in range(min_cm, max_cm + 1):
        c = combo[cm]
        al, be = a_m * c + f_m, e_m * c + g_m
        for fm in range(min_fm, max_fm + 1):
            sh = al * fever[fm] + be
            b_hi = 1.0e18
            for j in range(n_j):
                bv = vr_max[j] - prices[j, 1] * cm - prices[j, 2] * fm
                if bv < b_hi:
                    b_hi = bv
            if b_hi * sh >= thresh:
                lo_cm, hi_cm = min(lo_cm, cm), max(hi_cm, cm)
                lo_fm, hi_fm = min(lo_fm, fm), max(hi_fm, fm)
    return lo_cm, hi_cm, lo_fm, hi_fm


@jit(nopython=True, cache=True)
def _fg_dual_ceiling_jit(sh_e, u_mm, box4, lams_nn, ve_nn, combo, fever):
    """Sample dual bounds on a 5 by 5 grid to set the initial search floor."""
    min_cm, max_cm, min_fm, max_fm = box4
    best = 0.0
    for u in range(len(sh_e)):
        a, e, f, g = sh_e[u]
        ft, ff = u_mm[u, 0], u_mm[u, 2]
        for i in range(5):
            cm = min_cm + (max_cm - min_cm) * i // 4
            al, be = a * combo[cm] + f, e * combo[cm] + g
            for k in range(5):
                fm = min_fm + (max_fm - min_fm) * k // 4
                bound = 1.0e30
                for j in range(len(ve_nn)):
                    p = lams_nn[j]
                    bound = min(bound, ve_nn[j] - p[1]*cm - p[2]*fm - p[3]*ft - p[4]*ff)
                best = max(best, bound * (al * fever[fm] + be))
    return best


def winner_ids(orig_ids, wins):
    ids = orig_ids[wins]
    ids[:, 6:].sort(axis=1)
    return list(dict.fromkeys(map(tuple, ids.tolist())))


def _clip_cmfm_box(
    eff_arr: np.ndarray,
    dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    cmfm_box: tuple[int, int, int, int],
    curves: StatCurves,
    threshold: float,
) -> tuple[int, int, int, int]:
    """Soundly tighten all 4 sides of `[min_cm..max_cm] x [min_fm..max_fm]` using the 2D joint Base dual envelope."""
    values, prices, relief = dual
    if eff_arr.shape[0] == 0 or threshold <= 0.0:
        return cmfm_box
    combo, fever = curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]
    vr_max = values + relief.max(axis=0)
    a_m, e_m, f_m, g_m = eff_arr.max(axis=0)
    return _tighten_box_2d(vr_max, prices, (a_m, e_m, f_m, g_m), (combo, fever), cmfm_box, threshold)


def _initial_dual(space: tuple, orig_ids: np.ndarray, curves: StatCurves, surface_pack: tuple, boxes: tuple):
    shapes, cell_start, cells_ft, cells_ff = surface_pack
    pp_box, cmfm_box = boxes
    points = curves.f64["Perfect Points"]
    multipliers = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])
    count = 2 + _INIT_SHARPEN
    prices = np.empty((count, 5))
    values = np.empty(count)
    relief = np.empty((len(cells_ft), count))
    wins = np.empty((count, 9), dtype=np.int64)
    used = np.empty(5)
    caps = gem_price_caps(space[2])
    prices[0], prices[1] = caps, 0.7 * caps
    prices[:2, 0] = 0.8, 1.4
    for j in range(count):
        if j >= 2:
            dual = values[:j], prices[:j], relief[:, :j]
            _, u, cm, fm = _ceiling_peak(shapes, cell_start, multipliers, cmfm_box, dual)
            span = slice(cell_start[u], cell_start[u + 1])
            target, initial = peak_target(cm, fm, cells_ft[span], cells_ff[span], values[:j], prices[:j])
            _, prices[j] = optimize_prices(space, points, pp_box, target, initial, _SUBGRAD_STEPS)
        values[j] = eval_vertex(space, points, pp_box, prices[j], used, wins[j])
        _cell_relief(cells_ft, cells_ff, prices[j:j + 1], relief[:, j:j + 1])
    return values, prices, relief, winner_ids(orig_ids, wins)
