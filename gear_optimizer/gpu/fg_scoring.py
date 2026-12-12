"""GPU exact Force Greats (FG) batch gem scorer using software IEEE-754 float64 per-note floors.

Scores arbitrary batches of pre-gem stat 7-vectors `(PP, CM, FM, primary, secondary, FT, FF)` with per-loadout floors
against a song's resident `FgResponseFrontierScoringBundle` in full GPU parallelism across `(loadout, FT/FF cell)`:
  1. `fg_setup_loadouts_kernel`: computes exact `(ft_cap, ff_cap)` and a 10-float `GemReference` upper bound per loadout.
  2. `fg_seed_loadouts_kernel` (unfloored or dense floored loadouts): scores the highest-bound coarse cell to raise the incumbent.
  3. `fg_collect_cells_kernel` (32 lanes/loadout): 8-cell strip prefix pruning + O(1) constant-frontier dominance + exact
     per-cell `reference_bound` compaction into `fg_work_items`.
  4. `fg_score_work_kernel` (1 GPU thread per surviving cell): O(1) Great-loss surface rejection + 2-level 8x8 -> 4x2 tiled
     `(CM, FM)` search with Great-loss pruning and exact float64 per-note floors (`_score_note`).
  5. `fg_finish_winners_kernel`: fused deterministic winner reduction and host readback in triangular `(a, b)` order.
"""

from collections.abc import Callable
from typing import Any

import numpy as np

from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import GRID_SIZE
from gear_optimizer.gamedata import COMBO_RAMP_NOTES
from gear_optimizer.rules import ELEMENT_GEM_GAIN, GEM_BUDGET, MAX_STAT, STAT_GEM_ELEMENT_GAIN, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL
from gear_optimizer.solver.gem_search import GemWinner
from gear_optimizer.solver.timing_envelope import TimedSong

from . import device, fields
from .fields import FG_CELL_LANES, FG_MAX_BATCH, FG_MAX_WORK
from .runtime import register_reset_hook, ti
from .scoring import (
    GpuColorFlags,
    SearchContext,
    _BOUND_REL,
    _COARSE_CM,
    _COARSE_FM,
    _HEAD_MARGIN,
    _TILE_CM,
    _TILE_FM,
    _best_pp_gems,
    _bound_upper,
    _improves,
    _pair_base,
    _score_note,
    _split_base_value,
    _stat_index,
    gem_weights,
    gems_to_cap,
    gpu_color_flags,
    lookup_ref_cm,
    lookup_ref_fm,
    lookup_ref_pp,
    reference_bound,
    shape_value,
    surface_search,
)

_U32_2D = ti.types.ndarray(dtype=ti.u32, ndim=2)
_I32_2D = ti.types.ndarray(dtype=ti.i32, ndim=2)
_I32_1D = ti.types.ndarray(dtype=ti.i32, ndim=1)
_F32_2D = ti.types.ndarray(dtype=ti.f32, ndim=2)
_F32_1D = ti.types.ndarray(dtype=ti.f32, ndim=1)
_EMPTY_I32_1D = np.zeros(1, dtype=np.int32)
_EMPTY_SURF = np.zeros((1, 4), dtype=np.int32)
_EMPTY_PW = np.zeros((1, 8), dtype=np.uint32)
_EMPTY_PM = np.zeros((1, 6), dtype=np.int32)
_FG_MIN_SURF_CAP = 65536
_FG_MIN_PAT_CAP = 1024
_FG_MIN_EXT_CAP = 65536

_fg_bundle_ref: tuple | None = None
_fg_surf_buf = None
_fg_pw_buf = None
_fg_pm_buf = None
_fg_ext_eff_buf = None
_fg_ext_grt_buf = None
_fg_ext_mm_buf = None
_fg_ext_idx_buf = None


def _clear_fg_state() -> None:
    global _fg_bundle_ref, _fg_surf_buf, _fg_pw_buf, _fg_pm_buf
    global _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf
    _fg_bundle_ref = None
    _fg_surf_buf = None
    _fg_pw_buf = None
    _fg_pm_buf = None
    _fg_ext_eff_buf = None
    _fg_ext_grt_buf = None
    _fg_ext_mm_buf = None
    _fg_ext_idx_buf = None


register_reset_hook(_clear_fg_state)

FgSongSpec = ti.types.struct(
    n_batch=ti.i32,
    budget=ti.i32,
    single_color=ti.i32,
    ft_p=ti.i32,
    ft_s=ti.i32,
    ff_p=ti.i32,
    ff_s=ti.i32,
    cm_p=ti.i32,
    cm_s=ti.i32,
    fm_p=ti.i32,
    fm_s=ti.i32,
    pp_p=ti.i32,
    pp_s=ti.i32,
    ov_p=ti.i32,
    ov_s=ti.i32,
)


def _fg_song_spec(n_batch: int, budget: int, flags: dict[str, int], single_color: int) -> FgSongSpec:
    sg, eg = STAT_GEM_ELEMENT_GAIN, ELEMENT_GEM_GAIN
    return FgSongSpec(
        n_batch=n_batch,
        budget=budget,
        single_color=single_color,
        ft_p=sg * flags["is_p_ft"],
        ft_s=sg * flags["is_s_ft"],
        ff_p=sg * flags["is_p_ff"],
        ff_s=sg * flags["is_s_ff"],
        cm_p=sg * flags["is_p_cm"],
        cm_s=sg * flags["is_s_cm"],
        fm_p=sg * flags["is_p_fm"],
        fm_s=sg * flags["is_s_fm"],
        pp_p=sg * flags["is_p_pp"],
        pp_s=sg * flags["is_s_pp"],
        ov_p=eg * flags["is_p_ov"],
        ov_s=eg * flags["is_s_ov"],
    )


@ti.kernel
def upload_fg_bundle_kernel(
    meta: ti.types.vector(4, ti.i32),  # head_len, body_total, n_frontiers, n_surfaces
    f_idx: _I32_2D,
    f_off: _I32_1D,
    f_len: _I32_1D,
    surf_in: _I32_2D,
    pat_meta_in: _I32_2D,
):
    """Upload the song's FG frontier index and compute per-frontier upper-bound shapes directly on GPU."""
    for d in ti.static(range(4)):
        fields.fg_meta[d] = meta[d]
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        fields.fg_frontier_idx[ft, ff] = f_idx[ft, ff]
    for f in range(meta[2]):
        fields.fg_f_off[f] = f_off[f]
        fields.fg_f_len[f] = f_len[f]
        body_total = ti.cast(meta[1], ti.f32)
        max_a, max_f, tot_ae, tot_fg = ti.f32(0.0), ti.f32(0.0), ti.f32(0.0), ti.f32(0.0)
        max_bf = ti.i32(0)
        off, length = f_off[f], f_len[f]
        for r in range(off, off + length):
            pid = surf_in[r, 0]
            bf_i = surf_in[r, 1]
            if bf_i > max_bf:
                max_bf = bf_i
            bf = ti.cast(bf_i, ti.f32)
            bn = body_total - bf
            n_hn, n_hf = ti.cast(pat_meta_in[pid, 0], ti.f32), ti.cast(pat_meta_in[pid, 1], ti.f32)
            rn, rf = ti.cast(pat_meta_in[pid, 2], ti.f32) * 0.01, ti.cast(pat_meta_in[pid, 3], ti.f32) * 0.01
            a, e, fv, gv = bf + rf, bn + rn, n_hf - rf, n_hn - rn
            max_a = ti.max(max_a, a)
            max_f = ti.max(max_f, fv)
            tot_ae = a + e
            tot_fg = fv + gv
        fields.fg_f_max_bf[f] = max_bf
        fields.fg_f_shape[f] = ti.Vector([max_a, tot_ae - max_a, max_f, tot_fg - max_f])


@ti.kernel
def upload_fg_grid_bounds_kernel():
    """Populate per-cell `(a, f)`, song totals `(s_ae, s_fg)`, and 2D prefix maxima `(pref_a, pref_f)` in parallel."""
    for x in range(GRID_SIZE):
        row_ae, row_fg = ti.f32(0.0), ti.f32(0.0)
        pa, pf = ti.f32(0.0), ti.f32(0.0)
        for y in range(GRID_SIZE):
            f = fields.fg_frontier_idx[x, y]
            a, fv = ti.f32(0.0), ti.f32(0.0)
            if f >= 0:
                sh = fields.fg_f_shape[f]
                a, fv = sh[0], sh[2]
                row_ae = ti.max(row_ae, sh[0] + sh[1])
                row_fg = ti.max(row_fg, sh[2] + sh[3])
            fields.fg_cell_a[x, y] = a
            fields.fg_cell_f[x, y] = fv
            pa = ti.max(pa, a)
            pf = ti.max(pf, fv)
            fields.fg_pref_a[x, y] = pa
            fields.fg_pref_f[x, y] = pf
        fields.fg_row_totals[x, 0] = row_ae
        fields.fg_row_totals[x, 1] = row_fg
    for y in range(GRID_SIZE):
        pa = fields.fg_pref_a[0, y]
        pf = fields.fg_pref_f[0, y]
        for x in range(1, GRID_SIZE):
            pa = ti.max(pa, fields.fg_pref_a[x, y])
            pf = ti.max(pf, fields.fg_pref_f[x, y])
            fields.fg_pref_a[x, y] = pa
            fields.fg_pref_f[x, y] = pf
    for _ in range(1):
        s_ae, s_fg = ti.f32(0.0), ti.f32(0.0)
        for x in range(GRID_SIZE):
            s_ae = ti.max(s_ae, fields.fg_row_totals[x, 0])
            s_fg = ti.max(s_fg, fields.fg_row_totals[x, 1])
        fields.fg_song_totals[0] = s_ae
        fields.fg_song_totals[1] = s_fg


@ti.kernel
def copy_fg_arrays_kernel(
    meta: ti.types.vector(3, ti.i32),  # [n_surf, n_pat, head_len]
    surf_src: _I32_2D,
    surf_dst: _I32_2D,
    pw_src: _U32_2D,
    pw_dst: _U32_2D,
    pm_src: _I32_2D,
    pm_dst: _I32_2D,
):
    """Copy surface/pattern arrays into grow-only device buffers and precompute per-pattern head-Great sums."""
    n_surf, n_pat, h = meta[0], meta[1], ti.min(meta[2], 100)
    for r in range(n_surf):
        for d in ti.static(range(4)):
            surf_dst[r, d] = surf_src[r, d]
    for p in range(n_pat):
        for w in ti.static(range(8)):
            pw_dst[p, w] = pw_src[p, w]
        for d in ti.static(range(6)):
            pm_dst[p, d] = pm_src[p, d]
        n_gn, n_gf, s_gn, s_gf = ti.i32(0), ti.i32(0), ti.i32(0), ti.i32(0)
        if (pw_src[p, 4] | pw_src[p, 5] | pw_src[p, 6] | pw_src[p, 7]) != ti.u32(0):
            for bi in range(h):
                w_idx, bit = bi >> 5, bi & 31
                if ((pw_src[p, 4 + w_idx] >> ti.u32(bit)) & ti.u32(1)) != ti.u32(0):
                    if ((pw_src[p, w_idx] >> ti.u32(bit)) & ti.u32(1)) != ti.u32(0):
                        n_gf += 1
                        s_gf += bi + 1
                    else:
                        n_gn += 1
                        s_gn += bi + 1
        pm_dst[p, 6], pm_dst[p, 7], pm_dst[p, 8], pm_dst[p, 9] = n_gn, n_gf, s_gn, s_gf


FgExtractSpec = ti.types.struct(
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
    for ft, ff in ti.ndrange(GRID_SIZE, GRID_SIZE):
        fields.fg_post_mask[ft, ff] = 0 if fields.shortlist_count[ft * GRID_SIZE + ff] > 0 else (GEM_BUDGET + 1)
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

    head_len = fields.fg_meta[0]
    body_total = fields.fg_meta[1]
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
        fid = fields.fg_frontier_idx[ft, ff]
        if fid < 0:
            continue
        off, length = fields.fg_f_off[fid], fields.fg_f_len[fid]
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
        max_bf = fields.fg_f_max_bf[fid]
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
    eff_src: _F32_2D,
    grt_src: _F32_2D,
    mm_src: _I32_2D,
    idx_buf: _I32_1D,
    eff_dst: _F32_2D,
    grt_dst: _F32_2D,
    mm_dst: _I32_2D,
):
    """Compact extracted FG surfaces into deterministic `(ft, ff, surface_row)` order on GPU."""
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
        for d in ti.static(range(4)):
            eff_dst[out_i, d] = eff_src[u, d]
            grt_dst[out_i, d] = grt_src[u, d]
        ft_u = mm_src[u, 0]
        mm_dst[out_i, 0] = ft_u
        mm_dst[out_i, 1] = ft_u
        mm_dst[out_i, 2] = mm_src[u, 2]
        mm_dst[out_i, 3] = mm_src[u, 3]


@ti.func
def _fg_ctx(
    budget: ti.i32, stats: ti.types.vector(7, ti.i32), base_init: ti.i32, flags: GpuColorFlags, shape: ti.types.vector(4, ti.f32)
) -> SearchContext:
    weights = gem_weights(flags)
    allow_pp: ti.i32 = ti.cast((flags.is_p_pp != 0) | (flags.is_s_pp != 0), ti.i32)
    return SearchContext(
        budget=budget,
        max_pp_gems=ti.min(budget, gems_to_cap(stats[0], STAT_GEM_GAIN_NORMAL) * allow_pp),
        max_cm_gems=ti.min(budget, gems_to_cap(stats[1], STAT_GEM_GAIN_NORMAL)),
        max_fm_gems=ti.min(budget, gems_to_cap(stats[2], STAT_GEM_GAIN_FEVER)),
        cur_pp=stats[0],
        cur_cm=stats[1],
        cur_fm=stats[2],
        base_init=base_init,
        base_zero=base_init + (budget * weights[3]),
        pp_base=lookup_ref_pp(stats[0]),
        w_cm=weights[1],
        w_fm=weights[2],
        w_ov=weights[3],
        cm_delta=weights[1] - weights[3],
        fm_delta=weights[2] - weights[3],
        flags_idx=(
            ti.cast(flags.is_p_pp != 0, ti.i32) | (ti.cast(flags.is_s_pp != 0, ti.i32) << 1)
            | (ti.cast(flags.is_p_ov != 0, ti.i32) << 2) | (ti.cast(flags.is_s_ov != 0, ti.i32) << 3)
        ),
        delta_pp_vs_ov=weights[0] - weights[3],
        pool_idx=0,
        shape=shape,
    )


@ti.func
def _fg_gem_reference(ctx: SearchContext, base: ti.i32, best_bound: ti.i32) -> fields.GemReference:
    """Sound GemReference handling arbitrary gem weight orderings (including `w_ov == 0`)."""
    cm_cost, fm_cost = ti.max(0, ctx.w_ov - ctx.w_cm), ti.max(0, ctx.w_ov - ctx.w_fm)
    cm_gain, fm_gain = ti.max(0, ctx.w_cm - ctx.w_ov), ti.max(0, ctx.w_fm - ctx.w_ov)
    pp_base = lookup_ref_pp(ctx.cur_pp)
    base_hi = _split_base_value(ctx, 0, 0, _best_pp_gems(ctx, ctx.budget)) + ti.cast(
        ctx.max_cm_gems * cm_gain + ctx.max_fm_gems * fm_gain, ti.f32
    )
    lowest = ti.max(base - (ctx.max_cm_gems * cm_cost) - (ctx.max_fm_gems * fm_cost), ctx.base_init)
    base_lo = ti.cast(lowest, ti.f32) + pp_base
    top = (ti.cast(best_bound, ti.f32) + 2.0) * 1.00001 if base_lo > 0.0 else 1.0e20
    combo_lo = lookup_ref_cm(ctx.cur_cm)
    combo_hi = lookup_ref_cm(ctx.cur_cm + (ctx.max_cm_gems * STAT_GEM_GAIN_NORMAL))
    fever_lo = lookup_ref_fm(ctx.cur_fm)
    fever_hi = lookup_ref_fm(ctx.cur_fm + (ctx.max_fm_gems * STAT_GEM_GAIN_FEVER))
    return fields.GemReference(
        base=ti.cast(base, ti.f32),
        scale=top / ti.Vector([
            ti.max(shape_value(ctx.shape, combo_lo, fever_lo), 1.0e-6),
            ti.max(shape_value(ctx.shape, combo_lo, fever_hi), 1.0e-6),
            ti.max(shape_value(ctx.shape, combo_hi, fever_lo), 1.0e-6),
            ti.max(shape_value(ctx.shape, combo_hi, fever_hi), 1.0e-6),
        ]),
        combo_lo=combo_lo,
        combo_hi=combo_hi,
        fever_lo=fever_lo,
        fever_hi=fever_hi,
        inverse_base_lo=1.0 / ti.max(base_lo, 1.0),
        inverse_base_hi=1.0 / ti.max(base_hi, 1.0),
    )


@ti.func
def _fg_surface_score(
    sdata: ti.types.vector(4, ti.i32),  # pid, body_fever, body_great, body_fever_great
    head_shape: ti.types.vector(4, ti.f32),
    stats_pair: ti.types.vector(6, ti.i32),  # pri, sec, pp_stat, cm_stat, fm_stat, single_color
    floor: ti.i32,
    pat_words: _U32_2D,
) -> ti.i32:
    """Bit-exact FG surface score matching `gem_search._surface_score` via software IEEE-754 float64 floors."""
    pid, bf, bg, bfg = sdata[0], sdata[1], sdata[2], sdata[3]
    pri, sec, pp_stat, cm_stat, fm_stat, single_color = (
        stats_pair[0], stats_pair[1], stats_pair[2], stats_pair[3], stats_pair[4], stats_pair[5]
    )
    pp_val = ti.cast(fields.ref_pp_field[pp_stat], ti.i32)
    base = (pri << 1) + sec + pp_val
    base_f = ti.cast(base, ti.f32)
    fm_f = fields.ref_fm_field[fm_stat]
    body_total = fields.fg_meta[1]

    combo_val = _score_note(base, base_f, cm_stat, COMBO_RAMP_NOTES, fm_stat, fm_f, ti.u32(0))
    fever_val = _score_note(base, base_f, cm_stat, COMBO_RAMP_NOTES, fm_stat, fm_f, ti.u32(1))
    score = bf * fever_val + (body_total - bf) * combo_val

    great_or = pat_words[pid, 4] | pat_words[pid, 5] | pat_words[pid, 6] | pat_words[pid, 7]
    great_base = ti.i32(0)
    gb_f = ti.f32(0.0)
    if bg > 0 or great_or != ti.u32(0):
        great_base = ((pri << 1) + 150) if single_color != 0 else ((pri * 4) // 3 + (sec * 2) // 3 + 150)
        gb_f = ti.cast(great_base, ti.f32)
        if bg > 0:
            g_combo = _score_note(great_base, gb_f, cm_stat, COMBO_RAMP_NOTES, fm_stat, fm_f, ti.u32(0))
            g_fever = _score_note(great_base, gb_f, cm_stat, COMBO_RAMP_NOTES, fm_stat, fm_f, ti.u32(1))
            score -= (bg - bfg) * ti.max(0, combo_val - g_combo)
            score -= bfg * ti.max(0, fever_val - g_fever)

    head_sum = base_f * shape_value(head_shape, fields.ref_cm_field[cm_stat], fm_f)
    if score + ti.cast(head_sum + _HEAD_MARGIN, ti.i32) < floor:
        score = -1
    else:
        head_len = fields.fg_meta[0]
        if great_or == ti.u32(0):
            for wi in range(4):
                start = wi << 5
                if start < head_len:
                    end = ti.min(head_len, start + 32)
                    bits = pat_words[pid, wi]
                    for note in range(start, end):
                        score += _score_note(base, base_f, cm_stat, note, fm_stat, fm_f, bits & ti.u32(1))
                        bits >>= ti.u32(1)
        else:
            for wi in range(4):
                start = wi << 5
                if start < head_len:
                    end = ti.min(head_len, start + 32)
                    f_bits = pat_words[pid, wi]
                    g_bits = pat_words[pid, 4 + wi]
                    for note in range(start, end):
                        is_f = f_bits & ti.u32(1)
                        pv = _score_note(base, base_f, cm_stat, note, fm_stat, fm_f, is_f)
                        if (g_bits & ti.u32(1)) != ti.u32(0):
                            gv = _score_note(great_base, gb_f, cm_stat, note, fm_stat, fm_f, is_f)
                            pv = ti.min(pv, gv)
                        score += pv
                        f_bits >>= ti.u32(1)
                        g_bits >>= ti.u32(1)
    return score


@ti.func
def _fg_eval_pair(
    ctx: SearchContext,
    sdata: ti.types.vector(4, ti.i32),
    head_shape: ti.types.vector(4, ti.f32),
    pair_info: ti.types.vector(6, ti.i32),  # g_cm, g_fm, pri_cell, sec_cell, no_greats, floor
    pair_bounds: ti.types.vector(2, ti.f32),  # pair_val, pair_great_loss
    spec: FgSongSpec,
    best: ti.types.vector(5, ti.i32),
    pat_words: _U32_2D,
) -> ti.types.vector(5, ti.i32):
    """Exact PP split evaluation for one surviving `(g_cm, g_fm)` pair on one FG surface."""
    g_cm, g_fm, pri_c, sec_c, no_greats, floor = (
        pair_info[0], pair_info[1], pair_info[2], pair_info[3], pair_info[4], pair_info[5]
    )
    pair_val, pair_gl = pair_bounds[0], pair_bounds[1]
    leftover = ctx.budget - g_cm - g_fm
    cm_stat = _stat_index(ctx.cur_cm + g_cm * STAT_GEM_GAIN_NORMAL)
    fm_stat = _stat_index(ctx.cur_fm + g_fm * STAT_GEM_GAIN_FEVER)
    pri_base = pri_c + g_cm * spec.cm_p + g_fm * spec.fm_p + leftover * spec.ov_p
    sec_base = sec_c + g_cm * spec.cm_s + g_fm * spec.fm_s + leftover * spec.ov_s
    pp_dp, pp_ds = spec.pp_p - spec.ov_p, spec.pp_s - spec.ov_s

    if no_greats != 0 or ctx.max_pp_gems == 0:
        g_pp = _best_pp_gems(ctx, leftover) if no_greats != 0 else ti.i32(0)
        cur_f = ti.max(best[0], floor)
        sc = _fg_surface_score(
            sdata, head_shape,
            ti.Vector([
                pri_base + g_pp * pp_dp, sec_base + g_pp * pp_ds,
                _stat_index(ctx.cur_pp + g_pp * STAT_GEM_GAIN_NORMAL), cm_stat, fm_stat, spec.single_color,
            ]),
            cur_f, pat_words,
        )
        if sc >= floor and _improves(sc, g_cm, g_fm, g_pp, best) != 0:
            best = ti.Vector([sc, g_pp, g_cm, g_fm, leftover - g_pp])
    else:
        g_pp_max = ti.min(ctx.max_pp_gems, leftover)
        base_lin = ctx.base_zero + g_cm * ctx.cm_delta + g_fm * ctx.fm_delta
        for g_pp in range(g_pp_max + 1):
            cur_f = ti.max(best[0], floor)
            pp_stat = _stat_index(ctx.cur_pp + g_pp * STAT_GEM_GAIN_NORMAL)
            bv = ti.cast(base_lin + g_pp * ctx.delta_pp_vs_ov, ti.f32) + fields.ref_pp_field[pp_stat]
            if _bound_upper(bv * pair_val) - pair_gl >= ti.cast(cur_f, ti.f32):
                sc = _fg_surface_score(
                    sdata, head_shape,
                    ti.Vector([pri_base + g_pp * pp_dp, sec_base + g_pp * pp_ds, pp_stat, cm_stat, fm_stat, spec.single_color]),
                    cur_f, pat_words,
                )
                if sc >= floor and _improves(sc, g_cm, g_fm, g_pp, best) != 0:
                    best = ti.Vector([sc, g_pp, g_cm, g_fm, leftover - g_pp])
    return best


@ti.func
def _fg_surface_search(
    ctx: SearchContext,
    sdata: ti.types.vector(4, ti.i32),
    head_shape: ti.types.vector(4, ti.f32),
    great_shape: ti.types.vector(4, ti.f32),
    cell_info: ti.types.vector(4, ti.i32),  # pri_cell, sec_cell, no_greats, floor
    spec: FgSongSpec,
    pat_words: _U32_2D,
) -> ti.types.vector(5, ti.i32):
    """2-level 8x8 -> 4x2 tiled exact `(CM, FM, PP)` gem search on one FG surface with Great-loss pruning."""
    pri_c, sec_c, no_greats, floor = cell_info[0], cell_info[1], cell_info[2], cell_info[3]
    best = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
    floor_f = ti.cast(floor, ti.f32)
    monotone = (ctx.w_cm <= ctx.w_ov) and (ctx.w_fm <= ctx.w_ov)
    c_cm_s = _COARSE_CM if monotone else 1
    c_fm_s = _COARSE_FM if monotone else 1
    f_cm_s = _TILE_CM if monotone else 1
    f_fm_s = _TILE_FM if monotone else 1
    gl_scale = ti.f32(1.0 - _BOUND_REL)

    c_cm0 = ti.i32(0)
    while c_cm0 <= ctx.max_cm_gems:
        c_cm1 = ti.min(c_cm0 + c_cm_s - 1, ctx.max_cm_gems)
        c_fm_max = ti.min(ctx.max_fm_gems, ctx.budget - c_cm0)
        c_cm_hi = lookup_ref_cm(ctx.cur_cm + c_cm1 * STAT_GEM_GAIN_NORMAL)
        c_cm_lo = lookup_ref_cm(ctx.cur_cm + c_cm0 * STAT_GEM_GAIN_NORMAL)
        c_al, c_be = c_cm_hi * ctx.shape[0] + ctx.shape[2], c_cm_hi * ctx.shape[1] + ctx.shape[3]
        cg_al, cg_be = c_cm_lo * great_shape[0] + great_shape[2], c_cm_lo * great_shape[1] + great_shape[3]
        c_fm0 = ti.i32(0)
        while c_fm0 <= c_fm_max:
            c_fm1 = ti.min(c_fm0 + c_fm_s - 1, c_fm_max)
            c_fm_hi = lookup_ref_fm(ctx.cur_fm + c_fm1 * STAT_GEM_GAIN_FEVER)
            c_fm_lo = lookup_ref_fm(ctx.cur_fm + c_fm0 * STAT_GEM_GAIN_FEVER)
            c_gl = ti.max(0.0, (cg_al * c_fm_lo + cg_be) * gl_scale)
            c_ub = _bound_upper(_pair_base(ctx, c_cm0, c_fm0) * (c_al * c_fm_hi + c_be)) - c_gl
            if c_ub >= ti.cast(ti.max(best[0], floor), ti.f32) and c_ub >= floor_f:
                g_cm0 = c_cm0
                while g_cm0 <= c_cm1:
                    cm1 = ti.min(g_cm0 + f_cm_s - 1, c_cm1)
                    fm_hi_b = ti.min(c_fm1, ctx.budget - g_cm0)
                    if c_fm0 <= fm_hi_b:
                        b_cm_hi = lookup_ref_cm(ctx.cur_cm + cm1 * STAT_GEM_GAIN_NORMAL)
                        b_cm_lo = lookup_ref_cm(ctx.cur_cm + g_cm0 * STAT_GEM_GAIN_NORMAL)
                        b_al, b_be = b_cm_hi * ctx.shape[0] + ctx.shape[2], b_cm_hi * ctx.shape[1] + ctx.shape[3]
                        bg_al, bg_be = b_cm_lo * great_shape[0] + great_shape[2], b_cm_lo * great_shape[1] + great_shape[3]
                        g_fm0 = c_fm0
                        while g_fm0 <= fm_hi_b:
                            fm1 = ti.min(g_fm0 + f_fm_s - 1, fm_hi_b)
                            t_fm_hi = lookup_ref_fm(ctx.cur_fm + fm1 * STAT_GEM_GAIN_FEVER)
                            t_fm_lo = lookup_ref_fm(ctx.cur_fm + g_fm0 * STAT_GEM_GAIN_FEVER)
                            t_gl = ti.max(0.0, (bg_al * t_fm_lo + bg_be) * gl_scale)
                            t_ub = _bound_upper(_pair_base(ctx, g_cm0, g_fm0) * (b_al * t_fm_hi + b_be)) - t_gl
                            if t_ub >= ti.cast(ti.max(best[0], floor), ti.f32) and t_ub >= floor_f:
                                for g_cm in range(g_cm0, cm1 + 1):
                                    row_fm1 = ti.min(fm1, ctx.budget - g_cm)
                                    cm_v = lookup_ref_cm(ctx.cur_cm + g_cm * STAT_GEM_GAIN_NORMAL)
                                    r_al, r_be = cm_v * ctx.shape[0] + ctx.shape[2], cm_v * ctx.shape[1] + ctx.shape[3]
                                    rg_al, rg_be = cm_v * great_shape[0] + great_shape[2], cm_v * great_shape[1] + great_shape[3]
                                    for g_fm in range(g_fm0, row_fm1 + 1):
                                        fm_v = lookup_ref_fm(ctx.cur_fm + g_fm * STAT_GEM_GAIN_FEVER)
                                        p_val = r_al * fm_v + r_be
                                        p_gl = ti.max(0.0, (rg_al * fm_v + rg_be) * gl_scale)
                                        p_ub = _bound_upper(_pair_base(ctx, g_cm, g_fm) * p_val) - p_gl
                                        if p_ub >= ti.cast(ti.max(best[0], floor), ti.f32) and p_ub >= floor_f:
                                            best = _fg_eval_pair(
                                                ctx, sdata, head_shape,
                                                ti.Vector([g_cm, g_fm, pri_c, sec_c, no_greats, floor]),
                                                ti.Vector([p_val, p_gl]), spec, best, pat_words,
                                            )
                            g_fm0 = fm1 + 1
                    g_cm0 = cm1 + 1
            c_fm0 = c_fm1 + 1
        c_cm0 = c_cm1 + 1
    return best


@ti.func
def _fg_score_one_cell(
    cell: ti.types.vector(5, ti.i32),  # c, a, b, fid, floor
    spec: FgSongSpec,
    flags: GpuColorFlags,
    surf_data: _I32_2D,
    pat_words: _U32_2D,
    pat_meta: _I32_2D,
) -> ti.types.vector(4, ti.i32):  # [best_sc, best_ls, packed_gems, 0]
    """Score every surviving FG surface in frontier `fid` at `(a, b)` for loadout `c`."""
    c, a, b, fid, floor = cell[0], cell[1], cell[2], cell[3], cell[4]
    stats = fields.fg_in_stats[c]
    r_bud = spec.budget - a - b
    pri_c = stats[3] + a * spec.ft_p + b * spec.ff_p
    sec_c = stats[4] + a * spec.ft_s + b * spec.ff_s
    base_init_c = (pri_c << 1) + sec_c
    w_ov = (spec.ov_p << 1) + spec.ov_s
    base_cell_f = ti.cast(base_init_c + r_bud * w_ov, ti.f32)

    best_sc, best_ls, best_pk = ti.i32(-1), ti.i32(0), ti.i32(0)
    cur_floor = ti.max(floor, fields.fg_best_score[c])
    ref = fields.fg_ref[c]
    if reference_bound(ref, base_cell_f, fields.fg_f_shape[fid]) >= ti.cast(ti.max(0, cur_floor), ti.f32):
        gap = ti.cast(base_init_c, ti.f32) / 3.0 + lookup_ref_pp(stats[0]) - 150.0
        gl_scale = ti.f32(1.0 - _BOUND_REL)
        body_total = fields.fg_meta[1]
        start, length = fields.fg_f_off[fid], fields.fg_f_len[fid]
        for ls in range(length):
            sr = start + ls
            sdata = ti.Vector([surf_data[sr, 0], surf_data[sr, 1], surf_data[sr, 2], surf_data[sr, 3]])
            pid, bf, bg, bfg = sdata[0], sdata[1], sdata[2], sdata[3]
            n_hn, n_hf = ti.cast(pat_meta[pid, 0], ti.f32), ti.cast(pat_meta[pid, 1], ti.f32)
            rn, rf = ti.cast(pat_meta[pid, 2], ti.f32) * 0.01, ti.cast(pat_meta[pid, 3], ti.f32) * 0.01
            n_gn, n_gf = pat_meta[pid, 4], pat_meta[pid, 5]
            bf_f, bn_f = ti.cast(bf, ti.f32), ti.cast(body_total - bf, ti.f32)
            shape = ti.Vector([bf_f + rf, bn_f + rn, n_hf - rf, n_hn - rn])
            great_shape = ti.Vector([0.0, 0.0, 0.0, 0.0])
            min_gl = ti.f32(0.0)
            if gap >= 1.0 and (bg > 0 or n_gn > 0 or n_gf > 0):
                great_shape = ti.Vector([
                    gap * ti.cast(bfg, ti.f32),
                    gap * ti.cast(bg - bfg, ti.f32),
                    gap * ti.cast(n_gf, ti.f32),
                    gap * ti.cast(n_gn, ti.f32) - ti.cast(bg + n_gn + n_gf, ti.f32),
                ])
                min_gl = ti.max(0.0, shape_value(great_shape, ref.combo_lo, ref.fever_lo) * gl_scale)
            surf_floor = ti.max(ti.max(0, cur_floor), best_sc + 1)
            if reference_bound(ref, base_cell_f, shape) - min_gl >= ti.cast(surf_floor, ti.f32):
                head_shape = ti.Vector([rf, rn, n_hf - rf, n_hn - rn])
                no_greats = ti.i32(1) if (bg == 0 and n_gn == 0 and n_gf == 0) else ti.i32(0)
                ctx = _fg_ctx(r_bud, stats, base_init_c, flags, shape)
                cand = _fg_surface_search(
                    ctx, sdata, head_shape, great_shape, ti.Vector([pri_c, sec_c, no_greats, surf_floor]), spec, pat_words
                )
                if cand[0] > best_sc and cand[0] >= surf_floor:
                    best_sc, best_ls = cand[0], ls
                    best_pk = cand[1] | (cand[2] << 8) | (cand[3] << 16)
                    cur_floor = ti.max(cur_floor, best_sc)
    return ti.Vector([best_sc, best_ls, best_pk, 0])


@ti.kernel
def fg_setup_loadouts_kernel(
    spec: FgSongSpec,
    flags: GpuColorFlags,
    stats_in: _I32_2D,
    floors_in: _I32_1D,
):
    """Upload batch stats/floors, compute exact `(ft_cap, ff_cap)`, and build per-loadout `GemReference`."""
    w_ov = (spec.ov_p << 1) + spec.ov_s
    ft_gain = (spec.ft_p << 1) + spec.ft_s
    ff_gain = (spec.ff_p << 1) + spec.ff_s
    ft_caps = (ft_gain < w_ov) or (ft_gain == 0)
    ff_caps = (ff_gain < w_ov) or (ff_gain == 0)
    s_ae, s_fg = fields.fg_song_totals[0], fields.fg_song_totals[1]
    for _ in range(1):
        fields.fg_work_count[0] = 0
    for c in range(spec.n_batch):
        st = ti.Vector([
            stats_in[c, 0], stats_in[c, 1], stats_in[c, 2],
            stats_in[c, 3], stats_in[c, 4], stats_in[c, 5], stats_in[c, 6],
        ])
        fields.fg_in_stats[c] = st
        fl = floors_in[c]
        fields.fg_in_floor[c] = fl
        fields.fg_best_score[c] = fl - 1 if fl > 0 else -1
        fields.fg_win_tie[c] = 1 << 30
        for d in ti.static(range(8)):
            fields.fg_out_win[c, d] = -1 if d == 0 else 0
        ft_c = ti.min(spec.budget, gems_to_cap(st[5], STAT_GEM_GAIN_FEVER)) if ft_caps else spec.budget
        ff_c = ti.min(spec.budget, gems_to_cap(st[6], STAT_GEM_GAIN_FEVER)) if ff_caps else spec.budget
        fields.fg_in_caps[c] = ti.Vector([ft_c, ff_c])

        x_hi = _stat_index(st[5] + STAT_GEM_GAIN_FEVER * ft_c)
        y_hi = _stat_index(st[6] + STAT_GEM_GAIN_FEVER * ff_c)
        pa, pf = fields.fg_pref_a[x_hi, y_hi], fields.fg_pref_f[x_hi, y_hi]
        ref_shape = ti.Vector([pa, s_ae - pa, pf, s_fg - pf])
        base_init = (st[3] << 1) + st[4]
        ctx_ref = _fg_ctx(spec.budget, st, base_init, flags, ref_shape)
        ref_bound_val = surface_search(ctx_ref, 0, False)[0]
        fields.fg_ref[c] = _fg_gem_reference(ctx_ref, base_init + spec.budget * w_ov, ref_bound_val)


@ti.kernel
def fg_seed_loadouts_kernel(
    mode: ti.i32,  # 0 = unfloored (`floor < 0`), 1 = dense floored (`fg_cell_count > 16`)
    spec: FgSongSpec,
    flags: GpuColorFlags,
    surf_data: _I32_2D,
    pat_words: _U32_2D,
    pat_meta: _I32_2D,
):
    """Score the highest-bound non-dominated coarse cell to raise `fg_best_score[c]` before full cell collection."""
    w_ov = (spec.ov_p << 1) + spec.ov_s
    ft_gain = (spec.ft_p << 1) + spec.ft_s
    ff_gain = (spec.ff_p << 1) + spec.ff_s
    ft_d, ff_d = ft_gain - w_ov, ff_gain - w_ov
    ft_dom, ff_dom = ti.i32(1 if ft_gain < w_ov else 0), ti.i32(1 if ff_gain < w_ov else 0)
    s_ae, s_fg = fields.fg_song_totals[0], fields.fg_song_totals[1]
    for c in range(spec.n_batch):
        need = (fields.fg_in_floor[c] < 0) if mode == 0 else (fields.fg_cell_count[c] > 16)
        if not need:
            continue
        st = fields.fg_in_stats[c]
        ft0, ff0 = st[5], st[6]
        ft_c, ff_c = fields.fg_in_caps[c][0], fields.fg_in_caps[c][1]
        base0 = (st[3] << 1) + st[4] + spec.budget * w_ov
        ref = fields.fg_ref[c]
        floor = ti.max(0, fields.fg_in_floor[c])
        best_ub = ti.cast(ti.max(0, ti.max(floor, fields.fg_best_score[c])), ti.f32) - 1.0
        sa, sb, sfid = ti.i32(0), ti.i32(0), ti.i32(-1)
        a = ti.i32(0)
        while a <= ft_c:
            xx = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * a)
            xx_prev = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * (a - 1)) if a > 0 else -1
            b_lim = ti.min(ff_c, spec.budget - a)
            b = ti.i32(0)
            while b <= b_lim:
                yy = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b)
                fid = fields.fg_frontier_idx[xx, yy]
                dom_ft = ft_dom != 0 and a > 0 and fields.fg_frontier_idx[xx_prev, yy] == fid
                dom_ff = ff_dom != 0 and b > 0 and fields.fg_frontier_idx[xx, _stat_index(ff0 + STAT_GEM_GAIN_FEVER * (b - 1))] == fid
                if fid >= 0 and not dom_ft and not dom_ff:
                    ca, cf = fields.fg_cell_a[xx, yy], fields.fg_cell_f[xx, yy]
                    ub = reference_bound(ref, ti.cast(base0 + a * ft_d + b * ff_d, ti.f32), ti.Vector([ca, s_ae - ca, cf, s_fg - cf]))
                    if ub > best_ub:
                        best_ub, sa, sb, sfid = ub, a, b, fid
                b += 4
            a += 4
        if sfid >= 0:
            res = _fg_score_one_cell(ti.Vector([c, sa, sb, sfid, floor]), spec, flags, surf_data, pat_words, pat_meta)
            if res[0] >= floor and res[0] > fields.fg_best_score[c]:
                pk = res[2]
                fields.fg_best_score[c] = res[0]
                fields.fg_out_win[c, 0] = res[0]
                fields.fg_out_win[c, 1] = res[1]
                fields.fg_out_win[c, 2] = pk & 255
                fields.fg_out_win[c, 3] = (pk >> 8) & 255
                fields.fg_out_win[c, 4] = (pk >> 16) & 255
                fields.fg_out_win[c, 5] = sa
                fields.fg_out_win[c, 6] = sb
                fields.fg_out_win[c, 7] = sfid


@ti.kernel
def fg_collect_cells_kernel(spec: FgSongSpec):
    """32-lane parallel FT/FF cell filter per loadout: 8-cell strip prefix pruning + O(1) frontier dominance."""
    w_ov = (spec.ov_p << 1) + spec.ov_s
    ft_gain = (spec.ft_p << 1) + spec.ft_s
    ff_gain = (spec.ff_p << 1) + spec.ff_s
    ft_d, ff_d = ft_gain - w_ov, ff_gain - w_ov
    ft_dom, ff_dom = ti.i32(1 if ft_gain < w_ov else 0), ti.i32(1 if ff_gain < w_ov else 0)
    s_ae, s_fg = fields.fg_song_totals[0], fields.fg_song_totals[1]
    for _ in range(1):
        fields.fg_work_count[0] = 0
    for c in range(spec.n_batch):
        fields.fg_cell_count[c] = 0
    for tid in range(spec.n_batch * FG_CELL_LANES):
        c = tid // FG_CELL_LANES
        lane = tid - c * FG_CELL_LANES
        st = fields.fg_in_stats[c]
        ft0, ff0 = st[5], st[6]
        ft_c, ff_c = fields.fg_in_caps[c][0], fields.fg_in_caps[c][1]
        base0 = (st[3] << 1) + st[4] + spec.budget * w_ov
        ref = fields.fg_ref[c]
        floor_f = ti.cast(ti.max(0, ti.max(fields.fg_in_floor[c], fields.fg_best_score[c])), ti.f32)
        a = lane
        while a <= ft_c:
            xx = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * a)
            xx_prev = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * (a - 1)) if a > 0 else -1
            b_lim = ti.min(ff_c, spec.budget - a)
            b0 = ti.i32(0)
            while b0 <= b_lim:
                b1 = ti.min(b_lim, b0 + 7)
                b_hi_base = b1 if ff_d > 0 else b0
                y1 = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b1)
                pa, pf = fields.fg_pref_a[xx, y1], fields.fg_pref_f[xx, y1]
                s_ub = reference_bound(
                    ref, ti.cast(base0 + a * ft_d + b_hi_base * ff_d, ti.f32), ti.Vector([pa, s_ae - pa, pf, s_fg - pf])
                )
                if s_ub >= floor_f:
                    for b in range(b0, b1 + 1):
                        yy = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b)
                        fid = fields.fg_frontier_idx[xx, yy]
                        if fid < 0:
                            continue
                        if ft_dom != 0 and a > 0 and fields.fg_frontier_idx[xx_prev, yy] == fid:
                            continue
                        if ff_dom != 0 and b > 0 and fields.fg_frontier_idx[xx, _stat_index(ff0 + STAT_GEM_GAIN_FEVER * (b - 1))] == fid:
                            continue
                        ca, cf = fields.fg_cell_a[xx, yy], fields.fg_cell_f[xx, yy]
                        c_ub = reference_bound(
                            ref, ti.cast(base0 + a * ft_d + b * ff_d, ti.f32), ti.Vector([ca, s_ae - ca, cf, s_fg - cf])
                        )
                        if c_ub >= floor_f:
                            ti.atomic_add(fields.fg_cell_count[c], 1)
                            idx = ti.atomic_add(fields.fg_work_count[0], 1)
                            if idx < FG_MAX_WORK:
                                fields.fg_work_items[idx] = ti.Vector([c, a, b, fid])
                b0 = b1 + 1
            a += FG_CELL_LANES


@ti.kernel
def fg_score_work_kernel(
    w_cnt: ti.i32,
    spec: FgSongSpec,
    flags: GpuColorFlags,
    surf_data: _I32_2D,
    pat_words: _U32_2D,
    pat_meta: _I32_2D,
):
    """Score every surviving `(c, a, b, fid)` cell in parallel across all GPU threads."""
    for w in range(w_cnt):
        it = fields.fg_work_items[w]
        c, a, b, fid = it[0], it[1], it[2], it[3]
        floor = ti.max(0, fields.fg_in_floor[c])
        res = _fg_score_one_cell(ti.Vector([c, a, b, fid, floor]), spec, flags, surf_data, pat_words, pat_meta)
        if res[0] >= floor:
            ti.atomic_max(fields.fg_best_score[c], res[0])
            tie_key = (a * (2 * spec.budget + 3 - a)) // 2 + b
            fields.fg_work_res[w] = ti.Vector([res[0], res[1], res[2], tie_key])
        else:
            fields.fg_work_res[w] = ti.Vector([-1, 0, 0, 0])


@ti.kernel
def fg_finish_winners_kernel(w_cnt: ti.i32, n_batch: ti.i32, out_win: _I32_2D):
    """Fused deterministic winner reduction + readback in one GPU launch."""
    for w in range(w_cnt):
        res = fields.fg_work_res[w]
        if res[0] >= 0:
            c = fields.fg_work_items[w][0]
            if res[0] == fields.fg_best_score[c]:
                ti.atomic_min(fields.fg_win_tie[c], res[3])
    for w in range(w_cnt):
        res = fields.fg_work_res[w]
        if res[0] >= 0:
            it = fields.fg_work_items[w]
            c = it[0]
            if res[0] == fields.fg_best_score[c] and res[3] == fields.fg_win_tie[c]:
                pk = res[2]
                fields.fg_out_win[c, 0] = res[0]
                fields.fg_out_win[c, 1] = res[1]
                fields.fg_out_win[c, 2] = pk & 255
                fields.fg_out_win[c, 3] = (pk >> 8) & 255
                fields.fg_out_win[c, 4] = (pk >> 16) & 255
                fields.fg_out_win[c, 5] = it[1]
                fields.fg_out_win[c, 6] = it[2]
                fields.fg_out_win[c, 7] = it[3]
    for c, d in ti.ndrange(n_batch, 8):
        out_win[c, d] = fields.fg_out_win[c, d]


def upload_fg_bundle(
    bundle: FgResponseFrontierScoringBundle, head_len: int, body_total: int
) -> tuple[Any, Any, Any]:
    """Upload the song's FG scoring bundle once per song into fixed fields and grow-only device ndarrays."""
    global _fg_bundle_ref, _fg_surf_buf, _fg_pw_buf, _fg_pm_buf
    pool = bundle.pool
    f_idx = bundle.frontier_idx_by_stat
    if (
        _fg_bundle_ref is not None
        and _fg_surf_buf is not None
        and _fg_bundle_ref[0] == bundle.cache_key
        and _fg_bundle_ref[1] is pool.frontier_offsets
        and _fg_bundle_ref[2] is f_idx
        and _fg_bundle_ref[3] == head_len
        and _fg_bundle_ref[4] == body_total
    ):
        return _fg_surf_buf, _fg_pw_buf, _fg_pm_buf
    _fg_bundle_ref = None
    n_frontiers = int(pool.frontier_offsets.shape[0])
    n_surf = int(pool.pattern_ids.shape[0])
    n_pat = int(pool.pattern_words.shape[0])
    if _fg_surf_buf is None or _fg_surf_buf.shape[0] < max(1, n_surf):
        cap = max(max(1, n_surf), _FG_MIN_SURF_CAP if _fg_surf_buf is None else (_fg_surf_buf.shape[0] * 3) // 2)
        _fg_surf_buf = ti.ndarray(dtype=ti.i32, shape=(cap, 4))
    if _fg_pw_buf is None or _fg_pw_buf.shape[0] < max(1, n_pat):
        cap = max(max(1, n_pat), _FG_MIN_PAT_CAP if _fg_pw_buf is None else (_fg_pw_buf.shape[0] * 3) // 2)
        _fg_pw_buf = ti.ndarray(dtype=ti.u32, shape=(cap, 8))
        _fg_pm_buf = ti.ndarray(dtype=ti.i32, shape=(cap, 10))
    surf_src = (
        np.ascontiguousarray(np.column_stack((pool.pattern_ids, pool.counts)), dtype=np.int32)
        if n_surf > 0
        else _EMPTY_SURF
    )
    pw_src = np.ascontiguousarray(pool.pattern_words, dtype=np.uint32) if n_pat > 0 else _EMPTY_PW
    pm_src = (
        np.ascontiguousarray(np.column_stack((pool.head_coeffs, pool.head_greats)), dtype=np.int32)
        if n_pat > 0
        else _EMPTY_PM
    )
    f_off_src = np.ascontiguousarray(pool.frontier_offsets, dtype=np.int32) if n_frontiers > 0 else _EMPTY_I32_1D
    f_len_src = np.ascontiguousarray(pool.frontier_lengths, dtype=np.int32) if n_frontiers > 0 else _EMPTY_I32_1D
    copy_fg_arrays_kernel(
        ti.Vector([n_surf, n_pat, head_len]), surf_src, _fg_surf_buf, pw_src, _fg_pw_buf, pm_src, _fg_pm_buf
    )
    upload_fg_bundle_kernel(
        ti.Vector([head_len, body_total, n_frontiers, n_surf]),
        np.ascontiguousarray(f_idx, dtype=np.int32),
        f_off_src,
        f_len_src,
        _fg_surf_buf,
        _fg_pm_buf,
    )
    upload_fg_grid_bounds_kernel()
    _fg_bundle_ref = (bundle.cache_key, pool.frontier_offsets, f_idx, head_len, body_total)
    return _fg_surf_buf, _fg_pw_buf, _fg_pm_buf


def _run_fg_chunk(
    stats: np.ndarray,
    floors: np.ndarray,
    budget: int,
    flags_dict: dict[str, int],
    single_color: int,
    gpu_bufs: tuple,
    abort_requested: Callable[[], bool],
) -> np.ndarray:
    """Run one sub-batch (`<= FG_MAX_BATCH`) on GPU; recursively halves on work-queue overflow (impossible for `n=1`)."""
    n = int(stats.shape[0])
    if abort_requested():
        raise RuntimeError("GpuExecutor aborted: before fg_score_chunk")
    surf_buf, pw_buf, pm_buf = gpu_bufs
    spec = _fg_song_spec(n, budget, flags_dict, single_color)
    gpu_flags = gpu_color_flags(flags_dict)
    st_c = np.ascontiguousarray(stats, dtype=np.int32)
    fl_c = np.ascontiguousarray(floors, dtype=np.int32)
    has_unfloored = bool(np.any(fl_c < 0))
    seeded = has_unfloored
    fg_setup_loadouts_kernel(spec, gpu_flags, st_c, fl_c)
    if has_unfloored:
        fg_seed_loadouts_kernel(0, spec, gpu_flags, surf_buf, pw_buf, pm_buf)
    fg_collect_cells_kernel(spec)
    w_cnt = int(fields.fg_work_count[0])
    if not has_unfloored and w_cnt > max(2048, 16 * n):
        fg_seed_loadouts_kernel(1, spec, gpu_flags, surf_buf, pw_buf, pm_buf)
        seeded = True
        fg_collect_cells_kernel(spec)
        w_cnt = int(fields.fg_work_count[0])
    if w_cnt > FG_MAX_WORK:
        if n <= 1:
            raise RuntimeError(f"FG work queue overflow on single loadout: {w_cnt} > {FG_MAX_WORK}")
        mid = n // 2
        return np.vstack((
            _run_fg_chunk(stats[:mid], floors[:mid], budget, flags_dict, single_color, gpu_bufs, abort_requested),
            _run_fg_chunk(stats[mid:], floors[mid:], budget, flags_dict, single_color, gpu_bufs, abort_requested),
        ))
    out = np.full((n, 8), -1, dtype=np.int32)
    if w_cnt > 0:
        fg_score_work_kernel(w_cnt, spec, gpu_flags, surf_buf, pw_buf, pm_buf)
        fg_finish_winners_kernel(w_cnt, n, out)
    elif seeded:
        fg_finish_winners_kernel(0, n, out)
    return out


def extract_fg_pincer_gpu(
    frontiers: tuple[FgResponseFrontierScoringBundle, tuple[tuple | None, Any]],
    shortlist: Any,
    notes: tuple[int, int],
    boxes: tuple[int, int, int, int, int, int, int, int],
    dual_pair: tuple[np.ndarray, np.ndarray],
    fg_params: tuple[float, float],
    abort_requested: Callable[[], bool],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]]:
    """GPU parallel FG Pincer surface extraction from resident FG bundle + Base timeline VRAM tables."""
    global _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf
    bundle, (tl_key, tl_payload) = frontiers
    head_len, body_total = notes
    min_cm, max_cm, min_fm, max_fm, min_ft, max_ft, min_ff, max_ff = boxes
    values, prices = dual_pair
    threshold, c_pp = fg_params
    empty = (
        np.empty((0, 4), dtype=np.float32),
        np.empty((0, 4), dtype=np.float32),
        np.empty((0, 4), dtype=np.int32),
        (MAX_STAT, -1, MAX_STAT, -1),
    )
    if (
        min_cm > max_cm or min_fm > max_fm or min_ft > max_ft or min_ff > max_ff
        or bundle.pool.frontier_offsets.shape[0] == 0 or bundle.pool.pattern_ids.shape[0] == 0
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
        device.upload_shortlist(shortlist)
        device.ensure_pincer_base_dp(tl_key, tl_payload)
        surf_buf, _pw_buf, pm_buf = upload_fg_bundle(bundle, head_len, body_total)
        if _fg_ext_eff_buf is None:
            _fg_ext_eff_buf = ti.ndarray(dtype=ti.f32, shape=(_FG_MIN_EXT_CAP, 4))
            _fg_ext_grt_buf = ti.ndarray(dtype=ti.f32, shape=(_FG_MIN_EXT_CAP, 4))
            _fg_ext_mm_buf = ti.ndarray(dtype=ti.i32, shape=(_FG_MIN_EXT_CAP, 4))
            _fg_ext_idx_buf = ti.ndarray(dtype=ti.i32, shape=(_FG_MIN_EXT_CAP,))
        while True:
            cap = int(_fg_ext_eff_buf.shape[0])
            spec = FgExtractSpec(
                n_j=int(val32.shape[0]),
                min_cm=min_cm, max_cm=max_cm, min_fm=min_fm, max_fm=max_fm,
                min_ft=min_ft, max_ft=max_ft, min_ff=min_ff, max_ff=max_ff,
                threshold=float(threshold), c_pp=float(c_pp), margin=margin, out_cap=cap,
            )
            extract_fg_pincer_kernel(
                spec, val32, lams32, surf_buf, pm_buf, _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf
            )
            meta = np.empty(5, dtype=np.int32)
            read_fg_ext_meta_kernel(meta)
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
        read_fg_ext_surfaces_kernel(
            n_ext, _fg_ext_eff_buf, _fg_ext_grt_buf, _fg_ext_mm_buf, _fg_ext_idx_buf, eff_np, grt_np, mm_np
        )
        return eff_np, grt_np, mm_np, (int(meta[1]), int(meta[2]), int(meta[3]), int(meta[4]))

    return device.with_vulkan_retry(run)


def eval_fg_batch(
    base_components: np.ndarray,
    song: TimedSong,
    selected_color: str,
    scoring_bundle: FgResponseFrontierScoringBundle,
    *,
    floors: np.ndarray | None = None,
    budget: int = GEM_BUDGET,
    abort_requested: Callable[[], bool],
) -> dict[tuple[int, ...], GemWinner]:
    """GPU exact FG gem scorer matching `solver.fg_scoring.score_fg_base_components` bit-for-bit."""
    arr = np.asarray(base_components, dtype=np.int32)
    n = int(arr.shape[0])
    if n == 0:
        return {}
    floors_arr = None if floors is None else np.asarray(floors, dtype=np.int64)
    floor_list = None if floors_arr is None else floors_arr.tolist()
    pos_of: dict[tuple[int, ...], int] = {}
    keep_idx: list[int] = []
    keep_floors: list[int] = []
    for idx, row in enumerate(arr.tolist()):
        key = tuple(row)
        prev = pos_of.get(key)
        if prev is None:
            pos_of[key] = len(keep_idx)
            keep_idx.append(idx)
            keep_floors.append(-1 if floor_list is None else int(floor_list[idx]))
        elif floor_list is not None and floor_list[idx] < keep_floors[prev]:
            keep_floors[prev] = int(floor_list[idx])

    uniq_stats = arr if len(keep_idx) == n else arr[keep_idx]
    uniq_floors = np.asarray(keep_floors, dtype=np.int32)
    inputs = song.fg_inputs
    total_notes = int(inputs.total_notes)
    head_len, body_total = min(total_notes, 100), max(0, total_notes - 100)
    flags_dict = build_color_flags(inputs.primary_color, inputs.secondary_color, selected_color)
    single_color = int(inputs.primary_color == inputs.secondary_color)
    n_u = int(uniq_stats.shape[0])

    def run() -> np.ndarray:
        device.ensure_ready()
        gpu_bufs = upload_fg_bundle(scoring_bundle, head_len, body_total)
        chunks = [
            _run_fg_chunk(
                uniq_stats[off : off + FG_MAX_BATCH],
                uniq_floors[off : off + FG_MAX_BATCH],
                budget,
                flags_dict,
                single_color,
                gpu_bufs,
                abort_requested,
            )
            for off in range(0, n_u, FG_MAX_BATCH)
        ]
        return chunks[0] if len(chunks) == 1 else np.vstack(chunks)

    rows = device.with_vulkan_retry(run)
    pool = scoring_bundle.pool
    out: dict[tuple[int, ...], GemWinner] = {}
    win_idx = np.flatnonzero((rows[:, 0] >= 0) & ((uniq_floors < 0) | (rows[:, 0] >= uniq_floors)))
    if win_idx.size == 0:
        return out
    keys_list = list(pos_of)
    win_rows = rows[win_idx]
    surf_rows = pool.frontier_offsets[win_rows[:, 7]] + win_rows[:, 1]
    pids = pool.pattern_ids[surf_rows]
    pw_list = pool.pattern_words[pids].tolist()
    cnt_list = pool.counts[surf_rows].tolist()
    for i, idx in enumerate(win_idx.tolist()):
        sc, ls, g_pp, g_cm, g_fm, a, b, _fid = win_rows[i].tolist()
        r_bud = budget - a - b
        key = keys_list[idx]
        out[key] = GemWinner(
            ft=a,
            ff=b,
            ft_stat=min(max(key[5] + a * STAT_GEM_GAIN_FEVER, 0), MAX_STAT),
            ff_stat=min(max(key[6] + b * STAT_GEM_GAIN_FEVER, 0), MAX_STAT),
            inner_row=(sc, ls, g_pp, g_cm, g_fm, r_bud - g_pp - g_cm - g_fm),
            surface=(*pw_list[i], *cnt_list[i]),
        )
    return out
