"""Pincer tile dominance bounds."""

from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from . import fields
from .fields import (
    VORONOI_PINCER_K,
)
from .runtime import ti
from .scoring import (
    shape_value,
)
from .voronoi_kernels import VoronoiPincerSpec, _fg_base_dominates


@ti.func
def _pincer_tile_v_ok(j: ti.i32, tile: ti.types.vector(4, ti.i32), ft: ti.i32, ff: ti.i32) -> ti.i32:
    """True iff signed lambda[j] is sound across tile [cm0..cm1] x [fm0..fm1] at (ft, ff)."""
    ok = ti.i32(1)
    if (tile[0] <= 0 or tile[1] >= MAX_STAT) and fields.vor_p1[j] < 0.0:
        ok = 0
    if (tile[2] <= 0 or tile[3] >= MAX_STAT) and fields.vor_p2[j] < 0.0:
        ok = 0
    if (ft <= 0 or ft >= MAX_STAT) and fields.vor_p3[j] < 0.0:
        ok = 0
    if (ff <= 0 or ff >= MAX_STAT) and fields.vor_p4[j] < 0.0:
        ok = 0
    return ok


@ti.func
def _pincer_dual_sub(
    j: ti.i32, tile: ti.types.vector(4, ti.i32), ft: ti.i32, ff: ti.i32, pre_ft: ti.i32, pre_ff: ti.i32
) -> ti.f32:
    """Conservative 6-term dual subtraction over tile [cm0..cm1] x [fm0..fm1] at (ft, ff, pre_ft, pre_ff)."""
    cm_s = ti.cast(tile[0] if fields.vor_p1[j] >= 0.0 else tile[1], ti.f32)
    fm_s = ti.cast(tile[2] if fields.vor_p2[j] >= 0.0 else tile[3], ti.f32)
    return (
        fields.vor_p1[j] * cm_s + fields.vor_p2[j] * fm_s
        + fields.vor_p3[j] * ti.cast(ft, ti.f32) + fields.vor_p4[j] * ti.cast(ff, ti.f32)
        + fields.vor_m3[j] * ti.cast(pre_ft, ti.f32) + fields.vor_m4[j] * ti.cast(pre_ff, ti.f32)
    )

@ti.func
def _pincer_step_up(
    coords: ti.types.vector(4, ti.i32),  # ft, ff, cm, fm
    b0_vec: ti.types.vector(4, ti.f32),
    vals: ti.types.vector(6, ti.f32),  # cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s
    margin: ti.f32,
    g_ov_min: ti.i32,
) -> ti.types.vector(3, ti.i32):  # [pruned, ke_cap, kf_cap]
    """Exact 2D `(a FT, b FF)` + pure CM/FM Step-Up Base dominance over `a + b = k_st = 1..VORONOI_PINCER_K`."""
    ft, ff, cm, fm = coords[0], coords[1], coords[2], coords[3]
    cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s = vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
    ke_cap, kf_cap, pruned = ti.i32(GEM_BUDGET), ti.i32(GEM_BUDGET), ti.i32(0)
    cm_row, fm_row = VORONOI_PINCER_K + 1, VORONOI_PINCER_K + 2
    a_cap = (
        ti.min(VORONOI_PINCER_K, (MAX_STAT - ft + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER)
        if fields.vor_cost_e[1, 0] >= 0.0
        else VORONOI_PINCER_K
    )
    b_cap = (
        ti.min(VORONOI_PINCER_K, (MAX_STAT - ff + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER)
        if fields.vor_cost_e[0, 1] >= 0.0
        else VORONOI_PINCER_K
    )
    # O(1) sound upper-bound skip for each Step-Up axis (since cost_f >= cost_e >= 0 and b_lo_s >= 0).
    bp_su_ub = shape_value(fields.vor_su_ub[ft, ff], cv, fv) * 1.00001
    do_ab = ti.i32(1) if (
        (a_cap > 0 or b_cap > 0)
        and bp_su_ub > 0.0
        and _fg_base_dominates(phi_s, bp_su_ub, b_lo_s, b_hi_s, 0.0, c_psi_s, margin) != 0
    ) else ti.i32(0)
    bp_cm_ub = shape_value(b0_vec, fields.ref_cm_field[ti.min(MAX_STAT, cm + STAT_GEM_GAIN_NORMAL * VORONOI_PINCER_K)], fv) * 1.00001
    do_cm = ti.i32(1) if (
        cm < MAX_STAT
        and bp_cm_ub > 0.0
        and _fg_base_dominates(phi_s, bp_cm_ub, b_lo_s, b_hi_s, 0.0, c_psi_s, margin) != 0
    ) else ti.i32(0)
    bp_fm_ub = shape_value(b0_vec, cv, fields.ref_fm_field[ti.min(MAX_STAT, fm + STAT_GEM_GAIN_FEVER * VORONOI_PINCER_K)]) * 1.00001
    do_fm = ti.i32(1) if (
        fm < MAX_STAT
        and bp_fm_ub > 0.0
        and _fg_base_dominates(phi_s, bp_fm_ub, b_lo_s, b_hi_s, 0.0, c_psi_s, margin) != 0
    ) else ti.i32(0)
    if do_ab != 0 or do_cm != 0 or do_fm != 0:
        for k_st in range(1, VORONOI_PINCER_K + 1):
            if k_st - 1 >= ke_cap and k_st - 1 >= kf_cap:
                break
            if do_ab != 0:
                bp_k_ub = shape_value(fields.vor_su_k_ub[ft, ff, k_st], cv, fv) * 1.00001
                if bp_k_ub > 0.0 and _fg_base_dominates(
                    phi_s, bp_k_ub, b_lo_s, b_hi_s, fields.vor_min_cost_e[k_st], c_psi_s, margin
                ) != 0:
                    a_lo = ti.max(0, k_st - b_cap)
                    a_hi = ti.min(k_st, a_cap)
                    # O(1) real (a*, b*) witness short-circuit; falls back to exact a-scan only if needed.
                    a_w = fields.vor_su_k_a[ft, ff, k_st]
                    tested_w = ti.i32(-1)
                    if a_lo <= a_w <= a_hi:
                        tested_w = a_w
                        b_w = k_st - a_w
                        bp_w = shape_value(fields.vor_su_k_win[ft, ff, k_st], cv, fv) * 0.99999
                        if bp_w > 0.0:
                            if k_st - 1 < ke_cap and _fg_base_dominates(
                                phi_s, bp_w, b_lo_s, b_hi_s, fields.vor_cost_e[a_w, b_w], c_psi_s, margin
                            ) != 0:
                                if k_st <= g_ov_min:
                                    pruned = 1
                                ke_cap = k_st - 1
                            if k_st - 1 < kf_cap and _fg_base_dominates(
                                phi_s, bp_w, b_lo_s, b_hi_s, fields.vor_cost_f[a_w, b_w], c_psi_s, margin
                            ) != 0:
                                kf_cap = k_st - 1
                    if pruned == 0 and (k_st - 1 < ke_cap or k_st - 1 < kf_cap):
                        for a in range(a_lo, a_hi + 1):
                            if a == tested_w:
                                continue
                            b = k_st - a
                            nft = ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * a)
                            nff = ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b)
                            bpk = shape_value(fields.vor_base_up[nft, nff], cv, fv) * 0.99999
                            if bpk > 0.0:
                                if k_st - 1 < ke_cap and _fg_base_dominates(
                                    phi_s, bpk, b_lo_s, b_hi_s, fields.vor_cost_e[a, b], c_psi_s, margin
                                ) != 0:
                                    if k_st <= g_ov_min:
                                        pruned = 1
                                    ke_cap = k_st - 1
                                if k_st - 1 < kf_cap and _fg_base_dominates(
                                    phi_s, bpk, b_lo_s, b_hi_s, fields.vor_cost_f[a, b], c_psi_s, margin
                                ) != 0:
                                    kf_cap = k_st - 1
                            if pruned != 0 or (k_st - 1 >= ke_cap and k_st - 1 >= kf_cap):
                                break
            if pruned != 0:
                break
            if do_cm != 0:
                ncm = ti.min(MAX_STAT, cm + STAT_GEM_GAIN_NORMAL * k_st)
                bp_cm = shape_value(b0_vec, fields.ref_cm_field[ncm], fv) * 0.99999
                if bp_cm > 0.0:
                    if k_st - 1 < ke_cap and _fg_base_dominates(
                        phi_s, bp_cm, b_lo_s, b_hi_s, fields.vor_cost_e[cm_row, k_st], c_psi_s, margin
                    ) != 0:
                        if k_st <= g_ov_min:
                            pruned = 1
                        ke_cap = k_st - 1
                    if k_st - 1 < kf_cap and _fg_base_dominates(
                        phi_s, bp_cm, b_lo_s, b_hi_s, fields.vor_cost_f[cm_row, k_st], c_psi_s, margin
                    ) != 0:
                        kf_cap = k_st - 1
            if pruned == 0 and do_fm != 0:
                nfm = ti.min(MAX_STAT, fm + STAT_GEM_GAIN_FEVER * k_st)
                bp_fm = shape_value(b0_vec, cv, fields.ref_fm_field[nfm]) * 0.99999
                if bp_fm > 0.0:
                    if k_st - 1 < ke_cap and _fg_base_dominates(
                        phi_s, bp_fm, b_lo_s, b_hi_s, fields.vor_cost_e[fm_row, k_st], c_psi_s, margin
                    ) != 0:
                        if k_st <= g_ov_min:
                            pruned = 1
                        ke_cap = k_st - 1
                    if k_st - 1 < kf_cap and _fg_base_dominates(
                        phi_s, bp_fm, b_lo_s, b_hi_s, fields.vor_cost_f[fm_row, k_st], c_psi_s, margin
                    ) != 0:
                        kf_cap = k_st - 1
            if pruned != 0:
                break
    return ti.Vector([pruned, ke_cap, kf_cap])


@ti.func
def _step_down_d_start(
    ub_vec: ti.types.vector(4, ti.f32),
    vals: ti.types.vector(6, ti.f32),  # cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s
    margin: ti.f32,
    w_gain: ti.f32,
    lim: ti.i32,
) -> ti.i32:
    """O(1) sound lower bound on the first Step-Down step `d >= 1` able to dominate FG (returns `lim + 1` if impossible)."""
    d_start = ti.i32(1)
    if w_gain >= 0.0 and lim >= 1:
        bp_ub = shape_value(ub_vec, vals[0], vals[1]) * 1.00001
        b_use = vals[4] if vals[2] > bp_ub else vals[3]
        lhs0 = (vals[2] - bp_ub) * b_use - vals[5] + margin
        if lhs0 > 0.0:
            denom = bp_ub * w_gain
            if denom <= 0.0 or lhs0 > denom * ti.cast(lim, ti.f32) + 1.0e-2:
                d_start = lim + 1
            else:
                d_start = ti.max(1, ti.cast(lhs0 / denom, ti.i32))
                if d_start > 1 and lhs0 - denom * ti.cast(d_start - 1, ti.f32) <= 1.0e-2:
                    d_start -= 1
    return d_start


@ti.func
def _sd_cell_dominates(
    axis: ti.template(),
    ft_q: ti.i32,
    ff_q: ti.i32,
    r_lim: ti.i32,
    d_gain: ti.f32,
    r_cost: ti.f32,
    vals: ti.types.vector(6, ti.f32),
    margin: ti.f32,
) -> ti.i32:
    """O(1)-screened Step-Down check at `(ft_q, ff_q)` across `r = 0..r_lim` (uses `vor_base_{ft,ff}_ub` to skip `r>=1`)."""
    cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s = vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
    dom = ti.i32(0)
    sh0 = fields.vor_base_ft[ft_q, ff_q, 0] if ti.static(axis == 0) else fields.vor_base_ff[ft_q, ff_q, 0]
    bp0 = shape_value(sh0, cv, fv) * 0.99999
    if bp0 > 0.0 and _fg_base_dominates(phi_s, bp0, b_lo_s, b_hi_s, -d_gain, c_psi_s, margin) != 0:
        dom = 1
    elif r_lim >= 1:
        ub = fields.vor_base_ft_ub[ft_q, ff_q] if ti.static(axis == 0) else fields.vor_base_ff_ub[ft_q, ff_q]
        bp_ub = shape_value(ub, cv, fv) * 1.00001
        if bp_ub > 0.0 and _fg_base_dominates(phi_s, bp_ub, b_lo_s, b_hi_s, -(d_gain - r_cost), c_psi_s, margin) != 0:
            prev_sh = sh0
            for r in range(1, r_lim + 1):
                sh = fields.vor_base_ft[ft_q, ff_q, r] if ti.static(axis == 0) else fields.vor_base_ff[ft_q, ff_q, r]
                if sh[0] == prev_sh[0] and sh[1] == prev_sh[1] and sh[2] == prev_sh[2] and sh[3] == prev_sh[3]:
                    continue
                prev_sh = sh
                bpd = shape_value(sh, cv, fv) * 0.99999
                if bpd > 0.0 and _fg_base_dominates(
                    phi_s, bpd, b_lo_s, b_hi_s, -(d_gain - ti.cast(r, ti.f32) * r_cost), c_psi_s, margin
                ) != 0:
                    dom = 1
                    break
    return dom


@ti.func
def _pincer_step_down(
    coords: ti.types.vector(4, ti.i32),  # ft, ff, min_ft, min_ff
    vals: ti.types.vector(6, ti.f32),  # cv, fv, phi_s, b_lo_s, b_hi_s, c_psi_s
    gains: ti.types.vector(5, ti.f32),  # margin, w_ov_m_ff, w_ov_m_ft, w_ov_m_ff_pos, w_ov_m_ft_pos
    g_ov_min: ti.i32,
    axis_mask: ti.i32,  # bit 0: ft, bit 1: ff
) -> ti.types.vector(2, ti.i32):
    """Exact Step-Down + Reallocate Base dominance on active `axis_mask` axes (including `MAX_STAT = 160` via modular
    3-residue dominance), with O(1) upper-bound start skip and O(1) per-cell `r>=1` skip."""
    ft, ff, min_ft, min_ff = coords[0], coords[1], coords[2], coords[3]
    margin, w_ov_m_ff, w_ov_m_ft, w_ov_m_ff_pos, w_ov_m_ft_pos = gains[0], gains[1], gains[2], gains[3], gains[4]
    r_ft_cap = (MAX_STAT - ft + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
    r_ff_cap = (MAX_STAT - ff + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER

    pre_ff = min_ff
    b_lim = (ff - min_ff) // STAT_GEM_GAIN_FEVER
    if (axis_mask & 2) != 0 and b_lim >= 1 and (ff < MAX_STAT or w_ov_m_ff >= 0.0):
        d_ff0 = _step_down_d_start(fields.vor_sd_ff_ub[ft, ff], vals, margin, w_ov_m_ff, b_lim)
        if ff < MAX_STAT:
            for d_ff in range(d_ff0, b_lim + 1):
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ff + g_ov_min, r_ft_cap))
                if _sd_cell_dominates(
                    0, ft, ff - STAT_GEM_GAIN_FEVER * d_ff, r_lim,
                    ti.cast(d_ff, ti.f32) * w_ov_m_ff, w_ov_m_ft_pos, vals, margin,
                ) != 0:
                    pre_ff = ti.max(pre_ff, ff - STAT_GEM_GAIN_FEVER * (d_ff - 1))
                    break
        else:
            for d_ff in range(d_ff0, b_lim + 1):
                ff_t = MAX_STAT - STAT_GEM_GAIN_FEVER * d_ff
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ff + g_ov_min, r_ft_cap))
                all_r = ti.i32(1)
                for off in range(STAT_GEM_GAIN_FEVER):
                    if _sd_cell_dominates(
                        0, ft, ff_t + off, r_lim,
                        ti.cast(d_ff, ti.f32) * w_ov_m_ff, w_ov_m_ft_pos, vals, margin,
                    ) == 0:
                        all_r = 0
                        break
                if all_r != 0:
                    pre_ff = ti.max(pre_ff, ff_t + 1)
                    break

    pre_ft = min_ft
    a_lim = (ft - min_ft) // STAT_GEM_GAIN_FEVER
    if (axis_mask & 1) != 0 and a_lim >= 1 and (ft < MAX_STAT or w_ov_m_ft >= 0.0):
        d_ft0 = _step_down_d_start(fields.vor_sd_ft_ub[ft, ff], vals, margin, w_ov_m_ft, a_lim)
        if ft < MAX_STAT:
            for d_ft in range(d_ft0, a_lim + 1):
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ft + g_ov_min, r_ff_cap))
                if _sd_cell_dominates(
                    1, ft - STAT_GEM_GAIN_FEVER * d_ft, ff, r_lim,
                    ti.cast(d_ft, ti.f32) * w_ov_m_ft, w_ov_m_ff_pos, vals, margin,
                ) != 0:
                    pre_ft = ti.max(pre_ft, ft - STAT_GEM_GAIN_FEVER * (d_ft - 1))
                    break
        else:
            for d_ft in range(d_ft0, a_lim + 1):
                ft_t = MAX_STAT - STAT_GEM_GAIN_FEVER * d_ft
                r_lim = ti.min(VORONOI_PINCER_K, ti.min(d_ft + g_ov_min, r_ff_cap))
                all_r = ti.i32(1)
                for off in range(STAT_GEM_GAIN_FEVER):
                    if _sd_cell_dominates(
                        1, ft_t + off, ff, r_lim,
                        ti.cast(d_ft, ti.f32) * w_ov_m_ft, w_ov_m_ff_pos, vals, margin,
                    ) == 0:
                        all_r = 0
                        break
                if all_r != 0:
                    pre_ft = ti.max(pre_ft, ft_t + 1)
                    break
    return ti.Vector([pre_ft, pre_ff])


@ti.func
def _pincer_tile_dual_k0(
    spec: VoronoiPincerSpec,
    is_point: ti.template(),
    ft: ti.i32,
    ff: ti.i32,
    row_lin: ti.types.vector(6, ti.f32),  # al, be, ga_r, gb_r, b0_a, b0_b
    tile: ti.types.vector(4, ti.i32),
    sl_floor: ti.f32,
) -> ti.types.vector(7, ti.f32):
    """Sound Dual + k=0 Base screen over tile [cm0..cm1] x [fm0..fm1]; returns [alive, b_hi, g_ov_min, req, phi_hi, c_psi_lo, fv0]."""
    fv0 = fields.ref_fm_field[tile[2]]
    fv1 = fv0
    fg = fv0
    if ti.static(not is_point):
        fv1 = fields.ref_fm_field[tile[3]]
        fg = fv0 if spec.c_pp >= 0.0 else fv1
    phi_hi = row_lin[0] * fv1 + row_lin[1]
    c_psi_lo = spec.c_pp * (row_lin[2] * fg + row_lin[3])
    req_t = (spec.threshold + c_psi_lo) / phi_hi - 0.05
    req_cut = req_t + sl_floor
    req_m = req_t - 0.05
    ft_f, ff_f = ti.cast(ft, ti.f32), ti.cast(ff, ti.f32)
    mft_f, mff_f = ti.cast(spec.min_ft, ti.f32), ti.cast(spec.min_ff, ti.f32)
    cm0_f = ti.cast(tile[0], ti.f32)
    cm1_f = cm0_f
    fm0_f = ti.cast(tile[2], ti.f32)
    fm1_f = fm0_f
    if ti.static(not is_point):
        cm1_f = ti.cast(tile[1], ti.f32)
        fm1_f = ti.cast(tile[3], ti.f32)
    cm_bd = ti.i32(1) if (tile[0] <= 0 or tile[1] >= MAX_STAT) else ti.i32(0)
    fm_bd = ti.i32(1) if (tile[2] <= 0 or tile[3] >= MAX_STAT) else ti.i32(0)
    ft_bd = ti.i32(1) if (ft <= 0 or ft >= MAX_STAT) else ti.i32(0)
    ff_bd = ti.i32(1) if (ff <= 0 or ff >= MAX_STAT) else ti.i32(0)
    alive, b_hi, g_ov_min = ti.f32(1.0), ti.f32(1.0e18), ti.i32(0)
    for jj in range(spec.n_j):
        j = spec.n_j - 1 - jj
        p1, p2, p3, p4 = fields.vor_p1[j], fields.vor_p2[j], fields.vor_p3[j], fields.vor_p4[j]
        if (cm_bd != 0 and p1 < 0.0) or (fm_bd != 0 and p2 < 0.0) or (ft_bd != 0 and p3 < 0.0) or (ff_bd != 0 and p4 < 0.0):
            continue
        cm_s, fm_s = cm0_f, fm0_f
        if ti.static(not is_point):
            if p1 < 0.0:
                cm_s = cm1_f
            if p2 < 0.0:
                fm_s = fm1_f
        sub_j = p1 * cm_s + p2 * fm_s + p3 * ft_f + p4 * ff_f + fields.vor_m3[j] * mft_f + fields.vor_m4[j] * mff_f
        v90 = fields.vor_v_elem[j, GEM_BUDGET]
        bv = v90 - sub_j
        if bv < req_cut:
            alive = 0.0
            break
        if bv < b_hi:
            b_hi = bv
        if req_t > 0.05:
            v0 = fields.vor_v_elem[j, 0]
            bv0 = v0 - sub_j
            if bv0 < req_m:
                slope = (v90 - v0) * ti.f32(1.0 / GEM_BUDGET)
                k_est = ti.min(
                    VORONOI_PINCER_K,
                    ti.cast((req_m - bv0) / ti.max(slope, ti.f32(1.0e-6)), ti.i32) + 1,
                )
                while k_est > 0 and (fields.vor_v_elem[j, k_est - 1] - sub_j) >= req_m:
                    k_est -= 1
                if k_est > g_ov_min:
                    g_ov_min = k_est
    if alive > 0.5:
        phi_s = phi_hi * 1.00001
        c_psi_s = c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001)
        b_lo_s, b_hi_s = ti.max(ti.f32(0.0), req_t - 0.1), b_hi + 0.1
        bp0 = (row_lin[4] * fv0 + row_lin[5]) * 0.99999
        if bp0 > 0.0 and _fg_base_dominates(phi_s, bp0, b_lo_s, b_hi_s, 0.0, c_psi_s, spec.margin) != 0:
            alive = 0.0
    return ti.Vector([alive, b_hi, ti.cast(g_ov_min, ti.f32), req_t, phi_hi, c_psi_lo, fv0])


@ti.func
def _pincer_tile_step_up(
    spec: VoronoiPincerSpec,
    ft: ti.i32,
    ff: ti.i32,
    b0_vec: ti.types.vector(4, ti.f32),
    tile: ti.types.vector(4, ti.i32),
    tinfo: ti.types.vector(7, ti.f32),
) -> ti.i32:
    """Sound tile-level Step-Up + `(ke_cap, kf_cap)` check, reusing `tinfo` from `_pincer_tile_dual_k0`."""
    b_hi, g_ov_min, req_t, phi_hi, c_psi_lo = tinfo[1], ti.cast(tinfo[2], ti.i32), tinfo[3], tinfo[4], tinfo[5]
    t_vals = ti.Vector([
        fields.ref_cm_field[tile[0]], fields.ref_fm_field[tile[2]], phi_hi * 1.00001,
        ti.max(ti.f32(0.0), req_t - 0.1), b_hi + 0.1, c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001),
    ])
    step_res = _pincer_step_up(ti.Vector([ft, ff, tile[0], tile[2]]), b0_vec, t_vals, spec.margin, g_ov_min)
    alive = ti.i32(1)
    if step_res[0] != 0:
        alive = 0
    else:
        ke_cap, kf_cap = step_res[1], step_res[2]
        for jj in range(spec.n_j):
            j = spec.n_j - 1 - jj
            if _pincer_tile_v_ok(j, tile, ft, ff) == 0:
                continue
            sub_j = _pincer_dual_sub(j, tile, ft, ff, spec.min_ft, spec.min_ff)
            if ti.min(fields.vor_v_elem[j, ke_cap], fields.vor_v_free[j, kf_cap]) - sub_j < req_t:
                alive = 0
                break
    return alive
