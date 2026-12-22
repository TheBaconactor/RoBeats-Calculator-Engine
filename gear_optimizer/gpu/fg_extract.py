"""Frontier extraction for FG Pincer scans."""

from collections.abc import Callable

import numpy as np

from gear_optimizer.frontier.timeline_producer import GRID_SIZE
from gear_optimizer.rules import (
    GEM_BUDGET,
    MAX_STAT,
    STAT_GEM_GAIN_FEVER,
)
from gear_optimizer.solver.search_contracts import FgExtractRequest

from . import device, fields
from .fg_upload import _F32_1D, _F32_2D, _FG_MIN_EXT_CAP, _I32_1D, _I32_2D, upload_fg_bundle
from .runtime import register_reset_hook, ti
from .scoring import (
    shape_value,
)

_fg_ext_eff_buf = None
_fg_ext_grt_buf = None
_fg_ext_mm_buf = None
_fg_ext_idx_buf = None
_dummy_dev_eff = None
_dummy_dev_grt = None
_dummy_dev_mm = None


def _clear_extraction_buffers() -> None:
    global _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf
    global _dummy_dev_eff, _dummy_dev_grt, _dummy_dev_mm
    _fg_ext_eff_buf = _fg_ext_grt_buf = _fg_ext_mm_buf = _fg_ext_idx_buf = None
    _dummy_dev_eff = _dummy_dev_grt = _dummy_dev_mm = None


register_reset_hook(_clear_extraction_buffers)

FgExtractSpec = ti.types.struct(
    slot=ti.i32,
    n_j=ti.i32,
    min_cm=ti.i32,
    max_cm=ti.i32,
    min_fm=ti.i32,
    max_fm=ti.i32,
    min_ft=ti.i32,
    max_ft=ti.i32,
    min_ff=ti.i32,
    max_ff=ti.i32,
    threshold=ti.f32,
    c_pp=ti.f32,
    margin=ti.f32,
    out_cap=ti.i32,
)


@ti.func
def _ext_base_beats_fg(phi_hi: ti.f32, bp_lo: ti.f32, b_lo: ti.f32, b_hi: ti.f32, c_psi_s: ti.f32, margin: ti.f32) -> ti.i32:
    dk = phi_hi - bp_lo
    b_use = b_hi if dk > 0.0 else b_lo
    return ti.i32(1) if (dk * b_use - c_psi_s + margin <= 0.0) else ti.i32(0)


@ti.kernel
def extract_fg_pincer_kernel(
    spec: FgExtractSpec,
    val_in: _F32_1D,
    lams_in: _F32_2D,
    surf_buf: _I32_2D,
    pm_buf: _I32_2D,
    eff_out: _F32_2D,
    grt_out: _F32_2D,
    mm_out: _I32_2D,
    meta_out: _I32_1D,
):
    """GPU parallel FG Pincer surface extraction: exact post-gem reachability DP, per-cell dual screening,
    16x16 tile dual + k=0 Base dominance, and tightened surviving CM/FM bounding box."""
    for j in range(spec.n_j):
        fields.vor_val[j] = val_in[j]
        fields.vor_p1[j] = lams_in[j, 1]
        fields.vor_p2[j] = lams_in[j, 2]
        fields.vor_p3[j] = lams_in[j, 3]
        fields.vor_p4[j] = lams_in[j, 4]
    for _ in range(1):
        fields.fg_ext_count[0] = 0
        fields.vor_box[0], fields.vor_box[1], fields.vor_box[2], fields.vor_box[3] = MAX_STAT, -1, MAX_STAT, -1
    # Separable 161-thread parallel post-gem (FT, FF) reachability DP (exact <= GEM_BUDGET gems).
    slot = spec.slot
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        fields.fg_post_mask[ft, ff] = 0 if fields.shortlist_count[slot, ft * GRID_SIZE + ff] > 0 else (GEM_BUDGET + 1)
    for ft in range(GRID_SIZE):
        for ff in range(GRID_SIZE):
            c = fields.fg_post_mask[ft, ff]
            if c < GEM_BUDGET:
                nff = ti.min(MAX_STAT, ff + STAT_GEM_GAIN_FEVER)
                if c + 1 < fields.fg_post_mask[ft, nff]:
                    fields.fg_post_mask[ft, nff] = c + 1
    for ff in range(GRID_SIZE):
        for ft in range(GRID_SIZE):
            c = fields.fg_post_mask[ft, ff]
            if c < GEM_BUDGET:
                nft = ti.min(MAX_STAT, ft + STAT_GEM_GAIN_FEVER)
                if c + 1 < fields.fg_post_mask[nft, ff]:
                    fields.fg_post_mask[nft, ff] = c + 1

    head_len = fields.fg_meta[slot, 0]
    body_total = fields.fg_meta[slot, 1]
    s_head = ti.cast(head_len * (head_len + 1), ti.f32) * ti.f32(0.005)
    f_h = ti.cast(head_len, ti.f32) - s_head
    pos_c = ti.i32(1) if spec.c_pp >= 0.0 else ti.i32(0)
    c_lo, c_hi = fields.ref_cm_field[spec.min_cm], fields.ref_cm_field[spec.max_cm]
    f_lo, f_hi = fields.ref_fm_field[spec.min_fm], fields.ref_fm_field[spec.max_fm]
    cg_all = c_lo if pos_c != 0 else c_hi
    fg_all = f_lo if pos_c != 0 else f_hi
    n_ft = spec.max_ft - spec.min_ft + 1
    n_ff = spec.max_ff - spec.min_ff + 1

    # 16 parallel lanes per (ft, ff) cell prevent SIMD-group starvation on dense 300-800 surface frontiers.
    for tid in range(n_ft * n_ff * 16):
        cell = tid >> 4
        lane = tid & 15
        ft = spec.min_ft + (cell // n_ff)
        ff = spec.min_ff + (cell % n_ff)
        if fields.fg_post_mask[ft, ff] > GEM_BUDGET:
            continue
        fid = fields.fg_frontier_idx[slot, ft, ff]
        if fid < 0:
            continue
        off, length = fields.fg_f_off[slot, fid], fields.fg_f_len[slot, fid]
        if lane >= length:
            continue
        ft_f, ff_f = ti.cast(ft, ti.f32), ti.cast(ff, ti.f32)
        b_cell = ti.f32(1.0e30)
        for j in range(spec.n_j):
            if (
                ((ft <= 0 or ft >= MAX_STAT) and fields.vor_p3[j] < 0.0)
                or ((ff <= 0 or ff >= MAX_STAT) and fields.vor_p4[j] < 0.0)
                or ((spec.min_cm <= 0 or spec.max_cm >= MAX_STAT) and fields.vor_p1[j] < 0.0)
                or ((spec.min_fm <= 0 or spec.max_fm >= MAX_STAT) and fields.vor_p2[j] < 0.0)
            ):
                continue
            cm_e = spec.min_cm if fields.vor_p1[j] >= 0.0 else spec.max_cm
            fm_e = spec.min_fm if fields.vor_p2[j] >= 0.0 else spec.max_fm
            bv = (
                fields.vor_val[j] - fields.vor_p3[j] * ft_f - fields.vor_p4[j] * ff_f
                - fields.vor_p1[j] * ti.cast(cm_e, ti.f32) - fields.vor_p2[j] * ti.cast(fm_e, ti.f32)
            )
            if bv < b_cell:
                b_cell = bv
        if b_cell <= 0.0:
            continue
        max_bf = fields.fg_f_max_bf[slot, fid]
        phi_fid_hi = ((ti.cast(max_bf, ti.f32) + s_head) * c_hi + f_h) * f_hi + ti.cast(body_total - max_bf, ti.f32) * c_hi
        th_fid = spec.threshold if pos_c != 0 else ti.max(ti.f32(0.0), spec.threshold + spec.c_pp * phi_fid_hi)
        if b_cell * phi_fid_hi * 1.00002 < th_fid - 2.0:
            continue
        b_sh = fields.vor_base_up[ft, ff]
        has_base = ti.i32(1) if shape_value(b_sh, c_hi, f_hi) > 0.0 else ti.i32(0)
        bp_box_lo = shape_value(b_sh, c_lo, f_lo) * 0.99999
        loc_c0, loc_c1, loc_f0, loc_f1 = MAX_STAT, -1, MAX_STAT, -1
        r = off + lane
        while r < off + length:
            pid = surf_buf[r, 0]
            bg = surf_buf[r, 2]
            n_gn, n_gf = pm_buf[pid, 6], pm_buf[pid, 7]
            if bg == 0 and n_gn == 0 and n_gf == 0:
                r += 16
                continue
            bf, bfg = surf_buf[r, 1], surf_buf[r, 3]
            hc0, hc1 = ti.cast(pm_buf[pid, 0], ti.f32), ti.cast(pm_buf[pid, 1], ti.f32)
            rn, rf = ti.cast(pm_buf[pid, 2], ti.f32) * 0.01, ti.cast(pm_buf[pid, 3], ti.f32) * 0.01
            rgn, rgf = ti.cast(pm_buf[pid, 8], ti.f32) * 0.01, ti.cast(pm_buf[pid, 9], ti.f32) * 0.01
            ag, eg = ti.cast(bfg, ti.f32) + rgf, ti.cast(bg - bfg, ti.f32) + rgn
            fg, gg = ti.cast(n_gf, ti.f32) - rgf, ti.cast(n_gn, ti.f32) - rgn
            ae = ti.cast(bf, ti.f32) + rf - ag * ti.f32(1.0 / 3.0)
            ee = ti.cast(body_total - bf, ti.f32) + rn - eg * ti.f32(1.0 / 3.0)
            fe, ge = hc1 - rf - fg * ti.f32(1.0 / 3.0), hc0 - rn - gg * ti.f32(1.0 / 3.0)
            phi_hi_box = ((ae * c_hi + fe) * f_hi + (ee * c_hi + ge)) * 1.00001
            c_psi_box = spec.c_pp * ((ag * cg_all + fg) * fg_all + (eg * cg_all + gg))
            c_psi_box_s = c_psi_box * (0.99999 if c_psi_box >= 0.0 else 1.00001)
            req_all = (spec.threshold + c_psi_box_s) / phi_hi_box - 0.1
            if req_all > b_cell + 0.05:
                r += 16
                continue
            if has_base != 0 and _ext_base_beats_fg(
                phi_hi_box, bp_box_lo, ti.max(ti.f32(0.0), req_all), b_cell + 0.1, c_psi_box_s, spec.margin
            ) != 0:
                r += 16
                continue
            ok_tile = ti.i32(0)
            cc0 = spec.min_cm
            while cc0 <= spec.max_cm:
                cc1 = ti.min(cc0 + 15, spec.max_cm)
                c0v, c1v = fields.ref_cm_field[cc0], fields.ref_cm_field[cc1]
                ac_t, bc_t = ae * c1v + fe, ee * c1v + ge
                cg_n = c0v if pos_c != 0 else c1v
                ag_n, bg_n = ag * cg_n + fg, eg * cg_n + gg
                # Strip-level dual + k=0 Base pre-check skips all dead cf0 tiles in O(n_j).
                phi_cc_hi = (ac_t * f_hi + bc_t) * 1.00001
                c_psi_cc = spec.c_pp * (ag_n * fg_all + bg_n)
                c_psi_cc_s = c_psi_cc * (0.99999 if c_psi_cc >= 0.0 else 1.00001)
                rq_cc = (spec.threshold + c_psi_cc_s) / phi_cc_hi - 0.1
                cc_ok = ti.i32(1)
                cc_b_hi = ti.f32(1.0e30)
                for j in range(spec.n_j):
                    if (
                        ((ft <= 0 or ft >= MAX_STAT) and fields.vor_p3[j] < 0.0)
                        or ((ff <= 0 or ff >= MAX_STAT) and fields.vor_p4[j] < 0.0)
                        or ((cc0 <= 0 or cc1 >= MAX_STAT) and fields.vor_p1[j] < 0.0)
                        or ((spec.min_fm <= 0 or spec.max_fm >= MAX_STAT) and fields.vor_p2[j] < 0.0)
                    ):
                        continue
                    cc_e = cc0 if fields.vor_p1[j] >= 0.0 else cc1
                    fm_e = spec.min_fm if fields.vor_p2[j] >= 0.0 else spec.max_fm
                    bv_c = (
                        fields.vor_val[j] - fields.vor_p3[j] * ft_f - fields.vor_p4[j] * ff_f
                        - fields.vor_p1[j] * ti.cast(cc_e, ti.f32) - fields.vor_p2[j] * ti.cast(fm_e, ti.f32)
                    )
                    if bv_c < rq_cc:
                        cc_ok = 0
                        break
                    if bv_c < cc_b_hi:
                        cc_b_hi = bv_c
                ba_t, bb_t = b_sh[0] * c0v + b_sh[2], b_sh[1] * c0v + b_sh[3]
                if cc_ok != 0 and has_base != 0:
                    bp_cc_lo = (ba_t * f_lo + bb_t) * 0.99999
                    if _ext_base_beats_fg(
                        phi_cc_hi, bp_cc_lo, ti.max(ti.f32(0.0), rq_cc), cc_b_hi + 0.1, c_psi_cc_s, spec.margin
                    ) != 0:
                        cc_ok = 0
                if cc_ok == 0:
                    cc0 += 16
                    continue
                cf0 = spec.min_fm
                while cf0 <= spec.max_fm:
                    cf1 = ti.min(cf0 + 15, spec.max_fm)
                    if ok_tile != 0 and cc0 >= loc_c0 and cc1 <= loc_c1 and cf0 >= loc_f0 and cf1 <= loc_f1:
                        cf0 += 16
                        continue
                    f0v, f1v = fields.ref_fm_field[cf0], fields.ref_fm_field[cf1]
                    phi_t_hi = (ac_t * f1v + bc_t) * 1.00001
                    fg_n = f0v if pos_c != 0 else f1v
                    c_psi_t = spec.c_pp * (ag_n * fg_n + bg_n)
                    c_psi_t_s = c_psi_t * (0.99999 if c_psi_t >= 0.0 else 1.00001)
                    rq = (spec.threshold + c_psi_t_s) / phi_t_hi - 0.1
                    ok = ti.i32(1)
                    t_b_hi = ti.f32(1.0e30)
                    for j in range(spec.n_j):
                        if (
                            ((ft <= 0 or ft >= MAX_STAT) and fields.vor_p3[j] < 0.0)
                            or ((ff <= 0 or ff >= MAX_STAT) and fields.vor_p4[j] < 0.0)
                            or ((cc0 <= 0 or cc1 >= MAX_STAT) and fields.vor_p1[j] < 0.0)
                            or ((cf0 <= 0 or cf1 >= MAX_STAT) and fields.vor_p2[j] < 0.0)
                        ):
                            continue
                        cc_e = cc0 if fields.vor_p1[j] >= 0.0 else cc1
                        cf_e = cf0 if fields.vor_p2[j] >= 0.0 else cf1
                        bv_t = (
                            fields.vor_val[j] - fields.vor_p3[j] * ft_f - fields.vor_p4[j] * ff_f
                            - fields.vor_p1[j] * ti.cast(cc_e, ti.f32) - fields.vor_p2[j] * ti.cast(cf_e, ti.f32)
                        )
                        if bv_t < rq:
                            ok = 0
                            break
                        if bv_t < t_b_hi:
                            t_b_hi = bv_t
                    if ok != 0 and has_base != 0:
                        bp_lo = (ba_t * f0v + bb_t) * 0.99999
                        if _ext_base_beats_fg(
                            phi_t_hi, bp_lo, ti.max(ti.f32(0.0), rq), t_b_hi + 0.1, c_psi_t_s, spec.margin
                        ) != 0:
                            ok = 0
                    if ok != 0:
                        ok_tile = 1
                        if cc0 < loc_c0:
                            loc_c0 = cc0
                        if cc1 > loc_c1:
                            loc_c1 = cc1
                        if cf0 < loc_f0:
                            loc_f0 = cf0
                        if cf1 > loc_f1:
                            loc_f1 = cf1
                    cf0 += 16
                cc0 += 16
            if ok_tile != 0:
                u = ti.atomic_add(fields.fg_ext_count[0], 1)
                if u < spec.out_cap:
                    eff_out[u, 0], eff_out[u, 1], eff_out[u, 2], eff_out[u, 3] = ae, ee, fe, ge
                    grt_out[u, 0], grt_out[u, 1], grt_out[u, 2], grt_out[u, 3] = ag, eg, fg, gg
                    mm_out[u, 0], mm_out[u, 1], mm_out[u, 2], mm_out[u, 3] = ft, r, ff, ff
            r += 16
        if loc_c1 >= 0:
            if loc_c0 < fields.vor_box[0]:
                ti.atomic_min(fields.vor_box[0], loc_c0)
            if loc_c1 > fields.vor_box[1]:
                ti.atomic_max(fields.vor_box[1], loc_c1)
            if loc_f0 < fields.vor_box[2]:
                ti.atomic_min(fields.vor_box[2], loc_f0)
            if loc_f1 > fields.vor_box[3]:
                ti.atomic_max(fields.vor_box[3], loc_f1)
    for _ in range(1):
        meta_out[0] = fields.fg_ext_count[0]
        meta_out[1] = fields.vor_box[0]
        meta_out[2] = fields.vor_box[1]
        meta_out[3] = fields.vor_box[2]
        meta_out[4] = fields.vor_box[3]


@ti.kernel
def read_fg_ext_meta_kernel(meta_out: _I32_1D):
    for _ in range(1):
        meta_out[0] = fields.fg_ext_count[0]
        meta_out[1] = fields.vor_box[0]
        meta_out[2] = fields.vor_box[1]
        meta_out[3] = fields.vor_box[2]
        meta_out[4] = fields.vor_box[3]


@ti.kernel
def read_fg_ext_surfaces_kernel(
    n_u: ti.i32,
    store_dev: ti.i32,
    eff_src: _F32_2D,
    grt_src: _F32_2D,
    mm_src: _I32_2D,
    idx_buf: _I32_1D,
    eff_dst: _F32_2D,
    grt_dst: _F32_2D,
    mm_dst: _I32_2D,
    eff_dev: _F32_2D,
    grt_dev: _F32_2D,
    mm_dev: _I32_2D,
):
    """Compact extracted FG surfaces into deterministic `(ft, ff, surface_row)` order on GPU,
    optionally mirroring directly into the slot's GPU-resident pincer surface buffers."""
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        fields.fg_post_mask[ft, ff] = 0
    for u in range(n_u):
        ti.atomic_add(fields.fg_post_mask[mm_src[u, 0], mm_src[u, 2]], 1)
    for ft in range(GRID_SIZE):
        row_sum = ti.i32(0)
        for ff in range(GRID_SIZE):
            row_sum += fields.fg_post_mask[ft, ff]
        fields.fg_ext_row_off[ft] = row_sum
    for _ in range(1):
        acc = ti.i32(0)
        for ft in range(GRID_SIZE):
            c = fields.fg_ext_row_off[ft]
            fields.fg_ext_row_off[ft] = acc
            acc += c
    for ft in range(GRID_SIZE):
        acc = fields.fg_ext_row_off[ft]
        for ff in range(GRID_SIZE):
            c = fields.fg_post_mask[ft, ff]
            fields.fg_post_mask[ft, ff] = acc
            acc += c
    for u in range(n_u):
        pos = ti.atomic_add(fields.fg_post_mask[mm_src[u, 0], mm_src[u, 2]], 1)
        idx_buf[pos] = u
    for c in range(GRID_SIZE * GRID_SIZE):
        ft = c // GRID_SIZE
        ff = c % GRID_SIZE
        start = ti.i32(0)
        if c > 0:
            start = fields.fg_post_mask[(c - 1) // GRID_SIZE, (c - 1) % GRID_SIZE]
        end = fields.fg_post_mask[ft, ff]
        cnt = end - start
        if cnt > 1:
            gap = 1
            while gap < cnt // 3:
                gap = gap * 3 + 1
            while gap >= 1:
                i = start + gap
                while i < end:
                    u_cur = idx_buf[i]
                    k_cur = mm_src[u_cur, 1]
                    j = i
                    done = ti.i32(0)
                    while j >= start + gap and done == 0:
                        u_prev = idx_buf[j - gap]
                        if mm_src[u_prev, 1] > k_cur:
                            idx_buf[j] = u_prev
                            j -= gap
                        else:
                            done = 1
                    idx_buf[j] = u_cur
                    i += 1
                gap //= 3
    for out_i in range(n_u):
        u = idx_buf[out_i]
        ft_u = mm_src[u, 0]
        ff_u = mm_src[u, 2]
        ff3_u = mm_src[u, 3]
        for d in ti.static(range(4)):
            ev = eff_src[u, d]
            gv = grt_src[u, d]
            eff_dst[out_i, d] = ev
            grt_dst[out_i, d] = gv
            if store_dev != 0:
                eff_dev[out_i, d] = ev
                grt_dev[out_i, d] = gv
        mm_dst[out_i, 0] = ft_u
        mm_dst[out_i, 1] = ft_u
        mm_dst[out_i, 2] = ff_u
        mm_dst[out_i, 3] = ff3_u
        if store_dev != 0:
            mm_dev[out_i, 0] = ft_u
            mm_dev[out_i, 1] = ft_u
            mm_dev[out_i, 2] = ff_u
            mm_dev[out_i, 3] = ff3_u


def extract_fg_pincer_gpu(
    request: FgExtractRequest, abort_requested: Callable[[], bool], *, slot: int = 0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]]:
    """Extract the FG surfaces from `slot`'s resident FG bundle and Base timeline tables."""
    bundle, tl_key, tl_payload = request.bundle, request.key, request.payload
    shortlist = request.shortlist
    head_len, body_total = request.notes
    min_cm, max_cm, min_fm, max_fm = request.cmfm
    min_ft, max_ft, min_ff, max_ff = request.ftff
    values, prices = request.dual
    threshold, c_pp = request.threshold, request.c_pp
    empty = (
        np.empty((0, 4), dtype=np.float32),
        np.empty((0, 4), dtype=np.float32),
        np.empty((0, 4), dtype=np.int32),
        (MAX_STAT, -1, MAX_STAT, -1),
    )
    if (
        min_cm > max_cm or min_fm > max_fm or min_ft > max_ft or min_ff > max_ff
        or (bundle is not None and (bundle.pool.frontier_offsets.shape[0] == 0 or bundle.pool.pattern_ids.shape[0] == 0))
    ):
        return empty
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before extract_fg_pincer_gpu")
    val32 = np.ascontiguousarray(values, dtype=np.float32)
    lams32 = np.ascontiguousarray(prices, dtype=np.float32)
    margin = float(head_len + body_total) + 4.0

    def run():
        global _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf
        device.ensure_ready()
        if shortlist is not None:
            device.upload_shortlist(shortlist, token=request.shortlist_token, slot=slot)
        device.ensure_pincer_base_dp(tl_key, tl_payload, slot=slot)
        if bundle is not None:
            surf_buf, _pw_buf, pm_buf = upload_fg_bundle(bundle, head_len, body_total, slot=slot)
        else:
            from .fg_upload import fg_slot_buffers
            surf_buf, _pw_buf, pm_buf = fg_slot_buffers(slot)
        if _fg_ext_eff_buf is None:
            _fg_ext_eff_buf = ti.ndarray(dtype=ti.f32, shape=(_FG_MIN_EXT_CAP, 4))
            _fg_ext_grt_buf = ti.ndarray(dtype=ti.f32, shape=(_FG_MIN_EXT_CAP, 4))
            _fg_ext_mm_buf = ti.ndarray(dtype=ti.i32, shape=(_FG_MIN_EXT_CAP, 4))
            _fg_ext_idx_buf = ti.ndarray(dtype=ti.i32, shape=(_FG_MIN_EXT_CAP,))
        while True:
            cap = int(_fg_ext_eff_buf.shape[0])
            spec = FgExtractSpec(
                slot=slot,
                n_j=int(val32.shape[0]),
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                min_ft=min_ft, max_ft=max_ft, min_ff=min_ff, max_ff=max_ff,
                threshold=float(threshold), c_pp=float(c_pp), margin=margin, out_cap=cap,
            )
            meta = np.empty(5, dtype=np.int32)
            extract_fg_pincer_kernel(
                spec, val32, lams32, surf_buf, pm_buf, _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, meta
            )
            n_ext = int(meta[0])
            if n_ext <= cap:
                break
            new_cap = max(n_ext, cap * 2)
            _fg_ext_eff_buf = ti.ndarray(dtype=ti.f32, shape=(new_cap, 4))
            _fg_ext_grt_buf = ti.ndarray(dtype=ti.f32, shape=(new_cap, 4))
            _fg_ext_mm_buf = ti.ndarray(dtype=ti.i32, shape=(new_cap, 4))
            _fg_ext_idx_buf = ti.ndarray(dtype=ti.i32, shape=(new_cap,))
        if n_ext == 0 or int(meta[1]) > int(meta[2]):
            return empty
        eff_np = np.empty((n_ext, 4), dtype=np.float32)
        grt_np = np.empty((n_ext, 4), dtype=np.float32)
        mm_np = np.empty((n_ext, 4), dtype=np.int32)
        if request.surface_id != 0:
            eff_dev, grt_dev, mm_dev = device.ensure_pincer_surface_buffers(slot, n_ext)
            read_fg_ext_surfaces_kernel(
                n_ext, 1, _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf,
                eff_np, grt_np, mm_np, eff_dev, grt_dev, mm_dev,
            )
            st = device.slot_state(slot)
            st.pincer_surf_id = request.surface_id
            st.pincer_n_u = n_ext
            st.pincer_spans_id = 0
        else:
            global _dummy_dev_eff, _dummy_dev_grt, _dummy_dev_mm
            if _dummy_dev_eff is None:
                _dummy_dev_eff = ti.ndarray(dtype=ti.f32, shape=(1, 4))
                _dummy_dev_grt = ti.ndarray(dtype=ti.f32, shape=(1, 4))
                _dummy_dev_mm = ti.ndarray(dtype=ti.i32, shape=(1, 4))
            read_fg_ext_surfaces_kernel(
                n_ext, 0, _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf,
                eff_np, grt_np, mm_np, _dummy_dev_eff, _dummy_dev_grt, _dummy_dev_mm,
            )
        return eff_np, grt_np, mm_np, (int(meta[1]), int(meta[2]), int(meta[3]), int(meta[4]))

    return device.with_vulkan_retry(run)
