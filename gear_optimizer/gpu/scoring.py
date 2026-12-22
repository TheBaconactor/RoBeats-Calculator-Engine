"""Taichi scoring: the score of a gem allocation on a surface of the song's timeline frontier, and exact_gem_search, the
GPU's per-cell gem search: every (CM, FM) pair whose admissible bound can beat the best so far, bounded in 2D tiles of
_TILE_CM x _TILE_FM pairs and rows first (PP from the PP/element prefix-argmax table).

A surface's shape (A, E, F, G) gives its notes' sum before the score's floors: base value x (combo x (A x fever + E) + F x
fever + G). Each note's score is at most its share of that, so a bound is that sum, with _BOUND_REL/_BOUND_ABS over the
float order, and exact scores cost the head's notes only where the exact body and that sum over the head can reach the
floor."""

from collections.abc import Mapping
from functools import lru_cache

import numpy as np

from gear_optimizer.core.color_flags import COLOR_FLAG_KEYS
from gear_optimizer.gamedata import COMBO_RAMP_NOTES
from gear_optimizer.rules import (
    ELEMENT_GEM_GAIN,
    MAX_STAT,
    STAT_GEM_ELEMENT_GAIN,
    STAT_GEM_GAIN_FEVER,
    STAT_GEM_GAIN_NORMAL,
)

from . import fields
from .runtime import ti

# Coarse and fine (CM, FM) tile dimensions for 2-level 2D block pruning in surface_search.
_COARSE_CM = 8
_COARSE_FM = 8
_TILE_CM = 4
_TILE_FM = 2
# Relative + absolute slack over float32 rounding in base * shape_value (~6 ULPs = 3.6e-7 worst case; >25x safety).
_BOUND_REL = 1.0e-5
_BOUND_ABS = 16.0
_HEAD_MARGIN = 128.0  # Over the head's sum: float32 shapes hold it in sums with the body's notes.
FLOAT32_ERROR = 3.0e-7  # Relative: four float32 rounding steps of 2**-24, the multipliers' and the products'.

# The song's color flags as one kernel argument (core.color_flags).
GpuColorFlags = ti.types.struct(**dict.fromkeys(COLOR_FLAG_KEYS, ti.i32))


def gpu_color_flags(flags: Mapping[str, int]) -> GpuColorFlags:
    return _color_args(tuple(flags[key] for key in COLOR_FLAG_KEYS))


@lru_cache(maxsize=64)
def _color_args(values: tuple[int, ...]) -> GpuColorFlags:
    """Host-side kernel constants, passed by value. No song data or device state."""
    return GpuColorFlags(**dict(zip(COLOR_FLAG_KEYS, values, strict=True)))


@ti.func
def _stat_index(value: ti.i32) -> ti.i32:
    return ti.max(0, ti.min(MAX_STAT, value))


@ti.func
def lookup_ref_pp(value: ti.i32) -> ti.f32:
    return ti.cast(fields.ref_pp_field[_stat_index(value)], ti.f32)


@ti.func
def lookup_ref_cm(value: ti.i32) -> ti.f32:
    return fields.ref_cm_field[_stat_index(value)]


@ti.func
def lookup_ref_fm(value: ti.i32) -> ti.f32:
    return fields.ref_fm_field[_stat_index(value)]


def float64_words(values: np.ndarray) -> np.ndarray:
    """float64 values as pairs of 32-bit words, low word first: what float64_bits reads from a field."""
    return np.ascontiguousarray(values, dtype=np.float64).view(np.uint32).reshape(*values.shape, 2)


@ti.func
def float64_bits(words: ti.types.vector(2, ti.u32)) -> ti.u64:
    return ti.cast(words[0], ti.u64) | (ti.cast(words[1], ti.u64) << ti.u64(32))


@ti.func
def float64_of(value: ti.i32) -> ti.u64:
    """The float64 bits of a positive integer below 2**24, which float32 holds exactly."""
    bits = ti.cast(ti.bit_cast(ti.cast(value, ti.f32), ti.u32), ti.u64)
    return ((bits >> ti.u64(23)) + ti.u64(1023 - 127)) << ti.u64(52) | (bits & ti.u64(0x7FFFFF)) << ti.u64(29)


@ti.func
def float64_product(a: ti.u64, b: ti.u64) -> ti.u64:
    """a x b in IEEE float64, the game's arithmetic, on GPUs without it: bits of positive normal numbers, in 64-bit
    integers, rounded to nearest, ties to even."""
    hidden = ti.u64(1) << ti.u64(52)
    a_mantissa = (a & (hidden - ti.u64(1))) | hidden
    b_mantissa = (b & (hidden - ti.u64(1))) | hidden
    a_high, a_low = a_mantissa >> ti.u64(32), a_mantissa & ti.u64(0xFFFFFFFF)
    b_high, b_low = b_mantissa >> ti.u64(32), b_mantissa & ti.u64(0xFFFFFFFF)
    low = a_low * b_low
    middle = (a_low * b_high) + (a_high * b_low) + (low >> ti.u64(32))
    product_high = (a_high * b_high) + (middle >> ti.u64(32))
    product_low = (middle << ti.u64(32)) | (low & ti.u64(0xFFFFFFFF))
    # The 106-bit product's top bit is 104 or 105: the mantissa is its top 53 bits.
    carry = product_high >> ti.u64(41)
    shift = ti.u64(52) + carry
    mantissa = (product_high << (ti.u64(64) - shift)) | (product_low >> shift)
    half = ti.u64(1) << (shift - ti.u64(1))
    dropped = product_low & ((half << ti.u64(1)) - ti.u64(1))
    if dropped > half or (dropped == half and (mantissa & ti.u64(1)) != ti.u64(0)):
        mantissa += ti.u64(1)
    # Added, not or-ed: a mantissa rounded up to 2**53 carries into the exponent.
    return (((a >> ti.u64(52)) + (b >> ti.u64(52)) + carry - ti.u64(1023)) << ti.u64(52)) + (mantissa - hidden)


@ti.func
def float64_floor(x: ti.u64) -> ti.i32:
    """The floor of a float64 at least 1 and below 2**31, from its bits."""
    hidden = ti.u64(1) << ti.u64(52)
    return ti.cast(((x & (hidden - ti.u64(1))) | hidden) >> (ti.u64(1023 + 52) - (x >> ti.u64(52))), ti.i32)


@ti.func
def shape_value(shape: ti.types.vector(4, ti.f32), combo_mul: ti.f32, fever_mul: ti.f32) -> ti.f32:
    return combo_mul * ((shape[0] * fever_mul) + shape[1]) + (shape[2] * fever_mul) + shape[3]


@ti.func
def gem_weights(flags: GpuColorFlags) -> ti.types.vector(4, ti.i32):
    """What one PP, CM, FM or element gem adds to 2 x primary + secondary."""
    return ti.Vector([
        STAT_GEM_ELEMENT_GAIN * ((flags.is_p_pp << 1) + flags.is_s_pp),
        STAT_GEM_ELEMENT_GAIN * ((flags.is_p_cm << 1) + flags.is_s_cm),
        STAT_GEM_ELEMENT_GAIN * ((flags.is_p_fm << 1) + flags.is_s_fm),
        ELEMENT_GEM_GAIN * ((flags.is_p_ov << 1) + flags.is_s_ov),
    ])


# What one surface's search needs of the genome, the budget and the surface.
SearchContext = ti.types.struct(
    slot=ti.i32,
    budget=ti.i32,
    max_pp_gems=ti.i32,
    max_cm_gems=ti.i32,
    max_fm_gems=ti.i32,
    cur_pp=ti.i32,
    cur_cm=ti.i32,
    cur_fm=ti.i32,
    base_init=ti.i32,
    base_zero=ti.i32,
    pp_base=ti.f32,
    w_cm=ti.i32,
    w_fm=ti.i32,
    w_ov=ti.i32,
    cm_delta=ti.i32,
    fm_delta=ti.i32,
    flags_idx=ti.i32,
    delta_pp_vs_ov=ti.i32,
    pool_idx=ti.i32,
    shape=ti.types.vector(4, ti.f32),
)


@ti.func
def gems_to_cap(stat: ti.i32, gain: ti.i32) -> ti.i32:
    return ti.max(0, (MAX_STAT - stat + gain - 1) // gain)


@ti.func
def tl_shape_vec(tl_shape: ti.template(), pool_idx: ti.i32) -> ti.types.vector(4, ti.f32):
    return ti.Vector([tl_shape[pool_idx, 0], tl_shape[pool_idx, 1], tl_shape[pool_idx, 2], tl_shape[pool_idx, 3]])


@ti.func
def search_context(
    slot: ti.i32, budget: ti.i32, stats: ti.types.vector(7, ti.i32), base_init: ti.i32, flags: GpuColorFlags,
    pool_idx: ti.i32, tl_shape: ti.template(),
) -> SearchContext:
    """The search of surface pool_idx with `budget` gems, for pre-gem stats and base_init: their 2 x primary + secondary."""
    return surface_context(slot, budget, stats, base_init, flags, pool_idx, tl_shape_vec(tl_shape, pool_idx))


@ti.func
def surface_context(
    slot: ti.i32, budget: ti.i32, stats: ti.types.vector(7, ti.i32), base_init: ti.i32, flags: GpuColorFlags,
    pool_idx: ti.i32, shape: ti.types.vector(4, ti.f32),
) -> SearchContext:
    weights = gem_weights(flags)
    allow_pp: ti.i32 = ti.cast((flags.is_p_pp != 0) | (flags.is_s_pp != 0), ti.i32)
    return SearchContext(
        slot=slot,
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
        # The prefix table's key: its 16 flag combinations.
        flags_idx=(
            ti.cast(flags.is_p_pp != 0, ti.i32) | (ti.cast(flags.is_s_pp != 0, ti.i32) << 1)
            | (ti.cast(flags.is_p_ov != 0, ti.i32) << 2) | (ti.cast(flags.is_s_ov != 0, ti.i32) << 3)
        ),
        delta_pp_vs_ov=weights[0] - weights[3],
        pool_idx=pool_idx,
        shape=shape,
    )


@ti.func
def floored_product(base: ti.i32, rough: ti.f32, bits: ti.types.vector(2, ti.u32),
                    more_bits: ti.types.vector(2, ti.u32), multiply: ti.u32) -> ti.i32:
    """Use software float64 only when the float32 interval touches an integer."""
    whole = ti.floor(rough)
    score = ti.cast(whole, ti.i32)
    if ti.abs(rough - whole - 0.5) >= 0.5 - (rough * FLOAT32_ERROR):
        exact = float64_product(float64_of(base), float64_bits(bits))
        if multiply != ti.u32(0):
            exact = float64_product(exact, float64_bits(more_bits))
        score = float64_floor(exact)
    return score


@ti.func
def _score_note(
    base: ti.i32, base_f: ti.f32, combo_stat: ti.i32, note: ti.i32, fever_stat: ti.i32, fm_f: ti.f32, in_fever: ti.u32
) -> ti.i32:
    """A note's score, as score.py: base x combo x fever floored, in the game's float64 and operation order. float32
    settles it unless an integer lies within its error. Base values are integers: the Perfect Points curve is. All values
    are positive, so floors truncate."""
    rough: ti.f32 = base_f * fields.note_combo[combo_stat, note]
    if in_fever != ti.u32(0):
        rough *= fm_f
    return floored_product(base, rough, fields.note_combo_bits[combo_stat, note], fields.fever_bits[fever_stat], in_fever)


@ti.func
def _surface_score(
    ctx: SearchContext, base: ti.i32, combo_stat: ti.i32, fever_stat: ti.i32, floor: ti.i32,
    tl_body: ti.template(), tl_masks: ti.template(),
) -> ti.i32:
    """The exact score of a surface; -1 if it stays below `floor`, which the notes past the head and the head's sum before
    floors can tell."""
    body_fever = tl_body[ctx.pool_idx, 0]
    body_normal = tl_body[ctx.pool_idx, 1]
    base_f = ti.cast(base, ti.f32)
    fm_f = fields.ref_fm_field[fever_stat]
    score = (body_fever * _score_note(base, base_f, combo_stat, COMBO_RAMP_NOTES, fever_stat, fm_f, ti.u32(1))) + (
        body_normal * _score_note(base, base_f, combo_stat, COMBO_RAMP_NOTES, fever_stat, fm_f, ti.u32(0))
    )
    head_shape = ctx.shape - ti.Vector([ti.cast(body_fever, ti.f32), ti.cast(body_normal, ti.f32), 0.0, 0.0])
    head_sum = base_f * shape_value(head_shape, fields.ref_cm_field[combo_stat], fm_f)
    if score + ti.cast(head_sum + _HEAD_MARGIN, ti.i32) < floor:
        score = -1
    else:
        head_len = fields.song_head_len[ctx.slot]
        for wi in range(4):
            start = wi << 5
            if start < head_len:
                end = ti.min(head_len, start + 32)
                bits = tl_masks[ctx.pool_idx, wi]
                for note in range(start, end):
                    score += _score_note(base, base_f, combo_stat, note, fever_stat, fm_f, bits & ti.u32(1))
                    bits >>= ti.u32(1)
    return score


@ti.func
def _best_pp_gems(ctx: SearchContext, leftover: ti.i32) -> ti.i32:
    """The prefix table's PP gems of `leftover` gems split between PP and element gems: O(1) per (CM, FM) pair instead of
    a scan of the splits."""
    res = ti.i32(0)
    if ctx.max_pp_gems > 0:
        res = ti.cast(
            fields.exact_pp_best_gems_prefix[ctx.flags_idx, _stat_index(ctx.cur_pp), ti.min(ctx.max_pp_gems, leftover)],
            ti.i32,
        )
    return res


@ti.func
def _split_base_value(ctx: SearchContext, g_cm: ti.i32, g_fm: ti.i32, g_pp: ti.i32) -> ti.f32:
    base_linear: ti.i32 = ctx.base_zero + (g_cm * ctx.cm_delta) + (g_fm * ctx.fm_delta)
    pp_extra: ti.f32 = ctx.pp_base
    if g_pp > 0:
        pp_extra = ti.cast(g_pp * ctx.delta_pp_vs_ov, ti.f32) + lookup_ref_pp(ctx.cur_pp + (g_pp * STAT_GEM_GAIN_NORMAL))
    return ti.cast(base_linear, ti.f32) + pp_extra


@ti.func
def _pair_base(ctx: SearchContext, g_cm: ti.i32, g_fm: ti.i32) -> ti.f32:
    """A pair's base value, its PP gems from the prefix table."""
    base_linear: ti.i32 = ctx.base_zero + (g_cm * ctx.cm_delta) + (g_fm * ctx.fm_delta)
    pp_extra: ti.f32 = ctx.pp_base
    if ctx.max_pp_gems > 0:
        pp_extra = fields.exact_pp_best_extra_prefix[
            ctx.flags_idx, _stat_index(ctx.cur_pp), ti.min(ctx.max_pp_gems, ctx.budget - g_cm - g_fm)
        ]
    return ti.cast(base_linear, ti.f32) + pp_extra


@ti.func
def _bound_upper(raw: ti.f32) -> ti.f32:
    return raw * (1.0 + _BOUND_REL) + _BOUND_ABS


@ti.func
def pair_bound(ctx: SearchContext, g_cm: ti.i32, g_fm: ti.i32) -> ti.f32:
    return _bound_upper(_pair_base(ctx, g_cm, g_fm) * shape_value(
        ctx.shape, lookup_ref_cm(ctx.cur_cm + (g_cm * STAT_GEM_GAIN_NORMAL)),
        lookup_ref_fm(ctx.cur_fm + (g_fm * STAT_GEM_GAIN_FEVER)),
    ))


@ti.func
def pair_floor(ctx: SearchContext, g_cm: ti.i32, g_fm: ti.i32, tl_body: ti.template()) -> ti.i32:
    """A score the pair is sure to reach: its value less a floor on each note, with a margin over the float order."""
    notes: ti.i32 = (
        tl_body[ctx.pool_idx, 0] + tl_body[ctx.pool_idx, 1] + fields.song_head_len[ctx.slot]
    )
    raw = _pair_base(ctx, g_cm, g_fm) * shape_value(
        ctx.shape, lookup_ref_cm(ctx.cur_cm + (g_cm * STAT_GEM_GAIN_NORMAL)),
        lookup_ref_fm(ctx.cur_fm + (g_fm * STAT_GEM_GAIN_FEVER)),
    )
    return ti.cast(raw * (1.0 - _BOUND_REL) - _BOUND_ABS, ti.i32) - notes


@ti.func
def pair_score(
    ctx: SearchContext, g_cm: ti.i32, g_fm: ti.i32, floor: ti.i32, tl_body: ti.template(), tl_masks: ti.template()
) -> ti.i32:
    """The exact score of a (CM, FM) pair, its PP gems from the prefix table (-1 below `floor`: _surface_score)."""
    return _surface_score(
        ctx, ti.cast(_pair_base(ctx, g_cm, g_fm), ti.i32), _stat_index(ctx.cur_cm + (g_cm * STAT_GEM_GAIN_NORMAL)),
        _stat_index(ctx.cur_fm + (g_fm * STAT_GEM_GAIN_FEVER)), floor, tl_body, tl_masks,
    )


@ti.func
def _improves(
    score: ti.i32, g_cm: ti.i32, g_fm: ti.i32, g_pp: ti.i32, best: ti.types.vector(5, ti.i32)
) -> ti.i32:
    """Whether a split beats best [score, PP, CM, FM, element]: a higher score, then fewer CM, FM, PP gems."""
    return (
        score > best[0]
        or (score == best[0] and ((g_cm < best[2]) or (g_cm == best[2] and ((g_fm < best[3]) or (g_fm == best[3] and g_pp < best[1])))))
    )


@ti.func
def _seed_pair(ctx: SearchContext) -> ti.types.vector(2, ti.i32):
    """A (CM, FM) pair near the bound's peak, to start a search from: along a row or column it rises, then falls."""
    seed = ti.Vector([0, 0], dt=ti.i32)
    for axis in ti.static((0, 1, 0, 1)):
        lo = ti.i32(0)
        hi: ti.i32 = ti.min(ctx.max_cm_gems if axis == 0 else ctx.max_fm_gems, ctx.budget - seed[1 - axis])
        while lo < hi:
            seed[axis] = (lo + hi) // 2
            here = pair_bound(ctx, seed[0], seed[1])
            seed[axis] += 1
            if pair_bound(ctx, seed[0], seed[1]) > here:
                lo = seed[axis]
            else:
                hi = seed[axis] - 1
        seed[axis] = lo
    return seed


@ti.func
def _search_fine_tile(
    ctx: SearchContext,
    best: ti.types.vector(5, ti.i32),
    floor: ti.i32,
    floor_value: ti.f32,
    box: ti.types.vector(4, ti.i32),
    exact: ti.template(),
    tl_body: ti.template(),
    tl_masks: ti.template(),
) -> ti.types.vector(5, ti.i32):
    """Exact or bound scan over one surviving fine tile [cm0..cm1] x [fm0..fm1]."""
    g_cm: ti.i32 = box[0]
    while g_cm <= box[1]:
        row_fm1: ti.i32 = ti.min(box[3], ctx.budget - g_cm)
        if box[2] <= row_fm1:
            combo_mul: ti.f32 = lookup_ref_cm(ctx.cur_cm + (g_cm * STAT_GEM_GAIN_NORMAL))
            alpha: ti.f32 = (combo_mul * ctx.shape[0]) + ctx.shape[2]
            beta: ti.f32 = (combo_mul * ctx.shape[1]) + ctx.shape[3]
            g_fm: ti.i32 = box[2]
            while g_fm <= row_fm1:
                base_value: ti.f32 = _pair_base(ctx, g_cm, g_fm)
                fever_mul: ti.f32 = lookup_ref_fm(ctx.cur_fm + (g_fm * STAT_GEM_GAIN_FEVER))
                bound: ti.f32 = _bound_upper(base_value * ((alpha * fever_mul) + beta))
                if bound > ti.cast(best[0], ti.f32) and bound >= floor_value:
                    score = ti.cast(bound, ti.i32)
                    if ti.static(exact):
                        score = _surface_score(
                            ctx, ti.cast(base_value, ti.i32),
                            _stat_index(ctx.cur_cm + (g_cm * STAT_GEM_GAIN_NORMAL)),
                            _stat_index(ctx.cur_fm + (g_fm * STAT_GEM_GAIN_FEVER)),
                            ti.max(best[0], floor), tl_body, tl_masks,
                        )
                    g_pp: ti.i32 = _best_pp_gems(ctx, ctx.budget - g_cm - g_fm)
                    if _improves(score, g_cm, g_fm, g_pp, best):
                        best = ti.Vector([score, g_pp, g_cm, g_fm, ctx.budget - g_cm - g_fm - g_pp])
                g_fm += 1
        g_cm += 1
    return best


@ti.func
def surface_search(
    ctx: SearchContext, floor: ti.i32, exact: ti.template(), seed_cm: ti.i32 = -1, seed_fm: ti.i32 = -1,
    tl_body: ti.template() = None, tl_masks: ti.template() = None,
) -> ti.types.vector(5, ti.i32):
    """The best [score, PP, CM, FM, element gems] on one surface. Exact: a pair whose bound is below `floor` (the caller's
    incumbent: a result under it cannot win) is not scored. Else the scores are the pairs' bounds: no result on the
    surface passes the best of them, and a seed pair's bound starts the pruning.

    When CM and FM gems each gain no more base value than an element gem (every supported solve), a 2D tile's best base
    value lies at its fewest (CM, FM) gems (PP's share never falls with more leftover) and its highest multipliers at
    its most, so 2-level coarse->fine corner bounds skip dead regions before entering rows or pairs."""
    best = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
    floor_value: ti.f32 = ti.cast(floor, ti.f32)
    if ti.static(not exact):
        seed = _seed_pair(ctx)
        g_pp: ti.i32 = _best_pp_gems(ctx, ctx.budget - seed[0] - seed[1])
        best = ti.Vector([ti.cast(pair_bound(ctx, seed[0], seed[1]), ti.i32), g_pp, seed[0], seed[1], ctx.budget - seed[0] - seed[1] - g_pp])
    elif seed_cm >= 0:
        s_cm: ti.i32 = ti.min(seed_cm, ctx.max_cm_gems)
        s_fm: ti.i32 = ti.min(seed_fm, ti.min(ctx.max_fm_gems, ctx.budget - s_cm))
        if pair_bound(ctx, s_cm, s_fm) >= floor_value:
            s_score = pair_score(ctx, s_cm, s_fm, floor, tl_body, tl_masks)
            if s_score >= floor:
                s_pp: ti.i32 = _best_pp_gems(ctx, ctx.budget - s_cm - s_fm)
                best = ti.Vector([s_score, s_pp, s_cm, s_fm, ctx.budget - s_cm - s_fm - s_pp])
    monotone = (ctx.w_cm <= ctx.w_ov) and (ctx.w_fm <= ctx.w_ov)
    c_cm_step: ti.i32 = _COARSE_CM if monotone else 1
    c_fm_step: ti.i32 = _COARSE_FM if monotone else 1
    f_cm_step: ti.i32 = _TILE_CM if monotone else 1
    f_fm_step: ti.i32 = _TILE_FM if monotone else 1
    c_cm0: ti.i32 = 0
    while c_cm0 <= ctx.max_cm_gems:
        c_cm1: ti.i32 = ti.min(c_cm0 + c_cm_step - 1, ctx.max_cm_gems)
        c_fm_max: ti.i32 = ti.min(ctx.max_fm_gems, ctx.budget - c_cm0)
        c_cm_val: ti.f32 = lookup_ref_cm(ctx.cur_cm + (c_cm1 * STAT_GEM_GAIN_NORMAL))
        c_alpha: ti.f32 = (c_cm_val * ctx.shape[0]) + ctx.shape[2]
        c_beta: ti.f32 = (c_cm_val * ctx.shape[1]) + ctx.shape[3]
        c_fm0: ti.i32 = 0
        while c_fm0 <= c_fm_max:
            c_fm1: ti.i32 = ti.min(c_fm0 + c_fm_step - 1, c_fm_max)
            c_fm_val: ti.f32 = lookup_ref_fm(ctx.cur_fm + (c_fm1 * STAT_GEM_GAIN_FEVER))
            c_bound: ti.f32 = _bound_upper(_pair_base(ctx, c_cm0, c_fm0) * ((c_alpha * c_fm_val) + c_beta))
            if c_bound > ti.cast(best[0], ti.f32) and c_bound >= floor_value:
                g_cm0: ti.i32 = c_cm0
                while g_cm0 <= c_cm1:
                    cm1: ti.i32 = ti.min(g_cm0 + f_cm_step - 1, c_cm1)
                    fm_hi_band: ti.i32 = ti.min(c_fm1, ctx.budget - g_cm0)
                    if c_fm0 <= fm_hi_band:
                        band_cm: ti.f32 = lookup_ref_cm(ctx.cur_cm + (cm1 * STAT_GEM_GAIN_NORMAL))
                        b_alpha: ti.f32 = (band_cm * ctx.shape[0]) + ctx.shape[2]
                        b_beta: ti.f32 = (band_cm * ctx.shape[1]) + ctx.shape[3]
                        g_fm0: ti.i32 = c_fm0
                        while g_fm0 <= fm_hi_band:
                            fm1: ti.i32 = ti.min(g_fm0 + f_fm_step - 1, fm_hi_band)
                            tile_fm: ti.f32 = lookup_ref_fm(ctx.cur_fm + (fm1 * STAT_GEM_GAIN_FEVER))
                            tile_bound: ti.f32 = _bound_upper(_pair_base(ctx, g_cm0, g_fm0) * ((b_alpha * tile_fm) + b_beta))
                            if tile_bound > ti.cast(best[0], ti.f32) and tile_bound >= floor_value:
                                best = _search_fine_tile(
                                    ctx, best, floor, floor_value, ti.Vector([g_cm0, cm1, g_fm0, fm1]), exact,
                                    tl_body, tl_masks,
                                )
                            g_fm0 = fm1 + 1
                    g_cm0 = cm1 + 1
            c_fm0 = c_fm1 + 1
        c_cm0 = c_cm1 + 1
    return best


@ti.func
def gem_reference(ctx: SearchContext, base: ti.i32, best_bound: ti.i32) -> fields.GemReference:
    """The reference of a surface over the largest budget of a genome's combos, best_bound the highest of its pairs' bounds;
    `base`: its base value without (CM, FM) or PP gems. A base value that may reach zero bounds nothing: every combo
    stays."""
    cm_cost: ti.i32 = ctx.w_ov - ctx.w_cm
    fm_cost: ti.i32 = ctx.w_ov - ctx.w_fm
    pp_base: ti.f32 = lookup_ref_pp(ctx.cur_pp)
    # The most PP adds is at the largest leftover (the table's best never falls).
    base_hi: ti.f32 = _split_base_value(ctx, 0, 0, _best_pp_gems(ctx, ctx.budget))
    lowest: ti.i32 = ti.max(base - (ctx.max_cm_gems * cm_cost) - (ctx.max_fm_gems * fm_cost), ctx.base_init)
    base_lo: ti.f32 = ti.cast(lowest, ti.f32) + pp_base
    top: ti.f32 = ti.cast(best_bound, ti.f32) * 1.00001 if base_lo > 0.0 else 1.0e20
    combo_lo: ti.f32 = lookup_ref_cm(ctx.cur_cm)
    combo_hi: ti.f32 = lookup_ref_cm(ctx.cur_cm + (ctx.max_cm_gems * STAT_GEM_GAIN_NORMAL))
    fever_lo: ti.f32 = lookup_ref_fm(ctx.cur_fm)
    fever_hi: ti.f32 = lookup_ref_fm(ctx.cur_fm + (ctx.max_fm_gems * STAT_GEM_GAIN_FEVER))
    return fields.GemReference(
        base=ti.cast(base, ti.f32),
        scale=top / ti.Vector([
            shape_value(ctx.shape, combo_lo, fever_lo), shape_value(ctx.shape, combo_lo, fever_hi),
            shape_value(ctx.shape, combo_hi, fever_lo), shape_value(ctx.shape, combo_hi, fever_hi),
        ]),
        combo_lo=combo_lo,
        combo_hi=combo_hi,
        fever_lo=fever_lo,
        fever_hi=fever_hi,
        inverse_base_lo=1.0 / ti.max(base_lo, 1.0),
        inverse_base_hi=1.0 / base_hi,
    )


@ti.func
def reference_bound(reference, base: ti.f32, shape: ti.types.vector(4, ti.f32)) -> ti.f32:
    """At least every score of a surface of `shape` on a combo of the genome whose base value without (CM, FM) gems is
    `base`: at any pair its value is the reference's times the ratio of the base values, monotone in the base value, and
    the ratio of the shapes, monotone in each multiplier."""
    offset: ti.f32 = base - reference.base
    return ti.Vector([
        shape_value(shape, reference.combo_lo, reference.fever_lo) * reference.scale[0],
        shape_value(shape, reference.combo_lo, reference.fever_hi) * reference.scale[1],
        shape_value(shape, reference.combo_hi, reference.fever_lo) * reference.scale[2],
        shape_value(shape, reference.combo_hi, reference.fever_hi) * reference.scale[3],
    ]).max() * ti.max(1.0 + (offset * reference.inverse_base_lo), 1.0 + (offset * reference.inverse_base_hi))


@ti.func
def exact_gem_search(
    slot: ti.i32,
    option: ti.types.vector(4, ti.i32),
    stats: ti.types.vector(7, ti.i32),
    flags: GpuColorFlags,
    floor: ti.i32,
    reference,
    tl_body: ti.template(),
    tl_masks: ti.template(),
    tl_shape: ti.template(),
    seed_cm: ti.i32 = -1,
    seed_fm: ti.i32 = -1,
) -> ti.types.vector(5, ti.i32):
    """The best gem allocation over the surfaces of a combo (`option`: kernels._combo_option; the first surface wins a
    tie), skipping a surface whose bound by the genome's reference is below `floor`: a result under it cannot win."""
    result = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
    budget, base_init = option[2], option[3]
    base: ti.f32 = ti.cast(base_init + (budget * gem_weights(flags)[3]), ti.f32)
    for pool_idx in range(option[0], option[0] + option[1]):
        cur_floor = ti.max(floor, result[0] + 1)
        shape = tl_shape_vec(tl_shape, pool_idx)
        if reference_bound(reference, base, shape) >= ti.cast(cur_floor, ti.f32):
            candidate = surface_search(
                surface_context(slot, budget, stats, base_init, flags, pool_idx, shape),
                cur_floor, True, seed_cm, seed_fm, tl_body, tl_masks,
            )
            if candidate[0] > result[0]:
                result = candidate
    return result
