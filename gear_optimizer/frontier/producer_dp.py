"""Frontier reduction and fever-time dynamic program."""

import numpy as np
from numba import njit

from .producer_activation import (
    ActivationEnds,
    RegionTables,
    _BodyScratch,
    _FenwickWorkspace,
    _FrontierBounds,
    _HeadTables,
    _PairWorkspace,
)
from .producer_body import _body_tails, packet_families
from .producer_cone import _popcount64, _reduce_touched_pairs_inplace, head_envelope_filter
from .producer_region import reachability_prepass
from .producer_state import _region2_entries, _rows_ensure, _section_entries, _state_points, mask_hash


@njit(cache=True, nogil=True)
def _reduce_overflow_bucket(bucketed, start: int, end: int, radix: int, p_max_fg: int, fenwick, p_stack):
    """Bounded O(b) sparse fallback when a pattern bucket's dense pair extent exceeds the admitted pair workspace.

    Allocates only O(b) sort scratch (16 bytes per bucket point) and reuses the already-admitted Fenwick workspace
    (length >= n + 2, with a fresh stamp), preserving fail-loud bounds and exact equivalence to
    `_reduce_touched_pairs_inplace`."""
    b = end - start
    if b <= 0:
        return p_stack, 0
    if radix > 2_000_000:
        raise ValueError("FG response sparse overflow radix exceeded int64 sort key")
    bit_values, bit_stamps, bit_stamp = fenwick.values, fenwick.stamps, fenwick.epoch
    if p_max_fg + 1 >= bit_values.shape[0] or p_max_fg + 1 >= bit_stamps.shape[0]:
        raise ValueError("FG response sparse overflow Fenwick bound was too small")
    keys = np.empty(b, dtype=np.int64)
    for k in range(b):
        src = start + k
        keys[k] = (bucketed[src, 1] * radix + bucketed[src, 2]) * radix + (radix - 1 - bucketed[src, 0])
    order = np.argsort(keys)
    if b > p_stack.shape[0]:
        p_stack = _rows_ensure(p_stack, 0, b)
    limit = p_max_fg + 2
    kept = 0
    level = -1
    level_base = 0
    seen_ng = -1
    seen_fg = -1
    for pos in range(b):
        src = start + order[pos]
        bf, ng, fg = bucketed[src, 0], bucketed[src, 1], bucketed[src, 2]
        if ng == seen_ng and fg == seen_fg:
            continue
        seen_ng, seen_fg = ng, fg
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
                cross = (p_stack[kept - 1, 0] - p_stack[kept - 2, 0]) * (p_stack[kept - 2, 2] - fg) - (
                    p_stack[kept - 2, 2] - p_stack[kept - 1, 2]
                ) * (bf - p_stack[kept - 2, 0])
                if cross >= 0:
                    kept -= 1
                else:
                    break
            p_stack[kept, 0], p_stack[kept, 1], p_stack[kept, 2], p_stack[kept, 3] = bf, ng, fg, 0
            kept += 1
            cursor = fg + 1
            while cursor < limit:
                if bit_stamps[cursor] != bit_stamp:
                    bit_stamps[cursor] = bit_stamp
                    bit_values[cursor] = bf
                elif bf > bit_values[cursor]:
                    bit_values[cursor] = bf
                cursor += cursor & -cursor
    return p_stack, kept


@njit(cache=True, nogil=True)
def _points_frontier(points, masks, bounds, fenwick, pairs):
    """A state's frontier (uint64[k, 7]) from its candidate points (`int64[>= m, 4]`: body_fever, ng, fg, pattern_id)
    and interned head masks (`uint64[>= patterns, 4]`), bounded by `_FrontierBounds` using `_FenwickWorkspace` and
    `_PairWorkspace`:

    1. Counting-sort by integer pattern id (O(m + P)), then per-pattern skyline + upper hulls: singletons emit directly;
       buckets `b >= 2` stamp into the admitted pair workspace with compact stride `p_max_fg + 1` and reduce via
       `_reduce_touched_pairs_inplace`, falling back to bounded O(b) sparse `_reduce_overflow_bucket` if the pair extent
       exceeds the admitted workspace.
    2. The head envelope (cone) filter across patterns (`head_envelope_filter`, lossless by its 16-corner proof).
    3. The exact structural Pareto set of what remains, chained by fever/Great overlap pair.
    No points gives the zero surface when `bounds.empty_is_zero`, else nothing.
    Returns (frontier uint64[k, 7], updated pair_epoch, updated fen_stamp)."""
    m, n, patterns = bounds.m, bounds.n, bounds.patterns
    lo_pos, hi_pos, empty_is_zero = bounds.lo_pos, bounds.hi_pos, bounds.empty_is_zero
    fen_values, fen_stamps, fen_stamp, sort_bits = fenwick.values, fenwick.stamps, fenwick.epoch, fenwick.sort_bits
    pair_values, pair_stamps, pair_touched, pair_epoch = pairs.values, pairs.stamps, pairs.touched, pairs.epoch
    if m == 0:
        return np.zeros((1 if empty_is_zero else 0, 7), dtype=np.uint64), pair_epoch, fen_stamp
    radix = n + 1
    pair_size = pair_values.shape[0]
    pair_ok = pair_size <= 2147483647
    pat_count = np.zeros(patterns, dtype=np.int64)
    pat_max_ng = np.zeros(patterns, dtype=np.int64)
    pat_max_fg = np.zeros(patterns, dtype=np.int64)
    for idx in range(m):
        bf, ng, fg = points[idx, 0], points[idx, 1], points[idx, 2]
        if bf < 0 or ng < 0 or fg < 0 or bf >= radix or ng >= radix or fg >= radix:
            raise ValueError("FG response candidate body counts out of range")
        pid = points[idx, 3]
        pat_count[pid] += 1
        if ng > pat_max_ng[pid]:
            pat_max_ng[pid] = ng
        if fg > pat_max_fg[pid]:
            pat_max_fg[pid] = fg
    pat_off = np.empty(patterns + 1, dtype=np.int64)
    pat_off[0] = 0
    for p in range(patterns):
        pat_off[p + 1] = pat_off[p] + pat_count[p]
    pat_cur = pat_off[:patterns].copy()
    bucketed = np.empty((m, 3), dtype=np.int64)
    for idx in range(m):
        pid = points[idx, 3]
        pos = pat_cur[pid]
        pat_cur[pid] = pos + 1
        bucketed[pos, 0] = points[idx, 0]
        bucketed[pos, 1] = points[idx, 1]
        bucketed[pos, 2] = points[idx, 2]

    frontier = np.empty((m, 7), dtype=np.uint64)
    out_count = 0
    p_stack = np.empty((64, 4), dtype=np.int64)
    for p in range(patterns):
        start = pat_off[p]
        end = pat_off[p + 1]
        b = end - start
        if b == 0:
            continue
        m0, m1, m2, m3 = masks[p, 0], masks[p, 1], masks[p, 2], masks[p, 3]
        if b == 1:
            p_stack[0, 0], p_stack[0, 1], p_stack[0, 2] = bucketed[start, 0], bucketed[start, 1], bucketed[start, 2]
            kept_p = 1
        else:
            p_max_fg = pat_max_fg[p]
            p_stride = p_max_fg + 1
            need_pairs = (pat_max_ng[p] + 1) * p_stride
            use_dense = need_pairs <= pair_size and pair_ok
            if p_stride > 1 or not use_dense:
                fen_stamp += 1
                if fen_stamp > (1 << 30):
                    fen_stamps[:] = 0
                    fen_stamp = 1
            if use_dense:
                pair_epoch += 1
                if pair_epoch > (1 << 30):
                    pair_stamps[:] = 0
                    pair_epoch = 1
                u = 0
                for src in range(start, end):
                    bf = bucketed[src, 0]
                    pair = bucketed[src, 1] * p_stride + bucketed[src, 2]
                    if pair_stamps[pair] != pair_epoch:
                        pair_stamps[pair] = pair_epoch
                        pair_values[pair] = bf
                        pair_touched[u] = pair
                        u += 1
                    elif bf > pair_values[pair]:
                        pair_values[pair] = bf
                if u > p_stack.shape[0]:
                    p_stack = _rows_ensure(p_stack, 0, u)
                kept_p = _reduce_touched_pairs_inplace(
                    p_stride,
                    pair_touched,
                    u,
                    pair_values,
                    _FenwickWorkspace(fen_values, fen_stamps, fen_stamp, sort_bits),
                    p_stack,
                )
            else:
                p_stack, kept_p = _reduce_overflow_bucket(
                    bucketed,
                    start,
                    end,
                    radix,
                    p_max_fg,
                    _FenwickWorkspace(fen_values, fen_stamps, fen_stamp, sort_bits),
                    p_stack,
                )
        for k in range(kept_p):
            frontier[out_count, 0], frontier[out_count, 1] = m0, m1
            frontier[out_count, 2], frontier[out_count, 3] = m2, m3
            frontier[out_count, 4] = np.uint64(p_stack[k, 0])
            fg_v = np.uint64(p_stack[k, 2])
            frontier[out_count, 5] = np.uint64(p_stack[k, 1]) + fg_v
            frontier[out_count, 6] = fg_v
            out_count += 1

    frontier = head_envelope_filter(frontier[:out_count], lo_pos, hi_pos)
    rows = frontier.shape[0]
    rank_keys = np.empty(rows, dtype=np.int64)
    for k in range(rows):
        row = frontier[k]
        rank = (
            128
            + np.int64(_popcount64(row[2]))
            + np.int64(_popcount64(row[3]))
            - np.int64(_popcount64(row[0]))
            - np.int64(_popcount64(row[1]))
        )
        rank_keys[k] = (
            ((radix - 1 - np.int64(row[4])) * radix + (np.int64(row[5]) - np.int64(row[6]))) * radix + np.int64(row[6])
        ) * 257 + rank
    rank_order = np.argsort(rank_keys)
    group_cap = 16
    while group_cap < 2 * rows:
        group_cap *= 2
    group_mask = np.empty((group_cap, 2), dtype=np.uint64)
    group_used = np.zeros(group_cap, dtype=np.bool_)
    group_head = np.full(group_cap, -1, dtype=np.int64)
    group_next = np.full(max(1, rows), -1, dtype=np.int64)
    kept = np.empty(max(1, rows), dtype=np.int64)
    kept_count = 0
    for pos in range(rows):
        i = int(rank_order[pos])
        cand = frontier[i]
        pair0 = cand[0] & cand[2]
        pair1 = cand[1] & cand[3]
        slot = np.int64(mask_hash(pair0, pair1, np.uint64(0), np.uint64(0)) & np.uint64(group_cap - 1))
        while group_used[slot] and (group_mask[slot, 0] != pair0 or group_mask[slot, 1] != pair1):
            slot = (slot + 1) & (group_cap - 1)
        dominated = False
        kk = group_head[slot]
        while kk >= 0:
            k = frontier[kept[kk]]
            if (
                k[5] - k[6] <= cand[5] - cand[6]
                and k[6] <= cand[6]
                and (cand[0] & ~k[0]) == 0
                and (cand[1] & ~k[1]) == 0
                and (k[2] & ~cand[2]) == 0
                and (k[3] & ~cand[3]) == 0
            ):
                dominated = True
                break
            kk = group_next[kk]
        if not dominated:
            group_next[kept_count] = group_head[slot]
            group_head[slot] = kept_count
            if not group_used[slot]:
                group_used[slot] = True
                group_mask[slot, 0] = pair0
                group_mask[slot, 1] = pair1
            kept[kept_count] = i
            kept_count += 1
    out = np.empty((kept_count, 7), dtype=np.uint64)
    for kk in range(kept_count):
        out[kk] = frontier[kept[kk]]
    return out, pair_epoch, fen_stamp


@njit(cache=True, nogil=True)
def _frontier_of_fever_time(sizes, actions, runs, group, ends, forced_timing: int, region, workspace):
    """One fever time's frontier: its reachable states (reachability_prepass), the body states' tail frontiers
    (_body_tails), then the head states from 99 down and last the first section from the song start, each from its
    activation sections (_state_points, _points_frontier). group = what the group's fever times share: (the packet
    families, the first section's activations).
    Returns (frontier rows, states evaluated, surfaces generated, surfaces retained, the largest state frontier, the
    pair epoch, the bit epoch)."""
    n, action_count = sizes
    later_fill, first_fill, later_forced, first_forced, later_activation_forced, first_activation_forced = actions
    families, first_activations = group
    pair_values, pair_stamps, pair_touched, bit_values, bit_stamps, pair_epoch, bit_epoch, sort_bits = workspace
    reachable, max_eg_width = reachability_prepass(n, first_activations, runs, ends, forced_timing, region)
    section_bound = n // max(1, int(later_fill[0]) if action_count > 0 else 1) + 4
    pair_mod = min(n + 1, section_bound * (1 + max_eg_width) + 1)
    pair_size = (n + 1) * pair_mod
    if (
        pair_values.shape[0] < pair_size
        or pair_stamps.shape[0] < pair_size
        or pair_touched.shape[0] < pair_size
        or bit_values.shape[0] < n + 2
        or bit_stamps.shape[0] < n + 2
    ):
        raise ValueError("FG first-frontier stamp workspace is undersized for this geometry's pair radix")
    (
        body_values,
        body_starts,
        body_counts,
        states_evaluated,
        generated_surfaces,
        retained_total,
        max_state_frontier,
        pair_epoch,
        bit_epoch,
    ) = _body_tails(
        n,
        families,
        reachable,
        region,
        ends,
        _BodyScratch(
            pair_mod,
            max_eg_width,
            _PairWorkspace(pair_values[:pair_size], pair_stamps[:pair_size], pair_touched[:pair_size], pair_epoch),
            _FenwickWorkspace(bit_values[: pair_mod + 1], bit_stamps[: pair_mod + 1], bit_epoch, sort_bits),
        ),
    )

    head_limit = min(n, 100)
    head_pool = np.empty((256, 7), dtype=np.uint64)
    head_pool_cursor = 0
    head_state_start = np.zeros(max(1, head_limit), dtype=np.int64)
    head_state_count = np.zeros(max(1, head_limit), dtype=np.int64)
    head = _HeadTables(body_values, body_starts, body_counts, head_pool, head_state_start, head_state_count, head_limit)
    entries = np.empty((256, 7), dtype=np.int64)
    points = np.empty((1024, 4), dtype=np.int64)
    slots = np.full(1024, -1, dtype=np.int64)
    masks = np.empty((256, 4), dtype=np.uint64)
    arena = np.empty((1024, 3), dtype=np.int64)

    first_frontier = np.zeros((0, 7), dtype=np.uint64)
    for state_i in range(head_limit - 1, -2, -1):
        first = state_i < 0
        if not first and not reachable[state_i]:
            continue
        state = 0 if first else state_i
        if first:
            entries, count = _section_entries(
                entries, 0, (n, action_count, 0, 0), first_fill, first_forced, first_activation_forced, ends, forced_timing
            )
        else:
            states_evaluated += 1
            entries, count = _section_entries(
                entries,
                0,
                (n, action_count, state, state + 1),
                later_fill,
                later_forced,
                later_activation_forced,
                ends,
                forced_timing,
            )
        if forced_timing != 0:
            entries, count = _region2_entries(
                entries, count, n, 0 if first else state + 1, region, ends.perfect_exit_e, ends.late_exit_e
            )
        points, m, patterns, slots, masks, arena = _state_points(
            entries, count, n, head, (points, slots, masks, arena)
        )
        generated_surfaces += m
        frontier, pair_epoch, bit_epoch = _points_frontier(
            points,
            masks,
            _FrontierBounds(m, n, patterns, state, head_limit, not (first and action_count > 0 and int(first_fill[0]) >= 100)),
            _FenwickWorkspace(bit_values, bit_stamps, bit_epoch, sort_bits),
            _PairWorkspace(pair_values, pair_stamps, pair_touched, pair_epoch),
        )
        retained_total += len(frontier)
        if len(frontier) > max_state_frontier:
            max_state_frontier = len(frontier)
        if first:
            first_frontier = frontier
            break
        if head_pool_cursor + len(frontier) > head_pool.shape[0]:
            head_pool = _rows_ensure(head_pool, head_pool_cursor, len(frontier))
        head = _HeadTables(
            body_values, body_starts, body_counts, head_pool, head_state_start, head_state_count, head_limit
        )
        head_state_start[state] = head_pool_cursor
        head_state_count[state] = len(frontier)
        head_pool[head_pool_cursor : head_pool_cursor + len(frontier)] = frontier
        head_pool_cursor += len(frontier)

    return (
        first_frontier,
        states_evaluated,
        generated_surfaces,
        retained_total,
        max_state_frontier,
        pair_epoch,
        bit_epoch,
    )


@njit(cache=True, nogil=True)
def frontiers_of_fever_times(sizes, actions, runs, ends, fever, regions, workspace):
    """The frontier of each fever time of one (fill, non-Fever base) group, with no call back into Python between them.
    sizes: (notes, action rows, actions); actions: the action table's seven arrays; runs: the fill runs of its later
    offsets, then of those a late Great can activate at; ends: each note's Perfect and late-Great activation validity,
    then the six fever-end tables per fever-time row (ActivationEnds); fever: (raw fill, the fever times' rows,
    forced-Great timing); regions: the group's region table (region_core_table), then each hit token's end on the
    Perfect and the Great floor per fever-time row; workspace: a thread's five stamp arrays, then its pair and bit
    epochs.
    Returns the frontiers' rows, each one's first row (with the end), per fever time (states, generated surfaces,
    retained surfaces, largest state frontier), and the pair and bit epochs."""
    n, action_count, _region_action_count = sizes
    action_k, later_fill, first_fill, later_forced, first_forced, later_activation_forced, first_activation_forced = (
        actions
    )
    perfect_valid, late_valid, perfect_e, late_e, eg_perfect_e, eg_late_e, perfect_exit_e, late_exit_e = ends
    raw_fever_fill, fever_rows, forced_timing = fever
    head_starts, head_rows, key_starts, key_rows, perfect_ends, great_ends = regions
    w0, w1, w2, w3, w4, pair_epoch, bit_epoch = workspace
    families = packet_families(
        sizes, raw_fever_fill, (action_k, later_fill, later_forced, later_activation_forced), forced_timing
    )
    first_activations = np.zeros(n, dtype=np.int8)
    for action in range(action_count):
        fill = first_fill[action]
        if fill < 0:
            raise ValueError("FG first-fill offsets must be nonnegative")
        if fill < n:
            first_activations[fill] |= 1 if first_activation_forced[action] < 0 else 3
    count = fever_rows.shape[0]
    offsets = np.zeros(count + 1, dtype=np.int64)
    stats = np.empty((count, 4), dtype=np.int64)
    sort_bits = np.zeros(1024, dtype=np.uint64)
    frontiers = []
    for index in range(count):
        if pair_epoch > (1 << 30):
            w1[:] = 0
            pair_epoch = 0
        if bit_epoch > (1 << 30):
            w4[:] = 0
            bit_epoch = 0
        row = fever_rows[index]
        frontier, states, generated, retained, largest, pair_epoch, bit_epoch = _frontier_of_fever_time(
            (n, action_count),
            (later_fill, first_fill, later_forced, first_forced, later_activation_forced, first_activation_forced),
            runs,
            (families, first_activations),
            ActivationEnds(
                perfect_valid,
                late_valid,
                perfect_e[row],
                late_e[row],
                eg_perfect_e[row],
                eg_late_e[row],
                perfect_exit_e[row],
                late_exit_e[row],
            ),
            forced_timing,
            RegionTables(head_starts, head_rows, key_starts, key_rows, perfect_ends[row], great_ends[row]),
            (w0, w1, w2, w3, w4, pair_epoch, bit_epoch, sort_bits),
        )
        frontiers.append(frontier)
        offsets[index + 1] = offsets[index] + frontier.shape[0]
        stats[index, 0], stats[index, 1], stats[index, 2], stats[index, 3] = states, generated, retained, largest
    rows = np.empty((offsets[count], 7), dtype=np.uint64)
    for index in range(count):
        rows[offsets[index] : offsets[index + 1]] = frontiers[index]
    return rows, offsets, stats, pair_epoch, bit_epoch
