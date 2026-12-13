"""The stat lines of a score, on the GPU: every (surface, CM, FM, base, Perfect Points stat), and for a play with Greats
every class, Great points and body Greats in fever that give it.

A lookup hands surfaces over in fixed chunks, so a search cut short keeps the same sample on every run, whatever order the
GPU's threads wrote their rows in. Each chunk runs three packed stages, each thread of a stage one item of the stage before:
tiles and pairs in one launch (_find_pairs), whose base values the host weighs against the search's budget before the rows.

  tiles  8 x 8 (CM, FM) blocks whose best corner reaches the score under the ceiling, at an FT + FF the surface has
  pairs  the (CM, FM) of those likewise, as entries of up to 16 base values
  rows   a thread per base value: each Perfect Points stat of it and each per-pattern (held, body, h_1, P_0, P_1) class
         signature in float32, unpacking raw classes only on float32 hits to test the game's float64; a play's narrow
         signatures with few body Greats run in a pass of their own, each to the few stats its deficit leaves (_narrow_rows)

The float32 test never waits for float64: a value float32 cannot floor keeps both floors and a Great's floors are left to the
exact test. A SIMD group runs as long as its slowest thread, so a rare slow path in a common test costs every lane of the group.
The exact test is inline for the same reason a list of what to test costs more: threads queue for its one atomic counter (320 ns a
candidate on the M4 against 2 ns to test one), and a row is a thirtieth of the candidates.

Cost: O(U (B + J b + p J + b' (log s + s' o s_b + s_n g (log A + a o)) + h r)) where s_b, s_n are the per-head-pattern
collapsed signature counts (O(H) for listed 3-head-Great triples instead of Theta(H^2) raw classes), B = 441 tiles, b tiles
left, p pairs left, J vertices, b' base values, s stats of a residue of which s' give a sum the surface has, o <= 3 Great
points, g <= 5 body-fever counts, a of the A = 161 stats in range, h head notes and r candidates.
"""

from dataclasses import dataclass

import numpy as np

from gear_optimizer.gpu.runtime import init_taichi, register_reset_hook, ti
from gear_optimizer.gpu.scoring import FLOAT32_ERROR, float64_bits, float64_floor, float64_of, float64_product, float64_words, shape_value
from gear_optimizer.rules import MAX_STAT

from .greats import CLASS_COLUMNS, build_pattern_sigs, radix_sort_pairs

_AXIS = MAX_STAT + 1
_TILE = 8
_BLOCKS = (_AXIS + _TILE - 1) // _TILE
_TILES = _BLOCKS * _BLOCKS
_HEAD = 100
_MASK_WORDS = 4
_SUM_WORDS = 12
_MAX_VERTICES = 64
_POINTS = 1024  # over every Perfect Points value: the curve ends at 485
MAX_CLASSES = 1 << 13
_MAX_SIGS = 1 << 18
_MAX_SIG_CLS = 1 << 21
_SIG_MARGIN = 1.0e-5
CHUNK_SURFACES = 512
_MAX_TILES = CHUNK_SURFACES * _TILES
_MAX_PAIRS = 1 << 23
_BASE_BITS = 4
_ENTRY_BASES = 1 << _BASE_BITS
_CLASSES_PER_BASE = 16  # classes of a play that cost as much as its base value's other tests
MAX_ROWS = 1 << 22
_MARGIN = 2.0e-6  # Relative, over float32's order of a bound; rows past the ceiling by this much have no loadout.
_FLOOR_LOW, _FLOOR_HIGH = 1.0 - FLOAT32_ERROR, 1.0 + FLOAT32_ERROR
# Over any line, base - Great is under base / 3 + this: Great points are 2/3 of the elements + 150, and Perfect Points at
# most 485.
_GREAT_GAP = 185.0
_SPAN_EDGE = 1.0e-3
_HEAD_FLOAT_POINTS = 4
_SPANNED_EDGE = 0.02  # Over float32's order of a class's head span; `lookup._named_set` confirms each point of it.
# What _narrow_rows widens a deficit's drop range by, over float32's order of _fevered's arithmetic: a share each way, then 2 points.
_DROP_LOW, _DROP_HIGH = 0.999, 1.001
# casual_classes sorts classes by head Greats, so by body Greats down: those with this many or fewer come last, and when they
# are this many a pass of their own tests them class by class (_narrow_rows); fewer cost that pass more than it saves.
_NARROW_BODIES = 4
_NARROW_CLASSES = 512
# Threads a GPU work group of the rows kernels: a group runs as long as its slowest thread, and their threads' work is uneven.
# On the M4's GPU, the heaviest searches of 10 gate rows (19 searches, 124 launches): 10.7 s in groups of 256 (the runtime's
# default) with an entry's base values side by side, 4.4 s in groups of 32, and in _thread's order 2.7 s at 16, 2.0 s at 32,
# 2.4 s at 64, 3.1 s at 128.
_ROWS_BLOCK = 32
_COUNTERS = 4
_LIVE, _PAIRS, _BASES, _ROWS = range(_COUNTERS)
_ONE_BITS = (0, 0x3FF00000)  # 1.0 as float64 words
READ_COLUMNS = 6

_Search = ti.types.struct(
    score=ti.i32,
    wanted=ti.f32,
    vertices=ti.i32,
    greats=ti.i32,
    power=ti.i32,
    head_len=ti.i32,
    body_total=ti.i32,
    single_color=ti.i32,
    class_count=ti.i32,
    narrow_from=ti.i32,
    term_low=ti.f32,
    term_high=ti.f32,
)
_Vec2i = ti.types.vector(2, ti.i32)
_Vec2f = ti.types.vector(2, ti.f32)
_Vec2u = ti.types.vector(2, ti.u32)
_Vec3i = ti.types.vector(3, ti.i32)
_Vec4i = ti.types.vector(4, ti.i32)
_Vec7i = ti.types.vector(7, ti.i32)
_I32_ARRAY = ti.types.ndarray(dtype=ti.i32)

# Name: (type, shape), or (type, shape, vector size). Shapes are baked into the compiled kernels, as in gpu.fields.
_FIELDS = {
    # The song.
    "combo": (ti.f32, _AXIS),
    "fever": (ti.f32, _AXIS),
    "combo_bits": (ti.u32, _AXIS, 2),
    "fever_bits": (ti.u32, _AXIS, 2),
    "ramp": (ti.f32, (_AXIS, _HEAD)),
    "ramp_bits": (ti.u32, (_AXIS, _HEAD), 2),
    "vertex_values": (ti.f32, _MAX_VERTICES),
    "vertex_prices": (ti.f32, _MAX_VERTICES, 2),
    "points": (ti.i32, _AXIS),
    "stats_under": (ti.i32, _POINTS + 1),  # per points value, how many stats give fewer: the points never fall along the stats
    "stat_terms": (ti.i32, _AXIS),  # 5 x stat - 2 x its points, sorted within each residue of it mod 5
    "stats_by_term": (ti.i32, _AXIS),
    "residue_start": (ti.i32, 6),
    # A chunk of surfaces.
    "surface_id": (ti.i32, CHUNK_SURFACES),
    "shape_terms": (ti.f32, CHUNK_SURFACES, 4),
    "head_terms": (ti.f32, CHUNK_SURFACES, 4),
    "head_words": (ti.u32, CHUNK_SURFACES, _MASK_WORDS),
    "body_fever": (ti.i32, CHUNK_SURFACES),
    "sum_bits": (ti.u32, (CHUNK_SURFACES, _SUM_WORDS)),
    "sum_span": (ti.i32, CHUNK_SURFACES, 2),
    "relief": (ti.f32, (CHUNK_SURFACES, _MAX_VERTICES)),
    # A play.
    "classes": (ti.i32, MAX_CLASSES, CLASS_COLUMNS),
    "sig_span": (ti.i32, CHUNK_SURFACES, 4),  # per chunk surface: (broad_start, broad_end, narrow_start, narrow_end)
    "sig_meta": (ti.i32, _MAX_SIGS, 4),  # (held, body, cls_start, cls_end)
    "sig_head": (ti.i32, _MAX_SIGS, 4),  # listed: (h0, h1, P0, P1); spanned: (-1, 0, fewest, most)
    "sig_cls": (ti.i32, _MAX_SIG_CLS),  # raw class indices grouped by signature
    # The lists.
    "counters": (ti.i32, _COUNTERS),
    "live": (ti.i32, _MAX_TILES),
    "pairs": (ti.i32, _MAX_PAIRS, 2),  # ((span - 1) << 25 | surface << 16 | CM << 8 | FM, first base)
    "rows": (ti.i32, MAX_ROWS, 4),  # (surface, (stat + 1) << 16 | CM << 8 | FM, (great << 16) | base, klass)
}


class _Tables:
    """The fields of _FIELDS, by name."""


tables = _Tables()


def _allocate() -> None:
    for name, (dtype, shape, *vector) in _FIELDS.items():
        field = ti.Vector.field(vector[0], dtype=dtype, shape=shape) if vector else ti.field(dtype=dtype, shape=shape)
        setattr(tables, name, field)


@ti.func
def _floored(base: ti.i32, value: ti.f32, bits: _Vec2u, more: ti.f32, more_bits: _Vec2u) -> ti.i32:
    """floor(base x value x more) in the game's float64 and order; more is 1 for floor(base x value)."""
    rough: ti.f32 = ti.cast(base, ti.f32) * value * more
    whole: ti.f32 = ti.floor(rough)
    out = ti.cast(whole, ti.i32)
    if ti.abs(rough - whole - 0.5) >= 0.5 - (rough * FLOAT32_ERROR):
        exact = float64_product(float64_of(base), float64_bits(bits))
        out = float64_floor(float64_product(exact, float64_bits(more_bits)))
    return out


@ti.func
def _ceiling(u: ti.i32, cm: ti.i32, fm: ti.i32, floor: ti.f32, vertices: ti.i32) -> ti.f32:
    """The lowest vertex bound on surface u's base value at this CM and FM, or the first under floor."""
    best: ti.f32 = 1.0e18
    j = 0
    while j < vertices:
        prices = tables.vertex_prices[j]
        bound: ti.f32 = tables.vertex_values[j] - prices[0] * ti.cast(cm, ti.f32) - prices[1] * ti.cast(fm, ti.f32) + tables.relief[u, j]
        if bound < best:
            best = bound
            if best < floor:
                break
        j += 1
    return best


@ti.func
def _sum_in_span(u: ti.i32, low: ti.f32, high: ti.f32) -> ti.i32:
    """Whether surface u has an FT + FF in low..high."""
    first: ti.i32 = ti.max(ti.cast(ti.ceil(low), ti.i32), 0)
    last: ti.i32 = ti.min(ti.cast(ti.floor(high), ti.i32), 2 * MAX_STAT)
    hit = 0
    if last >= first:
        word = first >> 5
        while word <= (last >> 5):
            value: ti.u32 = tables.sum_bits[u, word]
            if word == first >> 5:
                value &= ~((ti.u32(1) << ti.cast(first & 31, ti.u32)) - ti.u32(1))
            if word == last >> 5 and (last & 31) < 31:
                value &= (ti.u32(1) << ti.cast((last & 31) + 1, ti.u32)) - ti.u32(1)
            if value != ti.u32(0):
                hit = 1
                break
            word += 1
    return hit


@ti.func
def _highest_base(q: _Search, bound: ti.f32, shape: ti.f32, combo: ti.f32, fever: ti.f32) -> ti.f32:
    """Over any base value of a play at this pair: each Great loses at most its base less Great points, a third of the base."""
    loses: ti.f32 = ti.cast(q.greats, ti.f32) * combo * fever * (bound / 3.0 + _GREAT_GAP)
    return ti.min(bound, (q.wanted + loses) / shape + 1.0) * (1.0 + _MARGIN)


@ti.kernel
def _find_pairs(offset: ti.i32, surfaces: ti.i32, q: _Search, terms: ti.types.ndarray(), bits: ti.types.ndarray(), counts: ti.types.ndarray(), relief: ti.types.ndarray()) -> _Vec2i:
    """A chunk of `surfaces` surfaces from surface `offset` on, in one launch: its tables, its live tiles, and their pairs as
    entries of base values; returns how many entries and base values. Its lists start anew, and the rows of the chunks before
    it stay. Per surface: terms (shape, head), bits (head mask, FT + FF sums), counts (body fever, lowest and highest FT + FF)
    and relief at each vertex."""
    tables.counters[_LIVE] = 0
    tables.counters[_PAIRS] = 0
    tables.counters[_BASES] = 0
    for i in range(surfaces):
        tables.surface_id[i] = offset + i
        tables.body_fever[i] = counts[i, 0]
        tables.sum_span[i] = ti.Vector([counts[i, 1], counts[i, 2]])
        tables.shape_terms[i] = ti.Vector([terms[i, 0], terms[i, 1], terms[i, 2], terms[i, 3]])
        tables.head_terms[i] = ti.Vector([terms[i, 4], terms[i, 5], terms[i, 6], terms[i, 7]])
        tables.head_words[i] = ti.Vector([bits[i, 0], bits[i, 1], bits[i, 2], bits[i, 3]])
        for j in range(_SUM_WORDS):
            tables.sum_bits[i, j] = bits[i, _MASK_WORDS + j]
        for j in range(q.vertices):
            tables.relief[i, j] = relief[i, j]
    for i in range(surfaces * _TILES):
        u = i // _TILES
        tile = i % _TILES
        cm_low = (tile // _BLOCKS) * _TILE
        fm_low = (tile % _BLOCKS) * _TILE
        cm_top = ti.min(cm_low + _TILE - 1, MAX_STAT)
        fm_top = ti.min(fm_low + _TILE - 1, MAX_STAT)
        lowest: ti.f32 = q.wanted * (1.0 - _MARGIN) / shape_value(tables.shape_terms[u], tables.combo[cm_top], tables.fever[fm_top])
        bound: ti.f32 = _ceiling(u, cm_low, fm_low, lowest, q.vertices)
        keep = bound >= lowest
        if keep and q.power >= 0:
            rest_low: ti.f32 = ti.cast(q.power - 5 * (cm_top + fm_top), ti.f32)
            rest_high: ti.f32 = ti.cast(q.power - 5 * (cm_low + fm_low), ti.f32)
            low: ti.f32 = (rest_low - 2.0 * bound - q.term_high) / 5.0 - _SPAN_EDGE
            keep = _sum_in_span(u, low, (rest_high - 2.0 * lowest - q.term_low) / 5.0 + _SPAN_EDGE) != 0
        if keep:
            slot = ti.atomic_add(tables.counters[_LIVE], 1)
            tables.live[slot] = i
    for i in range(tables.counters[_LIVE] * _TILE * _TILE):
        at = tables.live[i >> 6]
        u = at // _TILES
        tile = at % _TILES
        cm = (tile // _BLOCKS) * _TILE + ((i >> 3) & 7)
        fm = (tile % _BLOCKS) * _TILE + (i & 7)
        if cm <= MAX_STAT and fm <= MAX_STAT:
            combo: ti.f32 = tables.combo[cm]
            fever: ti.f32 = tables.fever[fm]
            shape: ti.f32 = shape_value(tables.shape_terms[u], combo, fever)
            floor: ti.f32 = q.wanted * (1.0 - _MARGIN) / shape
            bound: ti.f32 = _ceiling(u, cm, fm, floor, q.vertices)
            keep = bound >= floor
            highest: ti.f32 = _highest_base(q, bound, shape, combo, fever)
            if keep and q.power >= 0:
                rest: ti.f32 = ti.cast(q.power - 5 * (cm + fm), ti.f32)
                low: ti.f32 = (rest - 2.0 * highest - q.term_high) / 5.0 - _SPAN_EDGE
                keep = _sum_in_span(u, low, (rest - 2.0 * floor - q.term_low) / 5.0 + _SPAN_EDGE) != 0
            if keep:
                first: ti.i32 = ti.cast(ti.ceil(floor), ti.i32)
                last: ti.i32 = ti.cast(highest, ti.i32)
                bases: ti.i32 = last - first + 1
                if bases > 0:
                    ti.atomic_add(tables.counters[_BASES], bases)
                    entries: ti.i32 = (bases + _ENTRY_BASES - 1) >> _BASE_BITS
                    slot = ti.atomic_add(tables.counters[_PAIRS], entries)
                    if slot + entries <= _MAX_PAIRS:
                        packed: ti.i32 = (u << 16) | (cm << 8) | fm
                        for entry in range(entries):
                            start = first + (entry << _BASE_BITS)
                            span_minus_1 = ti.min(_ENTRY_BASES - 1, last - start)
                            tables.pairs[slot + entry] = ti.Vector([(span_minus_1 << 25) | packed, start])
    return ti.Vector([tables.counters[_PAIRS], tables.counters[_BASES]])


@ti.func
def _note_value(base: ti.i32, cm: ti.i32, note: ti.i32, fm: ti.i32, in_fever: ti.i32) -> ti.i32:
    more: ti.f32 = 1.0
    more_bits = ti.Vector(_ONE_BITS, dt=ti.u32)
    if in_fever != 0:
        more = tables.fever[fm]
        more_bits = tables.fever_bits[fm]
    return _floored(base, tables.ramp[cm, note], tables.ramp_bits[cm, note], more, more_bits)


@ti.func
def _in_fever(u: ti.i32, note: ti.i32) -> ti.i32:
    return ti.cast((tables.head_words[u][note >> 5] >> ti.cast(note & 31, ti.u32)) & ti.u32(1), ti.i32)


@ti.func
def _keeps(pair: _Vec3i, base: ti.i32, klass: ti.i32, great: ti.i32, need: ti.i32) -> ti.i32:
    """Whether a class and its body Greats in fever lose exactly a line's deficit, the head's listed notes exact to the point; a
    class that holds only their span has it float32, with an edge."""
    u, cm, fm = pair[0], pair[1], pair[2]
    spec = tables.classes[klass >> 16]
    fevered: ti.i32 = klass & 65535
    held: ti.i32 = spec[0]
    combo: ti.f32 = tables.combo[cm]
    one = ti.Vector(_ONE_BITS, dt=ti.u32)
    lost_normal: ti.i32 = _floored(base, combo, tables.combo_bits[cm], 1.0, one) - _floored(great, combo, tables.combo_bits[cm], 1.0, one)
    full: ti.i32 = _floored(base, combo, tables.combo_bits[cm], tables.fever[fm], tables.fever_bits[fm])
    gap: ti.i32 = full - _floored(great, combo, tables.combo_bits[cm], tables.fever[fm], tables.fever_bits[fm]) - lost_normal
    rest: ti.i32 = need - spec[1] * lost_normal - fevered * gap
    keep = 0
    if gap > 0 or fevered == 0:
        if held > 0 and spec[4] < 0:
            drop: ti.f32 = ti.cast(base - great, ti.f32)
            step: ti.f32 = (combo - 1.0) * 0.01 * drop
            whole: ti.f32 = drop * ti.cast(held, ti.f32) - ti.cast(held, ti.f32)
            low: ti.f32 = whole + ti.cast(spec[2], ti.f32) * step - _SPANNED_EDGE
            high: ti.f32 = whole + 2.0 * ti.cast(held, ti.f32) + ti.cast(spec[3], ti.f32) * step + _SPANNED_EDGE
            keep = ti.cast(ti.cast(rest, ti.f32) >= low and ti.cast(rest, ti.f32) <= high, ti.i32)
        else:
            for place in range(held):
                note = spec[4 + place]
                in_fever = _in_fever(u, note)
                rest -= _note_value(base, cm, note, fm, in_fever) - _note_value(great, cm, note, fm, in_fever)
            keep = ti.cast(rest == 0, ti.i32)
    return keep


@ti.func
def _clean_score(q: _Search, pair: _Vec3i, base: ti.i32) -> ti.i32:
    """A line's score with no Greats, in the game's float64."""
    u, cm, fm = pair[0], pair[1], pair[2]
    combo: ti.f32 = tables.combo[cm]
    bf: ti.i32 = tables.body_fever[u]
    normal: ti.i32 = _floored(base, combo, tables.combo_bits[cm], 1.0, ti.Vector(_ONE_BITS, dt=ti.u32))
    full: ti.i32 = _floored(base, combo, tables.combo_bits[cm], tables.fever[fm], tables.fever_bits[fm])
    clean: ti.i32 = bf * full + (q.body_total - bf) * normal
    for note in range(q.head_len):
        clean += _note_value(base, cm, note, fm, _in_fever(u, note))
    return clean


@ti.func
def _row(pair: _Vec3i, base: ti.i32, klass: ti.i32, great: ti.i32, stat: ti.i32):
    slot = ti.atomic_add(tables.counters[_ROWS], 1)
    if slot < MAX_ROWS:
        tables.rows[slot] = ti.Vector([
            tables.surface_id[pair[0]],
            ((stat + 1) << 16) | (pair[1] << 8) | pair[2],
            (great << 16) | base,
            klass,
        ])


@ti.func
def _great_points(elements: ti.i32, single_color: ti.i32, option: ti.i32) -> ti.i32:
    """A Great's points at these elements, 4/3 of the primary and 2/3 of the secondary floored: three cases of how the
    elements part, 2 x primary + secondary. On a one-color song 3 divides them, and 0 points means no such line."""
    value: ti.i32 = (2 * elements - option - (2 * ((elements - 2 * option) % 3)) % 3) // 3 + 150
    if single_color != 0:
        value = 0
        if elements % 3 == 0 and option == 0:
            value = 2 * elements // 3 + 150
    return value


@ti.func
def _sig_head_loss_span(meta: _Vec4i, head: _Vec4i, drop: ti.f32, multipliers: _Vec2f) -> _Vec2f:
    """Float32 head-loss span of a signature at drop; listed signatures widen by _SIG_MARGIN to bound float32 reassociation."""
    step: ti.f32 = (multipliers[0] - 1.0) * 0.01 * drop
    fewest: ti.f32 = 0.0
    most: ti.f32 = 0.0
    if head[0] < 0:
        base_loss: ti.f32 = drop * ti.cast(meta[0], ti.f32)
        fewest = base_loss + ti.cast(head[2], ti.f32) * step
        most = base_loss + ti.cast(head[3], ti.f32) * step
    else:
        normal: ti.f32 = drop * ti.cast(head[0], ti.f32) + ti.cast(head[2], ti.f32) * step
        fevered: ti.f32 = (drop * ti.cast(head[1], ti.f32) + ti.cast(head[3], ti.f32) * step) * multipliers[1]
        total: ti.f32 = normal + fevered
        fewest = total * (1.0 - _SIG_MARGIN)
        most = total * (1.0 + _SIG_MARGIN)
    return ti.Vector([fewest, most])


@ti.func
def _first_past(values: ti.template(), first: ti.i32, last: ti.i32, bound: ti.i32, strict: ti.i32) -> ti.i32:
    """The first index of first..last whose value is at least bound, or over it when strict; the values do not fall there."""
    while first < last:
        middle = (first + last) >> 1
        if values[middle] < bound or (strict != 0 and values[middle] == bound):
            first = middle + 1
        else:
            last = middle
    return first


@ti.func
def _narrow_rows(q: _Search, pair: _Vec3i, base: ti.i32, need: _Vec2i, multipliers: _Vec2f):
    """The rows of a base value's narrow-class signatures (sig_span[u][2:4]), signature by signature and count of body Greats
    in fever; raw classes inside a signature are unpacked only when float32 filtering passes, then tested exact in _keeps."""
    u = pair[0]
    combo, fever = multipliers[0], multipliers[1]
    bf: ti.i32 = tables.body_fever[u]
    outside: ti.i32 = q.body_total - bf
    rest: ti.i32 = q.power - 5 * (pair[1] + pair[2]) - 2 * base
    residue: ti.i32 = (2 * base - q.power) % 5
    span = tables.sum_span[u]
    low, high = need[0], need[1]
    clean: ti.i32 = -1
    sig_range = tables.sig_span[u]
    for s in range(sig_range[2], sig_range[3]):
        meta = tables.sig_meta[s]
        head = tables.sig_head[s]
        bodies = meta[1]
        rate = _sig_head_loss_span(meta, head, 1.0, multipliers)
        spare: ti.f32 = ti.cast(meta[0] + 2 * bodies, ti.f32) + 1.0
        body_rate: ti.f32 = ti.cast(bodies, ti.f32) * combo
        f = ti.max(0, bodies - outside)
        while f <= ti.min(bodies, bf):
            fevered_rate: ti.f32 = ti.cast(f, ti.f32) * combo * (fever - 1.0)
            lowest: ti.f32 = (ti.cast(low, ti.f32) - spare) / (rate[1] + body_rate + fevered_rate)
            highest: ti.f32 = (ti.cast(high, ti.f32) + spare) / (rate[0] + body_rate + fevered_rate)
            great_low: ti.i32 = base - ti.cast(ti.floor(highest * _DROP_HIGH), ti.i32) - 2
            great_high: ti.i32 = base - ti.cast(ti.ceil(ti.max(lowest, 0.0) * _DROP_LOW), ti.i32) + 2
            # A Great's points are 2/3 of the elements + 150, within a point, so the elements lie within 3/2 of that.
            first = tables.stats_under[ti.min(ti.max(base - (3 * (great_high - 147)) // 2 - 2, 0), _POINTS)]
            for stat in range(first, tables.stats_under[ti.min(ti.max(base - (3 * (great_low - 150)) // 2 + 3, 0), _POINTS)]):
                total: ti.i32 = (rest - (5 * stat - 2 * tables.points[stat])) // 5
                elements: ti.i32 = base - tables.points[stat]
                if (2 * tables.points[stat]) % 5 == residue and span[0] <= total and total <= span[1] and elements > 0:
                    if ((tables.sum_bits[u, total >> 5] >> ti.cast(total & 31, ti.u32)) & ti.u32(1)) != ti.u32(0):
                        previous = -1
                        for option in range(3):
                            great = _great_points(elements, q.single_color, option)
                            if great != previous and great != 0 and great < base:
                                previous = great
                                if great_low <= great and great <= great_high:
                                    fevered = _fevered(q, pair, meta, head, ti.Vector([base, great]), ti.Vector([low, high]), multipliers)
                                    if fevered[0] <= f and f <= fevered[1] and clean < 0:
                                        clean = _clean_score(q, pair, base)
                                        low, high = clean - q.score, clean - q.score
                                        fevered = _fevered(q, pair, meta, head, ti.Vector([base, great]), ti.Vector([low, high]), multipliers)
                                    if fevered[0] <= f and f <= fevered[1] and low > 0:
                                        for m in range(meta[2], meta[3]):
                                            k = tables.sig_cls[m]
                                            if _keeps(pair, base, (k << 16) | f, great, low) != 0:
                                                _row(pair, base, (k << 16) | f, great, stat)
            f += 1


@ti.func
def _class_rows(q: _Search, pair: _Vec3i, line: _Vec4i, need: _Vec2i, multipliers: _Vec2f) -> ti.i32:
    """The rows of a line's broad-class signatures (sig_span[u][0:2]): float32 range per signature, unpacking raw classes only
    on hits to test exact deficit in _keeps. line: (base, Great points, stat, its clean score or -1). Returns the clean score."""
    base, great, stat, clean = line[0], line[1], line[2], line[3]
    low, high = need[0], need[1]
    if clean >= 0:
        low, high = clean - q.score, clean - q.score
    sig_range = tables.sig_span[pair[0]]
    for s in range(sig_range[0], sig_range[1]):
        meta = tables.sig_meta[s]
        head = tables.sig_head[s]
        fevered = _fevered(q, pair, meta, head, ti.Vector([base, great]), ti.Vector([low, high]), multipliers)
        if fevered[0] <= fevered[1] and clean < 0:
            clean = _clean_score(q, pair, base)
            low, high = clean - q.score, clean - q.score
            fevered = _fevered(q, pair, meta, head, ti.Vector([base, great]), ti.Vector([low, high]), multipliers)
        f = fevered[0]
        while f <= fevered[1]:
            if low > 0:
                for m in range(meta[2], meta[3]):
                    k = tables.sig_cls[m]
                    if _keeps(pair, base, (k << 16) | f, great, low) != 0:
                        _row(pair, base, (k << 16) | f, great, stat)
            f += 1
    return clean


@ti.func
def _fevered(q: _Search, pair: _Vec3i, meta: _Vec4i, head: _Vec4i, line: _Vec2i, need: _Vec2i, multipliers: _Vec2f) -> _Vec2i:
    """The fewest and most body Greats in fever a signature's float32 bounds leave at a line (base, Great points) for a deficit
    in need. A Great's floors move its loss by a point each way, in fever and out of it."""
    drop: ti.f32 = ti.cast(line[0] - line[1], ti.f32)
    lost: ti.f32 = drop * multipliers[0]
    gap: ti.f32 = lost * (multipliers[1] - 1.0)
    bf: ti.i32 = tables.body_fever[pair[0]]
    bodies: ti.i32 = meta[1]
    span = _sig_head_loss_span(meta, head, drop, multipliers)
    spare: ti.f32 = ti.cast(meta[0] + 2 * bodies, ti.f32) + 1.0
    body_lost: ti.f32 = ti.cast(bodies, ti.f32) * lost
    fevered: ti.i32 = ti.max(ti.cast(ti.ceil((ti.cast(need[0], ti.f32) - span[1] - spare - body_lost) / gap), ti.i32), ti.max(0, bodies - (q.body_total - bf)))
    last: ti.i32 = ti.min(ti.cast(ti.floor((ti.cast(need[1], ti.f32) - span[0] + spare - body_lost) / gap), ti.i32), ti.min(bodies, bf))
    return ti.Vector([fevered, last])


@ti.func
def _stat_range(residue: ti.i32, low: ti.i32, high: ti.i32) -> _Vec2i:
    """The stats of a residue whose term lies in low..high: where they start and end in stats_by_term."""
    end: ti.i32 = tables.residue_start[residue + 1]
    first = _first_past(tables.stat_terms, tables.residue_start[residue], end, low, 0)
    return ti.Vector([first, _first_past(tables.stat_terms, first, end, high, 1)])


@ti.func
def _stat_rows(q: _Search, pair: _Vec3i, base: ti.i32, need: _Vec2i, multipliers: _Vec2f):
    """A base value's Perfect Points stats: Gear Power ties each to an FT + FF, and the surface must have it. A clean play's
    clean score is summed once, for the first that needs it; a play with Greats tests its classes with many body Greats there
    (_class_rows), and _find_narrow_rows the rest."""
    u = pair[0]
    rest: ti.i32 = q.power - 5 * (pair[1] + pair[2]) - 2 * base
    span = tables.sum_span[u]
    stats = _stat_range((2 * base - q.power) % 5, rest - 5 * span[1], rest - 5 * span[0])
    clean: ti.i32 = -1
    for at in range(stats[0], stats[1]):
        total: ti.i32 = (rest - tables.stat_terms[at]) // 5
        if ((tables.sum_bits[u, total >> 5] >> ti.cast(total & 31, ti.u32)) & ti.u32(1)) != ti.u32(0):
            stat = tables.stats_by_term[at]
            elements: ti.i32 = base - tables.points[stat]
            if q.greats == 0:
                if clean < 0:
                    clean = _clean_score(q, pair, base)
                # The base includes twice the primary stat plus the secondary, three times one stat on a single color.
                if clean == q.score and elements >= 0 and (q.single_color == 0 or elements % 3 == 0):
                    _row(pair, base, 0, 0, stat)
            elif elements > 0 and q.narrow_from > 0:
                previous = -1
                for option in range(3):
                    great = _great_points(elements, q.single_color, option)
                    if great != previous and great != 0 and great < base:
                        previous = great
                        clean = _class_rows(q, pair, ti.Vector([base, great, stat, clean]), need, multipliers)


@ti.func
def _thread(q: _Search, i: ti.i32) -> _Vec7i:
    """A rows thread's base value and pair, and the deficit range its float32 bounds leave: (live, surface, CM, FM, base,
    lowest, highest). Threads take every entry's first base value, then every entry's second, and so on: the threads of a GPU
    work group then mostly all work or all idle, where an entry's 16 places side by side left most of a group waiting."""
    entries: ti.i32 = ti.min(tables.counters[_PAIRS], _MAX_PAIRS)
    entry = tables.pairs[i % entries]
    offset: ti.i32 = i // entries
    base: ti.i32 = entry[1] + offset
    span_minus_1: ti.i32 = (entry[0] >> 25) & 15
    u = (entry[0] >> 16) & 511
    cm = (entry[0] >> 8) & 255
    fm = entry[0] & 255
    combo: ti.f32 = tables.combo[cm]
    fever: ti.f32 = tables.fever[fm]
    bf: ti.i32 = tables.body_fever[u]
    rough: ti.f32 = ti.cast(base, ti.f32) * combo
    rough_fever: ti.f32 = rough * fever
    body_low: ti.i32 = bf * ti.cast(rough_fever * _FLOOR_LOW, ti.i32) + (q.body_total - bf) * ti.cast(rough * _FLOOR_LOW, ti.i32)
    body_high: ti.i32 = bf * ti.cast(rough_fever * _FLOOR_HIGH, ti.i32) + (q.body_total - bf) * ti.cast(rough * _FLOOR_HIGH, ti.i32)
    # A head's floors lie within head_len of base x its shape.
    head: ti.i32 = ti.cast(ti.cast(base, ti.f32) * shape_value(tables.head_terms[u], combo, fever), ti.i32)
    need_high: ti.i32 = body_high + head - q.score + _HEAD_FLOAT_POINTS
    need_low: ti.i32 = body_low + head - q.score - q.head_len - _HEAD_FLOAT_POINTS
    live = (
        offset <= span_minus_1
        and tables.counters[_ROWS] <= MAX_ROWS
        and need_high >= 0
        and (q.greats > 0 or need_low <= 0)
    )
    return ti.Vector([ti.cast(live, ti.i32), u, cm, fm, base, need_low, need_high])


@ti.func
def _find_rows_pass(q: _Search):
    ti.loop_config(block_dim=_ROWS_BLOCK)
    for i in range(ti.min(tables.counters[_PAIRS], _MAX_PAIRS) * _ENTRY_BASES):
        t = _thread(q, i)
        if t[0] != 0:
            pair = ti.Vector([t[1], t[2], t[3]])
            if q.power < 0:
                if _clean_score(q, pair, t[4]) == q.score:
                    _row(pair, t[4], 0, 0, -1)
            else:
                _stat_rows(q, pair, t[4], ti.Vector([t[5], t[6]]), ti.Vector([tables.combo[t[2]], tables.fever[t[3]]]))


@ti.kernel
def _find_rows(q: _Search) -> ti.i32:
    """The rows of a chunk's pairs, a thread per base value of their entries; returns the rows of the search so far."""
    _find_rows_pass(q)
    return tables.counters[_ROWS]


@ti.kernel
def _find_rows_no_sync(q: _Search):
    _find_rows_pass(q)


@ti.kernel
def _find_narrow_rows(q: _Search) -> ti.i32:
    """_find_rows for a play's classes with few body Greats, a kernel of its own so that the common one keeps its registers
    (the two as loops of one kernel do not compile for Vulkan: Taichi 1.7.4, 'Value does not yet exist')."""
    ti.loop_config(block_dim=_ROWS_BLOCK)
    for i in range(ti.min(tables.counters[_PAIRS], _MAX_PAIRS) * _ENTRY_BASES):
        t = _thread(q, i)
        if t[0] != 0 and q.power >= 0:
            _narrow_rows(q, ti.Vector([t[1], t[2], t[3]]), t[4], ti.Vector([t[5], t[6]]), ti.Vector([tables.combo[t[2]], tables.fever[t[3]]]))
    return tables.counters[_ROWS]


@ti.kernel
def _forget_rows():
    tables.counters[_ROWS] = 0


@ti.kernel
def _read_rows(count: ti.i32, out: _I32_ARRAY):
    for i in range(count):
        row = tables.rows[i]
        out[i, 0] = row[0]
        out[i, 1] = row[1] & 65535
        out[i, 2] = row[2] & 65535
        out[i, 3] = row[3]
        out[i, 4] = (row[2] >> 16) & 32767
        out[i, 5] = (row[1] >> 16) - 1


@ti.kernel
def _load_classes(count: ti.i32, values: _I32_ARRAY):
    for i in range(count):
        for j in ti.static(range(CLASS_COLUMNS)):
            tables.classes[i][j] = values[i, j]


@ti.kernel
def _load_sigs(n_surf: ti.i32, n_sigs: ti.i32, n_cls: ti.i32, spans: _I32_ARRAY, meta: _I32_ARRAY, head: _I32_ARRAY, cls_ids: _I32_ARRAY):
    for i in range(n_surf):
        tables.sig_span[i] = ti.Vector([spans[i, 0], spans[i, 1], spans[i, 2], spans[i, 3]])
    for i in range(n_sigs):
        tables.sig_meta[i] = ti.Vector([meta[i, 0], meta[i, 1], meta[i, 2], meta[i, 3]])
        tables.sig_head[i] = ti.Vector([head[i, 0], head[i, 1], head[i, 2], head[i, 3]])
    for i in range(n_cls):
        tables.sig_cls[i] = cls_ids[i]


@dataclass(frozen=True, slots=True, eq=False)
class SongTables:
    """What a song's searches read: its multipliers and vertices."""

    combo: np.ndarray
    ramp: np.ndarray
    fever: np.ndarray
    points: np.ndarray
    vertex_values: np.ndarray
    vertex_prices: np.ndarray  # CM and FM
    head_len: int
    body_total: int
    single_color: bool


@dataclass(frozen=True, slots=True, eq=False)
class SurfaceTables:
    """The surfaces a search walks, in that order: a row names a surface by its place."""

    words: np.ndarray  # per surface its head mask
    head_terms: np.ndarray
    shape_terms: np.ndarray
    body_fever: np.ndarray
    sums: np.ndarray  # per surface, FT + FF as 32-bit words of bits
    relief: np.ndarray
    terms: np.ndarray
    bits: np.ndarray
    counts: np.ndarray
    pattern_words: np.ndarray  # unique head masks indexed by pattern_id
    pattern_id: np.ndarray  # per surface its head pattern index


def _sum_spans(bits: np.ndarray) -> np.ndarray:
    """Per surface the lowest and highest FT + FF of its bits."""
    if bits.shape[0] == 0:
        return np.empty((0, 2), dtype=np.int32)
    unpacked = np.unpackbits(bits.view(np.uint8), axis=1, bitorder="little").astype(bool)
    last = unpacked.shape[1] - 1 - unpacked[:, ::-1].argmax(axis=1)
    return np.column_stack((unpacked.argmax(axis=1), last)).astype(np.int32)


def surface_tables(patterns: tuple[np.ndarray, np.ndarray], surfaces: tuple[np.ndarray, np.ndarray], sums: np.ndarray, relief: np.ndarray, body_total: int) -> SurfaceTables:
    """The tables of arrays by surface, in their order. patterns: (words, coeffs) per head pattern; surfaces: (pattern, body fever)."""
    words, coeffs = patterns
    pattern, bodies = surfaces
    picked = coeffs[pattern].astype(np.float64)
    ramp_fever, ramp_normal = picked[:, 3] * 0.01, picked[:, 2] * 0.01
    head = np.column_stack(
        (ramp_fever, ramp_normal, picked[:, 1] - ramp_fever, picked[:, 0] - ramp_normal)
    ).astype(np.float32)
    shape = head.copy()
    shape[:, 0] += bodies
    shape[:, 1] += body_total - bodies
    head_words = np.ascontiguousarray(words[pattern, :_MASK_WORDS], dtype=np.uint32)
    sum_words = np.ascontiguousarray(sums).view(np.uint32).reshape(pattern.shape[0], _SUM_WORDS)
    body_i32 = np.ascontiguousarray(bodies, dtype=np.int32)
    relief_f32 = np.ascontiguousarray(relief, dtype=np.float32)
    pattern_words = np.ascontiguousarray(words[:, :_MASK_WORDS], dtype=np.uint32)
    pattern_id = np.ascontiguousarray(pattern, dtype=np.int32)
    return SurfaceTables(
        head_words,
        head,
        shape,
        body_i32,
        sum_words,
        relief_f32,
        np.ascontiguousarray(np.hstack((shape, head)), dtype=np.float32),
        np.ascontiguousarray(np.hstack((head_words, sum_words)), dtype=np.uint32),
        np.ascontiguousarray(np.column_stack((body_i32, _sum_spans(sum_words))), dtype=np.int32),
        pattern_words,
        pattern_id,
    )


def _stats_by_term(points: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The stats by residue of 2 x their points mod 5, each residue by term: 5 x stat - 2 x points, what Gear Power holds."""
    terms = 5 * np.arange(points.shape[0]) - 2 * points
    residues = (2 * points) % 5
    order = np.lexsort((terms, residues))
    return order.astype(np.int32), terms[order].astype(np.int32), np.searchsorted(residues[order], np.arange(6)).astype(np.int32)


_ready = False
_loaded_song = None


def _clear_gpu_lines_state() -> None:
    global _ready, _loaded_song
    _ready = False
    _loaded_song = None


register_reset_hook(_clear_gpu_lines_state)


def _start() -> None:
    """The fields, once per process; on macOS on the main thread, as gpu.runtime asks."""
    global _ready
    if not _ready:
        init_taichi()
        _allocate()
        _ready = True


def _load_song(song: SongTables) -> None:
    global _loaded_song
    if song is _loaded_song:
        return
    vertices, most = song.vertex_values.shape[0], int(song.points.max())
    if vertices > _MAX_VERTICES or most >= _POINTS:
        raise ValueError(f"reverse lookup: {vertices} vertices and Perfect Points up to {most}, the GPU tables hold {_MAX_VERTICES} and under {_POINTS}")
    by_term, terms, starts = _stats_by_term(song.points.astype(np.int64))
    values, prices = np.zeros(_MAX_VERTICES, dtype=np.float32), np.zeros((_MAX_VERTICES, 2), dtype=np.float32)
    values[:vertices], prices[:vertices] = song.vertex_values, song.vertex_prices
    tables.combo.from_numpy(song.combo.astype(np.float32))
    tables.fever.from_numpy(song.fever.astype(np.float32))
    tables.combo_bits.from_numpy(float64_words(song.combo))
    tables.fever_bits.from_numpy(float64_words(song.fever))
    tables.ramp.from_numpy(song.ramp.astype(np.float32))
    tables.ramp_bits.from_numpy(float64_words(song.ramp))
    tables.vertex_values.from_numpy(values)
    tables.vertex_prices.from_numpy(prices)
    tables.points.from_numpy(song.points.astype(np.int32))
    tables.stats_under.from_numpy(np.searchsorted(song.points, np.arange(_POINTS + 1)).astype(np.int32))
    tables.stat_terms.from_numpy(terms)
    tables.stats_by_term.from_numpy(by_term)
    tables.residue_start.from_numpy(starts)
    _loaded_song = song


def _chunk_pairs(surfaces: SurfaceTables, first: int, last: int, search) -> tuple[int, int]:
    """_find_pairs on surfaces first..last: the chunk's pair entries and base values."""
    span = slice(first, last)
    found = _find_pairs(
        first,
        last - first,
        search,
        surfaces.terms[span],
        surfaces.bits[span],
        surfaces.counts[span],
        surfaces.relief[span],
    )
    return int(found[0]), int(found[1])


@dataclass(frozen=True, slots=True)
class LineQuery:
    score: int
    power: int  # Gear Power, negative when unknown
    greats: int
    classes: np.ndarray  # greats.casual_classes, empty for a clean play
    bases: int  # the base values of (surface, CM, FM) pairs the search may walk; a play's classes multiply what one counts for


def _narrow_from(classes: np.ndarray) -> int:
    """Where a play's classes with few body Greats start, when there are enough of them for a pass of their own; else past
    the last."""
    narrow_from = int(np.count_nonzero(classes[:, 1] > _NARROW_BODIES))
    return narrow_from if classes.shape[0] - narrow_from >= _NARROW_CLASSES else classes.shape[0]


def scan_order(rows: np.ndarray, threads: np.ndarray, classes: np.ndarray, points: np.ndarray) -> np.ndarray:
    """The order of line_rows' rows (threads: a key per row that orders their threads) that every later step reads: by
    thread, and in a thread as its scan of stats by Gear Power term, each stat's Great points down, then classes and body
    Greats in fever."""
    order = np.arange(rows.shape[0], dtype=np.int32)
    if classes.shape[0] == 0:
        _, order = radix_sort_pairs(threads.astype(np.uint64, copy=True), order)
        return order
    at = np.empty(points.shape[0], dtype=np.int64)
    at[_stats_by_term(points.astype(np.int64))[0]] = np.arange(points.shape[0])
    stat = rows[:, 5].astype(np.int64)
    within = (np.where(stat >= 0, at[stat], 0) << 41) | ((4095 - rows[:, 4].astype(np.int64)) << 29) | rows[:, 3].astype(np.int64)
    _, order = radix_sort_pairs(within.view(np.uint64), order)
    _, order = radix_sort_pairs(threads[order].astype(np.uint64), order)
    return order


def _chunk_sig_batches(surfaces: SurfaceTables, span: slice, classes_i32: np.ndarray, narrow_from: int, sig_cache: dict):
    """Yield (surface_spans, meta, head, cls_ids) batches fitting inside _MAX_SIGS and _MAX_SIG_CLS for one chunk."""
    uniq_pids, local_pid = np.unique(surfaces.pattern_id[span], return_inverse=True)
    missing = np.asarray([p for p in uniq_pids.tolist() if p not in sig_cache], dtype=np.int32)
    if missing.shape[0]:
        pat_spans, meta_all, head_all, cls_all = build_pattern_sigs(surfaces.pattern_words, missing, classes_i32, narrow_from)
        n_cls = classes_i32.shape[0]
        for i, pid in enumerate(missing.tolist()):
            bs, be, ne = pat_spans[i].tolist()
            sig_cache[pid] = (meta_all[bs:ne], head_all[bs:ne], cls_all[i * n_cls : (i + 1) * n_cls], be - bs)
    pids_list = uniq_pids.tolist()
    at = 0
    while at < len(pids_list):
        sig_off = cls_off = 0
        batch_meta, batch_head, batch_cls = [], [], []
        pid_spans = np.zeros((len(pids_list), 4), dtype=np.int32)
        while at < len(pids_list):
            meta_p, head_p, cls_p, n_broad = sig_cache[pids_list[at]]
            ns, nc = meta_p.shape[0], cls_p.shape[0]
            if batch_meta and (sig_off + ns > _MAX_SIGS or cls_off + nc > _MAX_SIG_CLS):
                break
            m = meta_p.copy()
            m[:, 2:4] += cls_off
            batch_meta.append(m)
            batch_head.append(head_p)
            batch_cls.append(cls_p)
            pid_spans[at] = (sig_off, sig_off + n_broad, sig_off + n_broad, sig_off + ns)
            sig_off, cls_off, at = sig_off + ns, cls_off + nc, at + 1
        yield (
            np.ascontiguousarray(pid_spans[local_pid], dtype=np.int32),
            np.ascontiguousarray(np.vstack(batch_meta), dtype=np.int32),
            np.ascontiguousarray(np.vstack(batch_head), dtype=np.int32),
            np.ascontiguousarray(np.concatenate(batch_cls), dtype=np.int32),
        )


def line_rows(song: SongTables, surfaces: SurfaceTables, query: LineQuery) -> tuple[np.ndarray, bool]:
    """Every row (surface, CM << 8 | FM, base, class << 16 | body Greats in fever, Great points, Perfect Points stat) of a
    score, in no order, and whether they are all: the search stops before a chunk that would pass `bases`, or at MAX_ROWS rows."""
    _start()
    _load_song(song)
    classes_i32 = query.classes.astype(np.int32) if query.classes.shape[0] else np.empty((0, CLASS_COLUMNS), dtype=np.int32)
    if classes_i32.shape[0]:
        _load_classes(classes_i32.shape[0], classes_i32)
    terms = 5.0 * np.arange(song.points.shape[0]) - 2.0 * song.points
    vertices = song.vertex_values.shape[0]
    narrow_from = _narrow_from(query.classes)
    search = _Search(
        score=query.score, wanted=float(query.score), vertices=vertices, greats=query.greats, power=query.power, head_len=song.head_len,
        body_total=song.body_total, single_color=int(song.single_color), class_count=query.classes.shape[0],
        narrow_from=narrow_from, term_low=float(terms.min()), term_high=float(terms.max()),
    )
    _forget_rows()
    sig_cache: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, int]] = {}
    walked = kept = first = 0
    size = CHUNK_SURFACES
    complete = True
    per_base = 1 + query.classes.shape[0] // _CLASSES_PER_BASE
    while first < surfaces.body_fever.shape[0]:
        last = min(first + size, surfaces.body_fever.shape[0])
        pairs, bases = _chunk_pairs(surfaces, first, last, search)
        work = bases * per_base
        if pairs > _MAX_PAIRS or walked + work > query.bases:
            # Past the budget the search keeps what it has: a chunk that passes it alone gives way to a part of itself.
            complete = False
            if kept or size == 1:
                break
            size = max(size >> 2, 1)
            continue
        rows_so_far = kept
        if pairs > 0:
            if classes_i32.shape[0]:
                for surf_spans, batch_meta, batch_head, batch_cls in _chunk_sig_batches(surfaces, slice(first, last), classes_i32, narrow_from, sig_cache):
                    _load_sigs(last - first, batch_meta.shape[0], batch_cls.shape[0], surf_spans, batch_meta, batch_head, batch_cls)
                    if narrow_from < classes_i32.shape[0]:
                        _find_rows_no_sync(search)
                        rows_so_far = int(_find_narrow_rows(search))
                    else:
                        rows_so_far = int(_find_rows(search))
                    if rows_so_far > MAX_ROWS:
                        break
            else:
                rows_so_far = int(_find_rows(search))
        # A list that overflowed holds what the threads' race left: the chunk goes, so a run repeats.
        if rows_so_far > MAX_ROWS:
            complete = False
            break
        walked += work
        kept = rows_so_far
        first = last
    rows = np.empty((kept, READ_COLUMNS), dtype=np.int32)
    if kept:
        _read_rows(kept, rows)
    return rows, complete
