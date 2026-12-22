"""Exact dominance, pair reduction and skyline filters."""

import numpy as np
from numba import njit

from .producer_activation import _FenwickWorkspace, _range_mask, _rows_ensure


@njit(cache=True, nogil=True)
def touch_body_rows(queue, heads, tails, state: int, key, pair_stamp, best_fever_by_pair, touched_pair):
    """Register the live rows [heads, tails) of every family's queue as the body candidates of `state`: per (normal
    Greats, fever Greats) pair the largest body fever, in the stamped pair table. A row holds (body fever, normal
    Greats + 2 x its reader's state, fever Greats, activation); a row whose normal Greats come out negative for this
    state belongs to none of its plays. key = (pair radix, stamp). Returns (pairs touched, rows read)."""
    pair_mod, stamp = key
    touched = 0
    rows = 0
    pair_size = best_fever_by_pair.shape[0]
    for family in range(heads.shape[0]):
        for row in range(heads[family], tails[family]):
            rows += 1
            normal_great = queue[family, row, 1] - 2 * state
            if normal_great < 0:
                continue
            fever_great = queue[family, row, 2]
            if fever_great < 0 or fever_great >= pair_mod:
                raise ValueError("FG response body skyline fever-great exceeded pair radix")
            pair = normal_great * pair_mod + fever_great
            if pair >= pair_size:
                raise ValueError("FG response body skyline pair bound was too small")
            body_fever = queue[family, row, 0]
            if pair_stamp[pair] != stamp:
                pair_stamp[pair] = stamp
                best_fever_by_pair[pair] = body_fever
                touched_pair[touched] = pair
                touched += 1
            elif body_fever > best_fever_by_pair[pair]:
                best_fever_by_pair[pair] = body_fever
    return touched, rows


# The realizable stat box of the lossless cone filters. A surface's score is MULTILINEAR in (E = 2 x primary + secondary,
# b = the Perfect Points bonus, c = combo_mul, f = fever_mul): the base value v is E + b and the Great base g is 2E/3 + 150, so
# g < v everywhere (v - g >= 50) and every floor's max/min is resolved, and a multilinear function attains its extrema at the
# box VERTICES. A surface's exact dominance over the WHOLE box is decided at its 16 corners, with the integer floors bounded
# by a per-pair margin. No probe sampling. `b`, `c` and `f` span the gear's curves (gamedata.stat_curves), E every stat
# line. fg_cache._assert_head_dominance_box_covers fails loud if a gear rebalance leaves the box.
_HEAD_DOM_E = (0.0, 7600.0)
HEAD_DOM_B = (200.0, 485.0)
HEAD_DOM_C = (1.95, 2.72)
HEAD_DOM_F = (2.95, 5.48)
# Body floors hit combo_val/fever_val plus the two great penalties; 2x per body-count delta is a
# safe (over-)estimate of how far they can perturb a pairwise score difference.
_HEAD_DOM_BODY_FLOOR_W = 2
# The Great base's two floors put it up to 2 under 2E/3 + 150: at most 2 x c x f on each note judged Great in one row only.
_HEAD_DOM_GREAT_FLOOR_W = 30


# Precomputed bit-exact head combo weights (pos 0..99) and contiguous prefix sums [0, k) for _head_pattern_basis.
def _precompute_head_basis_tables():
    k_lo = (HEAD_DOM_C[0] - 1.0) / 100.0
    k_hi = (HEAD_DOM_C[1] - 1.0) / 100.0
    slo = np.empty(100, dtype=np.float64)
    shi = np.empty(100, dtype=np.float64)
    pref_lo = np.zeros(101, dtype=np.float64)
    pref_hi = np.zeros(101, dtype=np.float64)
    acc_lo = 0.0
    acc_hi = 0.0
    for pos in range(100):
        v_lo = 1.0 + k_lo * float(pos + 1)
        v_hi = 1.0 + k_hi * float(pos + 1)
        slo[pos] = v_lo
        shi[pos] = v_hi
        acc_lo += v_lo
        acc_hi += v_hi
        pref_lo[pos + 1] = acc_lo
        pref_hi[pos + 1] = acc_hi
    debruijn = np.empty(64, dtype=np.int32)
    magic = 0x03F79D71B4CB0A89
    for bit in range(64):
        idx = (((1 << bit) * magic) & 0xFFFFFFFFFFFFFFFF) >> 58
        debruijn[idx] = bit
    return slo, shi, pref_lo, pref_hi, debruijn


_HEAD_SLO, _HEAD_SHI, _HEAD_PREF_LO, _HEAD_PREF_HI, _DEBRUIJN_CTZ64 = _precompute_head_basis_tables()


def _precompute_cone_constants():
    """Exact 16-corner score multipliers for the _HEAD_DOM box, plus the 4 conic-hull body corners and 16-corner sums."""
    body_dn = np.empty(16, dtype=np.float64)
    pen_n = np.empty(16, dtype=np.float64)
    pen_f = np.empty(16, dtype=np.float64)
    hb = np.empty(16, dtype=np.float64)
    hc = np.empty(16, dtype=np.float64)
    hd = np.empty(16, dtype=np.float64)
    hi_c = np.empty(16, dtype=np.int8)
    col = 0
    for e in _HEAD_DOM_E:
        g = e * 2.0 / 3.0 + 150.0
        for ic in range(2):
            c = HEAD_DOM_C[ic]
            for f in HEAD_DOM_F:
                for b in HEAD_DOM_B:
                    v = e + b
                    gv = g - v
                    body_dn[col] = v * c * (f - 1.0)
                    pen_n[col] = c * gv
                    pen_f[col] = c * f * gv
                    hb[col] = v * (f - 1.0)
                    hc[col] = gv
                    hd[col] = gv * (f - 1.0)
                    hi_c[col] = ic
                    col += 1
    return body_dn, pen_n, pen_f, hb, hc, hd, hi_c, float(body_dn.sum()), float(pen_n.sum()), float(pen_f.sum())


_C16_BDN, _C16_PN, _C16_PF, _C16_HB, _C16_HC, _C16_HD, _C16_HIC, _SUM16_BDN, _SUM16_PN, _SUM16_PF = (
    _precompute_cone_constants()
)
# Compile-time scalar constants for the 4 conic-hull body corners (E=0, c=1.95, f in {2.95, 5.48}, b in {200, 485}):
# every E=7600 corner is a positive linear combination of E=0 corners with weight sum 34.78 > 1 and c=2.72 scales by
# 2.72/1.95 > 1, so dominance at corners 0..3 implies dominance at all 16 corners.
_C0_BDN, _C1_BDN, _C2_BDN, _C3_BDN = map(float, _C16_BDN[:4])
_C0_PN, _C1_PN, _C2_PN, _C3_PN = map(float, _C16_PN[:4])
_C0_PF, _C1_PF, _C2_PF, _C3_PF = map(float, _C16_PF[:4])


@njit(cache=True, nogil=True, inline="always")
def _ctz64(lsb: np.uint64) -> int:
    """Bit index (0..63) of a single-bit uint64 power of two."""
    return int(_DEBRUIJN_CTZ64[int((lsb * np.uint64(0x03F79D71B4CB0A89)) >> np.uint64(58))])


@njit(cache=True, nogil=True, inline="always")
def _insertion_sort_i32(arr, count: int) -> None:
    """Sort arr[:count] ascending in place (used for small batches <= 24 without NumPy sort dispatch)."""
    for i in range(1, count):
        val = arr[i]
        j = i - 1
        while j >= 0 and arr[j] > val:
            arr[j + 1] = arr[j]
            j -= 1
        arr[j + 1] = val


@njit(cache=True, nogil=True, inline="always")
def _sort_distinct_i32(arr, count: int, sort_bits) -> None:
    """Sort `count` distinct nonnegative int32 values in `arr[:count]` ascending in place.

    Uses a 64-bit word bitset (`O(count + span / 64)`, branch-free) when `count >= 12` and the span fits the
    reusable zeroed `sort_bits` buffer within 4 words per element; otherwise insertion sort (`<= 24`) or `.sort()`."""
    if count <= 1:
        return
    if count < 12:
        _insertion_sort_i32(arr, count)
        return
    if sort_bits.shape[0] > 0:
        lo = int(arr[0])
        hi = lo
        for i in range(1, count):
            v = int(arr[i])
            if v < lo:
                lo = v
            elif v > hi:
                hi = v
        nw = ((hi - lo) >> 6) + 1
        if nw <= sort_bits.shape[0] and nw <= 4 * count:
            for i in range(count):
                d = int(arr[i]) - lo
                sort_bits[d >> 6] |= np.uint64(1) << np.uint64(d & 63)
            k = 0
            for wi in range(nw):
                w = sort_bits[wi]
                if w != np.uint64(0):
                    sort_bits[wi] = np.uint64(0)
                    base = lo + (wi << 6)
                    while w != np.uint64(0):
                        lsb = w & (~w + np.uint64(1))
                        arr[k] = np.int32(base + _ctz64(lsb))
                        k += 1
                        w ^= lsb
            return
    if count <= 24:
        _insertion_sort_i32(arr, count)
    else:
        arr[:count].sort()


@njit(cache=True, nogil=True, inline="always")
def _insertion_sort_order(order, keys, count: int) -> None:
    """Sort order[:count] in place by ascending keys[order[i]]."""
    for i in range(1, count):
        oi = order[i]
        ki = keys[oi]
        j = i - 1
        while j >= 0 and keys[order[j]] > ki:
            order[j + 1] = order[j]
            j -= 1
        order[j + 1] = oi


@njit(cache=True, nogil=True)
def _popcount64(x):
    x = x - ((x >> np.uint64(1)) & np.uint64(0x5555555555555555))
    x = (x & np.uint64(0x3333333333333333)) + ((x >> np.uint64(2)) & np.uint64(0x3333333333333333))
    x = (x + (x >> np.uint64(4))) & np.uint64(0x0F0F0F0F0F0F0F0F)
    return int((x * np.uint64(0x0101010101010101)) >> np.uint64(56))


@njit(cache=True, nogil=True)
def _surface_margin(left, right) -> float:
    """The most the score's integer floors can move the gap between two surface rows: their head-class Hamming distance
    + the body floor weight x their body-count L1 distance + the Great floor weight x the Great notes they differ on."""
    normal_greats = abs(int((np.int64(left[5]) - np.int64(left[6])) - (np.int64(right[5]) - np.int64(right[6]))))
    fever_greats = abs(int(np.int64(left[6]) - np.int64(right[6])))
    body_term = _HEAD_DOM_BODY_FLOOR_W * abs(int(np.int64(left[4]) - np.int64(right[4]))) + (
        _HEAD_DOM_BODY_FLOOR_W + _HEAD_DOM_GREAT_FLOOR_W
    ) * (normal_greats + fever_greats)
    if left[0] == right[0] and left[1] == right[1] and left[2] == right[2] and left[3] == right[3]:
        return float(body_term)
    g0 = left[2] ^ right[2]
    g1 = left[3] ^ right[3]
    return float(
        _popcount64((left[0] ^ right[0]) | g0)
        + _popcount64((left[1] ^ right[1]) | g1)
        + _HEAD_DOM_GREAT_FLOOR_W * (_popcount64(g0) + _popcount64(g1))
        + body_term
    )


@njit(cache=True, nogil=True)
def _cone_kept(rows, scores, sums):
    """The rows no other row dominates (score gap >= the pair's margin at all 16 corners), by descending corner-score
    sum. Packs kept rows' 16-corner scores contiguously for L1-resident inner scans."""
    m = rows.shape[0]
    order = np.argsort(sums)
    kept_rows = np.empty(m, dtype=np.int64)
    kept_scores = np.empty((m, 16), dtype=np.float64)
    kept_count = 0
    for pos in range(m):
        i = order[pos]
        dominated = False
        for ki in range(kept_count):
            min_diff = 1.0e300
            ok = True
            for cc in range(16):
                d = kept_scores[ki, cc] - scores[i, cc]
                if d < 0.0:
                    ok = False
                    break
                if d < min_diff:
                    min_diff = d
            if ok and min_diff >= _surface_margin(rows[kept_rows[ki]], rows[i]):
                dominated = True
                break
        if not dominated:
            kept_rows[kept_count] = i
            for cc in range(16):
                kept_scores[kept_count, cc] = scores[i, cc]
            kept_count += 1
    return kept_rows[:kept_count]


@njit(cache=True, nogil=True)
def head_envelope_filter(frontier, lo_pos, hi_pos):
    """LOSSLESS prune of the head frontier to its cone-Pareto set -- the surfaces that are best for SOME realizable stat
    cell. The head+body score is multilinear on the _HEAD_DOM box, so its unfloored value hits its extrema at the 16 corners.
    Surface K dominates C over the WHOLE box iff unfloored score(K)-score(C) >= the per-pair floor margin at all 16 corners.
    This is the head analog of `_body_cone_filter_buf`: best-preserving for EVERY realizable cell, by a 16-corner proof, not
    probe sampling. Composition-safe (the score is additive over disjoint edge/tail head ranges), so an envelope-minimal
    tail stays representative as the DP prepends edges."""
    m = frontier.shape[0]
    if m < 2:
        return frontier
    scores = np.empty((m, 16), dtype=np.float64)
    sums = np.empty(m, dtype=np.float64)
    h_corners = np.empty(16, dtype=np.float64)
    for i in range(m):
        fl, fh, gl, gh = frontier[i, 0], frontier[i, 1], frontier[i, 2], frontier[i, 3]
        if (
            i == 0
            or fl != frontier[i - 1, 0]
            or fh != frontier[i - 1, 1]
            or gl != frontier[i - 1, 2]
            or gh != frontier[i - 1, 3]
        ):
            b_lo, c_lo, d_lo, b_hi, c_hi, d_hi = _head_pattern_basis(fl, fh, gl, gh, lo_pos, hi_pos)
            for col in range(16):
                if _C16_HIC[col] == 0:
                    h_corners[col] = _C16_HC[col] * c_lo + _C16_HB[col] * b_lo + _C16_HD[col] * d_lo
                else:
                    h_corners[col] = _C16_HC[col] * c_hi + _C16_HB[col] * b_hi + _C16_HD[col] * d_hi
        bf = float(np.int64(frontier[i, 4]))
        fg = float(np.int64(frontier[i, 6]))
        ng = float(np.int64(frontier[i, 5]) - np.int64(frontier[i, 6]))
        total = 0.0
        for col in range(16):
            val = h_corners[col] + bf * _C16_BDN[col] + ng * _C16_PN[col] + fg * _C16_PF[col]
            scores[i, col] = val
            total += val
        sums[i] = -total
    kept_rows = _cone_kept(frontier, scores, sums)
    out = np.empty((kept_rows.shape[0], 7), dtype=np.uint64)
    for ki in range(kept_rows.shape[0]):
        out[ki] = frontier[kept_rows[ki]]
    return out


@njit(cache=True, nogil=True)
def _body_cone_filter_buf(values, count: int, scores, sums, order, kept_meta, kept_mask) -> int:
    """Zero-allocation body cone filter using the 4 conic-hull corners (E=0, c=1.95, f in {2.95, 5.48}, b in
    {200, 485}) with register-held scalar constants and contiguous L1 kept rows. Keeps original row order."""
    if count < 2:
        return count
    for i in range(count):
        bf = float(values[i, 0])
        ng = float(values[i, 1])
        fg = float(values[i, 2])
        scores[i, 0] = bf * _C0_BDN + ng * _C0_PN + fg * _C0_PF
        scores[i, 1] = bf * _C1_BDN + ng * _C1_PN + fg * _C1_PF
        scores[i, 2] = bf * _C2_BDN + ng * _C2_PN + fg * _C2_PF
        scores[i, 3] = bf * _C3_BDN + ng * _C3_PN + fg * _C3_PF
        sums[i] = -(bf * _SUM16_BDN + ng * _SUM16_PN + fg * _SUM16_PF)
        order[i] = i
        kept_mask[i] = np.uint8(0)
    if count <= 32:
        _insertion_sort_order(order, sums, count)
    else:
        sorted_idx = np.argsort(sums[:count])
        for i in range(count):
            order[i] = sorted_idx[i]
    kept_count = 0
    for pos in range(count):
        i = order[pos]
        bf_i = values[i, 0]
        ng_i = values[i, 1]
        fg_i = values[i, 2]
        a0 = scores[i, 0]
        a1 = scores[i, 1]
        a2 = scores[i, 2]
        a3 = scores[i, 3]
        dominated = False
        for ki in range(kept_count):
            d1 = scores[ki, 5] - a1
            if d1 < 0.0:
                continue
            d0 = scores[ki, 4] - a0
            if d0 < 0.0:
                continue
            d3 = scores[ki, 7] - a3
            if d3 < 0.0:
                continue
            d2 = scores[ki, 6] - a2
            if d2 < 0.0:
                continue
            min_d = d0 if d0 < d1 else d1
            if d2 < min_d:
                min_d = d2
            if d3 < min_d:
                min_d = d3
            dbf = abs(kept_meta[ki, 0] - bf_i)
            dng = abs(kept_meta[ki, 1] - ng_i)
            dfg = abs(kept_meta[ki, 2] - fg_i)
            if min_d >= float(2 * dbf + 32 * (dng + dfg)):
                dominated = True
                break
        if not dominated:
            scores[kept_count, 4] = a0
            scores[kept_count, 5] = a1
            scores[kept_count, 6] = a2
            scores[kept_count, 7] = a3
            kept_meta[kept_count, 0] = bf_i
            kept_meta[kept_count, 1] = ng_i
            kept_meta[kept_count, 2] = fg_i
            kept_mask[i] = np.uint8(1)
            kept_count += 1
    out = 0
    for i in range(count):
        if kept_mask[i] != 0:
            if out != i:
                values[out, 0] = values[i, 0]
                values[out, 1] = values[i, 1]
                values[out, 2] = values[i, 2]
                values[out, 3] = values[i, 3]
            out += 1
    return out


@njit(cache=True, nogil=True, inline="always")
def _head_word_basis(fw: np.uint64, gw: np.uint64, offset: int, acc):
    b_lo, c_lo, d_lo, b_hi, c_hi, d_hi = acc
    w = fw | gw
    while w != np.uint64(0):
        lsb = w & (~w + np.uint64(1))
        pos = offset + _ctz64(lsb)
        slo = _HEAD_SLO[pos]
        shi = _HEAD_SHI[pos]
        fb = (fw & lsb) != np.uint64(0)
        gb = (gw & lsb) != np.uint64(0)
        if fb:
            b_lo += slo
            b_hi += shi
        if gb:
            c_lo += slo
            c_hi += shi
        if fb and gb:
            d_lo += slo
            d_hi += shi
        w ^= lsb
    return b_lo, c_lo, d_lo, b_hi, c_hi, d_hi


@njit(cache=True, nogil=True)
def _head_pattern_basis(fl, fh, gl, gh, lo_pos: int, hi_pos: int):
    """Head-only portion of a surface's basis at the box's low and high combo, bit-identical to the ascending
    bit-by-bit sum over [lo_pos, hi_pos). Prefix-only Great masks hit an O(1) precomputed prefix table; general masks
    walk only set bits in ascending order."""
    mlo, mhi = _range_mask(lo_pos, hi_pos, 100)
    f0, f1 = fl & mlo, fh & mhi
    g0, g1 = gl & mlo, gh & mhi
    if f0 == np.uint64(0) and f1 == np.uint64(0):
        if g0 == np.uint64(0) and g1 == np.uint64(0):
            return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
        if lo_pos == 0:
            if g1 == np.uint64(0) and (g0 & (g0 + np.uint64(1))) == np.uint64(0):
                k = 64 if g0 == np.uint64(0xFFFFFFFFFFFFFFFF) else _ctz64(g0 + np.uint64(1))
                return 0.0, _HEAD_PREF_LO[k], 0.0, 0.0, _HEAD_PREF_HI[k], 0.0
            if g0 == np.uint64(0xFFFFFFFFFFFFFFFF) and (g1 & (g1 + np.uint64(1))) == np.uint64(0):
                k = 64 + _ctz64(g1 + np.uint64(1))
                return 0.0, _HEAD_PREF_LO[k], 0.0, 0.0, _HEAD_PREF_HI[k], 0.0
    acc = _head_word_basis(f0, g0, 0, (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    return _head_word_basis(f1, g1, 64, acc)


@njit(cache=True, nogil=True)
def _reduce_touched_pairs_inplace(
    pair_mod: int, touched_pair, touched_count: int, best_fever_by_pair, fenwick, stack
) -> int:
    """In-place fused skyline + per-normal-Great upper-hull reduction of `touched_pair[:touched_count]` (int32 packed
    `ng * pair_mod + fg` keys) into pre-sized `stack` (`int64[>= touched_count, 4]`: body_fever, ng, fg, 0). Returns
    only the scalar kept row count (avoiding array-return NRT refcounting).

    Stride-1 (`pair_mod == 1`) skips division and Fenwick operations. General strides sort distinct keys via
    `_sort_distinct_i32` (64-bit word bitset when dense, else insertion/NumPy sort) and run one fused pass."""
    bit_values, bit_stamps, bit_stamp, sort_bits = fenwick.values, fenwick.stamps, fenwick.epoch, fenwick.sort_bits
    if touched_count <= 0:
        return 0
    if touched_count == 1:
        p0 = int(touched_pair[0])
        ng0 = p0 if pair_mod == 1 else p0 // pair_mod
        fg0 = 0 if pair_mod == 1 else p0 - ng0 * pair_mod
        stack[0, 0], stack[0, 1], stack[0, 2], stack[0, 3] = best_fever_by_pair[p0], ng0, fg0, 0
        return 1
    _sort_distinct_i32(touched_pair, touched_count, sort_bits)
    if pair_mod == 1:
        kept = 0
        best_bf = -1
        for index in range(touched_count):
            ng = int(touched_pair[index])
            bf = best_fever_by_pair[ng]
            if bf > best_bf:
                best_bf = bf
                stack[kept, 0] = bf
                stack[kept, 1] = ng
                stack[kept, 2] = 0
                stack[kept, 3] = 0
                kept += 1
        return kept
    limit = pair_mod + 1
    if limit > bit_values.shape[0]:
        limit = bit_values.shape[0]
    has_fg = False
    best_zero_bf = -1
    kept = 0
    level = -1
    level_base = 0
    ng = 0
    ng_base = 0
    next_base = pair_mod
    for index in range(touched_count):
        pair = int(touched_pair[index])
        if pair >= next_base:
            if pair < next_base + pair_mod:
                ng += 1
                ng_base = next_base
                next_base += pair_mod
            else:
                ng = pair // pair_mod
                ng_base = ng * pair_mod
                next_base = ng_base + pair_mod
        fg = pair - ng_base
        bf = best_fever_by_pair[pair]
        if not has_fg:
            if fg == 0:
                if bf > best_zero_bf:
                    best_zero_bf = bf
                    stack[kept, 0] = bf
                    stack[kept, 1] = ng
                    stack[kept, 2] = 0
                    stack[kept, 3] = 0
                    kept += 1
                continue
            has_fg = True
            if kept > 0:
                cursor = 1
                while cursor < limit:
                    bit_stamps[cursor] = bit_stamp
                    bit_values[cursor] = best_zero_bf
                    cursor += cursor & -cursor
                level = stack[kept - 1, 1]
                level_base = kept - 1
        best = -1
        cursor = fg + 1
        while cursor > 0:
            if bit_stamps[cursor] == bit_stamp and bit_values[cursor] > best:
                best = bit_values[cursor]
            cursor -= cursor & -cursor
        if bf > best:
            if ng != level:
                level = ng
                level_base = kept
            while kept - level_base >= 2:
                cross = (stack[kept - 1, 0] - stack[kept - 2, 0]) * (stack[kept - 2, 2] - fg) - (
                    stack[kept - 2, 2] - stack[kept - 1, 2]
                ) * (bf - stack[kept - 2, 0])
                if cross >= 0:
                    kept -= 1
                else:
                    break
            stack[kept, 0] = bf
            stack[kept, 1] = ng
            stack[kept, 2] = fg
            stack[kept, 3] = 0
            kept += 1
            cursor = fg + 1
            while cursor < limit:
                if bit_stamps[cursor] != bit_stamp:
                    bit_stamps[cursor] = bit_stamp
                    bit_values[cursor] = bf
                elif bf > bit_values[cursor]:
                    bit_values[cursor] = bf
                cursor += cursor & -cursor
    return kept


@njit(cache=True, nogil=True)
def reduce_touched_body_pairs(
    pair_mod: int, touched_pair, touched_count: int, best_fever_by_pair, bit_values, bit_stamps, bit_stamp: int, stack
):
    """A body state's frontier from its touched pairs: rows (body fever, normal Greats, fever Greats, 0) in the
    reusable `stack`, which grows as needed. Returns (stack, rows)."""
    if touched_count <= 0:
        return stack, 0
    if touched_count > stack.shape[0]:
        stack = _rows_ensure(stack, 0, touched_count)
    count = _reduce_touched_pairs_inplace(
        pair_mod,
        touched_pair,
        touched_count,
        best_fever_by_pair,
        _FenwickWorkspace(bit_values, bit_stamps, bit_stamp, np.empty(0, dtype=np.uint64)),
        stack,
    )
    return stack, count
