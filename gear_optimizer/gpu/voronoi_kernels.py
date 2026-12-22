"""Voronoi scans, common witnesses and sub-boxes."""

from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER

from . import fields
from .fields import (
    GRID_SIZE,
    VORONOI_NEG_INF,
    VORONOI_PINCER_COST_ROWS,
    VORONOI_PINCER_K,
    VORONOI_SLACK_SCALE,
    VORONOI_SUB_BINS,
    VORONOI_SUB_SIDE,
)
from .runtime import ti
from .scoring import (
    shape_value,
    tl_shape_vec,
)

VoronoiScanSpec = ti.types.struct(
    n_u=ti.i32,
    u_offset=ti.i32,
    surf_offset=ti.i32,
    n_j=ti.i32,
    min_cm=ti.i32,
    max_cm=ti.i32,
    min_fm=ti.i32,
    max_fm=ti.i32,
    threshold=ti.f32,
    do_sub=ti.i32,
    cm_lo=ti.i32,
    cm_step=ti.i32,
    fm_lo=ti.i32,
    fm_step=ti.i32,
)

VoronoiPincerSpec = ti.types.struct(
    track_rows=ti.i32,
    do_timing=ti.i32,
    n_u=ti.i32,
    u_offset=ti.i32,
    surf_offset=ti.i32,
    n_j=ti.i32,
    min_cm=ti.i32,
    max_cm=ti.i32,
    min_fm=ti.i32,
    max_fm=ti.i32,
    min_ft=ti.i32,
    min_ff=ti.i32,
    threshold=ti.f32,
    c_pp=ti.f32,
    margin=ti.f32,
    w_ov_minus_ff=ti.f32,
    w_ov_minus_ft=ti.f32,
    w_ov_minus_ff_pos=ti.f32,
    w_ov_minus_ft_pos=ti.f32,
    do_sub=ti.i32,
    need_pre=ti.i32,
    stride=ti.i32,
    cm_lo=ti.i32,
    cm_step=ti.i32,
    fm_lo=ti.i32,
    fm_step=ti.i32,
)


# --- Unified contention-free GPU Voronoi + 8x8 sub-box + FG Pincer scanner ------------------------------------


@ti.func
def _fg_base_dominates(
    phi_e_safe: ti.f32,
    bp_safe: ti.f32,
    b_lo: ti.f32,
    b_hi: ti.f32,
    cost: ti.f32,
    c_pp_psi_safe: ti.f32,
    margin: ti.f32,
) -> ti.i32:
    dk = phi_e_safe - bp_safe
    b_use = b_hi if dk > 0.0 else b_lo
    return ti.i32(1) if (dk * b_use + bp_safe * cost - c_pp_psi_safe + margin <= 0.0) else ti.i32(0)


@ti.kernel
def pincer_base_dp_init_kernel(slot: ti.i32, tl_shape: ti.types.ndarray(dtype=ti.f32, ndim=2)):
    """Populate step-0 Base witness surfaces across the 161x161 (FT, FF) grid from `slot`'s resident timeline."""
    c160 = fields.ref_cm_field[MAX_STAT]
    f160 = fields.ref_fm_field[MAX_STAT]
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        off = fields.grid_frontier_offset[slot, ft, ff]
        cnt = fields.grid_frontier_count[slot, ft, ff]
        best_v = ti.f32(-1.0)
        best_sh = ti.Vector([0.0, 0.0, 0.0, 0.0])
        for k in range(off, off + cnt):
            sh = tl_shape_vec(tl_shape, k)
            v = shape_value(sh, c160, f160)
            if v > best_v:
                best_v = v
                best_sh = sh
        fields.vor_base_up[ft, ff] = best_sh


@ti.kernel
def pincer_base_dp_build_kernel():
    """Build 1D FT/FF Step-Down witnesses, O(1) Step-Down/Step-Up envelopes, and per-k Step-Up witnesses in one launch."""
    c160 = fields.ref_cm_field[MAX_STAT]
    f160 = fields.ref_fm_field[MAX_STAT]
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        best_ft = fields.vor_base_up[ft, ff]
        best_ft_v = shape_value(best_ft, c160, f160)
        fields.vor_base_ft[ft, ff, 0] = best_ft
        ub_ft = best_ft
        for k in range(1, VORONOI_PINCER_K + 1):
            sh = fields.vor_base_up[ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * k), ff]
            v = shape_value(sh, c160, f160)
            if v > best_ft_v:
                best_ft_v, best_ft = v, sh
            fields.vor_base_ft[ft, ff, k] = best_ft
            ub_ft = ti.max(ub_ft, best_ft)
        fields.vor_base_ft_ub[ft, ff] = ub_ft
        fields.vor_sd_ff_ub[ft, ff] = ub_ft
        fields.vor_su_ub[ft, ff] = ub_ft

        best_ff = fields.vor_base_up[ft, ff]
        best_ff_v = shape_value(best_ff, c160, f160)
        fields.vor_base_ff[ft, ff, 0] = best_ff
        ub_ff = best_ff
        for k in range(1, VORONOI_PINCER_K + 1):
            sh = fields.vor_base_up[ft, ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * k)]
            v = shape_value(sh, c160, f160)
            if v > best_ff_v:
                best_ff_v, best_ff = v, sh
            fields.vor_base_ff[ft, ff, k] = best_ff
            ub_ff = ti.max(ub_ff, best_ff)
        fields.vor_base_ff_ub[ft, ff] = ub_ff
        fields.vor_sd_ft_ub[ft, ff] = ub_ff

        # Per-k 2D Step-Up envelope (component-wise max) + single real (a*, b*) witness for O(K) lossless Step-Up.
        for k in range(1, VORONOI_PINCER_K + 1):
            k_ub = ti.Vector([0.0, 0.0, 0.0, 0.0])
            k_win = ti.Vector([0.0, 0.0, 0.0, 0.0])
            k_win_v = ti.f32(-1.0)
            k_a = ti.i32(0)
            for a in range(k + 1):
                b = k - a
                sh = fields.vor_base_up[
                    ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER * a),
                    ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b),
                ]
                k_ub = ti.max(k_ub, sh)
                v = shape_value(sh, c160, f160)
                if v > k_win_v:
                    k_win_v, k_win, k_a = v, sh, a
            fields.vor_su_k_ub[ft, ff, k] = k_ub
            fields.vor_su_k_win[ft, ff, k] = k_win
            fields.vor_su_k_a[ft, ff, k] = k_a
    for ft in range(GRID_SIZE):
        cur = fields.vor_sd_ff_ub[ft, 0]
        for ff in range(1, GRID_SIZE):
            cur = ti.max(cur, fields.vor_sd_ff_ub[ft, ff])
            fields.vor_sd_ff_ub[ft, ff] = cur
        # In-place ascending `ff` scan reads only unmodified `ff + 3*b >= ff` entries: race-free 2D Step-Up envelope.
        for ff in range(GRID_SIZE):
            su = fields.vor_su_ub[ft, ff]
            for b in range(1, VORONOI_PINCER_K + 1):
                su = ti.max(su, fields.vor_su_ub[ft, ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER * b)])
            fields.vor_su_ub[ft, ff] = su
    for ff in range(GRID_SIZE):
        cur = fields.vor_sd_ft_ub[0, ff]
        for ft in range(1, GRID_SIZE):
            cur = ti.max(cur, fields.vor_sd_ft_ub[ft, ff])
            fields.vor_sd_ft_ub[ft, ff] = cur


# Scan directly from the chunk arrays. Only the alive flags need per-surface scratch.
_F32_ROWS = ti.types.ndarray(dtype=ti.f32, ndim=2)
_I32_ROWS = ti.types.ndarray(dtype=ti.i32, ndim=2)


@ti.func
def _reset_voronoi_subboxes(n_j: ti.i32, do_sub: ti.i32, pincer: ti.template()):
    for _ in range(1):
        fields.vor_box[0], fields.vor_box[1], fields.vor_box[2], fields.vor_box[3] = MAX_STAT, 0, MAX_STAT, 0
    tot_b = n_j * VORONOI_SUB_BINS if do_sub != 0 else 0
    for b, j in ti.ndrange(tot_b, n_j):
        fields.vor_b_sl[b, j] = VORONOI_NEG_INF
        if j != 0:
            continue
        fields.vor_b_cp[b, 0] = MAX_STAT
        for d in ti.static(range(1, 5)):
            fields.vor_b_cp[b, d] = 0
        for d in ti.static(range(4)):
            fields.vor_b_mn[b, d] = MAX_STAT
        if ti.static(pincer):
            fields.vor_b_pmn[b, 0] = MAX_STAT
            fields.vor_b_pmn[b, 1] = MAX_STAT


@ti.kernel
def pincer_prep_kernel(
    meta: ti.types.vector(3, ti.i32),
    lams: ti.types.ndarray(dtype=ti.f32, ndim=2),
    mus: ti.types.ndarray(dtype=ti.f32, ndim=2),
    v_elem: ti.types.ndarray(dtype=ti.f32, ndim=2),
    v_free: ti.types.ndarray(dtype=ti.f32, ndim=2),
    cost_e: ti.types.ndarray(dtype=ti.f32, ndim=2),
    cost_f: ti.types.ndarray(dtype=ti.f32, ndim=2),
):
    """Reset Voronoi output tables and upload FG Pincer 10-price dual tables in one GPU launch."""
    n_j, do_sub, do_timing = meta[0], meta[1], meta[2]
    for m in range(n_j):
        fields.vor_v_wsl[m] = VORONOI_NEG_INF
        fields.vor_v_wpt[m] = ti.Vector([0, 0, 0])
        fields.vor_v_wpre[m] = ti.Vector([0, 0])
        fields.vor_v_wk[m] = ti.Vector([GEM_BUDGET, GEM_BUDGET])
        fields.vor_p1[m] = lams[m, 1]
        fields.vor_p2[m] = lams[m, 2]
        fields.vor_p3[m] = lams[m, 3]
        fields.vor_p4[m] = lams[m, 4]
        fields.vor_m3[m] = mus[m, 3]
        fields.vor_m4[m] = mus[m, 4]
    _reset_voronoi_subboxes(n_j, do_sub, True)
    # Keep this loop at kernel scope so the device clears timing cells in parallel.
    for cell in range(GRID_SIZE * GRID_SIZE * do_timing):
        for d in ti.static(range(6)):
            fields.vor_timing_cells[cell, d] = MAX_STAT + 1 if d < 4 else 0
    for j, k in ti.ndrange(n_j, GEM_BUDGET + 1):
        fields.vor_v_elem[j, k] = v_elem[j, k]
        fields.vor_v_free[j, k] = v_free[j, k]
    for ax, k in ti.ndrange(VORONOI_PINCER_COST_ROWS, VORONOI_PINCER_K + 1):
        fields.vor_cost_e[ax, k] = cost_e[ax, k]
        fields.vor_cost_f[ax, k] = cost_f[ax, k]
    for k in range(VORONOI_PINCER_K + 1):
        mn_c = ti.f32(1.0e18)
        for a in range(k + 1):
            b = k - a
            mn_c = ti.min(mn_c, ti.min(cost_e[a, b], cost_f[a, b]))
        fields.vor_min_cost_e[k] = mn_c


@ti.func
def _voronoi_reset_body(n_j: ti.i32, do_sub: ti.i32, vertices: _F32_ROWS):
    for m, j in ti.ndrange(n_j, n_j):
        fields.vor_v_sl[m, j] = VORONOI_NEG_INF
    for m in range(n_j):
        fields.vor_v_wsl[m] = VORONOI_NEG_INF
        fields.vor_v_wpt[m] = ti.Vector([0, 0, 0])
        fields.vor_val[m], fields.vor_p1[m], fields.vor_p2[m] = vertices[m, 0], vertices[m, 1], vertices[m, 2]
        fields.vor_v_cp[m, 0] = MAX_STAT
        for d in ti.static(range(1, 5)):
            fields.vor_v_cp[m, d] = 0
    _reset_voronoi_subboxes(n_j, do_sub, False)


@ti.kernel
def voronoi_reset_kernel(n_j: ti.i32, do_sub: ti.i32, vertices: _F32_ROWS):
    _voronoi_reset_body(n_j, do_sub, vertices)


_WITNESS_SCAN = 0
_WITNESS_TIEBREAK = 1
_WITNESS_EXTRACT = 2


@ti.func
def _reset_chunk_witnesses(n_j: ti.i32, n_u: ti.i32):
    for u in range(n_u):
        fields.vor_u_alive[u] = 0
    for m in range(n_j):
        fields.vor_c_wsl[m] = -2147483647
        fields.vor_c_wtid[m] = 2147483647
        fields.vor_c_wtie[m] = -2147483647
        fields.vor_c_need[m] = 0
    for _ in range(1):
        fields.vor_c_any_need[0] = 0
        fields.vor_c_min_sl[0] = 2147483647


@ti.func
def _record_chunk_witness(m: ti.i32, tid: ti.i32, sl_m_i: ti.i32):
    """Track chunk-local max slack and winning tid for vertex m, flagging exact ties."""
    if sl_m_i > fields.vor_v_wsl[m] and sl_m_i >= fields.vor_c_wsl[m]:
        prev = ti.atomic_max(fields.vor_c_wsl[m], sl_m_i)
        if sl_m_i > prev:
            fields.vor_c_wtid[m] = tid
        elif sl_m_i == prev and sl_m_i > fields.vor_c_wtie[m]:
            ti.atomic_max(fields.vor_c_wtie[m], sl_m_i)


@ti.func
def _flag_witness_tiebreak(m: ti.i32, c_sl: ti.i32):
    """Schedule vertex m for deterministic minimum-tid tie-breaking and track minimum tied slack."""
    fields.vor_c_wtid[m] = 2147483647
    fields.vor_c_need[m] = 1
    ti.atomic_max(fields.vor_c_any_need[0], 1)
    ti.atomic_min(fields.vor_c_min_sl[0], c_sl)


@ti.func
def _update_scan_box(u: ti.i32, cm0: ti.i32, cm1: ti.i32, row_fm_lo: ti.i32, row_fm_hi: ti.i32):
    """Mark surface u alive and expand the surviving (CM, FM) bounding box."""
    fields.vor_u_alive[u] = 1
    if cm0 < fields.vor_box[0]:
        ti.atomic_min(fields.vor_box[0], cm0)
    if cm1 > fields.vor_box[1]:
        ti.atomic_max(fields.vor_box[1], cm1)
    if row_fm_lo < fields.vor_box[2]:
        ti.atomic_min(fields.vor_box[2], row_fm_lo)
    if row_fm_hi > fields.vor_box[3]:
        ti.atomic_max(fields.vor_box[3], row_fm_hi)


@ti.func
def _record_base_point(
    spec: VoronoiScanSpec,
    m_star: ti.i32,
    u: ti.i32,
    cm: ti.i32,
    fm: ti.i32,
    mm: ti.types.vector(4, ti.i32),
    req: ti.f32,
    relief: _F32_ROWS,
):
    """Update Base Voronoi piece and optional 8x8 sub-box bounds for one surviving point."""
    if cm > fields.vor_v_cp[m_star, 1]:
        ti.atomic_max(fields.vor_v_cp[m_star, 1], cm)
    if fm > fields.vor_v_cp[m_star, 2]:
        ti.atomic_max(fields.vor_v_cp[m_star, 2], fm)
    if mm[1] > fields.vor_v_cp[m_star, 3]:
        ti.atomic_max(fields.vor_v_cp[m_star, 3], mm[1])
    if mm[3] > fields.vor_v_cp[m_star, 4]:
        ti.atomic_max(fields.vor_v_cp[m_star, 4], mm[3])
    bid = ti.i32(0)
    if spec.do_sub != 0:
        cb = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (cm - spec.cm_lo) // spec.cm_step))
        fb = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (fm - spec.fm_lo) // spec.fm_step))
        bid = m_star * VORONOI_SUB_BINS + cb * VORONOI_SUB_SIDE + fb
        if cm > fields.vor_b_cp[bid, 1]:
            ti.atomic_max(fields.vor_b_cp[bid, 1], cm)
        if fm > fields.vor_b_cp[bid, 2]:
            ti.atomic_max(fields.vor_b_cp[bid, 2], fm)
        if mm[1] > fields.vor_b_cp[bid, 3]:
            ti.atomic_max(fields.vor_b_cp[bid, 3], mm[1])
        if mm[3] > fields.vor_b_cp[bid, 4]:
            ti.atomic_max(fields.vor_b_cp[bid, 4], mm[3])
        if cm < fields.vor_b_mn[bid, 0]:
            ti.atomic_min(fields.vor_b_mn[bid, 0], cm)
        if fm < fields.vor_b_mn[bid, 1]:
            ti.atomic_min(fields.vor_b_mn[bid, 1], fm)
        if mm[0] < fields.vor_b_mn[bid, 2]:
            ti.atomic_min(fields.vor_b_mn[bid, 2], mm[0])
        if mm[2] < fields.vor_b_mn[bid, 3]:
            ti.atomic_min(fields.vor_b_mn[bid, 3], mm[2])
    cm_f, fm_f = ti.cast(cm, ti.f32), ti.cast(fm, ti.f32)
    for j in range(spec.n_j):
        bv = fields.vor_val[j] + relief[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * fm_f
        sl_i = ti.cast(ti.min(2.0e9, (bv - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
        if sl_i > fields.vor_v_sl[m_star, j]:
            ti.atomic_max(fields.vor_v_sl[m_star, j], sl_i)
        if spec.do_sub != 0 and sl_i > fields.vor_b_sl[bid, j]:
            ti.atomic_max(fields.vor_b_sl[bid, j], sl_i)


@ti.func
def _voronoi_scan_row(
    spec: VoronoiScanSpec, eff: _F32_ROWS, bounds: _I32_ROWS, relief: _F32_ROWS,
    tid: ti.i32,
    mode: ti.template(),
    target_m: ti.i32,
    target_sl: ti.i32,
) -> ti.i32:
    """Evaluate one Base (u, cm) row in scan, tie-break, or witness-extract mode."""
    n_cm = spec.max_cm - spec.min_cm + 1
    u = tid // n_cm
    cm = spec.min_cm + (tid - u * n_cm)
    cm_f = ti.cast(cm, ti.f32)
    found = ti.i32(0)
    row_ok = ti.i32(1)
    sl_floor = ti.f32(0.0)
    if ti.static(mode == _WITNESS_TIEBREAK):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, fields.vor_c_min_sl[0]) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
        if fields.vor_u_alive[u] == 0 or cm < fields.vor_box[0] or cm > fields.vor_box[1]:
            row_ok = 0
    elif ti.static(mode == _WITNESS_EXTRACT):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, target_sl) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
    u_src = spec.surf_offset + u
    sh = ti.Vector([eff[u_src, i] for i in ti.static(range(4))])
    cv = fields.ref_cm_field[cm]
    al, be = sh[0] * cv + sh[2], sh[1] * cv + sh[3]
    if row_ok != 0:
        req_row = spec.threshold / (al * fields.ref_fm_field[spec.max_fm] + be) - 0.05 + sl_floor
        min_fm_f = ti.cast(spec.min_fm, ti.f32)
        for j in range(spec.n_j):
            if fields.vor_val[j] + relief[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * min_fm_f < req_row:
                row_ok = 0
                break
    if row_ok != 0:
        mm = ti.Vector([bounds[u_src, i] for i in ti.static(range(4))])
        row_fm_lo, row_fm_hi = MAX_STAT, -1
        prev_m, prev_sl = ti.i32(-1), ti.i32(-1)
        fm0 = spec.min_fm
        while fm0 <= spec.max_fm and found == 0:
            fm1 = ti.min(fm0 + 7, spec.max_fm)
            t_ok = ti.i32(1)
            if ti.static(mode == _WITNESS_TIEBREAK):
                if fm1 < fields.vor_box[2] or fm0 > fields.vor_box[3]:
                    t_ok = 0
            if t_ok != 0:
                req_t = spec.threshold / (al * fields.ref_fm_field[fm1] + be) - 0.05 + sl_floor
                fm0_f = ti.cast(fm0, ti.f32)
                for j in range(spec.n_j):
                    if fields.vor_val[j] + relief[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * fm0_f < req_t:
                        t_ok = 0
                        break
            if t_ok != 0:
                for fm in range(fm0, fm1 + 1):
                    if found != 0:
                        break
                    req = spec.threshold / (al * fields.ref_fm_field[fm] + be) - 0.05
                    req_cut = req + sl_floor
                    fm_f = ti.cast(fm, ti.f32)
                    m_star, b_min, ok = ti.i32(0), ti.f32(1.0e18), ti.i32(1)
                    for jj in range(spec.n_j):
                        j = spec.n_j - 1 - jj
                        bv = fields.vor_val[j] + relief[u, j] - fields.vor_p1[j] * cm_f - fields.vor_p2[j] * fm_f
                        if bv < req_cut:
                            ok = 0
                            break
                        if bv < b_min:
                            b_min, m_star = bv, j
                    if ok == 0:
                        continue
                    sl_m_i = ti.cast(ti.min(2.0e9, (b_min - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
                    if ti.static(mode == _WITNESS_SCAN):
                        if fm < row_fm_lo:
                            row_fm_lo = fm
                        if fm > row_fm_hi:
                            row_fm_hi = fm
                        if m_star != prev_m or sl_m_i != prev_sl:
                            _record_chunk_witness(m_star, tid, sl_m_i)
                            prev_m, prev_sl = m_star, sl_m_i
                        _record_base_point(spec, m_star, u, cm, fm, mm, req, relief)
                    elif ti.static(mode == _WITNESS_TIEBREAK):
                        if fields.vor_c_need[m_star] != 0 and sl_m_i == fields.vor_c_wsl[m_star]:
                            if tid < fields.vor_c_wtid[m_star]:
                                ti.atomic_min(fields.vor_c_wtid[m_star], tid)
                    else:
                        if m_star == target_m and sl_m_i == target_sl:
                            fields.vor_v_wsl[target_m] = target_sl
                            fields.vor_v_wpt[target_m] = ti.Vector([spec.u_offset + u, cm, fm])
                            found = 1
            fm0 += 8
        if ti.static(mode == _WITNESS_SCAN):
            if row_fm_hi >= 0:
                _update_scan_box(u, cm, cm, row_fm_lo, row_fm_hi)
    return found


@ti.func
def _voronoi_scan_chunk_body(spec: VoronoiScanSpec, eff: _F32_ROWS, bounds: _I32_ROWS, relief: _F32_ROWS):
    n_cm = spec.max_cm - spec.min_cm + 1
    n_tid = spec.n_u * n_cm
    _reset_chunk_witnesses(spec.n_j, spec.n_u)
    for tid in range(n_tid):
        _voronoi_scan_row(spec, eff, bounds, relief, tid, _WITNESS_SCAN, 0, 0)
    for m in range(spec.n_j):
        c_sl = fields.vor_c_wsl[m]
        if c_sl > fields.vor_v_wsl[m]:
            w_tid = fields.vor_c_wtid[m]
            if fields.vor_c_wtie[m] < c_sl and w_tid < n_tid:
                if _voronoi_scan_row(spec, eff, bounds, relief, w_tid, _WITNESS_EXTRACT, m, c_sl) == 0:
                    _flag_witness_tiebreak(m, c_sl)
            else:
                _flag_witness_tiebreak(m, c_sl)
    for tid in range(n_tid * fields.vor_c_any_need[0]):
        _voronoi_scan_row(spec, eff, bounds, relief, tid, _WITNESS_TIEBREAK, 0, 0)
    for m in range(spec.n_j * fields.vor_c_any_need[0]):
        if fields.vor_c_need[m] != 0:
            w_tid = fields.vor_c_wtid[m]
            if w_tid < n_tid:
                _voronoi_scan_row(spec, eff, bounds, relief, w_tid, _WITNESS_EXTRACT, m, fields.vor_c_wsl[m])


@ti.kernel
def voronoi_scan_chunk_kernel(spec: VoronoiScanSpec, eff: _F32_ROWS, bounds: _I32_ROWS, relief: _F32_ROWS):
    """Scan Base surfaces over [min_cm..max_cm] x [min_fm..max_fm] with deterministic minimum-(u, cm, fm) witnesses."""
    _voronoi_scan_chunk_body(spec, eff, bounds, relief)


@ti.kernel
def read_voronoi_alive_kernel(cnt: ti.i32, alive_out: ti.types.ndarray(dtype=ti.i32, ndim=1)):
    for u in range(cnt):
        alive_out[u] = fields.vor_u_alive[u]


@ti.func
def _read_voronoi_body(
    n_j: ti.i32,
    do_sub: ti.i32,
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    wpt_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_mn_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    for m, j in ti.ndrange(n_j, n_j):
        sl_out[m, j] = fields.vor_v_sl[m, j]
    for m in range(n_j):
        pt = fields.vor_v_wpt[m]
        wpt_out[m, 0], wpt_out[m, 1], wpt_out[m, 2] = pt[0], pt[1], pt[2]
        for d in ti.static(range(5)):
            cp_out[m, d] = fields.vor_v_cp[m, d]
    for d in ti.static(range(4)):
        box_out[d] = fields.vor_box[d]
    tot_b = n_j * VORONOI_SUB_BINS if do_sub != 0 else 0
    for b, j in ti.ndrange(tot_b, n_j):
        b_sl_out[b, j] = fields.vor_b_sl[b, j]
    for b in range(tot_b):
        for d in ti.static(range(5)):
            b_cp_out[b, d] = fields.vor_b_cp[b, d]
        for d in ti.static(range(4)):
            b_mn_out[b, d] = fields.vor_b_mn[b, d]


@ti.kernel
def read_voronoi_kernel(
    meta: ti.types.vector(2, ti.i32),  # [n_j, do_sub]
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    wpt_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_mn_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Read back Voronoi pieces and (when `meta[1] != 0`) 8x8 sub-boxes in a single Vulkan sync."""
    _read_voronoi_body(meta[0], meta[1], sl_out, wpt_out, cp_out, box_out, b_sl_out, b_cp_out, b_mn_out)


@ti.kernel
def voronoi_scan_fused_kernel(
    spec: VoronoiScanSpec,
    vertices: _F32_ROWS,
    eff: _F32_ROWS,
    bounds: _I32_ROWS,
    relief: _F32_ROWS,
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    wpt_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_cp_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_mn_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Single-chunk Base Voronoi reset + scan + readback in one Vulkan command buffer and one host sync."""
    _voronoi_reset_body(spec.n_j, spec.do_sub, vertices)
    _voronoi_scan_chunk_body(spec, eff, bounds, relief)
    _read_voronoi_body(spec.n_j, spec.do_sub, sl_out, wpt_out, cp_out, box_out, b_sl_out, b_cp_out, b_mn_out)
