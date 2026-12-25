"""Pincer scan, witnesses and results."""

from gear_optimizer.rules import GEM_BUDGET, MAX_STAT

from . import fields
from .fields import (
    GRID_SIZE,
    VORONOI_CAND_CAP,
    VORONOI_NEG_INF,
    VORONOI_PINCER_COST_ROWS,
    VORONOI_PINCER_K,
    VORONOI_POS_INF,
    VORONOI_SLACK_SCALE,
    VORONOI_SUB_BINS,
    VORONOI_SUB_SIDE,
)
from .pincer_bounds import (
    _pincer_dual_sub,
    _pincer_step_down,
    _pincer_step_up,
    _pincer_tile_dual_k0,
    _pincer_tile_step_up,
    _pincer_tile_v_ok,
)
from .runtime import ti
from .voronoi_kernels import (
    _F32_ROWS,
    _I32_ROWS,
    _WITNESS_EXTRACT,
    _WITNESS_SCAN,
    _WITNESS_TIEBREAK,
    VoronoiPincerSpec,
    _fg_base_dominates,
    _flag_witness_tiebreak,
    _reset_chunk_witnesses,
    _reset_voronoi_subboxes,
    _update_scan_box,
)


@ti.func
def _record_pincer_subboxes(
    spec: VoronoiPincerSpec,
    m_star: ti.i32,
    tile: ti.types.vector(4, ti.i32),
    cell_i: ti.types.vector(6, ti.i32),
    req: ti.f32,
):
    """Record sound sub-box slacks/caps/mins for tile `[cm0..cm1] x [fm0..fm1]` (`read_pincer_kernel` reduces `b -> v`)."""
    cm0, cm1, fm0, fm1 = tile[0], tile[1], tile[2], tile[3]
    ft, ff, pre_ft, pre_ff, ke_cap, kf_cap = cell_i[0], cell_i[1], cell_i[2], cell_i[3], cell_i[4], cell_i[5]
    if spec.do_timing != 0:
        timing = ft * GRID_SIZE + ff
        lower, upper = ti.Vector([pre_ft, pre_ff, cm0, fm0]), ti.Vector([cm1, fm1])
        for d in ti.static(range(4)):
            if lower[d] < fields.vor_timing_cells[timing, d]:
                ti.atomic_min(fields.vor_timing_cells[timing, d], lower[d])
        for d in ti.static(range(2)):
            if upper[d] > fields.vor_timing_cells[timing, d + 4]:
                ti.atomic_max(fields.vor_timing_cells[timing, d + 4], upper[d])
    cb0 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (cm0 - spec.cm_lo) // spec.cm_step))
    cb1 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (cm1 - spec.cm_lo) // spec.cm_step))
    fb0 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (fm0 - spec.fm_lo) // spec.fm_step))
    fb1 = ti.min(VORONOI_SUB_SIDE - 1, ti.max(0, (fm1 - spec.fm_lo) // spec.fm_step))
    for cb in range(cb0, cb1 + 1):
        for fb in range(fb0, fb1 + 1):
            bid = m_star * VORONOI_SUB_BINS + cb * VORONOI_SUB_SIDE + fb
            if cm1 > fields.vor_b_cp[bid, 1]:
                ti.atomic_max(fields.vor_b_cp[bid, 1], cm1)
            if fm1 > fields.vor_b_cp[bid, 2]:
                ti.atomic_max(fields.vor_b_cp[bid, 2], fm1)
            if ft > fields.vor_b_cp[bid, 3]:
                ti.atomic_max(fields.vor_b_cp[bid, 3], ft)
            if ff > fields.vor_b_cp[bid, 4]:
                ti.atomic_max(fields.vor_b_cp[bid, 4], ff)
            if cm0 < fields.vor_b_mn[bid, 0]:
                ti.atomic_min(fields.vor_b_mn[bid, 0], cm0)
            if fm0 < fields.vor_b_mn[bid, 1]:
                ti.atomic_min(fields.vor_b_mn[bid, 1], fm0)
            if ft < fields.vor_b_mn[bid, 2]:
                ti.atomic_min(fields.vor_b_mn[bid, 2], ft)
            if ff < fields.vor_b_mn[bid, 3]:
                ti.atomic_min(fields.vor_b_mn[bid, 3], ff)
            if pre_ft < fields.vor_b_pmn[bid, 0]:
                ti.atomic_min(fields.vor_b_pmn[bid, 0], pre_ft)
            if pre_ff < fields.vor_b_pmn[bid, 1]:
                ti.atomic_min(fields.vor_b_pmn[bid, 1], pre_ff)
            for j in range(spec.n_j):
                sl_i = ti.i32(VORONOI_POS_INF)
                if _pincer_tile_v_ok(j, tile, ft, ff) != 0:
                    v_top = ti.min(fields.vor_v_elem[j, ke_cap], fields.vor_v_free[j, kf_cap])
                    bv = v_top - _pincer_dual_sub(j, tile, ft, ff, pre_ft, pre_ff)
                    sl_i = ti.cast(ti.min(1.9e9, (bv - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
                if sl_i > fields.vor_b_sl[bid, j]:
                    ti.atomic_max(fields.vor_b_sl[bid, j], sl_i)


PincerPoint = ti.types.struct(
    tid=ti.i32, surface=ti.i32, ft=ti.i32, ff=ti.i32, floor=ti.f32, vertex=ti.i32, slack=ti.i32,
)


@ti.func
def _pincer_eval_tile(
    spec: VoronoiPincerSpec,
    mode: ti.template(),
    point: PincerPoint,
    tile: ti.types.vector(4, ti.i32),
    cv0: ti.f32,
    b0_vec: ti.types.vector(4, ti.f32),
    tinfo: ti.types.vector(7, ti.f32),
    sd_gains: ti.types.vector(5, ti.f32),
) -> ti.types.vector(4, ti.i32):
    """Evaluate a 1x1 point or coarse sub-tile via Step-Up, Step-Down, and vertex minimization; returns `[pt_alive, found, m_star, sl_m_i]`."""
    tid, u, ft, ff = point.tid, point.surface, point.ft, point.ff
    sl_floor, target_m, target_sl = point.floor, point.vertex, point.slack
    b_hi, g_ov_min, req, phi_hi, c_psi_lo, fv0 = tinfo[1], ti.cast(tinfo[2], ti.i32), tinfo[3], tinfo[4], tinfo[5], tinfo[6]
    vals = ti.Vector([
        cv0, fv0, phi_hi * 1.00001,
        ti.max(ti.f32(0.0), req - 0.1), b_hi + 0.1, c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001),
    ])
    pt_alive, found, out_m, out_sl = ti.i32(0), ti.i32(0), ti.i32(-1), ti.i32(-1)
    step_res = _pincer_step_up(ti.Vector([ft, ff, tile[0], tile[2]]), b0_vec, vals, spec.margin, g_ov_min)
    if step_res[0] == 0:
        ke_cap, kf_cap = step_res[1], step_res[2]
        pre_ft, pre_ff = spec.min_ft, spec.min_ff
        if spec.need_pre != 0:
            pre_pair = _pincer_step_down(
                ti.Vector([ft, ff, spec.min_ft, spec.min_ff]), vals, sd_gains, g_ov_min, spec.need_pre
            )
            pre_ft, pre_ff = pre_pair[0], pre_pair[1]
        ft_f, ff_f = ti.cast(ft, ti.f32), ti.cast(ff, ti.f32)
        pft_f, pff_f = ti.cast(pre_ft, ti.f32), ti.cast(pre_ff, ti.f32)
        cm0_f = ti.cast(tile[0], ti.f32)
        cm1_f = ti.cast(tile[1], ti.f32)
        fm0_f = ti.cast(tile[2], ti.f32)
        fm1_f = ti.cast(tile[3], ti.f32)
        cm_bd = ti.i32(1) if (tile[0] <= 0 or tile[1] >= MAX_STAT) else ti.i32(0)
        fm_bd = ti.i32(1) if (tile[2] <= 0 or tile[3] >= MAX_STAT) else ti.i32(0)
        ft_bd = ti.i32(1) if (ft <= 0 or ft >= MAX_STAT) else ti.i32(0)
        ff_bd = ti.i32(1) if (ff <= 0 or ff >= MAX_STAT) else ti.i32(0)
        req_cut = req + sl_floor
        m_star, b_min, ok2 = ti.i32(0), ti.f32(1.0e18), ti.i32(1)
        for jj in range(spec.n_j):
            j = spec.n_j - 1 - jj
            p1, p2, p3, p4 = fields.vor_p1[j], fields.vor_p2[j], fields.vor_p3[j], fields.vor_p4[j]
            if (cm_bd != 0 and p1 < 0.0) or (fm_bd != 0 and p2 < 0.0) or (ft_bd != 0 and p3 < 0.0) or (ff_bd != 0 and p4 < 0.0):
                continue
            cm_s = cm1_f if p1 < 0.0 else cm0_f
            fm_s = fm1_f if p2 < 0.0 else fm0_f
            sub_j = p1 * cm_s + p2 * fm_s + p3 * ft_f + p4 * ff_f + fields.vor_m3[j] * pft_f + fields.vor_m4[j] * pff_f
            v_top = ti.min(fields.vor_v_elem[j, ke_cap], fields.vor_v_free[j, kf_cap])
            bv = v_top - sub_j
            if bv < req_cut:
                ok2 = 0
                break
            if bv < b_min:
                b_min, m_star = bv, j
        if ok2 != 0:
            pt_alive = 1
            sl_m_i = ti.cast(ti.min(1.9e9, (b_min - req) * VORONOI_SLACK_SCALE + 2.0), ti.i32)
            out_m, out_sl = m_star, sl_m_i
            if ti.static(mode == _WITNESS_SCAN):
                if (
                    (m_star != target_m or sl_m_i != target_sl)
                    and sl_m_i > fields.vor_v_wsl[m_star]
                    and sl_m_i >= fields.vor_c_wsl[m_star]
                ):
                    prev = ti.atomic_max(fields.vor_c_wsl[m_star], sl_m_i)
                    if sl_m_i >= prev and fields.vor_cand_cnt[m_star] <= VORONOI_CAND_CAP:
                        cidx = ti.atomic_add(fields.vor_cand_cnt[m_star], 1)
                        if cidx < VORONOI_CAND_CAP:
                            cslot = m_star * VORONOI_CAND_CAP + cidx
                            fields.vor_cand[cslot, 0] = sl_m_i
                            fields.vor_cand[cslot, 1] = tid
                            fields.vor_cand[cslot, 2] = tile[1]
                            fields.vor_cand[cslot, 3] = tile[3]
                            fields.vor_cand[cslot, 4] = pre_ft
                            fields.vor_cand[cslot, 5] = pre_ff
                            fields.vor_cand[cslot, 6] = ke_cap
                            fields.vor_cand[cslot, 7] = kf_cap
                if spec.do_sub != 0:
                    _record_pincer_subboxes(
                        spec, m_star, tile, ti.Vector([ft, ff, pre_ft, pre_ff, ke_cap, kf_cap]), req
                    )
            elif ti.static(mode == _WITNESS_TIEBREAK):
                if fields.vor_c_need[m_star] != 0 and sl_m_i == fields.vor_c_wsl[m_star]:
                    if tid < fields.vor_c_wtid[m_star]:
                        ti.atomic_min(fields.vor_c_wtid[m_star], tid)
            else:
                if m_star == target_m and sl_m_i == target_sl:
                    w_pft, w_pff = pre_ft, pre_ff
                    if spec.need_pre != 3:
                        wp_pair = _pincer_step_down(
                            ti.Vector([ft, ff, spec.min_ft, spec.min_ff]),
                            vals, sd_gains, g_ov_min, 3 - spec.need_pre,
                        )
                        w_pft = ti.max(w_pft, wp_pair[0])
                        w_pff = ti.max(w_pff, wp_pair[1])
                    fields.vor_v_wsl[target_m] = target_sl
                    fields.vor_v_wpt[target_m] = ti.Vector([spec.u_offset + u, tile[1], tile[3]])
                    fields.vor_v_wpre[target_m] = ti.Vector([w_pft, w_pff])
                    fields.vor_v_wk[target_m] = ti.Vector([ke_cap, kf_cap])
                    found = 1
    return ti.Vector([pt_alive, found, out_m, out_sl])


@ti.func
def _pincer_fm_chunk(spec: VoronoiPincerSpec, n_cm: ti.i32) -> ti.i32:
    """Per-thread FM span: 1-2 tiles on under-saturated small grids, 8-tile strips on medium grids, full row on large grids."""
    n_rows = spec.n_u * n_cm
    fm_span = spec.max_fm - spec.min_fm + 1
    chunk = fm_span
    if spec.track_rows == 0:
        if n_rows < 2048:
            chunk = spec.stride
        elif n_rows < 8192:
            chunk = 2 * spec.stride
        elif n_rows < 16384:
            chunk = 8 * spec.stride
    return ti.max(1, chunk)


@ti.func
def _pincer_scan_row(
    spec: VoronoiPincerSpec, eff: _F32_ROWS, great: _F32_ROWS, bounds: _I32_ROWS,
    tid: ti.i32,
    mode: ti.template(),
    target_m: ti.i32,
    target_sl: ti.i32,
    spans: ti.types.ndarray(dtype=ti.i32, ndim=2),
) -> ti.i32:
    """Evaluate one Pincer (u, cm-strip[, fm-chunk]) task in scan, tie-break, or witness-extract mode."""
    stride = spec.stride
    n_cm = (spec.max_cm - spec.min_cm) // stride + 1
    tile_span = 8 * stride
    fm_chunk = _pincer_fm_chunk(spec, n_cm)
    n_ftiles = (spec.max_fm - spec.min_fm) // fm_chunk + 1
    corner_only = stride > 1 and spec.do_sub == 0
    f_min, f_max = fields.ref_fm_field[spec.min_fm], fields.ref_fm_field[spec.max_fm]
    pos_c = ti.i32(1) if spec.c_pp >= 0.0 else ti.i32(0)
    sd_gains = ti.Vector([
        spec.margin, spec.w_ov_minus_ff, spec.w_ov_minus_ft, spec.w_ov_minus_ff_pos, spec.w_ov_minus_ft_pos,
    ])
    row_tid = tid // n_ftiles
    ftile = tid - row_tid * n_ftiles
    u = row_tid // n_cm
    c_idx = row_tid - u * n_cm
    cm0 = spec.min_cm + c_idx * stride
    cm1 = ti.min(cm0 + stride - 1, spec.max_cm)
    found, row_ok = ti.i32(0), ti.i32(1)
    fm_start = spec.min_fm + ftile * fm_chunk
    fm_end = spec.max_fm if n_ftiles == 1 else ti.min(fm_start + fm_chunk - 1, spec.max_fm)
    if ti.static(mode == _WITNESS_SCAN):
        if spec.track_rows:
            span = spans[spec.u_offset + u, c_idx]
            fm_start = ti.max(fm_start, span >> 8)
            fm_end = ti.min(fm_end, span & 255)
            if fm_start > fm_end:
                row_ok = 0
    sl_floor = ti.f32(0.0)
    if ti.static(mode == _WITNESS_TIEBREAK):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, fields.vor_c_min_sl[0]) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
        if fields.vor_u_alive[u] == 0 or cm1 < fields.vor_box[0] or cm0 > fields.vor_box[1]:
            row_ok = 0
    elif ti.static(mode == _WITNESS_EXTRACT):
        sl_floor = ti.max(ti.f32(0.0), ti.cast(ti.max(0, target_sl) - 4, ti.f32) * ti.f32(1.0 / VORONOI_SLACK_SCALE))
    u_src = spec.surf_offset + u
    ft, ff = bounds[u_src, 0], bounds[u_src, 2]
    sh = ti.Vector([eff[u_src, i] for i in ti.static(range(4))])
    sg = ti.Vector([great[u_src, i] for i in ti.static(range(4))])
    cv0 = fields.ref_cm_field[cm0]
    cv1 = fields.ref_cm_field[cm1]
    cv_g = cv0 if pos_c != 0 else cv1
    al, be = sh[0] * cv1 + sh[2], sh[1] * cv1 + sh[3]
    ga_r, gb_r = sg[0] * cv_g + sg[2], sg[1] * cv_g + sg[3]
    if row_ok != 0 and n_ftiles == 1:
        row_tile = ti.Vector([cm0, cm1, spec.min_fm, spec.max_fm])
        req_row = (spec.threshold + spec.c_pp * (ga_r * (f_min if pos_c != 0 else f_max) + gb_r)) / (al * f_max + be) - 0.05 + sl_floor
        for j in range(spec.n_j):
            if _pincer_tile_v_ok(j, row_tile, ft, ff) == 0:
                continue
            if fields.vor_v_elem[j, GEM_BUDGET] - _pincer_dual_sub(j, row_tile, ft, ff, spec.min_ft, spec.min_ff) < req_row:
                row_ok = 0
                break
    if row_ok != 0:
        b0_vec = fields.vor_base_up[ft, ff]
        b0_a, b0_b = b0_vec[0] * cv0 + b0_vec[2], b0_vec[1] * cv0 + b0_vec[3]
        row_lin = ti.Vector([al, be, ga_r, gb_r, b0_a, b0_b])
        corner_lin = row_lin
        if corner_only:
            corner_lin = ti.Vector([
                al, be, sg[0] * cv1 + sg[2], sg[1] * cv1 + sg[3],
                b0_vec[0] * cv1 + b0_vec[2], b0_vec[1] * cv1 + b0_vec[3],
            ])
        row_fm_lo, row_fm_hi = MAX_STAT, -1
        prev_m, prev_sl = ti.i32(-1), ti.i32(-1)
        blk_span = tile_span if n_ftiles == 1 else fm_chunk
        fm0 = spec.min_fm + ((fm_start - spec.min_fm) // blk_span) * blk_span
        while fm0 <= fm_end and found == 0:
            fm1 = ti.min(fm0 + blk_span - 1, spec.max_fm)
            t_ok = ti.i32(1)
            if ti.static(mode == _WITNESS_TIEBREAK):
                if fm1 < fields.vor_box[2] or fm0 > fields.vor_box[3]:
                    t_ok = 0
            if t_ok != 0 and fm1 - fm0 >= stride:
                ff0_v, ff1_v = fields.ref_fm_field[fm0], fields.ref_fm_field[fm1]
                phi_t_hi = al * ff1_v + be
                c_psi_t_lo = spec.c_pp * (ga_r * (ff0_v if pos_c != 0 else ff1_v) + gb_r)
                req_t = (spec.threshold + c_psi_t_lo) / phi_t_hi - 0.05
                req_t_cut = req_t + sl_floor
                blk_tile = ti.Vector([cm0, cm1, fm0, fm1])
                t_b_hi = ti.f32(1.0e18)
                for j in range(spec.n_j):
                    if _pincer_tile_v_ok(j, blk_tile, ft, ff) == 0:
                        continue
                    bv_t = fields.vor_v_elem[j, GEM_BUDGET] - _pincer_dual_sub(j, blk_tile, ft, ff, spec.min_ft, spec.min_ff)
                    if bv_t < req_t_cut:
                        t_ok = 0
                        break
                    if bv_t < t_b_hi:
                        t_b_hi = bv_t
                if t_ok != 0:
                    bp0_t_lo = (b0_a * ff0_v + b0_b) * 0.99999
                    c_psi_t_s = c_psi_t_lo * (0.99999 if c_psi_t_lo >= 0.0 else 1.00001)
                    if bp0_t_lo > 0.0 and _fg_base_dominates(
                        phi_t_hi * 1.00001, bp0_t_lo, ti.max(ti.f32(0.0), req_t - 0.1), t_b_hi + 0.1, 0.0, c_psi_t_s, spec.margin
                    ) != 0:
                        t_ok = 0
            if t_ok != 0:
                fm_a = ti.max(fm0, fm_start)
                while fm_a <= ti.min(fm1, fm_end) and found == 0:
                    fm_b = ti.min(fm_a + stride - 1, fm1)
                    tile = ti.Vector([cm0, cm1, fm_a, fm_b])
                    # A unit-stride tile already has identical endpoints. Only a coarse
                    # scan without subboxes needs a separate upper-corner witness.
                    tinfo = _pincer_tile_dual_k0(spec, False, ft, ff, row_lin, tile, sl_floor)
                    if tinfo[0] >= 0.5:
                        witness_tile, witness_info, cv = tile, tinfo, cv0
                        if corner_only:
                            witness_tile = ti.Vector([cm1, cm1, fm_b, fm_b])
                            witness_info = _pincer_tile_dual_k0(spec, True, ft, ff, corner_lin, witness_tile, sl_floor)
                            cv = cv1
                        res = ti.Vector([0, 0, -1, -1])
                        if witness_info[0] >= 0.5:
                            p_m = prev_m if ti.static(mode == _WITNESS_SCAN) else target_m
                            p_sl = prev_sl if ti.static(mode == _WITNESS_SCAN) else target_sl
                            res = _pincer_eval_tile(
                                spec, mode, PincerPoint(tid, u, ft, ff, sl_floor, p_m, p_sl),
                                witness_tile, cv, b0_vec, witness_info, sd_gains,
                            )
                        if res[1] != 0:
                            found = 1
                        if ti.static(mode == _WITNESS_SCAN):
                            pt_alive = res[0]
                            if pt_alive != 0:
                                prev_m, prev_sl = res[2], res[3]
                            elif corner_only:
                                pt_alive = _pincer_tile_step_up(spec, ft, ff, sh, sg, b0_vec, tile, tinfo, sd_gains)
                            if pt_alive != 0:
                                if fm_a < row_fm_lo:
                                    row_fm_lo = fm_a
                                if fm_b > row_fm_hi:
                                    row_fm_hi = fm_b
                    fm_a += stride
            fm0 += blk_span
        if ti.static(mode == _WITNESS_SCAN):
            if row_fm_hi >= 0:
                _update_scan_box(u, cm0, cm1, row_fm_lo, row_fm_hi)
            if spec.track_rows:
                spans[spec.u_offset + u, c_idx] = (row_fm_lo << 8) | ti.max(0, row_fm_hi)
    return found


@ti.func
def _pincer_complete_witness_pre(
    spec: VoronoiPincerSpec,
    eff: _F32_ROWS,
    great: _F32_ROWS,
    bounds: _I32_ROWS,
    u: ti.i32,
    w_cm: ti.i32,
    w_fm: ti.i32,
    pre_ft: ti.i32,
    pre_ff: ti.i32,
) -> ti.types.vector(2, ti.i32):
    """Complete missing Step-Down pre-gem bounds for a single 1x1 witness point when `spec.need_pre != 3`."""
    u_src = spec.surf_offset + u
    ft, ff = bounds[u_src, 0], bounds[u_src, 2]
    sh = ti.Vector([eff[u_src, i] for i in ti.static(range(4))])
    sg = ti.Vector([great[u_src, i] for i in ti.static(range(4))])
    cv = fields.ref_cm_field[w_cm]
    b0_vec = fields.vor_base_up[ft, ff]
    pt_lin = ti.Vector([
        sh[0] * cv + sh[2], sh[1] * cv + sh[3],
        sg[0] * cv + sg[2], sg[1] * cv + sg[3],
        b0_vec[0] * cv + b0_vec[2], b0_vec[1] * cv + b0_vec[3],
    ])
    pt_tile = ti.Vector([w_cm, w_cm, w_fm, w_fm])
    tinfo = _pincer_tile_dual_k0(spec, True, ft, ff, pt_lin, pt_tile, ti.f32(0.0))
    b_hi, g_ov_min, req, phi_hi, c_psi_lo, fv0 = (
        tinfo[1], ti.cast(tinfo[2], ti.i32), tinfo[3], tinfo[4], tinfo[5], tinfo[6]
    )
    vals = ti.Vector([
        cv, fv0, phi_hi * 1.00001,
        ti.max(ti.f32(0.0), req - 0.1), b_hi + 0.1, c_psi_lo * (0.99999 if c_psi_lo >= 0.0 else 1.00001),
    ])
    sd_gains = ti.Vector([
        spec.margin, spec.w_ov_minus_ff, spec.w_ov_minus_ft, spec.w_ov_minus_ff_pos, spec.w_ov_minus_ft_pos,
    ])
    wp_pair = _pincer_step_down(
        ti.Vector([ft, ff, spec.min_ft, spec.min_ff]),
        vals, sd_gains, g_ov_min, 3 - spec.need_pre,
    )
    return ti.Vector([ti.max(pre_ft, wp_pair[0]), ti.max(pre_ff, wp_pair[1])])


@ti.func
def _voronoi_pincer_chunk_body(
    spec: VoronoiPincerSpec, spans: _I32_ROWS,
    eff: _F32_ROWS, great: _F32_ROWS, bounds: _I32_ROWS,
):
    n_cm = (spec.max_cm - spec.min_cm) // spec.stride + 1
    fm_chunk = _pincer_fm_chunk(spec, n_cm)
    n_ftiles = (spec.max_fm - spec.min_fm) // fm_chunk + 1
    u_stride = n_cm * n_ftiles
    n_tid = spec.n_u * u_stride
    _reset_chunk_witnesses(spec.n_j, spec.n_u)
    for tid in range(n_tid):
        _pincer_scan_row(spec, eff, great, bounds, tid, _WITNESS_SCAN, 0, 0, spans)
    for m in range(spec.n_j):
        c_sl = fields.vor_c_wsl[m]
        if c_sl > fields.vor_v_wsl[m]:
            cnt = fields.vor_cand_cnt[m]
            if 0 < cnt <= VORONOI_CAND_CAP:
                best_tid = ti.i32(2147483647)
                best_fm = ti.i32(2147483647)
                best_slot = ti.i32(-1)
                base_slot = m * VORONOI_CAND_CAP
                for k in range(cnt):
                    cslot = base_slot + k
                    if fields.vor_cand[cslot, 0] == c_sl:
                        ktid = fields.vor_cand[cslot, 1]
                        kfm = fields.vor_cand[cslot, 3]
                        if ktid < best_tid or (ktid == best_tid and kfm < best_fm):
                            best_tid, best_fm, best_slot = ktid, kfm, cslot
                if best_slot >= 0:
                    w_u_loc = best_tid // u_stride
                    w_cm = fields.vor_cand[best_slot, 2]
                    w_fm = fields.vor_cand[best_slot, 3]
                    w_pft = fields.vor_cand[best_slot, 4]
                    w_pff = fields.vor_cand[best_slot, 5]
                    w_ke = fields.vor_cand[best_slot, 6]
                    w_kf = fields.vor_cand[best_slot, 7]
                    if spec.need_pre != 3:
                        wp = _pincer_complete_witness_pre(spec, eff, great, bounds, w_u_loc, w_cm, w_fm, w_pft, w_pff)
                        w_pft, w_pff = wp[0], wp[1]
                    fields.vor_v_wsl[m] = c_sl
                    fields.vor_v_wpt[m] = ti.Vector([spec.u_offset + w_u_loc, w_cm, w_fm])
                    fields.vor_v_wpre[m] = ti.Vector([w_pft, w_pff])
                    fields.vor_v_wk[m] = ti.Vector([w_ke, w_kf])
                else:
                    _flag_witness_tiebreak(m, c_sl)
            else:
                _flag_witness_tiebreak(m, c_sl)
    for tid in range(n_tid * fields.vor_c_any_need[0]):
        _pincer_scan_row(spec, eff, great, bounds, tid, _WITNESS_TIEBREAK, 0, 0, spans)
    for m in range(spec.n_j * fields.vor_c_any_need[0]):
        if fields.vor_c_need[m] != 0:
            w_tid = fields.vor_c_wtid[m]
            if w_tid < n_tid:
                _pincer_scan_row(spec, eff, great, bounds, w_tid, _WITNESS_EXTRACT, m, fields.vor_c_wsl[m], spans)


@ti.kernel
def voronoi_pincer_chunk_kernel(
    spec: VoronoiPincerSpec, spans: _I32_ROWS,
    eff: _F32_ROWS, great: _F32_ROWS, bounds: _I32_ROWS,
):
    """Exact point-wise (`stride=1`) or sound tile-compacting (`stride>1`) GPU FG Pincer scan with deterministic witnesses."""
    _voronoi_pincer_chunk_body(spec, spans, eff, great, bounds)


@ti.kernel
def upload_pincer_surfaces_kernel(
    n_u: ti.i32,
    eff_src: _F32_ROWS, grt_src: _F32_ROWS, mm_src: _I32_ROWS,
    eff_dst: _F32_ROWS, grt_dst: _F32_ROWS, mm_dst: _I32_ROWS,
):
    """Upload FG Pincer surfaces once into GPU-resident slot buffers."""
    for u in range(n_u):
        for d in ti.static(range(4)):
            eff_dst[u, d] = eff_src[u, d]
            grt_dst[u, d] = grt_src[u, d]
            mm_dst[u, d] = mm_src[u, d]


@ti.kernel
def init_pincer_spans_kernel(n_u: ti.i32, n_cm: ti.i32, fill_val: ti.i32, spans_dst: _I32_ROWS):
    """Initialize GPU-resident per-row FM spans without host allocation or PCIe upload."""
    for u, c in ti.ndrange(n_u, n_cm):
        spans_dst[u, c] = fill_val


@ti.kernel
def copy_pincer_spans_kernel(n_u: ti.i32, n_cm: ti.i32, src: _I32_ROWS, dst: _I32_ROWS):
    """Copy a 2D spans matrix between host and device buffers (legacy host row_spans path)."""
    for u, c in ti.ndrange(n_u, n_cm):
        dst[u, c] = src[u, c]


@ti.kernel
def compact_pincer_state_kernel(
    n_alive: ti.i32,
    do_surf: ti.i32,
    do_spans: ti.i32,
    lo_cm: ti.i32,
    new_n_cm: ti.i32,
    alive_idx: ti.types.ndarray(dtype=ti.i32, ndim=1),
    eff_src: _F32_ROWS, grt_src: _F32_ROWS, mm_src: _I32_ROWS,
    eff_dst: _F32_ROWS, grt_dst: _F32_ROWS, mm_dst: _I32_ROWS,
    spans_src: _I32_ROWS, spans_dst: _I32_ROWS,
):
    """Compact surviving GPU-resident FG Pincer surfaces and row spans directly on device."""
    for new_u in range(n_alive if do_surf != 0 else 0):
        old_u = alive_idx[new_u]
        for d in ti.static(range(4)):
            eff_dst[new_u, d] = eff_src[old_u, d]
            grt_dst[new_u, d] = grt_src[old_u, d]
            mm_dst[new_u, d] = mm_src[old_u, d]
    for new_u, c in ti.ndrange(n_alive if do_spans != 0 else 0, new_n_cm if do_spans != 0 else 0):
        old_u = alive_idx[new_u]
        spans_dst[new_u, c] = spans_src[old_u, lo_cm + c]


@ti.func
def _read_pincer_body(
    meta: ti.types.vector(4, ti.i32),  # [n_j, do_sub, alive_cnt, do_timing]
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    v_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),  # [wpt(3), wpre(2), wk(2), cp(5), v_pmn(2)]
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),  # [b_cp(5), b_mn(4), b_pmn(2)]
    alive_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    timing_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    n_j, do_sub, alive_cnt = meta[0], meta[1], meta[2]
    for m, j in ti.ndrange(n_j, n_j):
        if do_sub != 0:
            mx = ti.i32(VORONOI_NEG_INF)
            b0 = m * VORONOI_SUB_BINS
            for k in range(VORONOI_SUB_BINS):
                v = fields.vor_b_sl[b0 + k, j]
                if v > mx:
                    mx = v
            sl_out[m, j] = mx
        else:
            sl_out[m, j] = fields.vor_v_wsl[m] if m == j else VORONOI_NEG_INF
    for m in range(n_j):
        pt, wp, wk = fields.vor_v_wpt[m], fields.vor_v_wpre[m], fields.vor_v_wk[m]
        v_meta_out[m, 0], v_meta_out[m, 1], v_meta_out[m, 2] = pt[0], pt[1], pt[2]
        v_meta_out[m, 3], v_meta_out[m, 4] = wp[0], wp[1]
        v_meta_out[m, 5], v_meta_out[m, 6] = wk[0], wk[1]
        if do_sub != 0:
            c1, c2, c3, c4 = ti.i32(0), ti.i32(0), ti.i32(0), ti.i32(0)
            p0, p1 = ti.i32(MAX_STAT), ti.i32(MAX_STAT)
            b0 = m * VORONOI_SUB_BINS
            for k in range(VORONOI_SUB_BINS):
                b = b0 + k
                c1 = ti.max(c1, fields.vor_b_cp[b, 1])
                c2 = ti.max(c2, fields.vor_b_cp[b, 2])
                c3 = ti.max(c3, fields.vor_b_cp[b, 3])
                c4 = ti.max(c4, fields.vor_b_cp[b, 4])
                p0 = ti.min(p0, fields.vor_b_pmn[b, 0])
                p1 = ti.min(p1, fields.vor_b_pmn[b, 1])
            v_meta_out[m, 7], v_meta_out[m, 8], v_meta_out[m, 9], v_meta_out[m, 10], v_meta_out[m, 11] = MAX_STAT, c1, c2, c3, c4
            v_meta_out[m, 12], v_meta_out[m, 13] = p0, p1
        else:
            v_meta_out[m, 7] = MAX_STAT
            for d in ti.static(range(1, 5)):
                v_meta_out[m, 7 + d] = 0
            v_meta_out[m, 12], v_meta_out[m, 13] = MAX_STAT, MAX_STAT
    for d in ti.static(range(4)):
        box_out[d] = fields.vor_box[d]
    tot_b = n_j * VORONOI_SUB_BINS if do_sub != 0 else 0
    for b, j in ti.ndrange(tot_b, n_j):
        b_sl_out[b, j] = fields.vor_b_sl[b, j]
    for b in range(tot_b):
        for d in ti.static(range(5)):
            b_meta_out[b, d] = fields.vor_b_cp[b, d]
        for d in ti.static(range(4)):
            b_meta_out[b, 5 + d] = fields.vor_b_mn[b, d]
        b_meta_out[b, 9], b_meta_out[b, 10] = fields.vor_b_pmn[b, 0], fields.vor_b_pmn[b, 1]
    for u in range(alive_cnt):
        alive_out[u] = fields.vor_u_alive[u]
    for row in range(timing_out.shape[0] * meta[3]):
        for d in ti.static(range(6)):
            timing_out[row, d + 1] = fields.vor_timing_cells[timing_out[row, 0], d]


@ti.kernel
def read_pincer_kernel(
    meta: ti.types.vector(4, ti.i32),  # [n_j, do_sub, alive_cnt, do_timing]
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    v_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),  # [wpt(3), wpre(2), wk(2), cp(5), v_pmn(2)]
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),  # [b_cp(5), b_mn(4), b_pmn(2)]
    alive_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    timing_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Read back all FG Pincer Voronoi pieces, optional 8x8 sub-boxes, and final-chunk alive flags in one sync."""
    _read_pincer_body(meta, sl_out, v_meta_out, box_out, b_sl_out, b_meta_out, alive_out, timing_out)


@ti.func
def _pincer_prep_from_flat(n_j: ti.i32, do_sub: ti.i32, do_timing: ti.i32,
                           dual_flat: ti.types.ndarray(dtype=ti.f32, ndim=1), timing_out: _I32_ROWS):
    """Unpack single contiguous dual_flat = [lams(n_j*5), mus(n_j*5), v_elem(n_j*91), v_free(n_j*91), cost_e(15*13), cost_f(15*13)]."""
    k_len = GEM_BUDGET + 1
    off_mu = n_j * 5
    off_ve = off_mu + n_j * 5
    off_vf = off_ve + n_j * k_len
    off_ce = off_vf + n_j * k_len
    c_stride = VORONOI_PINCER_K + 1
    off_cf = off_ce + VORONOI_PINCER_COST_ROWS * c_stride
    for m in range(n_j):
        fields.vor_v_wsl[m] = VORONOI_NEG_INF
        fields.vor_v_wpt[m] = ti.Vector([0, 0, 0])
        fields.vor_v_wpre[m] = ti.Vector([0, 0])
        fields.vor_v_wk[m] = ti.Vector([GEM_BUDGET, GEM_BUDGET])
        lb = m * 5
        mb = off_mu + m * 5
        fields.vor_p1[m] = dual_flat[lb + 1]
        fields.vor_p2[m] = dual_flat[lb + 2]
        fields.vor_p3[m] = dual_flat[lb + 3]
        fields.vor_p4[m] = dual_flat[lb + 4]
        fields.vor_m3[m] = dual_flat[mb + 3]
        fields.vor_m4[m] = dual_flat[mb + 4]
    _reset_voronoi_subboxes(n_j, do_sub, True)
    # The host supplies the unique FT/FF cells to read back for this scan.
    for row in range(timing_out.shape[0] * do_timing):
        cell = timing_out[row, 0]
        for d in ti.static(range(6)):
            fields.vor_timing_cells[cell, d] = MAX_STAT + 1 if d < 4 else 0
    for j, k in ti.ndrange(n_j, k_len):
        idx = j * k_len + k
        fields.vor_v_elem[j, k] = dual_flat[off_ve + idx]
        fields.vor_v_free[j, k] = dual_flat[off_vf + idx]
    for ax, k in ti.ndrange(VORONOI_PINCER_COST_ROWS, c_stride):
        idx = ax * c_stride + k
        fields.vor_cost_e[ax, k] = dual_flat[off_ce + idx]
        fields.vor_cost_f[ax, k] = dual_flat[off_cf + idx]
    for k in range(c_stride):
        mn_c = ti.f32(1.0e18)
        for a in range(k + 1):
            b = k - a
            idx = a * c_stride + b
            mn_c = ti.min(mn_c, ti.min(dual_flat[off_ce + idx], dual_flat[off_cf + idx]))
        fields.vor_min_cost_e[k] = mn_c


@ti.kernel
def pincer_prep_kernel(n_j: ti.i32, do_sub: ti.i32, do_timing: ti.i32,
                       dual_flat: ti.types.ndarray(dtype=ti.f32, ndim=1), timing: _I32_ROWS):
    _pincer_prep_from_flat(n_j, do_sub, do_timing, dual_flat, timing)


@ti.func
def _compact_pincer_on_device(
    spec: VoronoiPincerSpec,
    do_compact: ti.i32,
    use_gpu_spans: ti.i32,
    n_cm_coarse: ti.i32,
    eff_src: _F32_ROWS, grt_src: _F32_ROWS, mm_src: _I32_ROWS,
    eff_dst: _F32_ROWS, grt_dst: _F32_ROWS, mm_dst: _I32_ROWS,
    spans_src: _I32_ROWS, spans_dst: _I32_ROWS,
):
    """Order-preserving 2-pass parallel prefix-sum compaction of surviving surfaces and spans directly on GPU."""
    n_u = spec.n_u
    n_blk = (n_u + 255) // 256 if (do_compact != 0 and n_u > 0) else 0
    for b in range(n_blk):
        lo = b << 8
        hi = ti.min(n_u, lo + 256)
        cnt = ti.i32(0)
        for u in range(lo, hi):
            if fields.vor_u_alive[u] != 0:
                cnt += 1
        fields.vor_block_cnt[b] = cnt
    for _ in range(1):
        acc = ti.i32(0)
        for b in range(n_blk):
            fields.vor_block_off[b] = acc
            acc += fields.vor_block_cnt[b]
        n_alive = acc
        box_ok = fields.vor_box[0] <= fields.vor_box[1]
        did_surf = ti.i32(1) if (do_compact != 0 and box_ok and 0 < n_alive < n_u) else ti.i32(0)
        lo_cm = ti.i32(0)
        new_n_cm = ti.i32(0)
        if do_compact != 0 and use_gpu_spans != 0 and box_ok:
            lo_cm = (fields.vor_box[0] - spec.min_cm) // spec.stride
            hi_cm = (fields.vor_box[1] - spec.min_cm) // spec.stride + 1
            new_n_cm = hi_cm - lo_cm
        did_spans = (
            ti.i32(1)
            if (do_compact != 0 and use_gpu_spans != 0 and box_ok and n_alive > 0 and (n_alive < n_u or lo_cm > 0 or new_n_cm != n_cm_coarse))
            else ti.i32(0)
        )
        fields.vor_compact_meta[0] = n_alive
        fields.vor_compact_meta[1] = did_surf
        fields.vor_compact_meta[2] = did_spans
        fields.vor_compact_meta[3] = new_n_cm
        fields.vor_compact_meta[4] = lo_cm
    for b in range(n_blk * ti.min(1, fields.vor_compact_meta[1] + fields.vor_compact_meta[2])):
        lo = b << 8
        hi = ti.min(n_u, lo + 256)
        pos = fields.vor_block_off[b]
        for u in range(lo, hi):
            if fields.vor_u_alive[u] != 0:
                fields.vor_alive_idx[pos] = u
                pos += 1
    for new_u in range(fields.vor_compact_meta[0] * fields.vor_compact_meta[1]):
        old_u = fields.vor_alive_idx[new_u]
        for d in ti.static(range(4)):
            eff_dst[new_u, d] = eff_src[old_u, d]
            grt_dst[new_u, d] = grt_src[old_u, d]
            mm_dst[new_u, d] = mm_src[old_u, d]
    for idx in range(fields.vor_compact_meta[0] * fields.vor_compact_meta[3] * fields.vor_compact_meta[2]):
        new_n_cm = fields.vor_compact_meta[3]
        new_u = idx // new_n_cm
        c = idx - new_u * new_n_cm
        old_u = fields.vor_alive_idx[new_u]
        spans_dst[new_u, c] = spans_src[old_u, fields.vor_compact_meta[4] + c]


@ti.kernel
def pincer_scan_fused_kernel(
    spec: VoronoiPincerSpec,
    ctrl: ti.types.vector(8, ti.i32),  # n_j, do_sub, fuse_alive, do_timing, init_spans_val, do_compact, n_cm_coarse, use_gpu_spans
    dual_flat: ti.types.ndarray(dtype=ti.f32, ndim=1),
    spans: _I32_ROWS,
    eff: _F32_ROWS, great: _F32_ROWS, bounds: _I32_ROWS,
    eff_dst: _F32_ROWS, grt_dst: _F32_ROWS, mm_dst: _I32_ROWS, spans_dst: _I32_ROWS,
    sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    v_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    box_out: ti.types.ndarray(dtype=ti.i32, ndim=1),  # [cm_lo, cm_hi, fm_lo, fm_hi, n_alive, did_surf, did_spans, new_n_cm]
    b_sl_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    b_meta_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
    alive_out: ti.types.ndarray(dtype=ti.i32, ndim=1),
    timing_out: ti.types.ndarray(dtype=ti.i32, ndim=2),
):
    """Single-chunk FG Pincer prep + optional span init + scan + on-device compaction + readback in ONE Vulkan sync."""
    n_j, do_sub, fuse_alive, do_timing = ctrl[0], ctrl[1], ctrl[2], ctrl[3]
    init_spans_val, do_compact, n_cm_coarse, use_gpu_spans = ctrl[4], ctrl[5], ctrl[6], ctrl[7]
    _pincer_prep_from_flat(n_j, do_sub, do_timing, dual_flat, timing_out)
    init_u = spec.n_u if init_spans_val >= 0 else 0
    init_c = n_cm_coarse if init_spans_val >= 0 else 0
    for u, c in ti.ndrange(init_u, init_c):
        spans[u, c] = init_spans_val
    _voronoi_pincer_chunk_body(spec, spans, eff, great, bounds)
    _compact_pincer_on_device(
        spec, do_compact, use_gpu_spans, n_cm_coarse,
        eff, great, bounds, eff_dst, grt_dst, mm_dst, spans, spans_dst,
    )
    _read_pincer_body(
        ti.Vector([n_j, do_sub, fuse_alive, do_timing]),
        sl_out, v_meta_out, box_out, b_sl_out, b_meta_out, alive_out, timing_out,
    )
    for d in ti.static(range(4)):
        box_out[4 + d] = fields.vor_compact_meta[d]
