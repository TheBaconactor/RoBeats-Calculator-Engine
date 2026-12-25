"""Exact Force Greats gem search kernels."""

from functools import lru_cache

from gear_optimizer.core.color_flags import COLOR_FLAG_KEYS
from gear_optimizer.gamedata import COMBO_RAMP_NOTES
from gear_optimizer.rules import ELEMENT_GEM_GAIN, STAT_GEM_ELEMENT_GAIN, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from . import fields
from .base_eval_kernels import _result_row
from .fg_upload import _I32_1D, _I32_2D, _U32_2D
from .fields import FG_CELL_LANES, FG_MAX_WORK, FG_SURF_CHUNK, GA_EVAL_CACHE_SIZE, MAX_GENOMES
from .runtime import ti
from .scoring import (
    _BOUND_REL,
    _COARSE_CM,
    _COARSE_FM,
    _HEAD_MARGIN,
    _TILE_CM,
    _TILE_FM,
    GpuColorFlags,
    SearchContext,
    _best_pp_gems,
    _bound_upper,
    _improves,
    _pair_base,
    _score_note,
    _split_base_value,
    _stat_index,
    surface_context,
    gems_to_cap,
    lookup_ref_cm,
    lookup_ref_fm,
    lookup_ref_pp,
    reference_bound,
    shape_value,
    surface_search,
)

FgSongSpec = ti.types.struct(
    slot=ti.i32,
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


def _fg_song_spec(budget: int, flags: dict[str, int], single_color: int, slot: int = 0) -> FgSongSpec:
    return _fg_constants(budget, tuple(flags[key] for key in COLOR_FLAG_KEYS), single_color, slot)


@lru_cache(maxsize=128)
def _fg_constants(budget: int, values: tuple[int, ...], single_color: int, slot: int) -> FgSongSpec:
    flags = dict(zip(COLOR_FLAG_KEYS, values, strict=True))
    sg, eg = STAT_GEM_ELEMENT_GAIN, ELEMENT_GEM_GAIN
    return FgSongSpec(
        slot=slot,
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


@ti.func
def _fg_gem_reference(
    ctx: SearchContext,
    base: ti.i32,
    best_bound: ti.i32,
    box: ti.types.vector(4, ti.i32),  # cm_lo, cm_hi, fm_lo, fm_hi
) -> fields.GemReference:
    """Sound GemReference over `[cm_lo..cm_hi] x [fm_lo..fm_hi]` handling arbitrary gem weight orderings."""
    cm_lo, cm_hi, fm_lo, fm_hi = box[0], box[1], box[2], box[3]
    cm_cost, fm_cost = ti.max(0, ctx.w_ov - ctx.w_cm), ti.max(0, ctx.w_ov - ctx.w_fm)
    cm_gain, fm_gain = ti.max(0, ctx.w_cm - ctx.w_ov), ti.max(0, ctx.w_fm - ctx.w_ov)
    pp_base = lookup_ref_pp(ctx.cur_pp)
    leftover_hi = ti.max(0, ctx.budget - cm_lo - fm_lo)
    base_hi = _split_base_value(
        ctx,
        cm_lo if cm_gain == 0 else 0,
        fm_lo if fm_gain == 0 else 0,
        _best_pp_gems(ctx, leftover_hi),
    ) + ti.cast(cm_hi * cm_gain + fm_hi * fm_gain, ti.f32)
    lowest = ti.max(base - (cm_hi * cm_cost) - (fm_hi * fm_cost), ctx.base_init)
    base_lo = ti.cast(lowest, ti.f32) + pp_base
    top = (ti.cast(best_bound, ti.f32) + 2.0) * 1.00001 if base_lo > 0.0 else 1.0e20
    combo_lo = lookup_ref_cm(ctx.cur_cm + (cm_lo * STAT_GEM_GAIN_NORMAL))
    combo_hi = lookup_ref_cm(ctx.cur_cm + (cm_hi * STAT_GEM_GAIN_NORMAL))
    fever_lo = lookup_ref_fm(ctx.cur_fm + (fm_lo * STAT_GEM_GAIN_FEVER))
    fever_hi = lookup_ref_fm(ctx.cur_fm + (fm_hi * STAT_GEM_GAIN_FEVER))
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
def _fg_ref_search_box(
    ctx: SearchContext, floor: ti.i32,
) -> ti.types.vector(6, ti.i32):  # [best_bound, cm_lo, cm_hi, fm_lo, fm_hi, min_sum]
    """Exact max pair_bound and tight feasible (CM, FM) box of all pairs reaching `floor` (monotone weights)."""
    best = ti.i32(-1)
    floor_f = ti.cast(floor, ti.f32)
    cm_lo, cm_hi = ctx.max_cm_gems + 1, ti.i32(-1)
    fm_lo, fm_hi = ctx.max_fm_gems + 1, ti.i32(-1)
    min_sum = ctx.budget + 1
    c_cm0 = ti.i32(0)
    while c_cm0 <= ctx.max_cm_gems:
        c_cm1 = ti.min(c_cm0 + _COARSE_CM - 1, ctx.max_cm_gems)
        c_fm_max = ti.min(ctx.max_fm_gems, ctx.budget - c_cm0)
        c_cm_val = lookup_ref_cm(ctx.cur_cm + c_cm1 * STAT_GEM_GAIN_NORMAL)
        c_al = c_cm_val * ctx.shape[0] + ctx.shape[2]
        c_be = c_cm_val * ctx.shape[1] + ctx.shape[3]
        c_fm0 = ti.i32(0)
        while c_fm0 <= c_fm_max:
            c_fm1 = ti.min(c_fm0 + _COARSE_FM - 1, c_fm_max)
            c_fm_val = lookup_ref_fm(ctx.cur_fm + c_fm1 * STAT_GEM_GAIN_FEVER)
            c_bound = _bound_upper(_pair_base(ctx, c_cm0, c_fm0) * (c_al * c_fm_val + c_be))
            if c_bound >= floor_f:
                g_cm0 = c_cm0
                while g_cm0 <= c_cm1:
                    cm1 = ti.min(g_cm0 + _TILE_CM - 1, c_cm1)
                    fm_hi_band = ti.min(c_fm1, ctx.budget - g_cm0)
                    if c_fm0 <= fm_hi_band:
                        b_cm = lookup_ref_cm(ctx.cur_cm + cm1 * STAT_GEM_GAIN_NORMAL)
                        b_al = b_cm * ctx.shape[0] + ctx.shape[2]
                        b_be = b_cm * ctx.shape[1] + ctx.shape[3]
                        g_fm0 = c_fm0
                        while g_fm0 <= fm_hi_band:
                            fm1 = ti.min(g_fm0 + _TILE_FM - 1, fm_hi_band)
                            t_fm = lookup_ref_fm(ctx.cur_fm + fm1 * STAT_GEM_GAIN_FEVER)
                            t_bound = _bound_upper(_pair_base(ctx, g_cm0, g_fm0) * (b_al * t_fm + b_be))
                            if t_bound >= floor_f:
                                # Only refine fine tiles when they can raise `best` or expand the bounding box.
                                if (
                                    t_bound > ti.cast(best, ti.f32)
                                    or g_cm0 < cm_lo or cm1 > cm_hi
                                    or g_fm0 < fm_lo or fm1 > fm_hi
                                    or g_cm0 + g_fm0 < min_sum
                                ):
                                    g_cm = g_cm0
                                    while g_cm <= cm1:
                                        r_fm1 = ti.min(fm1, ctx.budget - g_cm)
                                        if g_fm0 <= r_fm1:
                                            cm_v = lookup_ref_cm(ctx.cur_cm + g_cm * STAT_GEM_GAIN_NORMAL)
                                            r_al = cm_v * ctx.shape[0] + ctx.shape[2]
                                            r_be = cm_v * ctx.shape[1] + ctx.shape[3]
                                            g_fm = g_fm0
                                            while g_fm <= r_fm1:
                                                pb = _bound_upper(
                                                    _pair_base(ctx, g_cm, g_fm)
                                                    * (r_al * lookup_ref_fm(ctx.cur_fm + g_fm * STAT_GEM_GAIN_FEVER) + r_be)
                                                )
                                                if pb >= floor_f:
                                                    p_i = ti.cast(pb, ti.i32)
                                                    if p_i > best:
                                                        best = p_i
                                                    if g_cm < cm_lo:
                                                        cm_lo = g_cm
                                                    if g_cm > cm_hi:
                                                        cm_hi = g_cm
                                                    if g_fm < fm_lo:
                                                        fm_lo = g_fm
                                                    if g_fm > fm_hi:
                                                        fm_hi = g_fm
                                                    if g_cm + g_fm < min_sum:
                                                        min_sum = g_cm + g_fm
                                                g_fm += 1
                                        g_cm += 1
                            g_fm0 = fm1 + 1
                    g_cm0 = cm1 + 1
            c_fm0 = c_fm1 + 1
        c_cm0 = c_cm1 + 1
    return ti.Vector([best, cm_lo, cm_hi, fm_lo, fm_hi, min_sum])


@ti.func
def _fg_surface_score(
    slot: ti.i32,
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
    body_total = fields.fg_meta[slot, 1]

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
        head_len = fields.fg_meta[slot, 0]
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
            spec.slot, sdata, head_shape,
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
                    spec.slot, sdata, head_shape,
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
    cmfm_box: ti.types.vector(4, ti.i32),  # cm_lo, cm_hi, fm_lo, fm_hi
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
    cm_lo_lim = cmfm_box[0]
    cm_hi_lim = ti.min(ctx.max_cm_gems, cmfm_box[1])
    fm_lo_lim = cmfm_box[2]
    fm_hi_lim = ti.min(ctx.max_fm_gems, cmfm_box[3])

    c_cm0 = cm_lo_lim
    while c_cm0 <= cm_hi_lim:
        c_cm1 = ti.min(c_cm0 + c_cm_s - 1, cm_hi_lim)
        c_fm_max = ti.min(fm_hi_lim, ctx.budget - c_cm0)
        c_cm_hi = lookup_ref_cm(ctx.cur_cm + c_cm1 * STAT_GEM_GAIN_NORMAL)
        c_cm_lo = lookup_ref_cm(ctx.cur_cm + c_cm0 * STAT_GEM_GAIN_NORMAL)
        c_al, c_be = c_cm_hi * ctx.shape[0] + ctx.shape[2], c_cm_hi * ctx.shape[1] + ctx.shape[3]
        cg_al, cg_be = c_cm_lo * great_shape[0] + great_shape[2], c_cm_lo * great_shape[1] + great_shape[3]
        c_fm0 = fm_lo_lim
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
def _fg_score_surface_slice(
    cell: ti.types.vector(5, ti.i32),  # c, a, b, fid, floor
    ls_lo: ti.i32,
    ls_hi: ti.i32,
    spec: FgSongSpec,
    flags: GpuColorFlags,
    surf_data: _I32_2D,
    pat_words: _U32_2D,
    pat_meta: _I32_2D,
) -> ti.types.vector(3, ti.i32):  # score, local surface index, packed gems
    """Score surviving FG surfaces `[ls_lo, ls_hi)` in frontier `fid` at `(a, b)` for loadout `c`."""
    c, a, b, fid, floor = cell[0], cell[1], cell[2], cell[3], cell[4]
    stats = fields.fg_in_stats[c]
    r_bud = spec.budget - a - b
    pri_c = stats[3] + a * spec.ft_p + b * spec.ff_p
    sec_c = stats[4] + a * spec.ft_s + b * spec.ff_s
    base_init_c = (pri_c << 1) + sec_c
    w_ov = (spec.ov_p << 1) + spec.ov_s
    base_cell_f = ti.cast(base_init_c + r_bud * w_ov, ti.f32)

    best_sc, best_ls, best_pk = ti.i32(-1), ti.i32(0), ti.i32(0)
    ref = fields.fg_ref[c]
    slot = spec.slot
    cur_fl = ti.max(floor, fields.fg_best_score[c])
    if reference_bound(ref, base_cell_f, fields.fg_f_shape[slot, fid]) >= ti.cast(cur_fl, ti.f32):
        pk_box = fields.ga_rep_pair[c, 1]
        cmfm_box = ti.Vector([pk_box & 255, (pk_box >> 8) & 255, (pk_box >> 16) & 255, (pk_box >> 24) & 255])
        gap = ti.cast(base_init_c, ti.f32) / 3.0 + lookup_ref_pp(stats[0]) - 150.0
        gl_scale = ti.f32(1.0 - _BOUND_REL)
        body_total = fields.fg_meta[slot, 1]
        start = fields.fg_f_off[slot, fid]
        for ls in range(ls_lo, ls_hi):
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
            surf_floor = ti.max(floor, fields.fg_best_score[c], best_sc + 1)
            if reference_bound(ref, base_cell_f, shape) - min_gl >= ti.cast(surf_floor, ti.f32):
                head_shape = ti.Vector([rf, rn, n_hf - rf, n_hn - rn])
                no_greats = ti.i32(1) if (bg == 0 and n_gn == 0 and n_gf == 0) else ti.i32(0)
                ctx = surface_context(slot, r_bud, stats, base_init_c, flags, 0, shape)
                cand = _fg_surface_search(
                    ctx, sdata, head_shape, great_shape,
                    ti.Vector([pri_c, sec_c, no_greats, surf_floor]), cmfm_box, spec, pat_words,
                )
                if cand[0] > best_sc and cand[0] >= surf_floor:
                    best_sc, best_ls = cand[0], ls
                    best_pk = cand[1] | (cand[2] << 8) | (cand[3] << 16)
                    ti.atomic_max(fields.fg_best_score[c], cand[0])
    return ti.Vector([best_sc, best_ls, best_pk])


@ti.func
def _fg_score_one_cell(
    cell: ti.types.vector(5, ti.i32),  # c, a, b, fid, floor
    spec: FgSongSpec,
    flags: GpuColorFlags,
    surf_data: _I32_2D,
    pat_words: _U32_2D,
    pat_meta: _I32_2D,
) -> ti.types.vector(3, ti.i32):
    return _fg_score_surface_slice(cell, 0, fields.fg_f_len[spec.slot, cell[3]], spec, flags, surf_data, pat_words, pat_meta)


@ti.func
def _fg_stats_hash(st: ti.types.vector(7, ti.i32)) -> ti.i32:
    h = ti.u32(2166136261)
    for i in ti.static(range(7)):
        h = (h ^ ti.cast(st[i] + 32769, ti.u32)) * ti.u32(16777619)
    return ti.cast(h % ti.u32(GA_EVAL_CACHE_SIZE), ti.i32)


@ti.func
def _setup_loadouts(
    n_batch: ti.i32, spec: FgSongSpec,
    flags: GpuColorFlags,
    stats_in: _I32_2D,
    floors_in: _I32_1D,
    resident: ti.i32,
    min_floor: ti.i32,
):
    """Upload batch stats/floors, deduplicate identical 7-stat rows in resident mode, prune globally dead reps, and
    compact surviving reps into `ga_search_list[:ga_search_count[0]]` with their `GemReference`."""
    w_ov = (spec.ov_p << 1) + spec.ov_s
    ft_gain = (spec.ft_p << 1) + spec.ft_s
    ff_gain = (spec.ff_p << 1) + spec.ff_s
    ft_d, ff_d = ft_gain - w_ov, ff_gain - w_ov
    ft_d_pos, ff_d_pos = ti.max(0, ft_d), ti.max(0, ff_d)
    ft_caps = (ft_gain < w_ov) or (ft_gain == 0)
    ff_caps = (ff_gain < w_ov) or (ff_gain == 0)
    slot = spec.slot
    s_ae, s_fg = fields.fg_song_totals[slot, 0], fields.fg_song_totals[slot, 1]
    for _ in range(1):
        fields.fg_work_count[0] = 0
        fields.ga_eval_dirty_count[0] = 0
        fields.ga_rep_count[0] = 0 if resident != 0 else n_batch
        fields.ga_search_count[0] = 0
    for c in range(n_batch):
        st = ti.Vector.zero(ti.i32, 7)
        fl = 0
        if resident != 0:
            # Base stores score + 1, exactly the strict FG eligibility floor.
            st = ti.cast(fields.genome_base_stats[c], ti.i32)
            fl = ti.max(min_floor, fields.chunk_best_results[c, 0])
        else:
            for j in ti.static(range(7)):
                st[j] = stats_in[c, j]
            fl = floors_in[c]
            fields.ga_exact_eval_rep_idx[c] = c
            fields.ga_rep_list[c] = c
        fields.fg_in_stats[c] = st
        fields.fg_in_floor[c] = fl
        if resident != 0:
            h = _fg_stats_hash(st)
            prev = ti.atomic_min(fields.ga_eval_cache_owner[slot, h], c)
            if prev == MAX_GENOMES:
                entry = ti.atomic_add(fields.ga_eval_dirty_count[0], 1)
                fields.ga_eval_dirty_slots[entry] = h
    for c in range(n_batch if resident != 0 else 0):
        st = fields.fg_in_stats[c]
        fl = fields.fg_in_floor[c]
        owner = fields.ga_eval_cache_owner[slot, _fg_stats_hash(st)]
        rep = c
        if owner < n_batch and fields.fg_in_floor[owner] == fl:
            same = True
            for j in ti.static(range(7)):
                if st[j] != fields.fg_in_stats[owner][j]:
                    same = False
            if same:
                rep = owner
        fields.ga_exact_eval_rep_idx[c] = rep
        if rep == c:
            r_idx = ti.atomic_add(fields.ga_rep_count[0], 1)
            fields.ga_rep_list[r_idx] = c
    for i in range(fields.ga_eval_dirty_count[0]):
        fields.ga_eval_cache_owner[slot, fields.ga_eval_dirty_slots[i]] = MAX_GENOMES
    for _ in range(1):
        fields.ga_eval_dirty_count[0] = 0
    for r in range(fields.ga_rep_count[0]):
        c = fields.ga_rep_list[r]
        st = fields.fg_in_stats[c]
        fl = fields.fg_in_floor[c]
        fields.fg_best_score[c] = ti.max(0, fl)
        fields.fg_win_tie[c] = 2147483647
        fields.fg_win_row[c] = ti.Vector([-1, 0, 0, 0, 0, 0])
        fields.fg_seed[c] = ti.Vector([-1, 0, 0, 0, 0, 0])
        ft_c = ti.min(spec.budget, gems_to_cap(st[5], STAT_GEM_GAIN_FEVER)) if ft_caps else spec.budget
        ff_c = ti.min(spec.budget, gems_to_cap(st[6], STAT_GEM_GAIN_FEVER)) if ff_caps else spec.budget
        fields.fg_in_caps[c] = ti.Vector([ft_c, ff_c])

        x_hi = _stat_index(st[5] + STAT_GEM_GAIN_FEVER * ft_c)
        y_hi = _stat_index(st[6] + STAT_GEM_GAIN_FEVER * ff_c)
        pa, pf = fields.fg_pref_a[slot, x_hi, y_hi], fields.fg_pref_f[slot, x_hi, y_hi]
        ref_shape = ti.Vector([pa, s_ae - pa, pf, s_fg - pf])
        base_init = (st[3] << 1) + st[4]
        base0 = base_init + spec.budget * w_ov
        ctx_ref = surface_context(slot, spec.budget, st, base_init, flags, 0, ref_shape)
        alive = ti.i32(1)
        if fl > 0:
            # Stage 1: O(1) decoupled global upper bound before running `surface_search`.
            max_extra = (
                ft_d_pos * ft_c + ff_d_pos * ff_c
                + ti.max(0, ctx_ref.cm_delta) * ctx_ref.max_cm_gems
                + ti.max(0, ctx_ref.fm_delta) * ctx_ref.max_fm_gems
            )
            max_base_f = ti.max(ti.f32(0.0), _pair_base(ctx_ref, 0, 0) + ti.cast(max_extra, ti.f32))
            cm_hi = lookup_ref_cm(ctx_ref.cur_cm + ctx_ref.max_cm_gems * STAT_GEM_GAIN_NORMAL)
            fm_hi = lookup_ref_fm(ctx_ref.cur_fm + ctx_ref.max_fm_gems * STAT_GEM_GAIN_FEVER)
            if _bound_upper(max_base_f * shape_value(ref_shape, cm_hi, fm_hi)) < ti.cast(fl, ti.f32):
                alive = 0
        if alive != 0:
            # Stage 2: Budget-coupled reference search, tightening (CM, FM) box & max (a+b) budget when monotone.
            monotone = (ctx_ref.w_cm <= ctx_ref.w_ov) and (ctx_ref.w_fm <= ctx_ref.w_ov)
            ref_bound_val = ti.i32(-1)
            ref_box = ti.Vector([0, ctx_ref.max_cm_gems, 0, ctx_ref.max_fm_gems])
            max_ab = spec.budget
            if fl > 0 and monotone and ft_d <= 0 and ff_d <= 0:
                res_box = _fg_ref_search_box(ctx_ref, fl)
                ref_bound_val = res_box[0]
                if ref_bound_val < fl or res_box[1] > res_box[2]:
                    alive = 0
                else:
                    ref_box = ti.Vector([res_box[1], res_box[2], res_box[3], res_box[4]])
                    max_ab = ti.max(0, spec.budget - res_box[5])
            else:
                ref_bound_val = surface_search(ctx_ref, 0, False)[0]
            if alive != 0:
                ref = _fg_gem_reference(ctx_ref, base0, ref_bound_val, ref_box)
                max_cell_base_f = ti.cast(base0 + ft_d_pos * ft_c + ff_d_pos * ff_c, ti.f32)
                if fl > 0 and reference_bound(ref, max_cell_base_f, ref_shape) < ti.cast(fl, ti.f32):
                    alive = 0
                else:
                    fields.fg_in_caps[c] = ti.Vector([ti.min(ft_c, max_ab), ti.min(ff_c, max_ab)])
                    fields.ga_rep_pair[c, 0] = max_ab
                    fields.ga_rep_pair[c, 1] = (
                        ref_box[0] | (ref_box[1] << 8) | (ref_box[2] << 16) | (ref_box[3] << 24)
                    )
                    fields.fg_ref[c] = ref
                    live_idx = ti.atomic_add(fields.ga_search_count[0], 1)
                    fields.ga_search_list[live_idx] = c
                    if fl < 0:
                        fields.ga_eval_dirty_count[0] = 1


@ti.func
def _seed_loadouts(
    spec: FgSongSpec,
    flags: GpuColorFlags,
    surf_data: _I32_2D,
    pat_words: _U32_2D,
    pat_meta: _I32_2D,
):
    """Score the highest-bound non-dominated coarse cell to set an initial pruning floor."""
    slot = spec.slot
    w_ov = (spec.ov_p << 1) + spec.ov_s
    ft_gain = (spec.ft_p << 1) + spec.ft_s
    ff_gain = (spec.ff_p << 1) + spec.ff_s
    ft_d, ff_d = ft_gain - w_ov, ff_gain - w_ov
    ft_dom, ff_dom = ti.i32(1 if ft_gain < w_ov else 0), ti.i32(1 if ff_gain < w_ov else 0)
    s_ae, s_fg = fields.fg_song_totals[slot, 0], fields.fg_song_totals[slot, 1]
    for r in range(fields.ga_search_count[0] * fields.ga_eval_dirty_count[0]):
        c = fields.ga_search_list[r]
        if fields.fg_in_floor[c] >= 0:
            continue
        st = fields.fg_in_stats[c]
        ft0, ff0 = st[5], st[6]
        ft_c, ff_c = fields.fg_in_caps[c][0], fields.fg_in_caps[c][1]
        base0 = (st[3] << 1) + st[4] + spec.budget * w_ov
        ref = fields.fg_ref[c]
        best_ub = ti.f32(-1.0)
        sa, sb, sfid = ti.i32(0), ti.i32(0), ti.i32(-1)
        a = ti.i32(0)
        while a <= ft_c:
            xx = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * a)
            xx_prev = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * (a - 1)) if a > 0 else -1
            b_lim = ti.min(ff_c, spec.budget - a)
            b = ti.i32(0)
            while b <= b_lim:
                yy = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b)
                fid = fields.fg_frontier_idx[slot, xx, yy]
                dom_ft = ft_dom != 0 and a > 0 and fields.fg_frontier_idx[slot, xx_prev, yy] == fid
                dom_ff = ff_dom != 0 and b > 0 and fields.fg_frontier_idx[slot, xx, _stat_index(ff0 + STAT_GEM_GAIN_FEVER * (b - 1))] == fid
                if fid >= 0 and not dom_ft and not dom_ff:
                    ca, cf = fields.fg_cell_a[slot, xx, yy], fields.fg_cell_f[slot, xx, yy]
                    ub = reference_bound(ref, ti.cast(base0 + a * ft_d + b * ff_d, ti.f32), ti.Vector([ca, s_ae - ca, cf, s_fg - cf]))
                    if ub > best_ub:
                        best_ub, sa, sb, sfid = ub, a, b, fid
                b += 4
            a += 4
        if sfid >= 0:
            res = _fg_score_one_cell(ti.Vector([c, sa, sb, sfid, 0]), spec, flags, surf_data, pat_words, pat_meta)
            if res[0] >= 0:
                fields.fg_seed[c] = ti.Vector([res[0], res[1], res[2], sa, sb, sfid])
                if res[0] > fields.fg_best_score[c]:
                    fields.fg_best_score[c] = res[0]


@ti.func
def _score_lanes(
    spec: FgSongSpec, flags: GpuColorFlags, surf_data: _I32_2D, pat_words: _U32_2D, pat_meta: _I32_2D,
):
    """Enqueues surviving `(c, a, b, fid)` surface slices into a flat GPU work queue so dense cells spread across all CUs,
    falling back inline only if the queue fills (preserving exactness unconditionally)."""
    slot = spec.slot
    w_ov = (spec.ov_p << 1) + spec.ov_s
    ft_gain = (spec.ft_p << 1) + spec.ft_s
    ff_gain = (spec.ff_p << 1) + spec.ff_s
    ft_d, ff_d = ft_gain - w_ov, ff_gain - w_ov
    ft_dom, ff_dom = ti.i32(1 if ft_gain < w_ov else 0), ti.i32(1 if ff_gain < w_ov else 0)
    s_ae, s_fg = fields.fg_song_totals[slot, 0], fields.fg_song_totals[slot, 1]
    for tid in range(fields.ga_search_count[0] * FG_CELL_LANES):
        r = tid // FG_CELL_LANES
        lane = tid - r * FG_CELL_LANES
        c = fields.ga_search_list[r]
        st = fields.fg_in_stats[c]
        ft0, ff0 = st[5], st[6]
        ft_c, ff_c = fields.fg_in_caps[c][0], fields.fg_in_caps[c][1]
        max_ab = fields.ga_rep_pair[c, 0]
        base0 = (st[3] << 1) + st[4] + spec.budget * w_ov
        ref = fields.fg_ref[c]
        best = ti.Vector([-1, 0, 0, 0, 0, 0])
        floor = ti.max(0, fields.fg_in_floor[c], fields.fg_seed[c][0], fields.fg_best_score[c])
        a_stride = ti.min(FG_CELL_LANES, ft_c + 1)
        b_lanes = FG_CELL_LANES // a_stride
        a_lane = lane % a_stride
        b_lane = lane // a_stride
        if b_lane < b_lanes:
            b_step = b_lanes << 3
            a = a_lane
            while a <= ft_c:
                xx = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * a)
                xx_prev = _stat_index(ft0 + STAT_GEM_GAIN_FEVER * (a - 1)) if a > 0 else -1
                b_lim = ti.min(ff_c, max_ab - a)
                floor = ti.max(floor, fields.fg_best_score[c])
                y_row = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b_lim)
                r_pa, r_pf = fields.fg_pref_a[slot, xx, y_row], fields.fg_pref_f[slot, xx, y_row]
                b_hi_row = b_lim if ff_d > 0 else ti.i32(0)
                row_ub = reference_bound(
                    ref, ti.cast(base0 + a * ft_d + b_hi_row * ff_d, ti.f32), ti.Vector([r_pa, s_ae - r_pa, r_pf, s_fg - r_pf])
                )
                b0 = (b_lane << 3) if row_ub >= ti.cast(floor, ti.f32) else (b_lim + 1)
                while b0 <= b_lim:
                    floor = ti.max(floor, fields.fg_best_score[c])
                    b1 = ti.min(b_lim, b0 + 7)
                    b_hi_base = b1 if ff_d > 0 else b0
                    y1 = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b1)
                    pa, pf = fields.fg_pref_a[slot, xx, y1], fields.fg_pref_f[slot, xx, y1]
                    s_ub = reference_bound(
                        ref, ti.cast(base0 + a * ft_d + b_hi_base * ff_d, ti.f32), ti.Vector([pa, s_ae - pa, pf, s_fg - pf])
                    )
                    if s_ub >= ti.cast(floor, ti.f32):
                        for b in range(b0, b1 + 1):
                            yy = _stat_index(ff0 + STAT_GEM_GAIN_FEVER * b)
                            fid = fields.fg_frontier_idx[slot, xx, yy]
                            if fid < 0:
                                continue
                            if ft_dom != 0 and a > 0 and fields.fg_frontier_idx[slot, xx_prev, yy] == fid:
                                continue
                            if ff_dom != 0 and b > 0 and fields.fg_frontier_idx[slot, xx, _stat_index(ff0 + STAT_GEM_GAIN_FEVER * (b - 1))] == fid:
                                continue
                            floor = ti.max(floor, fields.fg_best_score[c])
                            ca, cf = fields.fg_cell_a[slot, xx, yy], fields.fg_cell_f[slot, xx, yy]
                            c_ub = reference_bound(
                                ref, ti.cast(base0 + a * ft_d + b * ff_d, ti.f32), ti.Vector([ca, s_ae - ca, cf, s_fg - cf])
                            )
                            if c_ub >= ti.cast(floor, ti.f32):
                                length = fields.fg_f_len[slot, fid]
                                # Also check cell shape bound before enqueueing chunks to avoid dead work items.
                                cell_base_f = ti.cast(base0 + a * ft_d + b * ff_d, ti.f32)
                                if reference_bound(ref, cell_base_f, fields.fg_f_shape[slot, fid]) >= ti.cast(floor, ti.f32):
                                    n_chunks = (length + FG_SURF_CHUNK - 1) // FG_SURF_CHUNK
                                    queued = ti.i32(0)
                                    if length <= 131072 and fields.fg_work_count[0] + n_chunks <= FG_MAX_WORK:
                                        w0 = ti.atomic_add(fields.fg_work_count[0], n_chunks)
                                        if w0 + n_chunks <= FG_MAX_WORK:
                                            for ch in range(n_chunks):
                                                fields.fg_work_items[w0 + ch] = ti.Vector([c, a, b, fid, ch * FG_SURF_CHUNK])
                                            queued = 1
                                        elif w0 < FG_MAX_WORK:
                                            for ch in range(FG_MAX_WORK - w0):
                                                fields.fg_work_items[w0 + ch] = ti.Vector([-1, 0, 0, 0, 0])
                                    if queued == 0:
                                        res = _fg_score_one_cell(ti.Vector([c, a, b, fid, floor]), spec, flags, surf_data, pat_words, pat_meta)
                                        if res[0] > best[0]:
                                            best = ti.Vector([res[0], res[1], res[2], a, b, fid])
                                            if res[0] > floor:
                                                floor = res[0]
                                            ti.atomic_max(fields.fg_best_score[c], res[0])
                    b0 += b_step
                a += a_stride
        fields.fg_lane_winners[tid] = best

    for w in range(ti.min(fields.fg_work_count[0], FG_MAX_WORK)):
        item = fields.fg_work_items[w]
        c = item[0]
        if c >= 0:
            a, b, fid, ls0 = item[1], item[2], item[3], item[4]
            ls1 = ti.min(fields.fg_f_len[slot, fid], ls0 + FG_SURF_CHUNK)
            fl = ti.max(0, fields.fg_in_floor[c], fields.fg_best_score[c])
            fields.fg_work_res[w] = _fg_score_surface_slice(
                ti.Vector([c, a, b, fid, fl]), ls0, ls1, spec, flags, surf_data, pat_words, pat_meta
            )
        else:
            fields.fg_work_res[w] = ti.Vector([-1, 0, 0])
    # Deterministic O(1)-depth tie-break: highest score, then smallest (a, b, ls).
    for w in range(ti.min(fields.fg_work_count[0], FG_MAX_WORK)):
        item = fields.fg_work_items[w]
        c = item[0]
        res = fields.fg_work_res[w]
        if c >= 0 and res[0] >= 0 and res[0] == fields.fg_best_score[c]:
            tie_key = (item[1] << 24) | (item[2] << 17) | res[1]
            ti.atomic_min(fields.fg_win_tie[c], tie_key)
    for w in range(ti.min(fields.fg_work_count[0], FG_MAX_WORK)):
        item = fields.fg_work_items[w]
        c = item[0]
        res = fields.fg_work_res[w]
        if c >= 0 and res[0] >= 0 and res[0] == fields.fg_best_score[c]:
            a, b, fid = item[1], item[2], item[3]
            tie_key = (a << 24) | (b << 17) | res[1]
            if tie_key == fields.fg_win_tie[c]:
                fields.fg_win_row[c] = ti.Vector([res[0], res[1], res[2], a, b, fid])


@ti.func
def _reduce_one_fg_winner(c: ti.i32, lane_base: ti.i32) -> ti.types.vector(6, ti.i32):
    best = fields.fg_seed[c]
    qrow = fields.fg_win_row[c]
    earlier_q = qrow[3] < best[3] or (qrow[3] == best[3] and qrow[4] < best[4])
    if qrow[0] > best[0] or (qrow[0] == best[0] and earlier_q):
        best = qrow
    for lane in range(FG_CELL_LANES):
        row = fields.fg_lane_winners[lane_base + lane]
        earlier = row[3] < best[3] or (row[3] == best[3] and row[4] < best[4])
        if row[0] > best[0] or (row[0] == best[0] and earlier):
            best = row
    return best


@ti.func
def _finish_winners(n_batch: ti.i32, out_win: _I32_2D, resident: ti.i32):
    """Reduce across seed, queued surface-slice winner, and inline lanes in exact (score, FT, FF) order."""
    for r in range(fields.ga_search_count[0]):
        c = fields.ga_search_list[r]
        fields.fg_win_row[c] = _reduce_one_fg_winner(c, r * FG_CELL_LANES)
    for c in range(n_batch):
        best = fields.fg_win_row[fields.ga_exact_eval_rep_idx[c]]
        pk = best[2]
        out_win[c, 0], out_win[c, 1] = best[0], best[1]
        out_win[c, 2], out_win[c, 3], out_win[c, 4] = pk & 255, (pk >> 8) & 255, (pk >> 16) & 255
        out_win[c, 5], out_win[c, 6], out_win[c, 7] = best[3], best[4], best[5]
    for c in range(n_batch if resident != 0 else 0):
        result = _result_row(c)
        for j in ti.static(range(7)):
            out_win[c, 8 + j] = result[j]
            out_win[c, 15 + j] = fields.fg_in_stats[c][j]
    for _ in range(1):
        fields.ga_eval_dirty_count[0] = 0


@ti.kernel
def fg_score_kernel(
    spec: FgSongSpec, flags: GpuColorFlags, stats: _I32_2D, floors: _I32_1D,
    surf_data: _I32_2D, pat_words: _U32_2D, pat_meta: _I32_2D,
    resident: ti.i32, min_floor: ti.i32, out: _I32_2D,
):
    _setup_loadouts(out.shape[0], spec, flags, stats, floors, resident, min_floor)
    _seed_loadouts(spec, flags, surf_data, pat_words, pat_meta)
    _score_lanes(spec, flags, surf_data, pat_words, pat_meta)
    _finish_winners(out.shape[0], out, resident)
