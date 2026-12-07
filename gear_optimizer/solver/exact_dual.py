"""Surface extraction and 5-price / 10-price gem-capped Lagrangian dual machinery for exact Base and FG BnB.

Every dual bound is 100% sound for arbitrary item stats (including > 160 custom gear) because:
- Post-gem prices `lam >= 0` relax clamped post-gem stats `S_d + gain_d * g_d >= target_d`.
- Pre-gem prices `mu >= 0` (applied to items only, zero on gems) enforce exact pre-gem lower bounds `S_d >= pre_min_d`
  proved by FG Step-Down + Reallocate Base dominance.
- Gem-capped vertex values `V_elem(lam, mu, k)` and `V_free(lam, mu, k)` enforce exact `g_ov <= k` and `g_pp + g_ov <= k`
  caps proved by FG Step-Up Base dominance.
"""

from __future__ import annotations

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import (
    GEM_BUDGET,
    MAX_STAT,
    STAT_GEM_ELEMENT_GAIN,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_NORMAL,
    ELEMENT_GEM_GAIN,
)

from .genetic_pipeline import GaInputs

_BOUND_EPS = 1.0e-5
_INIT_SHARPEN = 4
_SUBGRAD_STEPS = 50
_PINCER_SUBGRAD_STEPS = 90
_PINCER_K_MAX = 12
_STAT_GAINS = (
    STAT_GEM_GAIN_NORMAL,
    STAT_GEM_GAIN_NORMAL,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_FEVER,
)


# --- 1. Exact Pareto & Per-Cell Surface Extraction (Base and FG Pincer) ---------------------------------------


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
def _reachable_post_ftff_mask(shortlist_count):
    """Exact 161x161 boolean mask of post-gem `(ft, ff)` cells reachable from any legal pre-gem `(S_FT, S_FF)` in `<= 90` gems."""
    side = MAX_STAT + 1
    # Propagate per-residue minimum gem cost to reach (ft, ff) in O(161^2) DP!
    cost = np.full((side, side), GEM_BUDGET + 1, dtype=np.int32)
    for ft in range(side):
        row_off = ft * side
        for ff in range(side):
            if shortlist_count[row_off + ff] > 0:
                cost[ft, ff] = 0
    for ft in range(side):
        for ff in range(side):
            c = cost[ft, ff]
            if c >= GEM_BUDGET:
                continue
            nft = ft + STAT_GEM_GAIN_FEVER
            if nft > MAX_STAT:
                nft = MAX_STAT
            if c + 1 < cost[nft, ff]:
                cost[nft, ff] = c + 1
            nff = ff + STAT_GEM_GAIN_FEVER
            if nff > MAX_STAT:
                nff = MAX_STAT
            if c + 1 < cost[ft, nff]:
                cost[ft, nff] = c + 1
    return cost <= GEM_BUDGET


@jit(nopython=True, cache=True)
def _fg_all_cells_and_box(frontier_idx_by_stat, post_mask, pool_arrays, notes, multipliers, boxes, dual_base, fg_params):
    """Collect all reachable (ft, ff) cells per FG frontier fid and tighten [min_cm..max_cm] x [min_fm..max_fm]."""
    f_offsets, f_lengths, _pids, _pwords, counts, _hc = pool_arrays
    head_len, body_total = notes
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm, min_ft, max_ft, min_ff, max_ff = boxes
    values, prices = dual_base
    threshold, c_pp = fg_params
    n_f, n_j = f_offsets.shape[0], values.shape[0]

    f_cnt = np.zeros(n_f, dtype=np.int32)
    f_rel = np.full((n_f, n_j), -1.0e18, dtype=np.float64)
    side_sq = (max_ft - min_ft + 1) * (max_ff - min_ff + 1)
    c_fid = np.empty(side_sq, dtype=np.int32)
    c_ft = np.empty(side_sq, dtype=np.int32)
    c_ff = np.empty(side_sq, dtype=np.int32)
    n_cells = 0
    for ft in range(min_ft, max_ft + 1):
        for ff in range(min_ff, max_ff + 1):
            if not post_mask[ft, ff]:
                continue
            fid = frontier_idx_by_stat[ft, ff]
            if fid >= 0:
                f_cnt[fid] += 1
                for j in range(n_j):
                    if ((ft <= 0 or ft >= MAX_STAT) and prices[j, 3] < 0.0) or (
                        (ff <= 0 or ff >= MAX_STAT) and prices[j, 4] < 0.0
                    ):
                        f_rel[fid, j] = 1.0e18
                    elif f_rel[fid, j] < 1.0e17:
                        rv = -prices[j, 3] * ft - prices[j, 4] * ff
                        if rv > f_rel[fid, j]:
                            f_rel[fid, j] = rv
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
                    if b_vr[b, j] >= 1.0e17:
                        continue
                    if ((cm <= 0 or cm1 >= MAX_STAT) and prices[j, 1] < 0.0) or (
                        (fm <= 0 or fm1 >= MAX_STAT) and prices[j, 2] < 0.0
                    ):
                        continue
                    cm_e = cm if prices[j, 1] >= 0.0 else cm1
                    fm_e = fm if prices[j, 2] >= 0.0 else fm1
                    bv = b_vr[b, j] - prices[j, 1] * cm_e - prices[j, 2] * fm_e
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
    return f_cnt, f_rel, f_max_bf, (fc_start, fc_ft, fc_ff), (lo_cm, hi_cm, lo_fm, hi_fm)


@jit(nopython=True, cache=True)
def _grow_fg_cells(sh_e, sh_g, u_mm, n_u):
    cap = sh_e.shape[0] * 2
    ne = np.empty((cap, 4), dtype=np.float64)
    ng = np.empty((cap, 4), dtype=np.float64)
    nm = np.empty((cap, 4), dtype=np.int32)
    ne[:n_u], ng[:n_u], nm[:n_u] = sh_e[:n_u], sh_g[:n_u], u_mm[:n_u]
    return ne, ng, nm


@jit(inline="always")
def _fg_cell_tiles_box(eff_t, grt_t, base_pack, boxes_pack, mult, cell_dual, fg_ctx):
    """Test 16x16 tiles for dual + k=0 Base dominance, expanding `t_box` with every surviving tile."""
    ae, ee, fe, ge = eff_t
    ag, eg, fg, gg = grt_t
    ba, be, bf, bg, has_base = base_pack
    box4, t_box = boxes_pack
    min_cm, max_cm, min_fm, max_fm = box4
    t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm = t_box
    combo, fever = mult
    cell_v, cell_ok, prices, n_j = cell_dual
    threshold, c_pp, pos_c, margin = fg_ctx
    ok_tile = False
    for cc0 in range(min_cm, max_cm + 1, 16):
        cc1 = min(cc0 + 15, max_cm)
        c0v, c1v = combo[cc0], combo[cc1]
        ac_t, bc_t = ae * c1v + fe, ee * c1v + ge
        cg_n = c0v if pos_c else c1v
        ag_n, bg_n = ag * cg_n + fg, eg * cg_n + gg
        ba_t, bb_t = ba * c0v + bf, be * c0v + bg
        for cf0 in range(min_fm, max_fm + 1, 16):
            cf1 = min(cf0 + 15, max_fm)
            if ok_tile and cc0 >= t_lo_cm and cc1 <= t_hi_cm and cf0 >= t_lo_fm and cf1 <= t_hi_fm:
                continue
            f0v, f1v = fever[cf0], fever[cf1]
            phi_hi = ac_t * f1v + bc_t
            fg_n = f0v if pos_c else f1v
            c_psi_lo = c_pp * (ag_n * fg_n + bg_n)
            rq = (threshold + c_psi_lo) / phi_hi
            ok = True
            t_b_hi = 1.0e30
            for j in range(n_j):
                if not cell_ok[j]:
                    continue
                if ((cc0 <= 0 or cc1 >= MAX_STAT) and prices[j, 1] < 0.0) or (
                    (cf0 <= 0 or cf1 >= MAX_STAT) and prices[j, 2] < 0.0
                ):
                    continue
                cc_e = cc0 if prices[j, 1] >= 0.0 else cc1
                cf_e = cf0 if prices[j, 2] >= 0.0 else cf1
                bv = cell_v[j] - prices[j, 1] * cc_e - prices[j, 2] * cf_e
                if bv < rq:
                    ok = False
                    break
                if bv < t_b_hi:
                    t_b_hi = bv
            if ok and has_base:
                bp_lo = (ba_t * f0v + bb_t) * 0.999999
                dk = phi_hi * 1.000001 - bp_lo
                b_use = (t_b_hi + 0.1) if dk > 0.0 else max(0.0, rq - 0.1)
                c_psi_s = c_psi_lo * (0.999999 if c_psi_lo >= 0.0 else 1.000001)
                if dk * b_use - c_psi_s + margin <= 0.0:
                    ok = False
            if ok:
                ok_tile = True
                t_lo_cm, t_hi_cm = min(t_lo_cm, cc0), max(t_hi_cm, cc1)
                t_lo_fm, t_hi_fm = min(t_lo_fm, cf0), max(t_hi_fm, cf1)
                if t_lo_cm == min_cm and t_hi_cm == max_cm and t_lo_fm == min_fm and t_hi_fm == max_fm:
                    return True, t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm
    return ok_tile, t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm


@jit(nopython=True, cache=True)
def _extract_fg_pincer_cells(
    frontier_grid_pack, pool_arrays, tl_arrays, notes, multipliers, boxes, dual_base, fg_params
):
    """Extract surviving exact-cell `(eff, great, [ft, ft, ff, ff])` FG entries and tightened surviving tile box."""
    frontier_idx_by_stat, post_mask = frontier_grid_pack
    f_offsets, f_lengths, pattern_ids, pattern_words, counts, head_coeffs = pool_arrays
    tl_off, tl_cnt, tl_bf, tl_bn, tl_hc = tl_arrays
    head_len, body_total = notes
    combo, fever = multipliers
    _c0, _c1, _f0, _f1, min_ft, max_ft, min_ff, max_ff = boxes
    values, prices = dual_base
    threshold, c_pp = fg_params
    n_f, n_j, pos_c = f_offsets.shape[0], values.shape[0], c_pp >= 0.0
    margin = float(head_len + body_total) + 4.0

    f_cnt, f_rel, f_max_bf, (fc_start, fc_ft, fc_ff), box4 = _fg_all_cells_and_box(
        frontier_idx_by_stat, post_mask, pool_arrays, notes, multipliers, boxes, dual_base, fg_params
    )
    min_cm, max_cm, min_fm, max_fm = box4
    if min_cm > max_cm:
        return (
            np.empty((0, 4), dtype=np.float64), np.empty((0, 4), dtype=np.float64),
            np.empty((0, 4), dtype=np.int32), box4,
        )
    corners = (combo[min_cm], combo[max_cm], fever[min_fm], fever[max_fm])
    c_max, f_max = corners[1], corners[3]
    pat_has_g, head_gc = _pattern_head_greats(pattern_words, head_len)

    base4 = np.full((MAX_STAT + 1, MAX_STAT + 1, 4), -1.0, dtype=np.float64)
    base_sh = np.zeros((MAX_STAT + 1, MAX_STAT + 1, 4), dtype=np.float64)
    tmp = np.empty(4, dtype=np.float64)
    for ft in range(min_ft, max_ft + 1):
        for ff in range(min_ff, max_ff + 1):
            if not post_mask[ft, ff] or frontier_idx_by_stat[ft, ff] < 0:
                continue
            off, cnt = tl_off[ft, ff], tl_cnt[ft, ff]
            best_c3 = -1.0
            for k in range(off, off + cnt):
                rf, rn = tl_hc[k, 3] * 0.01, tl_hc[k, 2] * 0.01
                ba, be = float(tl_bf[k]) + rf, float(tl_bn[k]) + rn
                bf_c, bg_c = float(tl_hc[k, 1]) - rf, float(tl_hc[k, 0]) - rn
                _fill_corners(ba, be, bf_c, bg_c, corners, tmp)
                if tmp[3] > best_c3:
                    best_c3 = tmp[3]
                    base4[ft, ff, :] = tmp
                    base_sh[ft, ff, 0], base_sh[ft, ff, 1], base_sh[ft, ff, 2], base_sh[ft, ff, 3] = ba, be, bf_c, bg_c

    sh_eff = np.empty((4096, 4), dtype=np.float64)
    sh_g = np.empty((4096, 4), dtype=np.float64)
    u_mm = np.empty((4096, 4), dtype=np.int32)
    n_u = 0
    t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm = MAX_STAT, -1, MAX_STAT, -1
    s_head = head_len * (head_len + 1) / 200.0
    f_h = float(head_len) - s_head
    cell_v = np.empty(n_j, dtype=np.float64)
    cell_ok = np.empty(n_j, dtype=np.bool_)
    up_tmp, uq_tmp = np.empty(4, dtype=np.float64), np.empty(4, dtype=np.float64)
    fg_ctx = (threshold, c_pp, pos_c, margin)

    for fid in range(n_f):
        c0, c1 = fc_start[fid], fc_start[fid + 1]
        if c0 == c1:
            continue
        b_fid = 1.0e30
        for j in range(n_j):
            if f_rel[fid, j] >= 1.0e17:
                continue
            if ((min_cm <= 0 or max_cm >= MAX_STAT) and prices[j, 1] < 0.0) or (
                (min_fm <= 0 or max_fm >= MAX_STAT) and prices[j, 2] < 0.0
            ):
                continue
            cm_e = min_cm if prices[j, 1] >= 0.0 else max_cm
            fm_e = min_fm if prices[j, 2] >= 0.0 else max_fm
            bv = values[j] + f_rel[fid, j] - prices[j, 1] * cm_e - prices[j, 2] * fm_e
            if bv < b_fid:
                b_fid = bv
        if b_fid <= 0.0:
            continue
        phi_fid_hi = ((float(f_max_bf[fid]) + s_head) * c_max + f_h) * f_max + float(body_total - f_max_bf[fid]) * c_max
        if b_fid * phi_fid_hi < (threshold if pos_c else max(0.0, threshold + c_pp * phi_fid_hi)):
            continue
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
            if req_all > b_fid:
                continue
            for ci in range(c0, c1):
                ft, ff = fc_ft[ci], fc_ff[ci]
                b_cell = 1.0e30
                for j in range(n_j):
                    v_ok = not (
                        ((ft <= 0 or ft >= MAX_STAT) and prices[j, 3] < 0.0)
                        or ((ff <= 0 or ff >= MAX_STAT) and prices[j, 4] < 0.0)
                    )
                    cell_ok[j] = v_ok
                    if not v_ok:
                        continue
                    cv_j = values[j] - prices[j, 3] * ft - prices[j, 4] * ff
                    cell_v[j] = cv_j
                    if ((min_cm <= 0 or max_cm >= MAX_STAT) and prices[j, 1] < 0.0) or (
                        (min_fm <= 0 or max_fm >= MAX_STAT) and prices[j, 2] < 0.0
                    ):
                        continue
                    cm_e = min_cm if prices[j, 1] >= 0.0 else max_cm
                    fm_e = min_fm if prices[j, 2] >= 0.0 else max_fm
                    bv = cv_j - prices[j, 1] * cm_e - prices[j, 2] * fm_e
                    if bv < b_cell:
                        b_cell = bv
                if req_all > b_cell:
                    continue
                bp4 = base4[ft, ff]
                has_base = bp4[3] > 0.0
                if has_base and _base_beats_fg(bp4, up_tmp, uq_tmp, req_all, b_cell, margin):
                    continue
                bpack = (base_sh[ft, ff, 0], base_sh[ft, ff, 1], base_sh[ft, ff, 2], base_sh[ft, ff, 3], has_base)
                ok_tile, t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm = _fg_cell_tiles_box(
                    (ae, ee, fe, ge), (ag, eg, fg, gg), bpack,
                    (box4, (t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm)),
                    multipliers, (cell_v, cell_ok, prices, n_j), fg_ctx,
                )
                if not ok_tile:
                    continue
                if n_u == sh_eff.shape[0]:
                    sh_eff, sh_g, u_mm = _grow_fg_cells(sh_eff, sh_g, u_mm, n_u)
                sh_eff[n_u, 0], sh_eff[n_u, 1], sh_eff[n_u, 2], sh_eff[n_u, 3] = ae, ee, fe, ge
                sh_g[n_u, 0], sh_g[n_u, 1], sh_g[n_u, 2], sh_g[n_u, 3] = ag, eg, fg, gg
                u_mm[n_u, 0], u_mm[n_u, 1], u_mm[n_u, 2], u_mm[n_u, 3] = ft, ft, ff, ff
                n_u += 1

    out_box = (t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm) if n_u > 0 else (MAX_STAT, -1, MAX_STAT, -1)
    return sh_eff[:n_u], sh_g[:n_u], u_mm[:n_u], out_box


# --- 2. Priced Loadout Space, 5-Price Dual, and 10-Price Gem-Capped Pincer Dual -------------------------------


def _build_priced_space(inputs: GaInputs):
    """Build compact `(space, orig_ids, min_clamped, max_gem, max_pre_pp)` in `[PP, CM, FM, FT, FF, elem]`."""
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
    # Lossless stat clamping: when no item or fixed base is negative in stat d, points above MAX_STAT can never change
    # clamped post-gem stats, pre-gem lower bounds (<= MAX_STAT), or hard upper bounds (< MAX_STAT).
    for d in range(5):
        if fixed6[d] >= 0 and items6[:, d].min() >= 0:
            if fixed6[d] > MAX_STAT:
                fixed6[d] = MAX_STAT
            np.minimum(items6[:, d], MAX_STAT, out=items6[:, d])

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
    max_pre_pp = int(max_s[0])
    gains_arr = np.asarray(_STAT_GAINS, dtype=np.int64)
    return (
        (items6, starts_arr, gems6, fixed6),
        orig_ids,
        np.clip(min_s, 0, MAX_STAT),
        np.clip(max_s + GEM_BUDGET * gains_arr, 0, MAX_STAT),
        max_pre_pp,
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
def _precompute_pincer_costs(points, min_pp, gems6, k_max):
    """Exact 2D `(a FT, b FF)` + pure CM/FM worst-case `(pp+elem)` swap costs for Step-Up Base dominance.

    Rows `0..k_max`: exact `a` FT + `b` FF gems (`a + b <= k_max`); row `k_max + 1`: pure CM; row `k_max + 2`: pure FM.
    """
    w_pp, w_cm, w_fm = float(gems6[0, 5]), float(gems6[1, 5]), float(gems6[2, 5])
    w_ft, w_ff, w_ov = float(gems6[3, 5]), float(gems6[4, 5]), float(gems6[5, 5])
    w_ov_m_ft, w_ov_m_ff = w_ov - w_ft, w_ov - w_ff
    c_ft = w_ov_m_ft if w_ov_m_ft > 0.0 else 0.0
    c_ff = w_ov_m_ff if w_ov_m_ff > 0.0 else 0.0
    c_cm = w_ov - w_cm if w_ov > w_cm else 0.0
    c_fm = w_ov - w_fm if w_ov > w_fm else 0.0

    max_pp_drop = np.zeros(k_max + 1, dtype=np.float64)
    for j in range(1, k_max + 1):
        best = 0.0
        for s in range(min_pp, MAX_STAT + 1):
            s0 = s - STAT_GEM_GAIN_NORMAL * j
            if s0 < min_pp:
                s0 = min_pp
            d = points[s] - points[s0]
            if d > best:
                best = d
        max_pp_drop[j] = best

    n_rows = k_max + 3
    cost_e = np.zeros((n_rows, k_max + 1), dtype=np.float64)
    cost_f = np.zeros((n_rows, k_max + 1), dtype=np.float64)
    for a in range(k_max + 1):
        for b in range(k_max + 1 - a):
            k = a + b
            if k == 0:
                continue
            cost_e[a, b] = float(a) * c_ft + float(b) * c_ff
            gain = float(a) * w_ft + float(b) * w_ff
            best = 0.0
            for j in range(k + 1):
                loss = max_pp_drop[j] + j * w_pp + (k - j) * w_ov - gain
                if loss > best:
                    best = loss
            cost_f[a, b] = best
    for idx, (c_ax, w_ax) in enumerate(((c_cm, w_cm), (c_fm, w_fm))):
        row = k_max + 1 + idx
        for k in range(1, k_max + 1):
            cost_e[row, k] = float(k) * c_ax
            best = 0.0
            for j in range(k + 1):
                loss = max_pp_drop[j] + j * w_pp + (k - j) * w_ov - float(k) * w_ax
                if loss > best:
                    best = loss
            cost_f[row, k] = best
    return cost_e, cost_f, w_ov_m_ff, w_ov_m_ft


@jit(nopython=True, cache=True)
def _eval_10p_caps_batch(space, points, pp_box, max_pre_pp, lams, mus):
    """Exact gem-capped vertex values `v_elem[j, k]` (`g_ov <= k`) and `v_free[j, k]` (`g_pp+g_ov <= k`)."""
    items, starts, gems, fixed = space
    min_pp, max_pp = pp_box
    n_j = lams.shape[0]
    v_elem = np.empty((n_j, GEM_BUDGET + 1), dtype=np.float64)
    v_free = np.empty((n_j, GEM_BUDGET + 1), dtype=np.float64)
    for j in range(n_j):
        lam, mu = lams[j], mus[j]
        tot_p = lam + mu
        v_items = _row_worth(fixed, tot_p)
        for s in range(6):
            best = -1.0e18
            for i in range(starts[s], starts[s + 1]):
                w = _row_worth(items[i], tot_p)
                if w > best:
                    best = w
            v_items += best
        f1 = f2 = f3 = -1.0e18
        for i in range(starts[6], starts[7]):
            w = _row_worth(items[i], tot_p)
            if w > f1:
                f3, f2, f1 = f2, f1, w
            elif w > f2:
                f3, f2 = f2, w
            elif w > f3:
                f3 = w
        v_items += f1 + f2 + f3

        b_all = b_ne = b_s4 = 0.0
        for g in range(6):
            w = _row_worth(gems[g], lam)
            if w > b_all:
                b_all = w
            if g < 5 and w > b_ne:
                b_ne = w
            if 1 <= g <= 4 and w > b_s4:
                b_s4 = w

        pp_all = -1.0e18
        for s in range(min_pp, max_pp + 1):
            v = points[s] - lam[0] * s
            if v > pp_all:
                pp_all = v

        for k in range(GEM_BUDGET + 1):
            v_elem[j, k] = v_items + pp_all + k * b_all + (GEM_BUDGET - k) * b_ne + _BOUND_EPS
            pp_hi = min(max_pp, max(min_pp, max_pre_pp + STAT_GEM_GAIN_NORMAL * k))
            pp_k = -1.0e18
            for s in range(min_pp, pp_hi + 1):
                v = points[s] - lam[0] * s
                if v > pp_k:
                    pp_k = v
            v_free[j, k] = v_items + pp_k + k * b_all + (GEM_BUDGET - k) * b_s4 + _BOUND_EPS
    return v_elem, v_free


@jit(nopython=True, cache=True)
def _optimize_10p_at(space, points, pp_box, max_pre_pp, target_post, pre_lo, k_caps, init_lam):
    """Subgradient optimization over signed `(lam, mu >= 0)` under exact `(ke, kf)` gem caps; returns `(lam, mu, win)`.

    Allows `lam[d] < 0` for `d in 1..4` whenever `0 < target_post[d] < MAX_STAT` (exact equality `S_d + gain_d g_d = t_d`).
    """
    items, starts, gems, fixed = space
    min_pp, max_pp = pp_box
    ke, kf = int(k_caps[0]), int(k_caps[1])
    pp_hi_f = min(max_pp, max(min_pp, max_pre_pp + STAT_GEM_GAIN_NORMAL * kf))
    lam = init_lam.copy()
    if lam[0] < 0.0:
        lam[0] = 0.0
    free_sign = np.zeros(5, dtype=np.bool_)
    for d in range(1, 5):
        if 0.0 < target_post[d] < float(MAX_STAT):
            free_sign[d] = True
        elif lam[d] < 0.0:
            lam[d] = 0.0
    mu = np.zeros(5, dtype=np.float64)
    best_lam, best_mu = lam.copy(), mu.copy()
    best_win = np.empty(9, dtype=np.int64)
    win = np.empty(9, dtype=np.int64)
    best_b = 1.0e18
    used = np.zeros(5, dtype=np.float64)
    pre = np.zeros(5, dtype=np.float64)
    g_lam = np.zeros(5, dtype=np.float64)
    g_mu = np.zeros(5, dtype=np.float64)
    steps = _PINCER_SUBGRAD_STEPS
    step, decay = 3.0, 0.005 ** (1.0 / steps)

    for _ in range(steps):
        tot_p = lam + mu
        pre[:] = fixed[:5]
        v_tot = _row_worth(fixed, tot_p)
        for s in range(6):
            best, ch = -1.0e18, starts[s]
            for i in range(starts[s], starts[s + 1]):
                w = _row_worth(items[i], tot_p)
                if w > best:
                    best, ch = w, i
            v_tot += best
            win[s] = ch
            pre += items[ch, :5]
        f1 = f2 = f3 = -1.0e18
        i1 = i2 = i3 = starts[6]
        for i in range(starts[6], starts[7]):
            w = _row_worth(items[i], tot_p)
            if w > f1:
                f3, i3, f2, i2, f1, i1 = f2, i2, f1, i1, w, i
            elif w > f2:
                f3, i3, f2, i2 = f2, i2, w, i
            elif w > f3:
                f3, i3 = w, i
        v_tot += f1 + f2 + f3
        win[6], win[7], win[8] = i1, i2, i3
        pre += items[i1, :5] + items[i2, :5] + items[i3, :5]
        used[:] = pre

        b_all, g_all = 0.0, -1
        b_ne, g_ne = 0.0, -1
        b_s4, g_s4 = 0.0, -1
        for g in range(gems.shape[0]):
            w = _row_worth(gems[g], lam)
            if w > b_all:
                b_all, g_all = w, g
            if g < 5 and w > b_ne:
                b_ne, g_ne = w, g
            if 1 <= g <= 4 and w > b_s4:
                b_s4, g_s4 = w, g
        pp_all, s_all = -1.0e18, min_pp
        for s in range(min_pp, max_pp + 1):
            v = points[s] - lam[0] * s
            if v > pp_all:
                pp_all, s_all = v, s
        pp_f, s_f = -1.0e18, min_pp
        for s in range(min_pp, pp_hi_f + 1):
            v = points[s] - lam[0] * s
            if v > pp_f:
                pp_f, s_f = v, s
        val_e = pp_all + ke * b_all + (GEM_BUDGET - ke) * b_ne
        val_f = pp_f + kf * b_all + (GEM_BUDGET - kf) * b_s4
        if val_e <= val_f:
            v_tot += val_e + _BOUND_EPS
            if g_all >= 0 and ke > 0:
                used += ke * gems[g_all, :5]
            if g_ne >= 0 and ke < GEM_BUDGET:
                used += (GEM_BUDGET - ke) * gems[g_ne, :5]
            used[0] -= s_all
        else:
            v_tot += val_f + _BOUND_EPS
            if g_all >= 0 and kf > 0:
                used += kf * gems[g_all, :5]
            if g_s4 >= 0 and kf < GEM_BUDGET:
                used += (GEM_BUDGET - kf) * gems[g_s4, :5]
            used[0] -= s_f

        bound = v_tot
        g_lam[0] = used[0]
        for d in range(1, 5):
            bound -= lam[d] * target_post[d]
            g_lam[d] = used[d] - target_post[d]
        for d in range(5):
            if pre_lo[d] > 0.0:
                bound -= mu[d] * pre_lo[d]
                g_mu[d] = pre[d] - pre_lo[d]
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
        nl0 = lam[0] - step * g_lam[0] / norm
        lam[0] = nl0 if nl0 > 0.0 else 0.0
        for d in range(1, 5):
            nl = lam[d] - step * g_lam[d] / norm
            lam[d] = nl if (free_sign[d] or nl > 0.0) else 0.0
        for d in range(5):
            if pre_lo[d] > 0.0:
                nm = mu[d] - step * g_mu[d] / norm
                mu[d] = nm if nm > 0.0 else 0.0
        step *= decay
    return best_lam, best_mu, best_win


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
    """Fast scale-invariant upper bound on FG #1 in the filtered FG space (immune to eliminated custom-item outliers)."""
    n_u = sh_e.shape[0]
    n_j = lams_nn.shape[0]
    min_cm, max_cm, min_fm, max_fm = box4
    if n_u == 0 or n_j == 0 or min_cm > max_cm or min_fm > max_fm:
        return 0.0
    cm_pts = np.empty(5, dtype=np.int32)
    fm_pts = np.empty(5, dtype=np.int32)
    for k in range(5):
        cm_pts[k] = min_cm + ((max_cm - min_cm) * k) // 4
        fm_pts[k] = min_fm + ((max_fm - min_fm) * k) // 4
    best = 0.0
    for u in range(n_u):
        a, e, f, g = sh_e[u, 0], sh_e[u, 1], sh_e[u, 2], sh_e[u, 3]
        ft_f, ff_f = float(u_mm[u, 0]), float(u_mm[u, 2])
        for ci in range(5):
            if ci > 0 and cm_pts[ci] == cm_pts[ci - 1]:
                continue
            cm = cm_pts[ci]
            c = combo[cm]
            al, be = a * c + f, e * c + g
            for fi in range(5):
                if fi > 0 and fm_pts[fi] == fm_pts[fi - 1]:
                    continue
                fm = fm_pts[fi]
                b_u = 1.0e30
                for j in range(n_j):
                    bv = (
                        ve_nn[j]
                        - lams_nn[j, 1] * cm
                        - lams_nn[j, 2] * fm
                        - lams_nn[j, 3] * ft_f
                        - lams_nn[j, 4] * ff_f
                    )
                    if bv < b_u:
                        b_u = bv
                sc = b_u * (al * fever[fm] + be)
                if sc > best:
                    best = sc
    return best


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
    u: int, cm: int, fm: int, cells_csr: tuple[np.ndarray, np.ndarray, np.ndarray],
    values: np.ndarray, prices: np.ndarray,
) -> np.ndarray:
    cell_start, cells_ft, cells_ff = cells_csr
    c0, c1 = cell_start[u].item(), cell_start[u + 1].item()
    cft, cff = cells_ft[c0:c1], cells_ff[c0:c1]
    st_mat = np.column_stack((np.full(c1 - c0, cm), np.full(c1 - c0, fm), cft, cff))
    ci = int(np.argmax((values[None, :] - st_mat @ prices[:, 1:].T).min(axis=1)))
    return np.array([0.0, float(cm), float(fm), float(cft[ci]), float(cff[ci])], dtype=np.float64)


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
    shapes, cell_start, cells_ft, cells_ff, _mm = surface_pack
    pp_box, cmfm_box = boxes
    points = curves.f64["Perfect Points"]
    multipliers = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])
    values, prices, winners = _seed_dual_vertices(space, orig_ids, points, pp_box)
    relief = _cell_relief(cell_start, cells_ft, cells_ff, prices)
    used, win = np.zeros(5, dtype=np.float64), np.empty(9, dtype=np.int64)
    for _ in range(_INIT_SHARPEN):
        _best, bu, bcm, bfm = _ceiling_peak(shapes, multipliers, cmfm_box, (values, prices, relief))
        target = _worst_cell_target(bu, bcm, bfm, (cell_start, cells_ft, cells_ff), values, prices)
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
