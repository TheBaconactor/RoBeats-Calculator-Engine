"""Test-only CPU reference callbacks for GPU-free brute-force soundness tests and GPU-vs-CPU Voronoi/Pincer parity.

Production solves always supply GPU callbacks from `gear_optimizer.pipeline.solve`.
"""

from __future__ import annotations

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL
from gear_optimizer.solver.exact_bnb import (
    BatchEvaluator,
    FgPincerExtractor,
    PincerScanner,
    SeedPolishEvaluator,
    VoronoiScanner,
    _SUB_BINS,
    _SUB_SIDE,
)
from gear_optimizer.solver.search_contracts import VORONOI_PINCER_K
from gear_optimizer.solver.loadout_selection import select_top_effective
from gear_optimizer.solver.search_inputs import SearchInputs


@jit(nopython=True, cache=True)
def _cpu_voronoi_ref(eff_arr, mm_arr, relief, dual_vp, multipliers, box, scan_cfg):
    values, prices = dual_vp
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm = box
    threshold, do_sub = scan_cfg
    n_u, n_j = eff_arr.shape[0], values.shape[0]
    cm_step = max(1, (max_cm - min_cm + _SUB_SIDE) // _SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + _SUB_SIDE) // _SUB_SIDE)

    v_sl = np.full((n_j, n_j), -1.0e18, dtype=np.float64)
    v_wpt = np.zeros((n_j, 3), dtype=np.int32)
    v_cp = np.zeros((n_j, 5), dtype=np.int32)
    v_cp[:, 0] = MAX_STAT
    bx = np.array([MAX_STAT, 0, MAX_STAT, 0], dtype=np.int32)

    tot_b = n_j * _SUB_BINS if do_sub else 1
    b_sl = np.full((tot_b, n_j), -1.0e18, dtype=np.float64)
    b_cp = np.zeros((tot_b, 5), dtype=np.int32)
    b_cp[:, 0] = MAX_STAT
    b_mn = np.full((tot_b, 4), MAX_STAT, dtype=np.int32)
    b_buf = np.empty(n_j, dtype=np.float64)
    v_plus_r = np.empty(n_j, dtype=np.float64)

    for u in range(n_u):
        ae, ee, fe, ge = eff_arr[u, 0], eff_arr[u, 1], eff_arr[u, 2], eff_arr[u, 3]
        for j in range(n_j):
            v_plus_r[j] = values[j] + relief[u, j]
        m0, m1, m2, m3 = mm_arr[u, 0], mm_arr[u, 1], mm_arr[u, 2], mm_arr[u, 3]
        for cm in range(min_cm, max_cm + 1):
            cv = combo[cm]
            al, be = ae * cv + fe, ee * cv + ge
            for fm in range(min_fm, max_fm + 1):
                req = threshold / (al * fever[fm] + be)
                m_star, b_min, ok = 0, 1.0e18, True
                for jj in range(n_j - 1, -1, -1):
                    bv = v_plus_r[jj] - prices[jj, 1] * cm - prices[jj, 2] * fm
                    if bv < req:
                        ok = False
                        break
                    b_buf[jj] = bv
                    if bv < b_min:
                        b_min, m_star = bv, jj
                if not ok:
                    continue
                bx[0], bx[1] = min(bx[0], cm), max(bx[1], cm)
                bx[2], bx[3] = min(bx[2], fm), max(bx[3], fm)
                # Traversal is lexicographic in (surface, CM, FM); retain the first tied witness.
                if b_min - req > v_sl[m_star, m_star]:
                    v_wpt[m_star, 0], v_wpt[m_star, 1], v_wpt[m_star, 2] = u, cm, fm
                v_cp[m_star, 1], v_cp[m_star, 2] = max(v_cp[m_star, 1], cm), max(v_cp[m_star, 2], fm)
                v_cp[m_star, 3], v_cp[m_star, 4] = max(v_cp[m_star, 3], m1), max(v_cp[m_star, 4], m3)
                bid = 0
                if do_sub:
                    cb = min(_SUB_SIDE - 1, (cm - min_cm) // cm_step)
                    fb = min(_SUB_SIDE - 1, (fm - min_fm) // fm_step)
                    bid = m_star * _SUB_BINS + cb * _SUB_SIDE + fb
                    b_cp[bid, 1], b_cp[bid, 2] = max(b_cp[bid, 1], cm), max(b_cp[bid, 2], fm)
                    b_cp[bid, 3], b_cp[bid, 4] = max(b_cp[bid, 3], m1), max(b_cp[bid, 4], m3)
                    b_mn[bid, 0], b_mn[bid, 1] = min(b_mn[bid, 0], cm), min(b_mn[bid, 1], fm)
                    b_mn[bid, 2], b_mn[bid, 3] = min(b_mn[bid, 2], m0), min(b_mn[bid, 3], m2)
                for j in range(n_j):
                    sl = b_buf[j] - req
                    if sl > v_sl[m_star, j]:
                        v_sl[m_star, j] = sl
                    if do_sub and sl > b_sl[bid, j]:
                        b_sl[bid, j] = sl
    return v_sl, v_wpt, v_cp, bx, b_sl, b_cp, b_mn


@jit(nopython=True, cache=True)
def _build_cpu_pincer_base_dp(tl_off, tl_cnt, tl_bf, tl_bn, tl_hc, c160, f160):
    side = MAX_STAT + 1
    k_max = VORONOI_PINCER_K
    dp_up = np.zeros((side, side, 4), dtype=np.float64)
    dp_ft = np.zeros((side, side, k_max + 1, 4), dtype=np.float64)
    dp_ff = np.zeros((side, side, k_max + 1, 4), dtype=np.float64)
    for ft in range(side):
        for ff in range(side):
            o, c = tl_off[ft, ff], tl_cnt[ft, ff]
            best_v = -1.0
            for k in range(o, o + c):
                rf, rn = tl_hc[k, 3] * 0.01, tl_hc[k, 2] * 0.01
                a, e = float(tl_bf[k]) + rf, float(tl_bn[k]) + rn
                f, g = float(tl_hc[k, 1]) - rf, float(tl_hc[k, 0]) - rn
                v = (a * c160 + f) * f160 + (e * c160 + g)
                if v > best_v:
                    best_v = v
                    dp_up[ft, ff, 0], dp_up[ft, ff, 1], dp_up[ft, ff, 2], dp_up[ft, ff, 3] = a, e, f, g
            dp_ft[ft, ff, 0, :] = dp_up[ft, ff, :]
            dp_ff[ft, ff, 0, :] = dp_up[ft, ff, :]

    def sv(row):
        return (row[0] * c160 + row[2]) * f160 + (row[1] * c160 + row[3])

    for k in range(1, k_max + 1):
        for ft in range(side):
            ft3 = min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER)
            for ff in range(side):
                ff3 = min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER)
                t0, t1 = dp_ft[ft, ff, k - 1], dp_ft[ft3, ff, k - 1]
                dp_ft[ft, ff, k, :] = t1 if sv(t1) > sv(t0) else t0
                u0, u1 = dp_ff[ft, ff, k - 1], dp_ff[ft, ff3, k - 1]
                dp_ff[ft, ff, k, :] = u1 if sv(u1) > sv(u0) else u0
    return dp_up, dp_ft, dp_ff


@jit(inline="always")
def _cpu_fg_dom(phi_e, bp, b_lo, b_hi, cost, c_psi, margin):
    dk = phi_e - bp
    return (dk * (b_hi if dk > 0.0 else b_lo) + bp * cost - c_psi + margin) <= 0.0


@jit(inline="always")
def _cpu_v_ok(lams, j, cm, fm, ft, ff):
    if (cm <= 0 or cm >= MAX_STAT) and lams[j, 1] < 0.0:
        return False
    if (fm <= 0 or fm >= MAX_STAT) and lams[j, 2] < 0.0:
        return False
    if (ft <= 0 or ft >= MAX_STAT) and lams[j, 3] < 0.0:
        return False
    if (ff <= 0 or ff >= MAX_STAT) and lams[j, 4] < 0.0:
        return False
    return True


@jit(nopython=True, cache=True)
def _cpu_pincer_ref(
    eff_arr, great_arr, mm_arr, dp_pack, dual_tables, multipliers, box, cfg
):
    dp_up, dp_ft, dp_ff = dp_pack
    lams, mus, v_elem, v_free, cost_e, cost_f = dual_tables
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm = box
    threshold, c_pp, margin, min_ft, min_ff, w_ov_m_ff, w_ov_m_ft, do_sub, trace_points = cfg
    w_ov_m_ff_pos = w_ov_m_ff if w_ov_m_ff > 0.0 else 0.0
    w_ov_m_ft_pos = w_ov_m_ft if w_ov_m_ft > 0.0 else 0.0
    n_u, n_j = eff_arr.shape[0], lams.shape[0]
    cm_step = max(1, (max_cm - min_cm + _SUB_SIDE) // _SUB_SIDE)
    fm_step = max(1, (max_fm - min_fm + _SUB_SIDE) // _SUB_SIDE)

    v_sl = np.full((n_j, n_j), -1.0e18, dtype=np.float64)
    v_wpt = np.zeros((n_j, 3), dtype=np.int32)
    v_wpre = np.zeros((n_j, 2), dtype=np.int32)
    v_wk = np.full((n_j, 2), GEM_BUDGET, dtype=np.int32)
    v_cp = np.zeros((n_j, 5), dtype=np.int32)
    v_cp[:, 0] = MAX_STAT
    v_pmn = np.full((n_j, 2), MAX_STAT, dtype=np.int32)
    bx = np.array([MAX_STAT, 0, MAX_STAT, 0], dtype=np.int32)
    alive = np.zeros(n_u, dtype=np.bool_)
    n_cells = n_u * (max_cm - min_cm + 1) * (max_fm - min_fm + 1) if trace_points else 0
    survivors = np.empty((n_cells, 6 + n_j), dtype=np.float64)
    n_survivors = 0

    tot_b = n_j * _SUB_BINS if do_sub else 1
    b_sl = np.full((tot_b, n_j), -1.0e18, dtype=np.float64)
    b_cp = np.zeros((tot_b, 5), dtype=np.int32)
    b_cp[:, 0] = MAX_STAT
    b_mn = np.full((tot_b, 4), MAX_STAT, dtype=np.int32)
    b_pmn = np.full((tot_b, 2), MAX_STAT, dtype=np.int32)
    timing = np.zeros((MAX_STAT + 1, MAX_STAT + 1, 6), dtype=np.int32)
    timing[:, :, :4] = MAX_STAT + 1
    b_buf = np.empty(n_j, dtype=np.float64)
    cm_row, fm_row = VORONOI_PINCER_K + 1, VORONOI_PINCER_K + 2

    for u in range(n_u):
        ft, ff = mm_arr[u, 0], mm_arr[u, 2]
        ae, ee, fe, ge = eff_arr[u, 0], eff_arr[u, 1], eff_arr[u, 2], eff_arr[u, 3]
        ag, eg, fg, gg = great_arr[u, 0], great_arr[u, 1], great_arr[u, 2], great_arr[u, 3]
        s0 = dp_up[ft, ff]
        for cm in range(min_cm, max_cm + 1):
            cv = combo[cm]
            al, be = ae * cv + fe, ee * cv + ge
            ga, gb = ag * cv + fg, eg * cv + gg
            for fm in range(min_fm, max_fm + 1):
                fv = fever[fm]
                phi_e = al * fv + be
                c_psi = c_pp * (ga * fv + gb)
                req = (threshold + c_psi) / phi_e
                b_hi = 1.0e18
                ok = True
                for jj in range(n_j - 1, -1, -1):
                    if not _cpu_v_ok(lams, jj, cm, fm, ft, ff):
                        continue
                    bv = v_elem[jj, GEM_BUDGET] - (
                        lams[jj, 1] * cm + lams[jj, 2] * fm + lams[jj, 3] * ft + lams[jj, 4] * ff
                        + mus[jj, 3] * min_ft + mus[jj, 4] * min_ff
                    )
                    if bv < req:
                        ok = False
                        break
                    if bv < b_hi:
                        b_hi = bv
                if not ok:
                    continue
                b_lo = req if req > 0.0 else 0.0
                bp0 = (s0[0] * cv + s0[2]) * fv + (s0[1] * cv + s0[3])
                if bp0 > 0.0 and _cpu_fg_dom(phi_e, bp0, b_lo, b_hi, 0.0, c_psi, margin):
                    continue
                g_ov_min = 0
                if req > 0.05:
                    for k_try in range(1, VORONOI_PINCER_K + 1):
                        b_try = 1.0e18
                        for j in range(n_j):
                            if not _cpu_v_ok(lams, j, cm, fm, ft, ff):
                                continue
                            bv = v_elem[j, k_try - 1] - (
                                lams[j, 1] * cm + lams[j, 2] * fm + lams[j, 3] * ft + lams[j, 4] * ff
                                + mus[j, 3] * min_ft + mus[j, 4] * min_ff
                            )
                            if bv < b_try:
                                b_try = bv
                        if b_try < req:
                            g_ov_min = k_try
                        else:
                            break
                ke_cap, kf_cap, pruned = GEM_BUDGET, GEM_BUDGET, False
                for k_st in range(1, VORONOI_PINCER_K + 1):
                    if k_st - 1 >= ke_cap and k_st - 1 >= kf_cap:
                        break
                    for a in range(k_st + 1):
                        b = k_st - a
                        sab = dp_up[min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * a), min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b)]
                        bpk = (sab[0] * cv + sab[2]) * fv + (sab[1] * cv + sab[3])
                        if bpk > 0.0:
                            if k_st - 1 < ke_cap and _cpu_fg_dom(phi_e, bpk, b_lo, b_hi, cost_e[a, b], c_psi, margin):
                                if k_st <= g_ov_min:
                                    pruned = True
                                ke_cap = k_st - 1
                            if k_st - 1 < kf_cap and _cpu_fg_dom(phi_e, bpk, b_lo, b_hi, cost_f[a, b], c_psi, margin):
                                kf_cap = k_st - 1
                        if pruned or (k_st - 1 >= ke_cap and k_st - 1 >= kf_cap):
                            break
                    if pruned:
                        break
                    c2 = combo[min(MAX_STAT, cm + STAT_GEM_GAIN_NORMAL * k_st)]
                    f2 = fever[min(MAX_STAT, fm + STAT_GEM_GAIN_FEVER * k_st)]
                    bp_cm = (s0[0] * c2 + s0[2]) * fv + (s0[1] * c2 + s0[3])
                    bp_fm = (s0[0] * cv + s0[2]) * f2 + (s0[1] * cv + s0[3])
                    if bp_cm > 0.0:
                        if k_st - 1 < ke_cap and _cpu_fg_dom(phi_e, bp_cm, b_lo, b_hi, cost_e[cm_row, k_st], c_psi, margin):
                            if k_st <= g_ov_min:
                                pruned = True
                            ke_cap = k_st - 1
                        if k_st - 1 < kf_cap and _cpu_fg_dom(phi_e, bp_cm, b_lo, b_hi, cost_f[cm_row, k_st], c_psi, margin):
                            kf_cap = k_st - 1
                    if not pruned and bp_fm > 0.0:
                        if k_st - 1 < ke_cap and _cpu_fg_dom(phi_e, bp_fm, b_lo, b_hi, cost_e[fm_row, k_st], c_psi, margin):
                            if k_st <= g_ov_min:
                                pruned = True
                            ke_cap = k_st - 1
                        if k_st - 1 < kf_cap and _cpu_fg_dom(phi_e, bp_fm, b_lo, b_hi, cost_f[fm_row, k_st], c_psi, margin):
                            kf_cap = k_st - 1
                    if pruned:
                        break
                if pruned:
                    continue
                pre_ff = min_ff
                if ff < MAX_STAT:
                    for d_ff in range(1, (ff - min_ff) // STAT_GEM_GAIN_FEVER + 1):
                        ff_b = ff - STAT_GEM_GAIN_FEVER * d_ff
                        r_lim = min(VORONOI_PINCER_K, d_ff + g_ov_min)
                        dom_d = False
                        for r_ft in range(r_lim + 1):
                            sd = dp_ft[ft, ff_b, r_ft]
                            bpd = (sd[0] * cv + sd[2]) * fv + (sd[1] * cv + sd[3])
                            if bpd <= 0.0:
                                continue
                            de = float(d_ff) * w_ov_m_ff - float(r_ft) * w_ov_m_ft_pos
                            if _cpu_fg_dom(phi_e, bpd, b_lo, b_hi, -de, c_psi, margin):
                                dom_d = True
                                break
                        if dom_d:
                            pre_ff = max(pre_ff, ff - STAT_GEM_GAIN_FEVER * (d_ff - 1))
                            break
                elif w_ov_m_ff >= 0.0:
                    for d_ff in range(1, (MAX_STAT - min_ff) // STAT_GEM_GAIN_FEVER + 1):
                        ff_t = MAX_STAT - STAT_GEM_GAIN_FEVER * d_ff
                        r_lim = min(VORONOI_PINCER_K, d_ff + g_ov_min)
                        all_r = True
                        for off in range(STAT_GEM_GAIN_FEVER):
                            dom_o = False
                            for r_ft in range(r_lim + 1):
                                sd = dp_ft[ft, ff_t + off, r_ft]
                                bpd = (sd[0] * cv + sd[2]) * fv + (sd[1] * cv + sd[3])
                                if bpd <= 0.0:
                                    continue
                                de = float(d_ff) * w_ov_m_ff - float(r_ft) * w_ov_m_ft_pos
                                if _cpu_fg_dom(phi_e, bpd, b_lo, b_hi, -de, c_psi, margin):
                                    dom_o = True
                                    break
                            if not dom_o:
                                all_r = False
                                break
                        if all_r:
                            pre_ff = max(pre_ff, ff_t + 1)
                            break
                pre_ft = min_ft
                if ft < MAX_STAT:
                    for d_ft in range(1, (ft - min_ft) // STAT_GEM_GAIN_FEVER + 1):
                        ft_b = ft - STAT_GEM_GAIN_FEVER * d_ft
                        r_lim = min(VORONOI_PINCER_K, d_ft + g_ov_min)
                        dom_a = False
                        for r_ff in range(r_lim + 1):
                            sd = dp_ff[ft_b, ff, r_ff]
                            bpd = (sd[0] * cv + sd[2]) * fv + (sd[1] * cv + sd[3])
                            if bpd <= 0.0:
                                continue
                            de = float(d_ft) * w_ov_m_ft - float(r_ff) * w_ov_m_ff_pos
                            if _cpu_fg_dom(phi_e, bpd, b_lo, b_hi, -de, c_psi, margin):
                                dom_a = True
                                break
                        if dom_a:
                            pre_ft = max(pre_ft, ft - STAT_GEM_GAIN_FEVER * (d_ft - 1))
                            break
                elif w_ov_m_ft >= 0.0:
                    for d_ft in range(1, (MAX_STAT - min_ft) // STAT_GEM_GAIN_FEVER + 1):
                        ft_t = MAX_STAT - STAT_GEM_GAIN_FEVER * d_ft
                        r_lim = min(VORONOI_PINCER_K, d_ft + g_ov_min)
                        all_r = True
                        for off in range(STAT_GEM_GAIN_FEVER):
                            dom_o = False
                            for r_ff in range(r_lim + 1):
                                sd = dp_ff[ft_t + off, ff, r_ff]
                                bpd = (sd[0] * cv + sd[2]) * fv + (sd[1] * cv + sd[3])
                                if bpd <= 0.0:
                                    continue
                                de = float(d_ft) * w_ov_m_ft - float(r_ff) * w_ov_m_ff_pos
                                if _cpu_fg_dom(phi_e, bpd, b_lo, b_hi, -de, c_psi, margin):
                                    dom_o = True
                                    break
                            if not dom_o:
                                all_r = False
                                break
                        if all_r:
                            pre_ft = max(pre_ft, ft_t + 1)
                            break
                m_star, b_min, ok2 = 0, 1.0e18, True
                for jj in range(n_j - 1, -1, -1):
                    if not _cpu_v_ok(lams, jj, cm, fm, ft, ff):
                        b_buf[jj] = 1.0e18
                        continue
                    vt = v_elem[jj, ke_cap]
                    if v_free[jj, kf_cap] < vt:
                        vt = v_free[jj, kf_cap]
                    bv = vt - (
                        lams[jj, 1] * cm + lams[jj, 2] * fm + lams[jj, 3] * ft + lams[jj, 4] * ff
                        + mus[jj, 3] * pre_ft + mus[jj, 4] * pre_ff
                    )
                    if bv < req:
                        ok2 = False
                        break
                    b_buf[jj] = bv
                    if bv < b_min:
                        b_min, m_star = bv, jj
                if not ok2:
                    continue
                alive[u] = True
                bx[0], bx[1] = min(bx[0], cm), max(bx[1], cm)
                bx[2], bx[3] = min(bx[2], fm), max(bx[3], fm)
                # Traversal is lexicographic in (surface, CM, FM); retain the first tied witness.
                if b_min - req > v_sl[m_star, m_star]:
                    v_wpt[m_star, 0], v_wpt[m_star, 1], v_wpt[m_star, 2] = u, cm, fm
                    v_wpre[m_star, 0], v_wpre[m_star, 1] = pre_ft, pre_ff
                    v_wk[m_star, 0], v_wk[m_star, 1] = ke_cap, kf_cap
                v_cp[m_star, 1], v_cp[m_star, 2] = max(v_cp[m_star, 1], cm), max(v_cp[m_star, 2], fm)
                v_cp[m_star, 3], v_cp[m_star, 4] = max(v_cp[m_star, 3], ft), max(v_cp[m_star, 4], ff)
                v_pmn[m_star, 0], v_pmn[m_star, 1] = min(v_pmn[m_star, 0], pre_ft), min(v_pmn[m_star, 1], pre_ff)
                bid = 0
                if do_sub:
                    cb = min(_SUB_SIDE - 1, (cm - min_cm) // cm_step)
                    fb = min(_SUB_SIDE - 1, (fm - min_fm) // fm_step)
                    bid = m_star * _SUB_BINS + cb * _SUB_SIDE + fb
                    b_cp[bid, 1], b_cp[bid, 2] = max(b_cp[bid, 1], cm), max(b_cp[bid, 2], fm)
                    b_cp[bid, 3], b_cp[bid, 4] = max(b_cp[bid, 3], ft), max(b_cp[bid, 4], ff)
                    b_mn[bid, 0], b_mn[bid, 1] = min(b_mn[bid, 0], cm), min(b_mn[bid, 1], fm)
                    b_mn[bid, 2], b_mn[bid, 3] = min(b_mn[bid, 2], ft), min(b_mn[bid, 3], ff)
                    b_pmn[bid, 0], b_pmn[bid, 1] = min(b_pmn[bid, 0], pre_ft), min(b_pmn[bid, 1], pre_ff)
                    t = timing[ft, ff]
                    t[0], t[1] = min(t[0], pre_ft), min(t[1], pre_ff)
                    t[2], t[3], t[4], t[5] = min(t[2], cm), min(t[3], fm), max(t[4], cm), max(t[5], fm)
                if trace_points:
                    row = survivors[n_survivors]
                    row[0], row[1], row[2], row[3], row[4], row[5] = cm, fm, ft, ff, pre_ft, pre_ff
                for j in range(n_j):
                    sl = 1.0e18 if b_buf[j] >= 0.5e18 else (b_buf[j] - req)
                    if sl > v_sl[m_star, j]:
                        v_sl[m_star, j] = sl
                    if do_sub and sl > b_sl[bid, j]:
                        b_sl[bid, j] = sl
                    if trace_points:
                        survivors[n_survivors, 6 + j] = sl
                if trace_points:
                    n_survivors += 1
    return v_sl, v_wpt, v_wpre, v_wk, v_cp, v_pmn, bx, alive, b_sl, b_cp, b_mn, b_pmn, timing, survivors[:n_survivors]


def cpu_voronoi_scanner(curves: StatCurves) -> VoronoiScanner:
    """Reference CPU Base Voronoi scanner for unit tests and GPU-vs-CPU parity verification."""
    multipliers = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])

    def scan(surfaces, relief, vertices, box, params):
        eff, mm = surfaces
        threshold, do_sub = params
        v_sl, v_wpt, v_cp, bx, b_sl, b_cp, b_mn = _cpu_voronoi_ref(
            eff, mm, relief, vertices, multipliers, box, (float(threshold), bool(do_sub)),
        )
        return v_sl, v_wpt, v_cp, tuple(bx.tolist()), ((b_sl, b_cp, b_mn) if do_sub else None)

    return scan


def cpu_voronoi_pincer_scanner(
    curves: StatCurves, payload: TimelineFrontierGridPayload, *, trace: list[np.ndarray] | None = None
) -> PincerScanner:
    """Reference CPU FG Pincer scanner matching `gpu.exact_search.voronoi_pincer_scan` for GPU-free soundness & parity tests."""
    multipliers = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])
    used = int(payload.frontier_pool_used)
    dp_pack = _build_cpu_pincer_base_dp(
        payload.grid_frontier_offset[0],
        payload.grid_frontier_count[0],
        payload.grid_frontier_body_fever_pool[0, :used],
        payload.grid_frontier_body_normal_pool[0, :used],
        payload.grid_frontier_head_coeffs_pool[0, :used],
        float(multipliers[0][MAX_STAT]),
        float(multipliers[1][MAX_STAT]),
    )

    def scan(_tl_ctx, surfaces, dual_tables, box, params, _spans=None):
        eff, grt, mm = surfaces
        threshold, c_pp, margin, min_ft, min_ff, w_ov_m_ff, w_ov_m_ft, do_sub, want_alive, _stride, do_timing = params
        v_sl, v_wpt, v_wpre, v_wk, v_cp, v_pmn, bx, alive, b_sl, b_cp, b_mn, b_pmn, timing, survivors = _cpu_pincer_ref(
            eff, grt, mm, dp_pack, dual_tables, multipliers, box,
            (
                float(threshold), float(c_pp), float(margin), int(min_ft), int(min_ff),
                float(w_ov_m_ff), float(w_ov_m_ft), bool(do_sub), trace is not None,
            ),
        )
        if trace is not None:
            trace.append(survivors)
        subs = None
        if do_sub:
            cells = np.empty((0, 8), dtype=np.int32)
            if do_timing:
                ft, ff = np.nonzero(timing[:, :, 0] <= MAX_STAT)
                cells = np.column_stack((ft, ff, timing[ft, ff])).astype(np.int32)
            subs = b_sl, b_cp, b_mn, b_pmn, cells
        return (
            v_sl, v_wpt, v_wpre, v_wk, v_cp, v_pmn, tuple(bx.tolist()),
            (alive if want_alive else None), subs,
        )

    return scan


def cpu_seed_and_polish(
    inputs: SearchInputs, evaluate: BatchEvaluator, gear_rank: np.ndarray, mini_sig: np.ndarray, limit: int
) -> SeedPolishEvaluator:
    """Reference CPU 2-wave 1-swap seeder matching GPU `eval_seed_and_polish` for GPU-free unit tests."""

    def expand(centers, seen):
        fresh = []
        for center in centers:
            for slot, (start, count) in enumerate(zip(inputs.slot_start, inputs.slot_count)):
                excluded = center[6:] if slot >= 6 else (center[slot],)
                for item in range(start, start + count):
                    if item in excluded:
                        continue
                    row = list(center)
                    row[slot] = item
                    key = (*row[:6], *sorted(row[6:]))
                    if key not in seen:
                        seen.add(key)
                        fresh.append(key)
        return fresh

    def run(centers: np.ndarray, on_submitted):
        c_list = [tuple(row) for row in centers.tolist()]
        seen = set(c_list)
        g1 = np.asarray(sorted(c_list + expand(c_list[-3:], seen)), dtype=np.int32)
        r1, s1 = evaluate(g1, 0, on_submitted)
        sel1 = select_top_effective(g1, r1, s1, gear_rank, mini_sig, limit)
        p_rows = expand(sel1.genomes[:5], seen)
        if not p_rows:
            return g1, r1, s1
        g2 = np.asarray(sorted(p_rows), dtype=np.int32)
        r2, s2 = evaluate(g2, 0, None)
        return np.vstack([g1, g2]), np.vstack([r1, r2]), np.vstack([s1, s2])

    return run


@jit(nopython=True, cache=True)
def _cpu_fg_extract_cells(frontier_idx, shortlist_count, pool_arrays, tl_arrays, notes, multipliers, boxes, dual_pair, fg_params):
    """Reference CPU FG Pincer surface extractor for GPU-free brute-force tests and GPU-vs-CPU parity."""
    f_offsets, f_lengths, pattern_ids, pattern_words, counts, head_coeffs = pool_arrays
    tl_off, tl_cnt, tl_bf, tl_bn, tl_hc = tl_arrays
    head_len, body_total = notes
    combo, fever = multipliers
    min_cm, max_cm, min_fm, max_fm, min_ft, max_ft, min_ff, max_ff = boxes
    values, prices = dual_pair
    threshold, c_pp = fg_params
    n_j, pos_c, margin = values.shape[0], c_pp >= 0.0, float(head_len + body_total) + 4.0

    side = MAX_STAT + 1
    cost = np.full((side, side), GEM_BUDGET + 1, dtype=np.int32)
    for ft in range(side):
        for ff in range(side):
            if shortlist_count[ft * side + ff] > 0:
                cost[ft, ff] = 0
    for ft in range(side):
        for ff in range(side):
            c = cost[ft, ff]
            if c < GEM_BUDGET:
                nff = min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER)
                if c + 1 < cost[ft, nff]:
                    cost[ft, nff] = c + 1
    for ff in range(side):
        for ft in range(side):
            c = cost[ft, ff]
            if c < GEM_BUDGET:
                nft = min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER)
                if c + 1 < cost[nft, ff]:
                    cost[nft, ff] = c + 1

    n_pat, h = pattern_words.shape[0], min(head_len, 100)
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
            head_gc[p, 0], head_gc[p, 1], head_gc[p, 2], head_gc[p, 3] = n_gn, n_gf, s_gn, s_gf

    cap = 4096
    sh_eff = np.empty((cap, 4), dtype=np.float64)
    sh_g = np.empty((cap, 4), dtype=np.float64)
    u_mm = np.empty((cap, 4), dtype=np.int32)
    n_u = 0
    t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm = MAX_STAT, -1, MAX_STAT, -1
    c_lo, c_hi, f_lo, f_hi = combo[min_cm], combo[max_cm], fever[min_fm], fever[max_fm]
    cg_all = c_lo if pos_c else c_hi
    fg_all = f_lo if pos_c else f_hi

    for ft in range(min_ft, max_ft + 1):
        for ff in range(min_ff, max_ff + 1):
            if cost[ft, ff] > GEM_BUDGET:
                continue
            fid = frontier_idx[ft, ff]
            if fid < 0:
                continue
            off_tl, cnt_tl = tl_off[ft, ff], tl_cnt[ft, ff]
            ba = be = bf_c = bg_c = 0.0
            best_v = -1.0
            for k in range(off_tl, off_tl + cnt_tl):
                rf, rn = tl_hc[k, 3] * 0.01, tl_hc[k, 2] * 0.01
                a0, e0 = float(tl_bf[k]) + rf, float(tl_bn[k]) + rn
                f0, g0 = float(tl_hc[k, 1]) - rf, float(tl_hc[k, 0]) - rn
                v = (a0 * c_hi + f0) * f_hi + (e0 * c_hi + g0)
                if v > best_v:
                    best_v, ba, be, bf_c, bg_c = v, a0, e0, f0, g0
            has_base = best_v > 0.0
            for r in range(f_offsets[fid], f_offsets[fid] + f_lengths[fid]):
                pid, bf, bg, bfg = pattern_ids[r], counts[r, 0], counts[r, 1], counts[r, 2]
                gc = head_gc[pid]
                if bg == 0 and gc[0] == 0 and gc[1] == 0:
                    continue
                hc = head_coeffs[pid]
                rf, rn, rgf, rgn = hc[3] * 0.01, hc[2] * 0.01, gc[3] * 0.01, gc[2] * 0.01
                ag, eg, fg, gg = float(bfg) + rgf, float(bg - bfg) + rgn, float(gc[1]) - rgf, float(gc[0]) - rgn
                ae, ee = float(bf) + rf - ag / 3.0, float(body_total - bf) + rn - eg / 3.0
                fe, ge = float(hc[1]) - rf - fg / 3.0, float(hc[0]) - rn - gg / 3.0
                ok_tile = False
                for cc0 in range(min_cm, max_cm + 1, 16):
                    cc1 = min(cc0 + 15, max_cm)
                    c0v, c1v = combo[cc0], combo[cc1]
                    ac_t, bc_t = ae * c1v + fe, ee * c1v + ge
                    cg_n = c0v if pos_c else c1v
                    ag_n, bg_n = ag * cg_n + fg, eg * cg_n + gg
                    ba_t, bb_t = ba * c0v + bf_c, be * c0v + bg_c
                    for cf0 in range(min_fm, max_fm + 1, 16):
                        cf1 = min(cf0 + 15, max_fm)
                        f0v, f1v = fever[cf0], fever[cf1]
                        phi_hi = ac_t * f1v + bc_t
                        fg_n = f0v if pos_c else f1v
                        c_psi_lo = c_pp * (ag_n * fg_n + bg_n)
                        rq = (threshold + c_psi_lo) / phi_hi
                        ok = True
                        t_b_hi = 1.0e30
                        for j in range(n_j):
                            if (
                                ((ft <= 0 or ft >= MAX_STAT) and prices[j, 3] < 0.0)
                                or ((ff <= 0 or ff >= MAX_STAT) and prices[j, 4] < 0.0)
                                or ((cc0 <= 0 or cc1 >= MAX_STAT) and prices[j, 1] < 0.0)
                                or ((cf0 <= 0 or cf1 >= MAX_STAT) and prices[j, 2] < 0.0)
                            ):
                                continue
                            cc_e = cc0 if prices[j, 1] >= 0.0 else cc1
                            cf_e = cf0 if prices[j, 2] >= 0.0 else cf1
                            bv = values[j] - prices[j, 3] * ft - prices[j, 4] * ff - prices[j, 1] * cc_e - prices[j, 2] * cf_e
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
                if ok_tile:
                    if n_u == sh_eff.shape[0]:
                        nc = sh_eff.shape[0] * 2
                        ne, ng, nm = np.empty((nc, 4), dtype=np.float64), np.empty((nc, 4), dtype=np.float64), np.empty((nc, 4), dtype=np.int32)
                        ne[:n_u], ng[:n_u], nm[:n_u] = sh_eff[:n_u], sh_g[:n_u], u_mm[:n_u]
                        sh_eff, sh_g, u_mm = ne, ng, nm
                    sh_eff[n_u, 0], sh_eff[n_u, 1], sh_eff[n_u, 2], sh_eff[n_u, 3] = ae, ee, fe, ge
                    sh_g[n_u, 0], sh_g[n_u, 1], sh_g[n_u, 2], sh_g[n_u, 3] = ag, eg, fg, gg
                    u_mm[n_u, 0], u_mm[n_u, 1], u_mm[n_u, 2], u_mm[n_u, 3] = ft, ft, ff, ff
                    n_u += 1
    out_box = (t_lo_cm, t_hi_cm, t_lo_fm, t_hi_fm) if n_u > 0 else (MAX_STAT, -1, MAX_STAT, -1)
    return sh_eff[:n_u], sh_g[:n_u], u_mm[:n_u], out_box


def cpu_fg_pincer_extractor(curves: StatCurves) -> FgPincerExtractor:
    """Reference CPU FG Pincer surface extractor for GPU-free tests and GPU-vs-CPU parity."""
    mult = (curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])

    def extract(frontiers, shortlist, notes, boxes, dual_pair, fg_params):
        bundle, (_tl_key, payload) = frontiers
        pool = bundle.pool
        used_n = int(payload.frontier_pool_used)
        tl_arrays = (
            payload.grid_frontier_offset[0], payload.grid_frontier_count[0],
            payload.grid_frontier_body_fever_pool[0, :used_n], payload.grid_frontier_body_normal_pool[0, :used_n],
            payload.grid_frontier_head_coeffs_pool[0, :used_n],
        )
        pool_arrays = (
            pool.frontier_offsets, pool.frontier_lengths, pool.pattern_ids,
            pool.pattern_words, pool.counts, pool.head_coeffs,
        )
        return _cpu_fg_extract_cells(
            bundle.frontier_idx_by_stat, shortlist.count, pool_arrays, tl_arrays, notes, mult, boxes, dual_pair, fg_params
        )

    return extract
