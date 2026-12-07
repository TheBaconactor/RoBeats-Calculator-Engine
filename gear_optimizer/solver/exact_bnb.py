"""Unified Exact Voronoi Multi-Vertex Dual-Ceiling Branch-and-Bound solver for Base and Force Greats (FG).

For any non-negative price vector lambda in R^5_{>=0} on (PP, CM, FM, FT, FF), pricing every item, gem, and fixed stat
row yields an additive shortfall Delta_lambda(x) >= 0 and an exact upper bound B_lambda(u, CM, FM) on the base value
e + pp(PP) of any loadout reaching surface u at clamped stats (CM, FM) (sound for arbitrary stats including > 160 custom
gear because lambda >= 0).

Both Base and FG share the exact same dual and BnB machinery:
- Base surface u requires base >= T / Phi_u(CM, FM).
- FG >0-Great surface u has exact Great base <= (2/3)(2P+S) + 150 on both 1- and 2-color songs, giving
  FG_score(u) <= (Phi_u - Psi_u / 3)(e + pp) - c_pp * Psi_u with c_pp = (2/3) * pp(min_PP) - 150, hence
  base >= (T + c_pp * Psi_u(CM, FM)) / (Phi_u(CM, FM) - Psi_u(CM, FM) / 3).

Surviving (u, CM, FM) points are partitioned on the GPU into Voronoi pieces with 8x8 spatial sub-boxes. A single
multi-vertex Branch-and-Bound DFS per active piece applies exact stat-cap overflow penalties, mini-signature symmetry
breaking, and an 8x8 sub-box leaf filter (stat caps + 90-gem min reachability).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import (
    ELEMENT_GEM_GAIN,
    GEM_BUDGET,
    MAX_STAT,
    STAT_GEM_ELEMENT_GAIN,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_NORMAL,
)

from .fg_scoring import score_fg_base_components
from .ga_selection import GaSelection, select_top_effective
from .gem_search import GemMemo
from .genetic_pipeline import GaInputs, one_swap_neighborhood

_BOUND_EPS = 1.0e-5
_INIT_SHARPEN = 4
_SUBGRAD_STEPS = 50
_MIN_CUT_GAIN = 0.05
_SUB_SIDE = 8
_SUB_BINS = _SUB_SIDE * _SUB_SIDE
_MAX_VERTICES = 32
_BASE_EXACT_CAP = 131_072
_FG_EXACT_CAP = 65_536
_STAT_GAINS = (
    STAT_GEM_GAIN_NORMAL,
    STAT_GEM_GAIN_NORMAL,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_FEVER,
)

BatchEvaluator = Callable[[np.ndarray, int, Callable[[], None] | None], tuple[np.ndarray, np.ndarray]]
SeedPolishEvaluator = Callable[[np.ndarray, Callable[[], None] | None], tuple[np.ndarray, np.ndarray, np.ndarray]]
VoronoiScanner = Callable[
    [
        tuple[np.ndarray, np.ndarray | None, np.ndarray],
        np.ndarray,
        tuple[np.ndarray, np.ndarray],
        tuple[int, int, int, int],
        tuple[float, float, bool],
    ],
    tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int], tuple[np.ndarray, np.ndarray, np.ndarray] | None],
]


@dataclass(frozen=True, slots=True)
class ExactCallbacks:
    """GPU device callbacks supplied by pipeline.solve (seed+polish and Voronoi/sub-box scan)."""

    seed_and_polish: SeedPolishEvaluator
    voronoi_scan: VoronoiScanner


@dataclass(frozen=True, slots=True)
class DualState:
    """Reusable song-level priced space, effective tables, and sharpened Base dual vertices handed to FG."""

    space: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]
    orig_ids: np.ndarray
    gear_rank: np.ndarray
    mini_sig: np.ndarray
    min_s: np.ndarray
    max_s: np.ndarray
    values: np.ndarray
    prices: np.ndarray


@dataclass(frozen=True, slots=True)
class ExactBaseSolve:
    """Result of the exact Voronoi BnB Base search."""

    selection: GaSelection
    dual: DualState
    certified_top1: bool
    certified_top_k: bool
    survivors_evaluated: int


@dataclass(frozen=True, slots=True)
class ExactFgSolve:
    """Result of the exact Voronoi BnB FG search extending Base top-K with provably optimal >0-Great FG loadouts."""

    fg_rows: dict[tuple[int, ...], Any]
    outside_loadouts: tuple[np.ndarray, np.ndarray, np.ndarray]  # (genomes, base_results, base_stats)
    certified_top1: bool
    certified_top_k: bool


# --- 1. Exact Pareto & Dominance Surface Extraction (Base and FG) ---------------------------------------------


@jit(inline="always")
def _fill_corners(a, e, f, g, box4, out):
    c0, c1, f0, f1 = box4
    a0, b0 = a * c0 + f, e * c0 + g
    a1, b1 = a * c1 + f, e * c1 + g
    out[0], out[1], out[2], out[3] = a0 * f0 + b0, a0 * f1 + b0, a1 * f0 + b1, a1 * f1 + b1


@jit(inline="always")
def _base_beats_fg(bp4, up4, uq4, b_lo, b_hi, margin):
    for k in range(4):
        dk = up4[k] - bp4[k]
        if dk * (b_hi if dk > 0.0 else b_lo) - uq4[k] + margin > 0.0:
            return False
    return True


@jit(nopython=True, cache=True)
def _build_cells_csr(n_u, counts, tri_u, tri_ft, tri_ff, n_tri):
    cstart = np.empty(n_u + 1, dtype=np.int32)
    cur = 0
    for i in range(n_u):
        cstart[i] = cur
        cur += counts[i]
    cstart[n_u] = cur
    wpos = cstart[:-1].copy()
    cft = np.empty(n_tri, dtype=np.int32)
    cff = np.empty(n_tri, dtype=np.int32)
    for k in range(n_tri):
        u = tri_u[k]
        p = wpos[u]
        cft[p], cff[p] = tri_ft[k], tri_ff[k]
        wpos[u] = p + 1
    mm = np.empty((n_u, 4), dtype=np.int32)
    for u in range(n_u):
        mn_ft = mn_ff = MAX_STAT
        mx_ft = mx_ff = 0
        for k in range(cstart[u], cstart[u + 1]):
            ft, ff = cft[k], cff[k]
            if ft < mn_ft:
                mn_ft = ft
            if ft > mx_ft:
                mx_ft = ft
            if ff < mn_ff:
                mn_ff = ff
            if ff > mx_ff:
                mx_ff = ff
        mm[u, 0], mm[u, 1], mm[u, 2], mm[u, 3] = mn_ft, mx_ft, mn_ff, mx_ff
    return cstart, cft, cff, mm


@jit(nopython=True, cache=True)
def _grow_tri(tri_u, tri_ft, tri_ff, n_tri):
    cap = tri_u.shape[0] * 2
    nu = np.empty(cap, dtype=np.int32)
    nft = np.empty(cap, dtype=np.int32)
    nff = np.empty(cap, dtype=np.int32)
    nu[:n_tri], nft[:n_tri], nff[:n_tri] = tri_u[:n_tri], tri_ft[:n_tri], tri_ff[:n_tri]
    return nu, nft, nff


@jit(nopython=True, cache=True)
def _hash_base_shapes(body_fever, body_normal, head_coeffs):
    used = body_fever.shape[0]
    cap = 1
    while cap < used * 4 + 16:
        cap <<= 1
    mask = cap - 1
    ht_key = np.full((cap, 5), -1, dtype=np.int64)
    ht_val = np.empty(cap, dtype=np.int32)
    pool_to_u = np.full(used, -1, dtype=np.int32)
    shapes = np.empty((used, 4), dtype=np.float64)
    n_u = 0
    for p in range(used):
        bf = np.int64(body_fever[p])
        c0, c1 = np.int64(head_coeffs[p, 0]), np.int64(head_coeffs[p, 1])
        c2, c3 = np.int64(head_coeffs[p, 2]), np.int64(head_coeffs[p, 3])
        h = (bf * 1000003 ^ c0 * 9176 ^ c1 * 2654435761 ^ c2 * 40503 ^ c3 * 12289) & mask
        while ht_key[h, 0] != -1:
            if ht_key[h, 0] == bf and ht_key[h, 1] == c0 and ht_key[h, 2] == c1 and ht_key[h, 3] == c2 and ht_key[h, 4] == c3:
                pool_to_u[p] = ht_val[h]
                break
            h = (h + 1) & mask
        else:
            ht_key[h, 0], ht_key[h, 1], ht_key[h, 2], ht_key[h, 3], ht_key[h, 4] = bf, c0, c1, c2, c3
            ht_val[h] = n_u
            pool_to_u[p] = n_u
            rf, rn = c3 * 0.01, c2 * 0.01
            shapes[n_u, 0], shapes[n_u, 1] = float(bf) + rf, float(body_normal[p]) + rn
            shapes[n_u, 2], shapes[n_u, 3] = float(c1) - rf, float(c0) - rn
            n_u += 1
    return pool_to_u, shapes[:n_u]


@jit(nopython=True, cache=True)
def _extract_base_surfaces(grid_offset, grid_count, pool_arrays, ftff_box):
    """Deduplicate reachable Base surfaces and keep only non-dominated lower-left Pareto (ft, ff) cells."""
    body_fever, body_normal, head_coeffs = pool_arrays
    min_ft, max_ft, min_ff, max_ff = ftff_box
    pool_to_u, shapes = _hash_base_shapes(body_fever, body_normal, head_coeffs)
    n_u = shapes.shape[0]
    side = MAX_STAT + 1
    pref_a = np.full((side, side), -1.0, dtype=np.float64)
    pref_ba = np.full((side, side), -1.0, dtype=np.float64)
    pref_bf = np.full((side, side), -1.0, dtype=np.float64)
    min_ff_seen = np.full(n_u, 1 << 30, dtype=np.int32)
    counts = np.zeros(n_u, dtype=np.int32)
    tri_u = np.empty(4096, dtype=np.int32)
    tri_ft = np.empty(4096, dtype=np.int32)
    tri_ff = np.empty(4096, dtype=np.int32)
    n_tri = 0

    for ft in range(min_ft, max_ft + 1):
        for ff in range(min_ff, max_ff + 1):
            pa = ba = bf_v = -1.0
            if ft > min_ft:
                pa, ba, bf_v = pref_a[ft - 1, ff], pref_ba[ft - 1, ff], pref_bf[ft - 1, ff]
            if ff > min_ff:
                pa = max(pa, pref_a[ft, ff - 1])
                if pref_bf[ft, ff - 1] > bf_v or (pref_bf[ft, ff - 1] == bf_v and pref_ba[ft, ff - 1] > ba):
                    ba, bf_v = pref_ba[ft, ff - 1], pref_bf[ft, ff - 1]
            off, cnt = grid_offset[ft, ff], grid_count[ft, ff]
            c_max_a, c_ba, c_bf = pa, ba, bf_v
            for k in range(off, off + cnt):
                u = pool_to_u[k]
                au, fu = shapes[u, 0], shapes[u, 2]
                if au > c_max_a:
                    c_max_a = au
                if fu > c_bf or (fu == c_bf and au > c_ba):
                    c_ba, c_bf = au, fu
            for k in range(off, off + cnt):
                u = pool_to_u[k]
                if ff >= min_ff_seen[u]:
                    continue
                au, fu = shapes[u, 0], shapes[u, 2]
                if (fu <= 1e-12 and (pa >= au - 1e-12 or c_max_a > au + 1e-12)) or (ba >= au - 1e-12 and bf_v >= fu - 1e-12):
                    continue
                min_ff_seen[u] = ff
                counts[u] += 1
                if n_tri == tri_u.shape[0]:
                    tri_u, tri_ft, tri_ff = _grow_tri(tri_u, tri_ft, tri_ff, n_tri)
                tri_u[n_tri], tri_ft[n_tri], tri_ff[n_tri] = u, ft, ff
                n_tri += 1
            pref_a[ft, ff], pref_ba[ft, ff], pref_bf[ft, ff] = c_max_a, c_ba, c_bf

    active_u = np.flatnonzero(counts > 0).astype(np.int32)
    order = np.argsort(-shapes[active_u, 0])
    n_active = active_u.shape[0]
    u_remap = np.full(n_u, -1, dtype=np.int32)
    active_shapes = np.empty((n_active, 4), dtype=np.float64)
    active_counts = np.empty(n_active, dtype=np.int32)
    for idx in range(n_active):
        u = active_u[order[idx]]
        u_remap[u] = idx
        active_shapes[idx] = shapes[u]
        active_counts[idx] = counts[u]
    for idx in range(n_tri):
        tri_u[idx] = u_remap[tri_u[idx]]
    cstart, cft, cff, mm = _build_cells_csr(n_active, active_counts, tri_u, tri_ft, tri_ff, n_tri)
    return active_shapes, cstart, cft, cff, mm


@jit(nopython=True, cache=True)
def _pattern_head_greats(pattern_words, head_len):
    n_pat = pattern_words.shape[0]
    h = min(head_len, 100)
    pat_has_g = np.zeros(n_pat, dtype=np.bool_)
    head_gc = np.zeros((n_pat, 4), dtype=np.int32)
    for p in range(n_pat):
        if (pattern_words[p, 4] | pattern_words[p, 5] | pattern_words[p, 6] | pattern_words[p, 7]) != 0:
            n_gn = n_gf = s_gn = s_gf = 0
            for bi in range(h):
                w, b = bi >> 5, bi & 31
                if ((pattern_words[p, 4 + w] >> b) & 1) != 0:
                    if ((pattern_words[p, w] >> b) & 1) != 0:
                        n_gf += 1
                        s_gf += bi + 1
                    else:
                        n_gn += 1
                        s_gn += bi + 1
            if n_gn > 0 or n_gf > 0:
                pat_has_g[p] = True
                head_gc[p, 0], head_gc[p, 1], head_gc[p, 2], head_gc[p, 3] = n_gn, n_gf, s_gn, s_gf
    return pat_has_g, head_gc


@jit(nopython=True, cache=True)
def _fg_frontier_cells_and_box(frontier_idx_by_stat, pool_arrays, notes, multipliers, boxes, dual_base, fg_params):
    """Collect Pareto-minimal (ft, ff) cells per FG frontier fid, compute fid's exact relief & max_bf, and tighten
    (min_cm, max_cm, min_fm, max_fm) via 16-bucket (body_fever, dual_relief) upper-bound screening."""
    f_offsets, f_lengths, _pids, _pwords, counts, _hc = pool_arrays
    head_len, body_total = notes
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm, min_ft, max_ft, min_ff, max_ff = boxes
    values, prices = dual_base
    threshold, c_pp = fg_params
    n_f, n_j = f_offsets.shape[0], values.shape[0]

    min_ff_f = np.full(n_f, 1 << 30, dtype=np.int32)
    f_cnt = np.zeros(n_f, dtype=np.int32)
    f_mm = np.empty((n_f, 4), dtype=np.int32)
    f_mm[:, 0], f_mm[:, 1], f_mm[:, 2], f_mm[:, 3] = MAX_STAT, 0, MAX_STAT, 0
    f_rel = np.full((n_f, n_j), -1.0e18, dtype=np.float64)
    side_sq = (max_ft - min_ft + 1) * (max_ff - min_ff + 1)
    c_fid, c_ft, c_ff = np.empty(side_sq, dtype=np.int32), np.empty(side_sq, dtype=np.int32), np.empty(side_sq, dtype=np.int32)
    n_cells = 0
    for ft in range(min_ft, max_ft + 1):
        for ff in range(min_ff, max_ff + 1):
            fid = frontier_idx_by_stat[ft, ff]
            if fid >= 0 and ff < min_ff_f[fid]:
                min_ff_f[fid] = ff
                f_cnt[fid] += 1
                f_mm[fid, 0], f_mm[fid, 1] = min(f_mm[fid, 0], ft), max(f_mm[fid, 1], ft)
                f_mm[fid, 2], f_mm[fid, 3] = min(f_mm[fid, 2], ff), max(f_mm[fid, 3], ff)
                for j in range(n_j):
                    r_v = -prices[j, 3] * ft - prices[j, 4] * ff
                    if r_v > f_rel[fid, j]:
                        f_rel[fid, j] = r_v
                c_fid[n_cells], c_ft[n_cells], c_ff[n_cells] = fid, ft, ff
                n_cells += 1

    f_max_bf = np.zeros(n_f, dtype=np.int32)
    g_max_bf = 0
    for fid in range(n_f):
        if f_cnt[fid] == 0:
            continue
        mx = 0
        for r in range(f_offsets[fid], f_offsets[fid] + f_lengths[fid]):
            if counts[r, 0] > mx:
                mx = counts[r, 0]
        f_max_bf[fid] = mx
        if mx > g_max_bf:
            g_max_bf = mx

    nb = 16
    b_bf = np.full(nb, -1, dtype=np.int32)
    b_vr = np.full((nb, n_j), -1.0e18, dtype=np.float64)
    step = (g_max_bf // nb) + 1
    for fid in range(n_f):
        if f_cnt[fid] == 0:
            continue
        bf = f_max_bf[fid]
        b = min(nb - 1, bf // step)
        if bf > b_bf[b]:
            b_bf[b] = bf
        for j in range(n_j):
            v = values[j] + f_rel[fid, j]
            if v > b_vr[b, j]:
                b_vr[b, j] = v

    s_head = head_len * (head_len + 1) / 200.0
    f_h = float(head_len) - s_head
    lo_cm, hi_cm, lo_fm, hi_fm = MAX_STAT, -1, MAX_STAT, -1
    for b in range(nb):
        if b_bf[b] < 0:
            continue
        a_m, e_m = float(b_bf[b]) + s_head, float(body_total - b_bf[b])
        nf = threshold if c_pp >= 0.0 else max(0.0, threshold + c_pp * ((a_m * combo[max_cm] + f_h) * fever[max_fm] + e_m * combo[max_cm]))
        th = nf - 1.0
        for cm in range(min_cm, max_cm + 1, 2):
            cm1 = min(cm + 1, max_cm)
            c = combo[cm1]
            al, be = a_m * c + f_h, e_m * c
            for fm in range(min_fm, max_fm + 1, 2):
                fm1 = min(fm + 1, max_fm)
                sh = al * fever[fm1] + be
                b_hi = 1.0e18
                for j in range(n_j):
                    bv = b_vr[b, j] - prices[j, 1] * cm - prices[j, 2] * fm
                    if bv < b_hi:
                        b_hi = bv
                if b_hi * sh >= th:
                    lo_cm, hi_cm = min(lo_cm, cm), max(hi_cm, cm1)
                    lo_fm, hi_fm = min(lo_fm, fm), max(hi_fm, fm1)

    fc_start = np.empty(n_f + 1, dtype=np.int32)
    cur = 0
    for fid in range(n_f):
        fc_start[fid] = cur
        cur += f_cnt[fid]
    fc_start[n_f] = cur
    wpos = fc_start[:-1].copy()
    fc_ft, fc_ff = np.empty(n_cells, dtype=np.int32), np.empty(n_cells, dtype=np.int32)
    for k in range(n_cells):
        fid = c_fid[k]
        p = wpos[fid]
        fc_ft[p], fc_ff[p] = c_ft[k], c_ff[k]
        wpos[fid] = p + 1
    return f_cnt, f_mm, f_rel, f_max_bf, (fc_start, fc_ft, fc_ff), (lo_cm, hi_cm, lo_fm, hi_fm)


@jit(nopython=True, cache=True)
def _fid_base_min_corners(frontier_idx_by_stat, f_cnt, tl_arrays, ftff_box, corners):
    """Exact per-frontier minimum 0-Great Base corners over every (ft, ff) cell mapping to `fid` (zero monotonicity assumption)."""
    tl_off, tl_cnt, tl_bf, tl_bn, tl_hc = tl_arrays
    min_ft, max_ft, min_ff, max_ff = ftff_box
    n_f = f_cnt.shape[0]
    fid_b4 = np.full((n_f, 4), 1.0e30, dtype=np.float64)
    has_b = np.zeros(n_f, dtype=np.bool_)
    cell_best, tmp = np.empty(4, dtype=np.float64), np.empty(4, dtype=np.float64)
    for ft in range(min_ft, max_ft + 1):
        for ff in range(min_ff, max_ff + 1):
            fid = frontier_idx_by_stat[ft, ff]
            if fid < 0 or f_cnt[fid] == 0:
                continue
            off, cnt = tl_off[ft, ff], tl_cnt[ft, ff]
            if cnt <= 0:
                has_b[fid] = False
                fid_b4[fid, :] = -1.0
                continue
            cell_best[:] = -1.0
            for k in range(off, off + cnt):
                rf, rn = tl_hc[k, 3] * 0.01, tl_hc[k, 2] * 0.01
                _fill_corners(
                    float(tl_bf[k]) + rf, float(tl_bn[k]) + rn,
                    float(tl_hc[k, 1]) - rf, float(tl_hc[k, 0]) - rn, corners, tmp,
                )
                if tmp[3] > cell_best[3]:
                    cell_best[:] = tmp
            if fid_b4[fid, 3] > 0.0:
                has_b[fid] = True
                for d in range(4):
                    if cell_best[d] < fid_b4[fid, d]:
                        fid_b4[fid, d] = cell_best[d]
    return fid_b4, has_b


@jit(nopython=True, cache=True)
def _extract_fg_surfaces(
    frontier_idx_by_stat, pool_arrays, tl_arrays, notes, multipliers, boxes, dual_base, fg_params
):
    """O(n_rows) single-pass exact >0-Great FG surface extraction: inspects each active frontier's rows at most once,
    applying 16-bucket 2D box clipping, exact per-cell Base-dominance pruning, and stride-16 dual pre-filtering."""
    f_offsets, f_lengths, pattern_ids, pattern_words, counts, head_coeffs = pool_arrays
    head_len, body_total = notes
    combo, fever = multipliers
    _c0, _c1, _f0, _f1, min_ft, max_ft, min_ff, max_ff = boxes
    values, prices = dual_base
    threshold, c_pp = fg_params
    n_f, n_j = f_offsets.shape[0], values.shape[0]
    pos_c = c_pp >= 0.0
    margin = float(head_len + body_total) + 2.0

    f_cnt, f_mm, f_rel, f_max_bf, f_csr, box4 = _fg_frontier_cells_and_box(
        frontier_idx_by_stat, pool_arrays, notes, multipliers, boxes, dual_base, fg_params
    )
    min_cm, max_cm, min_fm, max_fm = box4
    if min_cm > max_cm:
        return (
            np.empty((0, 4), dtype=np.float64), np.empty((0, 4), dtype=np.float64),
            np.empty(0, dtype=np.int32), np.empty((0, n_j), dtype=np.float64),
            np.empty((0, 4), dtype=np.int32), f_csr, box4,
        )
    corners = (combo[min_cm], combo[max_cm], fever[min_fm], fever[max_fm])
    c_max, f_max = corners[1], corners[3]
    pat_has_g, head_gc = _pattern_head_greats(pattern_words, head_len)
    fid_b4, has_b = _fid_base_min_corners(frontier_idx_by_stat, f_cnt, tl_arrays, (min_ft, max_ft, min_ff, max_ff), corners)

    n_rows_cap = 0
    for fid in range(n_f):
        if f_cnt[fid] > 0:
            n_rows_cap += f_lengths[fid]
    sh_eff, sh_g = np.empty((n_rows_cap, 4), dtype=np.float64), np.empty((n_rows_cap, 4), dtype=np.float64)
    u_fid = np.empty(n_rows_cap, dtype=np.int32)
    u_rel = np.empty((n_rows_cap, n_j), dtype=np.float64)
    u_mm = np.empty((n_rows_cap, 4), dtype=np.int32)
    n_u = 0

    s_head = head_len * (head_len + 1) / 200.0
    f_h = float(head_len) - s_head
    fid_v = np.empty(n_j, dtype=np.float64)
    up_tmp, uq_tmp = np.empty(4, dtype=np.float64), np.empty(4, dtype=np.float64)

    for fid in range(n_f):
        if f_cnt[fid] == 0:
            continue
        b_cell = 1.0e30
        for j in range(n_j):
            fv_j = values[j] + f_rel[fid, j]
            fid_v[j] = fv_j
            bv = fv_j - prices[j, 1] * min_cm - prices[j, 2] * min_fm
            if bv < b_cell:
                b_cell = bv
        if b_cell <= 0.0:
            continue
        phi_fid_hi = ((float(f_max_bf[fid]) + s_head) * c_max + f_h) * f_max + float(body_total - f_max_bf[fid]) * c_max
        if b_cell * phi_fid_hi < (threshold if pos_c else max(0.0, threshold + c_pp * phi_fid_hi)):
            continue
        bp4, has_base = fid_b4[fid], has_b[fid]
        for r in range(f_offsets[fid], f_offsets[fid] + f_lengths[fid]):
            pid = pattern_ids[r]
            bg = counts[r, 1]
            if bg == 0 and not pat_has_g[pid]:
                continue
            bf, bfg = counts[r, 0], counts[r, 2]
            hc, gc = head_coeffs[pid], head_gc[pid]
            rf, rn, rgf, rgn = hc[3] * 0.01, hc[2] * 0.01, gc[3] * 0.01, gc[2] * 0.01
            ag, eg, fg, gg = float(bfg) + rgf, float(bg - bfg) + rgn, float(gc[1]) - rgf, float(gc[0]) - rgn
            ae, ee = float(bf) + rf - ag / 3.0, float(body_total - bf) + rn - eg / 3.0
            fe, ge = float(hc[1]) - rf - fg / 3.0, float(hc[0]) - rn - gg / 3.0
            _fill_corners(ae, ee, fe, ge, corners, up_tmp)
            _fill_corners(ag, eg, fg, gg, corners, uq_tmp)
            for k in range(4):
                uq_tmp[k] *= c_pp
            req_all = (threshold + (uq_tmp[0] if pos_c else uq_tmp[3])) / up_tmp[3]
            if req_all > b_cell:
                continue
            if has_base and _base_beats_fg(bp4, up_tmp, uq_tmp, req_all, b_cell, margin):
                continue
            ok_tile = False
            for cc0 in range(min_cm, max_cm + 1, 16):
                cc1 = min(cc0 + 15, max_cm)
                c1v = combo[cc1]
                ac_t, bc_t = ae * c1v + fe, ee * c1v + ge
                cg_n = combo[cc0] if pos_c else c1v
                ag_n, bg_n = ag * cg_n + fg, eg * cg_n + gg
                for cf0 in range(min_fm, max_fm + 1, 16):
                    cf1 = min(cf0 + 15, max_fm)
                    f1v = fever[cf1]
                    fg_n = fever[cf0] if pos_c else f1v
                    rq = (threshold + c_pp * (ag_n * fg_n + bg_n)) / (ac_t * f1v + bc_t)
                    ok = True
                    for j in range(n_j):
                        if fid_v[j] - prices[j, 1] * cc0 - prices[j, 2] * cf0 < rq:
                            ok = False
                            break
                    if ok:
                        ok_tile = True
                        break
                if ok_tile:
                    break
            if not ok_tile:
                continue
            sh_eff[n_u, 0], sh_eff[n_u, 1], sh_eff[n_u, 2], sh_eff[n_u, 3] = ae, ee, fe, ge
            sh_g[n_u, 0], sh_g[n_u, 1], sh_g[n_u, 2], sh_g[n_u, 3] = ag, eg, fg, gg
            u_fid[n_u], u_rel[n_u], u_mm[n_u] = fid, f_rel[fid], f_mm[fid]
            n_u += 1

    return sh_eff[:n_u], sh_g[:n_u], u_fid[:n_u], u_rel[:n_u], u_mm[:n_u], f_csr, box4


# --- 2. Priced Loadout Space & Projected Lagrangian Dual (lambda >= 0) ---------------------------------------


def _build_priced_space(inputs: GaInputs):
    """Build compact `(space, orig_ids, min_clamped, max_gem)` in `[PP, CM, FM, FT, FF, elem]`.

    Pads empty gear slots or pools with < 3 minis using zero-stat id=0 rows so every pool runs through the exact solver.
    """
    cf = inputs.color_flags
    p_cols = (cf["is_p_ft"], cf["is_p_ff"], cf["is_p_fm"], cf["is_p_cm"], cf["is_p_pp"])
    s_cols = (cf["is_s_ft"], cf["is_s_ff"], cf["is_s_fm"], cf["is_s_cm"], cf["is_s_pp"])
    elem_w = np.array([2 * p_cols[k] + s_cols[k] for k in range(5)], dtype=np.int64)

    def to_row6(arr: np.ndarray) -> np.ndarray:
        out = np.empty((*arr.shape[:-1], 6), dtype=np.int64)
        out[..., :5] = arr[..., :5]
        out[..., 5] = arr[..., 5:10].astype(np.int64) @ elem_w
        return out

    fixed6 = to_row6(inputs.base_fixed_stats_arr)
    slot_rows, slot_ids, starts = [], [], [0]
    s_starts, s_counts = inputs.slot_start.tolist(), inputs.slot_count.tolist()
    for s in range(7):
        st, cnt = s_starts[s], s_counts[s]
        min_needed = 3 if s == 6 else 1
        rows = to_row6(inputs.item_stats[st : st + cnt]) if cnt > 0 else np.empty((0, 6), dtype=np.int64)
        ids = np.arange(st, st + cnt, dtype=np.int32) if cnt > 0 else np.empty(0, dtype=np.int32)
        if cnt < min_needed:
            pad = min_needed - cnt
            rows = np.vstack((rows, np.zeros((pad, 6), dtype=np.int64))) if cnt > 0 else np.zeros((pad, 6), dtype=np.int64)
            ids = np.concatenate((ids, np.zeros(pad, dtype=np.int32))) if cnt > 0 else np.zeros(pad, dtype=np.int32)
        slot_rows.append(rows)
        slot_ids.append(ids)
        starts.append(starts[-1] + rows.shape[0])
    items6 = np.concatenate(slot_rows, axis=0)
    orig_ids = np.concatenate(slot_ids, axis=0)
    starts_arr = np.asarray(starts, dtype=np.int64)

    gems6 = np.zeros((6, 6), dtype=np.int64)
    p_gem = (cf["is_p_pp"], cf["is_p_cm"], cf["is_p_fm"], cf["is_p_ft"], cf["is_p_ff"])
    s_gem = (cf["is_s_pp"], cf["is_s_cm"], cf["is_s_fm"], cf["is_s_ft"], cf["is_s_ff"])
    for d in range(5):
        gems6[d, d] = _STAT_GAINS[d]
        gems6[d, 5] = STAT_GEM_ELEMENT_GAIN * (2 * p_gem[d] + s_gem[d])
    gems6[5, 5] = ELEMENT_GEM_GAIN * (2 * cf["is_p_ov"] + cf["is_s_ov"])

    min_s, max_s = fixed6[:5].copy(), fixed6[:5].copy()
    for s in range(6):
        span = items6[starts_arr[s] : starts_arr[s + 1], :5]
        min_s += span.min(axis=0)
        max_s += span.max(axis=0)
    mspan = items6[starts_arr[6] : starts_arr[7], :5]
    for d in range(5):
        col = np.sort(mspan[:, d])
        min_s[d] += col[0] + col[1] + col[2]
        max_s[d] += col[-1] + col[-2] + col[-3]
    gains_arr = np.asarray(_STAT_GAINS, dtype=np.int64)
    return (
        (items6, starts_arr, gems6, fixed6),
        orig_ids,
        np.clip(min_s, 0, MAX_STAT),
        np.clip(max_s + GEM_BUDGET * gains_arr, 0, MAX_STAT),
    )


@jit(inline="always")
def _row_worth(row, prices):
    return (
        float(row[5]) + prices[0] * row[0] + prices[1] * row[1]
        + prices[2] * row[2] + prices[3] * row[3] + prices[4] * row[4]
    )


@jit(nopython=True, cache=True)
def _eval_vertex(space, points, pp_box, prices, used_out, winner_out):
    items, starts, gems, fixed = space
    min_pp, max_pp = pp_box
    used_out[:] = fixed[:5]
    total = _row_worth(fixed, prices)
    for s in range(6):
        best, chosen = -1.0e18, starts[s]
        for i in range(starts[s], starts[s + 1]):
            v = _row_worth(items[i], prices)
            if v > best:
                best, chosen = v, i
        total += best
        winner_out[s] = chosen
        used_out += items[chosen, :5]
    f1 = f2 = f3 = -1.0e18
    i1 = i2 = i3 = starts[6]
    for i in range(starts[6], starts[7]):
        v = _row_worth(items[i], prices)
        if v > f1:
            f3, i3, f2, i2, f1, i1 = f2, i2, f1, i1, v, i
        elif v > f2:
            f3, i3, f2, i2 = f2, i2, v, i
        elif v > f3:
            f3, i3 = v, i
    total += f1 + f2 + f3
    winner_out[6], winner_out[7], winner_out[8] = i1, i2, i3
    used_out += items[i1, :5] + items[i2, :5] + items[i3, :5]
    gbest, gchosen = 0.0, -1
    for g in range(gems.shape[0]):
        v = _row_worth(gems[g], prices)
        if v > gbest:
            gbest, gchosen = v, g
    total += GEM_BUDGET * gbest
    if gchosen >= 0:
        used_out += GEM_BUDGET * gems[gchosen, :5]
    pp_best, pp_stat = -1.0e18, min_pp
    for s in range(min_pp, max_pp + 1):
        v = points[s] - prices[0] * s
        if v > pp_best:
            pp_best, pp_stat = v, s
    total += pp_best
    used_out[0] -= pp_stat
    return total + _BOUND_EPS


@jit(nopython=True, cache=True)
def _optimize_vertex_at(space, points, pp_box, target_stats, init_prices, steps):
    cur = np.maximum(init_prices, 0.0)
    best_p = cur.copy()
    best_b = best_v = 1.0e18
    used = np.zeros(5, dtype=np.float64)
    winner = np.empty(9, dtype=np.int64)
    step, decay = 1.0, 0.02 ** (1.0 / steps)
    for _ in range(steps):
        v_tot = _eval_vertex(space, points, pp_box, cur, used, winner)
        bound = v_tot
        for d in range(1, 5):
            bound -= cur[d] * target_stats[d]
            used[d] -= target_stats[d]
        if bound < best_b:
            best_b, best_v = bound, v_tot
            best_p[:] = cur
        norm = np.sqrt(used[0] ** 2 + used[1] ** 2 + used[2] ** 2 + used[3] ** 2 + used[4] ** 2)
        if norm < 1.0e-9:
            break
        for d in range(5):
            nxt = cur[d] - step * used[d] / norm
            cur[d] = nxt if nxt > 0.0 else 0.0
        step *= decay
    return best_v, best_p


@jit(nopython=True, cache=True)
def _cell_relief(cell_start, cells_ft, cells_ff, prices):
    n_u, n_j = cell_start.shape[0] - 1, prices.shape[0]
    relief = np.empty((n_u, n_j), dtype=np.float64)
    for u in range(n_u):
        c0, c1 = cell_start[u], cell_start[u + 1]
        for j in range(n_j):
            p3, p4 = prices[j, 3], prices[j, 4]
            best = -1.0e18
            for k in range(c0, c1):
                val = -p3 * cells_ft[k] - p4 * cells_ff[k]
                if val > best:
                    best = val
            relief[u, j] = best
    return relief


@jit(inline="always")
def _all_ge_req(v_plus_r, prices, cm, fm, req):
    for j in range(v_plus_r.shape[0]):
        if v_plus_r[j] - prices[j, 1] * cm - prices[j, 2] * fm <= req:
            return False
    return True


@jit(nopython=True, cache=True)
def _ceiling_peak(shapes, multipliers, cmfm_box, dual):
    """Fast heuristic coarse-grid peak finder for placing initial dual cutting planes (any target is sound)."""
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
            a, e, f, g = shapes[u, 0], shapes[u, 1], shapes[u, 2], shapes[u, 3]
            for j in range(n_j):
                v_plus_r[j] = values[j] + relief[u, j]
            if not _all_ge_req(v_plus_r, prices, min_cm, min_fm, best / ((a * c_max + f) * f_max + (e * c_max + g))):
                continue
            for cc0 in range(min_cm, max_cm + 1, 32):
                cc1 = min(cc0 + 31, max_cm)
                ac_top, bc_top = a * combo[cc1] + f, e * combo[cc1] + g
                for cf0 in range(min_fm, max_fm + 1, 32):
                    cf1 = min(cf0 + 31, max_fm)
                    if not _all_ge_req(v_plus_r, prices, cc0, cf0, best / (ac_top * fever[cf1] + bc_top)):
                        continue
                    for cm in range(cc0, cc1 + 1, 2):
                        al, be = a * combo[cm] + f, e * combo[cm] + g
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
    """Exact 4-sided 2D upper-bound bounding box over [min_cm..max_cm] x [min_fm..max_fm] (~0.04 ms)."""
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
                if cm < lo_cm:
                    lo_cm = cm
                if cm > hi_cm:
                    hi_cm = cm
                if fm < lo_fm:
                    lo_fm = fm
                if fm > hi_fm:
                    hi_fm = fm
    return lo_cm, hi_cm, lo_fm, hi_fm


# --- 3. Exact Single-Pass Multi-Vertex BnB DFS with Overflow & 8x8 Sub-Box Leaf Filter -----------------------


@jit(nopython=True, cache=True)
def _prep_piece_tables(items, starts, orig_ids, mini_sigs, prices, primary_j):
    """Order slots by primary_j worth (equal-sig minis adjacent), plus item stats and suffix min lookahead."""
    n_items, n_j = items.shape[0], prices.shape[0]
    worth = np.empty((n_items, n_j), dtype=np.float64)
    for i in range(n_items):
        for j in range(n_j):
            worth[i, j] = _row_worth(items[i], prices[j])

    m0, m1 = starts[6], starts[7]
    n_mini = m1 - m0
    gear_max = np.empty((6, n_j), dtype=np.float64)
    order = np.empty(n_items, dtype=np.int64)
    for s in range(6):
        s0, s1 = starts[s], starts[s + 1]
        for j in range(n_j):
            gear_max[s, j] = worth[s0:s1, j].max()
        order[s0:s1] = s0 + np.argsort(-worth[s0:s1, primary_j])

    mini_top3 = np.empty(n_j, dtype=np.float64)
    for j in range(n_j):
        f1 = f2 = f3 = -1.0e18
        for i in range(m0, m1):
            v = worth[i, j]
            if v > f1:
                f3, f2, f1 = f2, f1, v
            elif v > f2:
                f3, f2 = f2, v
            elif v > f3:
                f3 = v
        mini_top3[j] = f1 + f2 + f3

    m_order = np.arange(m0, m1, dtype=np.int64)
    for a in range(1, n_mini):
        cur = m_order[a]
        cw, cs, cid = worth[cur, primary_j], mini_sigs[orig_ids[cur]], orig_ids[cur]
        b = a - 1
        while b >= 0:
            prev = m_order[b]
            pw, ps, pid = worth[prev, primary_j], mini_sigs[orig_ids[prev]], orig_ids[prev]
            if pw < cw - 1e-12 or (abs(pw - cw) <= 1e-12 and (ps > cs or (ps == cs and pid > cid))):
                m_order[b + 1] = prev
                b -= 1
            else:
                break
        m_order[b + 1] = cur
    order[m0:m1] = m_order

    gear_short = np.empty((m0, n_j), dtype=np.float64)
    gear_oid = np.empty(m0, dtype=np.int32)
    gear_st = np.empty((m0, 5), dtype=np.int32)
    for s in range(6):
        for pos in range(starts[s], starts[s + 1]):
            it = order[pos]
            gear_oid[pos], gear_st[pos] = orig_ids[it], items[it, :5]
            for j in range(n_j):
                d_v = gear_max[s, j] - worth[it, j]
                gear_short[pos, j] = d_v if d_v > 0.0 else 0.0

    mini_w = np.empty((n_mini, n_j), dtype=np.float64)
    mini_sig = np.empty(n_mini, dtype=np.int32)
    mini_oid = np.empty(n_mini, dtype=np.int32)
    mini_st = np.empty((n_mini, 5), dtype=np.int32)
    for k in range(n_mini):
        it = order[m0 + k]
        mini_oid[k], mini_sig[k] = orig_ids[it], mini_sigs[orig_ids[it]]
        mini_st[k], mini_w[k] = items[it, :5], worth[it]

    suf1 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    suf2 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    for j in range(n_j):
        b1 = b2 = -1.0e18
        for k in range(n_mini - 1, -1, -1):
            v = mini_w[k, j]
            if v > b1:
                b2, b1 = b1, v
            elif v > b2:
                b2 = v
            suf1[k, j], suf2[k, j] = b1, b1 + b2

    suf_min = np.zeros((7, 5), dtype=np.int32)
    msuf1 = np.empty((n_mini + 1, 5), dtype=np.int32)
    msuf2 = np.empty((n_mini + 1, 5), dtype=np.int32)
    for d in range(5):
        a = b = c = m1v = m2v = 1 << 30
        msuf1[n_mini, d], msuf2[n_mini, d] = m1v, m2v
        for k in range(n_mini - 1, -1, -1):
            v = mini_st[k, d]
            if v < a:
                c, b, a = b, a, v
            elif v < b:
                c, b = b, v
            elif v < c:
                c = v
            if v < m1v:
                m2v, m1v = m1v, v
            elif v < m2v:
                m2v = v
            msuf1[k, d], msuf2[k, d] = m1v, m1v + m2v
        suf_min[6, d] = a + b + c
        for s in range(5, -1, -1):
            suf_min[s, d] = suf_min[s + 1, d] + gear_st[starts[s] : starts[s + 1], d].min()

    return (
        (gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid),
        (gear_st, mini_st, suf_min, msuf1, msuf2),
    )


@jit(inline="always")
def _pen5(prices, j, ov):
    return prices[j, 0]*ov[0] + prices[j, 1]*ov[1] + prices[j, 2]*ov[2] + prices[j, 3]*ov[3] + prices[j, 4]*ov[4]


@jit(inline="always")
def _subbox_ok(f_st, leaf_sh, prices, sub_lim, sub_cp, sub_mn):
    n_sub, n_j = sub_lim.shape[0], leaf_sh.shape[0]
    if n_sub == 0:
        return True
    f0, f1, f2, f3, f4 = f_st[0], f_st[1], f_st[2], f_st[3], f_st[4]
    for sb in range(n_sub):
        need = 0
        if f1 < sub_mn[sb, 0]:
            need += (sub_mn[sb, 0] - f1 + STAT_GEM_GAIN_NORMAL - 1) // STAT_GEM_GAIN_NORMAL
        if f2 < sub_mn[sb, 1]:
            need += (sub_mn[sb, 1] - f2 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if f3 < sub_mn[sb, 2]:
            need += (sub_mn[sb, 2] - f3 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if f4 < sub_mn[sb, 3]:
            need += (sub_mn[sb, 3] - f4 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if need > GEM_BUDGET:
            continue
        o0 = float(f0 - sub_cp[sb, 0]) if f0 > sub_cp[sb, 0] else 0.0
        o1 = float(f1 - sub_cp[sb, 1]) if f1 > sub_cp[sb, 1] else 0.0
        o2 = float(f2 - sub_cp[sb, 2]) if f2 > sub_cp[sb, 2] else 0.0
        o3 = float(f3 - sub_cp[sb, 3]) if f3 > sub_cp[sb, 3] else 0.0
        o4 = float(f4 - sub_cp[sb, 4]) if f4 > sub_cp[sb, 4] else 0.0
        ok = True
        for j in range(n_j):
            pen = prices[j, 0]*o0 + prices[j, 1]*o1 + prices[j, 2]*o2 + prices[j, 3]*o3 + prices[j, 4]*o4
            if leaf_sh[j] + pen > sub_lim[sb, j]:
                ok = False
                break
        if ok:
            return True
    return False


@jit(nopython=True, cache=True)
def _dfs_piece(starts, tables, stat_tables, fixed5, piece_ctx, sub_ctx, out_genomes, start_written):
    """Single-pass exact multi-vertex DFS with stat-cap overflow penalties and 8x8 sub-box leaf filtering."""
    gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid = tables
    gear_st, mini_st, suf_min, msuf1, msuf2 = stat_tables
    prices, slacks, v_cap, primary_j = piece_ctx
    sub_sl, sub_cp, sub_mn = sub_ctx
    n_j, n_mini, cap = slacks.shape[0], mini_w.shape[0], out_genomes.shape[0]
    lim, sub_lim = slacks + 1.0e-7, sub_sl + 1.0e-7
    p_lim = lim[primary_j]

    g_end = np.empty(6, dtype=np.int64)
    for s in range(6):
        e = starts[s]
        while e < starts[s + 1] and gear_short[e, primary_j] <= p_lim:
            e += 1
        if e == starts[s]:
            return start_written, True
        g_end[s] = e

    used = np.zeros((7, n_j), dtype=np.float64)
    cur_s = np.zeros((7, 5), dtype=np.int32)
    cur_s[0] = fixed5
    pos, chosen = np.empty(6, dtype=np.int64), np.empty(6, dtype=np.int32)
    pos[0] = starts[0]
    written, depth, m_top3_p = start_written, 0, mini_top3[primary_j]
    ov, leaf_sh = np.empty(5, dtype=np.float64), np.empty(n_j, dtype=np.float64)
    t_st, u_st, f_st = np.empty(5, dtype=np.int32), np.empty(5, dtype=np.int32), np.empty(5, dtype=np.int32)

    while True:
        if depth == 6:
            rem_p = p_lim - used[6, primary_j]
            for i0 in range(n_mini - 2):
                if m_top3_p - (mini_w[i0, primary_j] + mini_w[i0 + 1, primary_j] + mini_w[i0 + 2, primary_j]) > rem_p:
                    break
                if i0 > 0 and mini_sig[i0] == mini_sig[i0 - 1]:
                    continue
                for d in range(5):
                    t_st[d] = cur_s[6, d] + mini_st[i0, d]
                    ex = t_st[d] + msuf2[i0 + 1, d] - v_cap[d]
                    ov[d] = float(ex) if ex > 0 else 0.0
                ok0 = True
                for j in range(n_j):
                    if used[6, j] + _pen5(prices, j, ov) + (mini_top3[j] - mini_w[i0, j] - suf2[i0 + 1, j]) > lim[j]:
                        ok0 = False
                        break
                if not ok0:
                    continue
                w0_p = mini_w[i0, primary_j]
                for i1 in range(i0 + 1, n_mini - 1):
                    if m_top3_p - (w0_p + mini_w[i1, primary_j] + mini_w[i1 + 1, primary_j]) > rem_p:
                        break
                    if i1 > i0 + 1 and mini_sig[i1] == mini_sig[i1 - 1]:
                        continue
                    for d in range(5):
                        u_st[d] = t_st[d] + mini_st[i1, d]
                        ex = u_st[d] + msuf1[i1 + 1, d] - v_cap[d]
                        ov[d] = float(ex) if ex > 0 else 0.0
                    ok1 = True
                    for j in range(n_j):
                        if used[6, j] + _pen5(prices, j, ov) + (mini_top3[j] - mini_w[i0, j] - mini_w[i1, j] - suf1[i1 + 1, j]) > lim[j]:
                            ok1 = False
                            break
                    if not ok1:
                        continue
                    w01_p = w0_p + mini_w[i1, primary_j]
                    for i2 in range(i1 + 1, n_mini):
                        if m_top3_p - (w01_p + mini_w[i2, primary_j]) > rem_p:
                            break
                        if i2 > i1 + 1 and mini_sig[i2] == mini_sig[i2 - 1]:
                            continue
                        for d in range(5):
                            f_st[d] = u_st[d] + mini_st[i2, d]
                            ex = f_st[d] - v_cap[d]
                            ov[d] = float(ex) if ex > 0 else 0.0
                        ok2 = True
                        for j in range(n_j):
                            sh = used[6, j] + (mini_top3[j] - mini_w[i0, j] - mini_w[i1, j] - mini_w[i2, j])
                            leaf_sh[j] = sh
                            if sh + _pen5(prices, j, ov) > lim[j]:
                                ok2 = False
                                break
                        if not ok2 or not _subbox_ok(f_st, leaf_sh, prices, sub_lim, sub_cp, sub_mn):
                            continue
                        if written >= cap:
                            return written, False
                        out_genomes[written, :6] = chosen
                        a, b, c = mini_oid[i0], mini_oid[i1], mini_oid[i2]
                        if b < a:
                            a, b = b, a
                        if c < b:
                            b, c = c, b
                        if b < a:
                            a, b = b, a
                        out_genomes[written, 6], out_genomes[written, 7], out_genomes[written, 8] = a, b, c
                        written += 1
            depth = 5
            continue

        at = pos[depth]
        if at >= g_end[depth] or used[depth, primary_j] + gear_short[at, primary_j] > p_lim:
            if depth == 0:
                return written, True
            depth -= 1
            continue
        pos[depth] = at + 1
        nd = depth + 1
        for d in range(5):
            ns = cur_s[depth, d] + gear_st[at, d]
            cur_s[nd, d] = ns
            ex = ns + suf_min[nd, d] - v_cap[d]
            ov[d] = float(ex) if ex > 0 else 0.0
        ok = True
        for j in range(n_j):
            nv = used[depth, j] + gear_short[at, j]
            if nv + _pen5(prices, j, ov) > lim[j]:
                ok = False
                break
            used[nd, j] = nv
        if not ok:
            continue
        chosen[depth] = gear_oid[at]
        depth = nd
        if depth < 6:
            pos[depth] = starts[depth]


# --- 5. Shared Dual / Voronoi / BnB Orchestration (Base and FG) ----------------------------------------------


def _seed_dual_vertices(space: tuple, orig_ids: np.ndarray, points: np.ndarray, pp_box: tuple[int, int]):
    gems6 = space[2]
    best_elem_gem = float(gems6[5, 5])
    caps = np.array([max(0.0, (best_elem_gem - float(gems6[d, 5])) / float(_STAT_GAINS[d])) for d in range(5)])
    prices = np.vstack((
        np.array([0.8, caps[1], caps[2], caps[3], caps[4]], dtype=np.float64),
        np.array([1.4, 0.7 * caps[1], 0.7 * caps[2], 0.7 * caps[3], 0.7 * caps[4]], dtype=np.float64),
    ))
    used, win = np.zeros(5, dtype=np.float64), np.empty(9, dtype=np.int64)
    values = np.empty(2, dtype=np.float64)
    winners: list[tuple[int, ...]] = []
    for j in range(2):
        values[j] = _eval_vertex(space, points, pp_box, prices[j], used, win)
        ids = orig_ids[win].tolist()
        g_ids = (*ids[:6], *sorted(ids[6:9]))
        if g_ids not in winners:
            winners.append(g_ids)
    return values, prices, winners


def _worst_cell_target(
    u: int, cm: int, fm: int, cells_csr: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None],
    values: np.ndarray, prices: np.ndarray,
) -> np.ndarray:
    cell_start, cells_ft, cells_ff, u_fid = cells_csr
    cid = u if u_fid is None else u_fid[u].item()
    c0, c1 = cell_start[cid].item(), cell_start[cid + 1].item()
    cft, cff = cells_ft[c0:c1], cells_ff[c0:c1]
    st_mat = np.column_stack((np.full(c1 - c0, cm), np.full(c1 - c0, fm), cft, cff))
    ci = int(np.argmax((values[None, :] - st_mat @ prices[:, 1:].T).min(axis=1)))
    return np.array([0.0, float(cm), float(fm), float(cft[ci]), float(cff[ci])], dtype=np.float64)


def _clip_cmfm_box(
    surf_spec: tuple[np.ndarray, np.ndarray | None, float],
    dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    cmfm_box: tuple[int, int, int, int],
    curves: StatCurves,
    threshold: float,
) -> tuple[int, int, int, int]:
    """Soundly tighten all 4 sides of `[min_cm..max_cm] x [min_fm..max_fm]` using the 2D joint dual-surface envelope."""
    eff_arr, great_arr, c_pp = surf_spec
    values, prices, relief = dual
    min_cm, max_cm, min_fm, max_fm = cmfm_box
    if eff_arr.shape[0] == 0 or threshold <= 0.0:
        return cmfm_box
    combo, fever = curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"]
    vr_max = values + relief.max(axis=0)
    a_m, e_m, f_m, g_m = eff_arr.max(axis=0)
    num_floor = threshold
    if great_arr is not None and c_pp < 0.0:
        ag, eg, fg, gg = great_arr.max(axis=0)
        num_floor = max(0.0, threshold + c_pp * ((ag * combo[max_cm] + fg) * fever[max_fm] + (eg * combo[max_cm] + gg)))
    return _tighten_box_2d(vr_max, prices, (a_m, e_m, f_m, g_m), (combo, fever), cmfm_box, num_floor)


def _initial_dual(space: tuple, orig_ids: np.ndarray, curves: StatCurves, surface_pack: tuple, boxes: tuple):
    shapes, cell_start, cells_ft, cells_ff, _mm = surface_pack
    pp_box, cmfm_box = boxes
    points = curves.f64["Perfect Points"]
    multipliers = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])
    values, prices, winners = _seed_dual_vertices(space, orig_ids, points, pp_box)
    relief = _cell_relief(cell_start, cells_ft, cells_ff, prices)
    used, win = np.zeros(5, dtype=np.float64), np.empty(9, dtype=np.int64)
    for _ in range(_INIT_SHARPEN):
        _best, bu, bcm, bfm = _ceiling_peak(shapes, multipliers, cmfm_box, (values, prices, relief))
        target = _worst_cell_target(bu, bcm, bfm, (cell_start, cells_ft, cells_ff, None), values, prices)
        init_j = int(np.argmin(values - prices[:, 1:] @ target[1:]))
        _nv, np_vec = _optimize_vertex_at(space, points, pp_box, target, prices[init_j], _SUBGRAD_STEPS)
        nv = _eval_vertex(space, points, pp_box, np_vec, used, win)
        ids = orig_ids[win].tolist()
        g_ids = (*ids[:6], *sorted(ids[6:9]))
        if g_ids not in winners:
            winners.append(g_ids)
        values = np.append(values, nv)
        prices = np.vstack((prices, np_vec))
        relief = np.hstack((relief, _cell_relief(cell_start, cells_ft, cells_ff, np_vec[None, :])))
    return values, prices, relief, winners


def _expand_neighbors(
    centers: list[tuple[int, ...]] | np.ndarray, seen: set[tuple[int, ...]], slot_start: np.ndarray, slot_count: np.ndarray
) -> list[tuple[int, ...]]:
    fresh: list[tuple[int, ...]] = []
    for center in centers:
        for row in one_swap_neighborhood(np.asarray(center, dtype=np.int32), slot_start, slot_count, 9).tolist():
            key = (*row[:6], *sorted(row[6:9]))
            if key not in seen:
                seen.add(key)
                fresh.append(key)
    return fresh


def _add_batch_cuts(
    space: tuple, curves: StatCurves, pp_box: tuple[int, int], cells_csr: tuple,
    dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    scan_res: tuple[np.ndarray, np.ndarray], max_cuts: int, cut_cells: set[tuple[int, int, int]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    """Optimize up to `max_cuts` new cutting planes simultaneously across the worst active Voronoi pieces."""
    values, prices, relief = dual
    v_sl, v_wpt = scan_res
    diag = np.diag(v_sl)
    act = np.flatnonzero(diag > -1.0e17)
    if act.size == 0:
        return values, prices, relief, 0
    points = curves.f64["Perfect Points"]
    used, win = np.zeros(5, dtype=np.float64), np.empty(9, dtype=np.int64)
    cell_start, cells_ft, cells_ff, u_fid = cells_csr
    add_v, add_p, add_r = [], [], []
    for m in act[np.argsort(-diag[act])].tolist():
        if len(add_v) >= max_cuts or values.shape[0] + len(add_v) >= _MAX_VERTICES:
            break
        bu, bcm, bfm = v_wpt[m].tolist()
        ck = (bu, bcm, bfm)
        if ck in cut_cells:
            continue
        cut_cells.add(ck)
        target = _worst_cell_target(bu, bcm, bfm, cells_csr, values, prices)
        _nv, np_vec = _optimize_vertex_at(space, points, pp_box, target, prices[m], _SUBGRAD_STEPS)
        nv = _eval_vertex(space, points, pp_box, np_vec, used, win)
        raw_rel = _cell_relief(cell_start, cells_ft, cells_ff, np_vec[None, :])
        new_rel = raw_rel if u_fid is None else raw_rel[u_fid]
        old_b = float(values[m] + relief[bu, m] - prices[m, 1] * bcm - prices[m, 2] * bfm)
        new_b = float(nv + new_rel[bu, 0] - np_vec[1] * bcm - np_vec[2] * bfm)
        if new_b < old_b - _MIN_CUT_GAIN:
            add_v.append(nv)
            add_p.append(np_vec)
            add_r.append(new_rel)
    if not add_v:
        return values, prices, relief, 0
    return (
        np.concatenate((values, np.asarray(add_v, dtype=np.float64))),
        np.vstack((prices, np.vstack(add_p))),
        np.hstack((relief, np.hstack(add_r))),
        len(add_v),
    )


def _run_subbox_dfs(
    space: tuple, orig_ids: np.ndarray, mini_sig: np.ndarray, prices: np.ndarray, vor_out: tuple, cap: int
) -> tuple[np.ndarray, bool]:
    v_sl, _v_wpt, v_cp, box, subs = vor_out
    if box[0] > box[1]:
        return np.empty((0, 9), dtype=np.int32), True
    items6, starts, _gems6, fixed6 = space
    fixed5 = fixed6[:5].astype(np.int32)
    b_sl, b_cp, b_mn = subs
    buf = np.empty((cap, 9), dtype=np.int32)
    written, complete = 0, True
    for m in range(prices.shape[0]):
        if v_sl[m, m] <= -1.0e17:
            continue
        b0, b1 = m * _SUB_BINS, (m + 1) * _SUB_BINS
        act_b = np.flatnonzero(b_sl[b0:b1, m] > -1.0e17)
        if act_b.size == 0:
            continue
        tables, stat_tables = _prep_piece_tables(items6, starts, orig_ids, mini_sig, prices, m)
        written, complete = _dfs_piece(
            starts, tables, stat_tables, fixed5, (prices, v_sl[m], v_cp[m], m),
            (b_sl[b0 + act_b], b_cp[b0 + act_b], b_mn[b0 + act_b]), buf, written,
        )
        if not complete:
            break
    return (np.empty((0, 9), dtype=np.int32), complete) if written == 0 else (np.unique(buf[:written], axis=0), complete)


def _voronoi_cuts_and_dfs(
    space: tuple, orig_ids: np.ndarray, mini_sig: np.ndarray, curves: StatCurves,
    surfaces_pack: tuple, dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    search_cfg: tuple, scanner: VoronoiScanner,
) -> tuple[np.ndarray, bool, tuple[np.ndarray, np.ndarray, np.ndarray], tuple[int, int, int, int]]:
    """Shared Voronoi cutting-plane + 8x8 sub-box DFS driver for both Base and FG."""
    eff_arr, great_arr, cells_csr, mm_arr = surfaces_pack
    values, prices, relief = dual
    pp_box, cmfm_box, threshold, c_pp, cut_rounds, cuts_per_round, cap = search_cfg
    cur_box = _clip_cmfm_box((eff_arr, great_arr, c_pp), (values, prices, relief), cmfm_box, curves, threshold)
    if cur_box[0] > cur_box[1]:
        return np.empty((0, 9), dtype=np.int32), True, (values, prices, relief), cur_box, None
    surfaces = (eff_arr, great_arr, mm_arr)
    cut_cells: set[tuple[int, int, int]] = set()
    for _ in range(cut_rounds):
        v_sl, v_wpt, _v_cp, next_box, _ = scanner(surfaces, relief, (values, prices), cur_box, (threshold, c_pp, False))
        if next_box[0] > next_box[1]:
            return np.empty((0, 9), dtype=np.int32), True, (values, prices, relief), next_box, None
        cur_box = next_box
        values, prices, relief, added = _add_batch_cuts(
            space, curves, pp_box, cells_csr, (values, prices, relief), (v_sl, v_wpt), cuts_per_round, cut_cells
        )
        if added == 0:
            break
    vor_out = scanner(surfaces, relief, (values, prices), cur_box, (threshold, c_pp, True))
    # If slack is still very wide on a hard chart, spend one extra batched GPU cut round before CPU DFS.
    if vor_out[3][0] <= vor_out[3][1] and float(np.diag(vor_out[0]).max()) > 70.0 and values.shape[0] < _MAX_VERTICES:
        values, prices, relief, added = _add_batch_cuts(
            space, curves, pp_box, cells_csr, (values, prices, relief), (vor_out[0], vor_out[1]), cuts_per_round, cut_cells
        )
        if added > 0:
            vor_out = scanner(surfaces, relief, (values, prices), vor_out[3], (threshold, c_pp, True))
    surv, complete = _run_subbox_dfs(space, orig_ids, mini_sig, prices, vor_out, cap)
    return surv, complete, (values, prices, relief), vor_out[3], (vor_out[0], vor_out[1])


def _certify_voronoi_bnb(
    space: tuple, orig_ids: np.ndarray, mini_sig: np.ndarray, curves: StatCurves,
    surfaces_pack: tuple, dual: tuple[np.ndarray, np.ndarray, np.ndarray],
    search_cfg: tuple, scanner: VoronoiScanner,
) -> tuple[np.ndarray, bool, tuple[np.ndarray, np.ndarray, np.ndarray], tuple[int, int, int, int]]:
    """Run Voronoi BnB and adaptively add batched cutting planes up to _MAX_VERTICES until certified or stalled."""
    eff_arr, great_arr, cells_csr, mm_arr = surfaces_pack
    pp_box, cmfm_box, threshold, c_pp, init_rounds, cuts_per_round, cap, refine_over = search_cfg
    probe_cap = min(cap, 4_096)
    surv, complete, (values, prices, relief), surv_box, last_scan = _voronoi_cuts_and_dfs(
        space, orig_ids, mini_sig, curves, surfaces_pack, dual,
        (pp_box, cmfm_box, threshold, c_pp, init_rounds, cuts_per_round, probe_cap), scanner,
    )
    cut_cells: set[tuple[int, int, int]] = set()
    surfaces = (eff_arr, great_arr, mm_arr)
    last_vor = None
    while (
        (not complete or (refine_over > 0 and surv.shape[0] > refine_over))
        and values.shape[0] < _MAX_VERTICES
        and last_scan is not None
        and surv_box[0] <= surv_box[1]
    ):
        values, prices, relief, added = _add_batch_cuts(
            space, curves, pp_box, cells_csr, (values, prices, relief), last_scan, cuts_per_round, cut_cells
        )
        if added == 0:
            break
        last_vor = scanner(surfaces, relief, (values, prices), surv_box, (threshold, c_pp, True))
        surv_box, last_scan = last_vor[3], (last_vor[0], last_vor[1])
        if surv_box[0] > surv_box[1]:
            return np.empty((0, 9), dtype=np.int32), True, (values, prices, relief), surv_box
        surv2, comp2 = _run_subbox_dfs(space, orig_ids, mini_sig, prices, last_vor, probe_cap)
        if comp2 or not complete:
            surv, complete = surv2, comp2
        if complete and (refine_over <= 0 or surv.shape[0] <= refine_over):
            break
    if not complete and cap > probe_cap and surv_box[0] <= surv_box[1]:
        if last_vor is None:
            last_vor = scanner(surfaces, relief, (values, prices), surv_box, (threshold, c_pp, True))
        surv, complete = _run_subbox_dfs(space, orig_ids, mini_sig, prices, last_vor, cap)
    return surv, complete, (values, prices, relief), surv_box


def _eff_key(genome: list[int] | tuple[int, ...], gear_rank: np.ndarray, mini_sig: np.ndarray) -> tuple[int, ...]:
    return (*sorted(gear_rank[list(genome[:6])].tolist()), *sorted(mini_sig[list(genome[6:9])].tolist()))


def _score_and_record_fg(
    genomes: np.ndarray,
    evaluate_batch: BatchEvaluator,
    fg_ctx: tuple,
    elig: dict[tuple[int, ...], tuple[int, tuple[int, ...], tuple[int, ...], np.ndarray | None, np.ndarray | None]],
    all_fg: dict[tuple[int, ...], Any],
    scored_eff: set[tuple[int, ...]],
    min_fg_floor: int,
) -> None:
    """Evaluate exact Base (GPU) and eligible-floored FG scores for `genomes`, recording all `FG > Base` winners."""
    if genomes.shape[0] == 0:
        return
    timed, curves, selected_color, bundle, memo, gear_rank, mini_sig = fg_ctx
    b_res, b_st = evaluate_batch(genomes, 0, None)
    b_scores = b_res[:, 0].tolist()
    fresh_idx: list[int] = []
    fresh_floors: list[int] = []
    seen_st: set[tuple[int, ...]] = set(all_fg)
    for idx, (bsc, st_row) in enumerate(zip(b_scores, b_st.tolist(), strict=True)):
        key = tuple(st_row)
        if key not in seen_st:
            seen_st.add(key)
            fresh_idx.append(idx)
            fresh_floors.append(max(min_fg_floor, int(bsc) + 1))
    if fresh_idx:
        extra = score_fg_base_components(
            base_components=np.ascontiguousarray(b_st[fresh_idx], dtype=np.int32),
            song=timed, curves=curves, selected_color=selected_color, scoring_bundle=bundle,
            floors=np.asarray(fresh_floors, dtype=np.int64), memo=memo,
        )
        all_fg.update(extra)
    for g_row, r_row, st_row in zip(genomes.tolist(), b_res, b_st, strict=True):
        ek = _eff_key(g_row, gear_rank, mini_sig)
        scored_eff.add(ek)
        key = tuple(st_row.tolist())
        winner = all_fg.get(key)
        if winner is None:
            continue
        fsc = int(winner.inner_row[0])
        if fsc > int(r_row[0]) and (ek not in elig or fsc > elig[ek][0]):
            elig[ek] = (fsc, key, tuple(g_row), r_row.copy(), st_row.copy())


def _seed_fg_eligible(
    inputs: GaInputs,
    selection: GaSelection,
    evaluate_batch: BatchEvaluator,
    fg_ctx: tuple,
    elig: dict[tuple[int, ...], tuple[int, tuple[int, ...], tuple[int, ...], np.ndarray | None, np.ndarray | None]],
    all_fg: dict[tuple[int, ...], Any],
    scored_eff: set[tuple[int, ...]],
    limit: int,
) -> None:
    """Fast 1-swap FG-guided polish to find genuine `FG > Base` incumbents before certifying the FG leaderboard."""
    seen_g: set[tuple[int, ...]] = {(*row[:6], *sorted(row[6:9])) for row in selection.genomes.tolist()}
    n_centers = 10
    centers: list[tuple[int, ...]] = [v[2] for v in sorted(elig.values(), key=lambda x: -x[0])[:n_centers]]
    if len(centers) < n_centers:
        for row in selection.genomes[:n_centers].tolist():
            key = (*row[:6], *sorted(row[6:9]))
            if key not in centers:
                centers.append(key)
                if len(centers) >= n_centers:
                    break
    prev_k = 0
    for _ in range(3):
        nb = _expand_neighbors(centers, seen_g, inputs.slot_start, inputs.slot_count)
        if not nb:
            break
        _score_and_record_fg(np.asarray(nb, dtype=np.int32), evaluate_batch, fg_ctx, elig, all_fg, scored_eff, prev_k)
        es = sorted((v[0] for v in elig.values()), reverse=True)
        prev_k = es[limit - 1] if len(es) >= limit else 0
        centers = [v[2] for v in sorted(elig.values(), key=lambda x: -x[0])[:n_centers]]
        if not centers:
            break


# --- 6. Public Entry Points: Exact Base & Exact FG ------------------------------------------------------------


def solve_base_exact(
    inputs: GaInputs,
    payload: TimelineFrontierGridPayload,
    effective: tuple[np.ndarray, np.ndarray],
    evaluate_batch: BatchEvaluator,
    *,
    limit: int,
    on_submitted: Callable[[], None] | None = None,
    callbacks: ExactCallbacks,
    survivor_cap: int = _BASE_EXACT_CAP,
) -> ExactBaseSolve:
    """Find and certify the exact top-`limit` Base loadouts via GPU-accelerated Voronoi Multi-Vertex BnB."""
    gear_rank, mini_sig = effective
    space, orig_ids, min_s, max_s = _build_priced_space(inputs)
    mn, mx = min_s.tolist(), max_s.tolist()
    used_n = payload.frontier_pool_used.item() if hasattr(payload.frontier_pool_used, "item") else payload.frontier_pool_used
    pool_arrays = (
        payload.grid_frontier_body_fever_pool[0, :used_n],
        payload.grid_frontier_body_normal_pool[0, :used_n],
        payload.grid_frontier_head_coeffs_pool[0, :used_n],
    )
    surface_pack = _extract_base_surfaces(
        payload.grid_frontier_offset[0], payload.grid_frontier_count[0], pool_arrays, (mn[3], mx[3], mn[4], mx[4])
    )
    shapes, cell_start, cells_ft, cells_ff, mm_arr = surface_pack
    pp_box, cmfm_box = (mn[0], mx[0]), (mn[1], mx[1], mn[2], mx[2])
    values, prices, relief, winners = _initial_dual(space, orig_ids, inputs.curves, surface_pack, (pp_box, cmfm_box))

    all_g, all_r, all_s = callbacks.seed_and_polish(np.asarray(winners, dtype=np.int32), on_submitted)
    n_eval = all_g.shape[0]
    sel = select_top_effective(all_g, all_r, all_s, gear_rank, mini_sig, limit)

    scanner = callbacks.voronoi_scan
    have_k = sel.scores.shape[0] >= limit
    t1 = float(sel.best_score) - 1.0e-3 if sel.scores.shape[0] > 0 else 0.0
    tk = float(sel.scores[-1]) - 1.0e-3 if have_k else 0.0
    cells_csr = (cell_start, cells_ft, cells_ff, None)
    surfaces_pack = (shapes, None, cells_csr, mm_arr)

    init_dual = (values.copy(), prices.copy(), relief.copy())
    surv, cert_k, (values, prices, relief), surv_box = _certify_voronoi_bnb(
        space, orig_ids, mini_sig, inputs.curves, surfaces_pack, (values, prices, relief),
        (pp_box, cmfm_box, tk, 0.0, 1, 6, survivor_cap, 0), scanner,
    )
    cert_1 = cert_k
    eval_floor = int(sel.scores[-1]) if (have_k and cert_k) else 0
    if not cert_k and t1 > tk:
        # Start top-1 recovery from the unsaturated initial dual so all 26 cut slots focus strictly on t1.
        surv_1, cert_1, _, _ = _certify_voronoi_bnb(
            space, orig_ids, mini_sig, inputs.curves, surfaces_pack, init_dual,
            (pp_box, surv_box if surv_box[0] <= surv_box[1] else cmfm_box, t1, 0.0, 1, 6, survivor_cap, 0), scanner,
        )
        if surv_1.shape[0] > 0:
            surv = surv_1
        eval_floor = int(sel.best_score) if cert_1 else 0

    if surv.shape[0] > 0:
        # GPU path holds a 65k-slot 7-stat device memo; only filter out current top-K genomes.
        sel_set = set(map(tuple, sel.genomes.tolist()))
        fresh = [row for row in surv.tolist() if tuple(row) not in sel_set]
        if fresh:
            f_arr = np.asarray(fresh, dtype=np.int32)
            f_r, f_s = evaluate_batch(f_arr, eval_floor, None)
            n_eval += f_arr.shape[0]
            sel = select_top_effective(
                np.vstack([sel.genomes, f_arr]), np.vstack([sel.results, f_r]), np.vstack([sel.base_stats, f_s]),
                gear_rank, mini_sig, limit,
            )

    if not cert_k:
        seen = set(map(tuple, sel.genomes.tolist()))
        tail_rows = _expand_neighbors(sel.genomes[:20], seen, inputs.slot_start, inputs.slot_count)
        if tail_rows:
            t_arr = np.asarray(sorted(tail_rows), dtype=np.int32)
            t_r, t_s = evaluate_batch(t_arr, int(sel.scores[-1]) if sel.scores.shape[0] >= limit else 0, None)
            n_eval += t_arr.shape[0]
            sel = select_top_effective(
                np.vstack([sel.genomes, t_arr]), np.vstack([sel.results, t_r]), np.vstack([sel.base_stats, t_s]),
                gear_rank, mini_sig, limit,
            )

    dual = DualState(space, orig_ids, gear_rank, mini_sig, min_s, max_s, values, prices)
    return ExactBaseSolve(sel, dual, cert_1, cert_k, n_eval)


def solve_fg_exact(
    inputs: GaInputs,
    selection: GaSelection,
    seed_fg_rows: dict[tuple[int, ...], Any],
    frontiers: tuple[FgResponseFrontierScoringBundle, TimelineFrontierGridPayload],
    *,
    memo: GemMemo,
    limit: int,
    context: tuple[DualState, VoronoiScanner, BatchEvaluator],
    survivor_cap: int = _FG_EXACT_CAP,
) -> ExactFgSolve:
    """Find and certify exact top-`limit` Force Greats loadouts (`FG > Base`) reusing Base's dual state."""
    bundle, payload = frontiers
    dual, scanner, evaluate_batch = context
    timed, curves = inputs.timed_song, inputs.curves
    selected_color = timed.chart.primary

    empty_out = (np.empty((0, 9), dtype=np.int32), np.empty((0, 7), dtype=np.int32), np.empty((0, 7), dtype=np.int32))
    all_fg = dict(seed_fg_rows)
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    fg_ctx = (timed, curves, selected_color, bundle, memo, gear_rank, mini_sig)

    base_eff: set[tuple[int, ...]] = set()
    scored_eff: set[tuple[int, ...]] = set()
    elig: dict[tuple[int, ...], tuple[int, tuple[int, ...], tuple[int, ...], np.ndarray | None, np.ndarray | None]] = {}
    for g_row, b_sc, st_row in zip(
        selection.genomes.tolist(), selection.scores.tolist(), selection.base_stats.tolist(), strict=True
    ):
        ek = _eff_key(g_row, gear_rank, mini_sig)
        base_eff.add(ek)
        scored_eff.add(ek)
        key = tuple(st_row)
        w = all_fg.get(key)
        if w is not None:
            fsc = int(w.inner_row[0])
            if fsc > int(b_sc) and (ek not in elig or fsc > elig[ek][0]):
                elig[ek] = (fsc, key, tuple(g_row), None, None)

    total_notes = timed.fg_inputs.total_notes
    notes = (min(total_notes, 100), max(0, total_notes - 100))
    mn, mx = dual.min_s.tolist(), dual.max_s.tolist()
    pp_box, cmfm_box, ftff_box = (mn[0], mx[0]), (mn[1], mx[1], mn[2], mx[2]), (mn[3], mx[3], mn[4], mx[4])
    c_pp = (2.0 / 3.0) * float(curves.f64["Perfect Points"][pp_box[0]]) - 150.0
    mult = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])

    pool = bundle.pool
    used_n = payload.frontier_pool_used.item() if hasattr(payload.frontier_pool_used, "item") else payload.frontier_pool_used
    tl_arrays = (
        payload.grid_frontier_offset[0], payload.grid_frontier_count[0],
        payload.grid_frontier_body_fever_pool[0, :used_n], payload.grid_frontier_body_normal_pool[0, :used_n],
        payload.grid_frontier_head_coeffs_pool[0, :used_n],
    )
    pool_arrays = (
        pool.frontier_offsets, pool.frontier_lengths, pool.pattern_ids,
        pool.pattern_words, pool.counts, pool.head_coeffs,
    )

    def run_at_threshold(threshold: float, init_rounds: int, refine_over: int) -> tuple[np.ndarray, bool]:
        sh_eff, sh_g, u_fid, f_rel, f_mm, (fcstart, fcft, fcff), fg_cmfm = _extract_fg_surfaces(
            bundle.frontier_idx_by_stat, pool_arrays, tl_arrays, notes, mult,
            (*cmfm_box, *ftff_box), (dual.values, dual.prices), (threshold, c_pp),
        )
        if sh_eff.shape[0] == 0:
            return np.empty((0, 9), dtype=np.int32), True
        surv_out, comp, _, _ = _certify_voronoi_bnb(
            dual.space, dual.orig_ids, dual.mini_sig, curves, (sh_eff, sh_g, (fcstart, fcft, fcff, u_fid), f_mm),
            (dual.values.copy(), dual.prices.copy(), f_rel),
            (pp_box, fg_cmfm, threshold, c_pp, init_rounds, 6, survivor_cap, refine_over), scanner,
        )
        return surv_out, comp

    if len(elig) < limit:
        sh0, *_ = _extract_fg_surfaces(
            bundle.frontier_idx_by_stat, pool_arrays, tl_arrays, notes, mult,
            (*cmfm_box, *ftff_box), (dual.values, dual.prices), (0.0, c_pp),
        )
        if sh0.shape[0] == 0:
            return ExactFgSolve(all_fg, empty_out, True, True)
        _seed_fg_eligible(inputs, selection, evaluate_batch, fg_ctx, elig, all_fg, scored_eff, limit)

    elig_scores = sorted((v[0] for v in elig.values()), reverse=True)
    have_k = len(elig_scores) >= limit
    tk = float(elig_scores[limit - 1]) - 1.0e-3 if have_k else 0.0
    t1 = float(elig_scores[0]) - 1.0e-3 if elig_scores else 0.0

    surv, cert_k = run_at_threshold(tk, 0 if have_k else 1, 400 if have_k else 0)
    cert_1 = cert_k
    eval_floor = elig_scores[limit - 1] if (have_k and cert_k) else 0
    if not cert_k:
        surv = np.empty((0, 9), dtype=np.int32)
        if t1 > tk:
            surv_1, cert_1 = run_at_threshold(t1, 1, 0)
            if cert_1:
                surv, eval_floor = surv_1, elig_scores[0]

    if surv.shape[0] > 0:
        fresh = [row for row in surv.tolist() if _eff_key(row, gear_rank, mini_sig) not in scored_eff]
        if fresh:
            _score_and_record_fg(np.asarray(fresh, dtype=np.int32), evaluate_batch, fg_ctx, elig, all_fg, scored_eff, eval_floor)

    outside = sorted((v for ek, v in elig.items() if ek not in base_eff), key=lambda x: -x[0])
    if not outside:
        return ExactFgSolve(all_fg, empty_out, cert_1, cert_k)
    # Preserve exact score ties at rank `limit` so _selected_surface breaks ties deterministically by loadout hash.
    cutoff = outside[limit - 1][0] if len(outside) >= limit else 0
    kept = [v for v in outside if v[0] >= cutoff]
    out_g = np.asarray([v[2] for v in kept], dtype=np.int32)
    out_r = np.asarray([v[3] for v in kept], dtype=np.int32)
    out_s = np.asarray([v[4] for v in kept], dtype=np.int32)
    return ExactFgSolve(all_fg, (out_g, out_r, out_s), cert_1, cert_k)
