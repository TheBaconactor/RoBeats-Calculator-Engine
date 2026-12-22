"""Body-tail dynamic program and sorted skylines."""

import numpy as np
from numba import njit

from .producer_activation import (
    _KEY_FIRST_SECTION,
    _KEY_LAST_SECTION,
    _LATE_FAMILY,
    _PERFECT_FAMILY,
    _REGION_FAMILY,
    _ROW_GREAT_END,
    _ROW_LATE_HIT,
    _ROW_PERFECT_HIT,
    _FenwickWorkspace,
    _RegionShift,
    _rows_ensure,
    late_edge_extends,
    region2_k_scan_stop,
    region2_offset_for_count,
)
from .producer_cone import _body_cone_filter_buf, _reduce_touched_pairs_inplace, touch_body_rows
from .producer_region import region_edge


@njit(cache=True, nogil=True)
def _points_append(buf, base: int, write: int, cf: int, cn: int, cq: int) -> int:
    """Packet-point Pareto insert: a dominated candidate is dropped, the points it dominates are compacted out in
    order, and the candidate is appended last. The working set is
    buf rows [base, write); returns the new write cursor."""
    for idx in range(base, write):
        if buf[idx, 0] >= cf and buf[idx, 1] <= cn and buf[idx, 2] <= cq:
            return write

    out = base
    for idx in range(base, write):
        kf = buf[idx, 0]
        kn = buf[idx, 1]
        kq = buf[idx, 2]
        if not (cf >= kf and cn <= kn and cq <= kq):
            if out != idx:
                buf[out, 0] = kf
                buf[out, 1] = kn
                buf[out, 2] = kq
            out += 1
    buf[out, 0] = np.int64(cf)
    buf[out, 1] = np.int64(cn)
    buf[out, 2] = np.int64(cq)
    return out + 1


@njit(cache=True, nogil=True)
def _points_skyline_sorted(buf, start: int, end: int) -> int:
    """The skyline of rows [start, end) by one sorted pass: a row's dominators (body fever >= its own, normal and
    fever Greats <= its own) all precede it under (normal Greats, -body fever, fever Greats) order, so a point is
    dominated iff the best body fever an earlier point reaches at its fever-Great count is at least its own - one
    Fenwick prefix-maximum per row decides, and kept rows update the tree. O(m log m).

    Not `_reduce_touched_pairs_inplace`: that one prunes further to per-normal-Great upper hulls (which drops
    Pareto-optimal but hull-interior rows) and emits hull order; callers here need the exact Pareto set in the rows'
    original order, so this keeps the first occurrence of an exact duplicate (stable mergesort) just as
    `_points_append` does."""
    m = end - start
    n_lo, n_hi = buf[start, 1], buf[start, 1]
    f_lo, f_hi = buf[start, 0], buf[start, 0]
    q_lo, q_hi = buf[start, 2], buf[start, 2]
    for idx in range(start + 1, end):
        n_lo = min(n_lo, buf[idx, 1])
        n_hi = max(n_hi, buf[idx, 1])
        f_lo = min(f_lo, buf[idx, 0])
        f_hi = max(f_hi, buf[idx, 0])
        q_lo = min(q_lo, buf[idx, 2])
        q_hi = max(q_hi, buf[idx, 2])
    # The sort key packs the three coordinates into one int64, so the product of their ranges must fit: huge spans
    # (an int64 subtraction wraps to a negative range) refuse the packed path and take the fold instead.
    n_rng = n_hi - n_lo + 1
    f_rng = f_hi - f_lo + 1
    q_rng = q_hi - q_lo + 1
    if n_rng > 0 and f_rng > 0 and q_rng > 0 and float(n_rng) * float(f_rng) * float(q_rng) < 4.0e18:
        keys = np.empty(m, dtype=np.int64)
        for i in range(m):
            keys[i] = ((buf[start + i, 1] - n_lo) * f_rng + (f_hi - buf[start + i, 0])) * q_rng + (
                buf[start + i, 2] - q_lo
            )
        order = np.argsort(keys, kind="mergesort")
        q_sorted = np.empty(m, dtype=np.int64)
        for i in range(m):
            q_sorted[i] = buf[start + i, 2]
        q_sorted.sort()
        uniq = np.empty(m, dtype=np.int64)
        width = 0
        for i in range(m):
            if i == 0 or q_sorted[i] != q_sorted[i - 1]:
                uniq[width] = q_sorted[i]
                width += 1
        fenwick = np.full(width + 1, f_lo - 1, dtype=np.int64)
        keep = np.zeros(m, dtype=np.bool_)
        for pos in range(m):
            i = order[pos]
            body_fever = buf[start + i, 0]
            rank = int(np.searchsorted(uniq[:width], buf[start + i, 2])) + 1
            best = f_lo - 1
            j = rank
            while j > 0:
                if fenwick[j] > best:
                    best = fenwick[j]
                j -= j & -j
            if best >= body_fever:
                continue
            keep[i] = True
            j = rank
            while j <= width:
                if body_fever > fenwick[j]:
                    fenwick[j] = body_fever
                j += j & -j
        write = start
        for i in range(m):
            if keep[i]:
                if write != start + i:
                    buf[write, 0] = buf[start + i, 0]
                    buf[write, 1] = buf[start + i, 1]
                    buf[write, 2] = buf[start + i, 2]
                write += 1
        return int(write)
    kept = start
    for idx in range(start, end):
        cf = buf[idx, 0]
        cn = buf[idx, 1]
        cq = buf[idx, 2]
        kept = _points_append(buf, start, int(kept), int(cf), int(cn), int(cq))
    return int(kept)


@njit(cache=True, nogil=True)
def _points_skyline(buf, start: int, end: int) -> int:
    """Reduce rows [start, end) to their Pareto skyline in place (the dominance of `_points_append`); returns
    the new end. A packet spanning several fever ends can hold points one end dominates with another's, and the queue's
    unions keep a packet verbatim when it is the only operand.

    The incremental fold costs O(m x kept), which is O(m) when the skyline stays small - the common case, packets
    and state windows reduce to a handful of rows. Only when the kept set itself grows past the crossover measured
    below (~64 rows: where an insertion's kept-set scan exceeds a Fenwick update's amortized cost) does the fold go
    quadratic, so at that point the unprocessed tail is slid down behind the kept prefix and the window is finished
    by `_points_skyline_sorted`. Rows already dropped are dominated by a kept row, so re-reducing kept prefix + tail
    yields the same set; the prefix and the tail each keep original order, so the output order is unchanged too."""
    kept = start
    for idx in range(start, end):
        cf = buf[idx, 0]
        cn = buf[idx, 1]
        cq = buf[idx, 2]
        kept = _points_append(buf, start, int(kept), int(cf), int(cn), int(cq))
        if kept - start > 64:
            remaining = end - (idx + 1)
            for i in range(remaining):
                buf[kept + i, 0] = buf[idx + 1 + i, 0]
                buf[kept + i, 1] = buf[idx + 1 + i, 1]
                buf[kept + i, 2] = buf[idx + 1 + i, 2]
            return _points_skyline_sorted(buf, start, int(kept + remaining))
    return int(kept)


@njit(cache=True, nogil=True)
def packet_families(sizes, raw_fever_fill: float, plan, forced_timing: int):
    """The activation families of a body state, as rows (kind, defect, first offset, last offset): a family is a run of
    consecutive activation offsets past the state whose forced Greats grow by two per offset, so `defect` = forced
    Greats - 2 x offset is one number and an activation's packet serves every state that reaches it (_body_tails).
    Perfect activations come first, then with forced-Great timing the late-Great activations (their forced Greats
    are the ones before the activation) and the region-2 runs (an action's k Greats end on the activation: offset =
    its region offset + k, forced Greats k - 1)."""
    n, action_count, region_action_count = sizes
    action_k, later_fill, later_forced, later_activation_forced = plan
    families = np.empty((2 * action_count + region_action_count, 4), dtype=np.int64)
    count = 0
    for kind in range(3 if forced_timing != 0 else 1):
        first_action, actions = 0, action_count
        if kind == _REGION_FAMILY:
            first_action, actions = 1, region2_k_scan_stop(region_action_count, raw_fever_fill)
        previous_offset = -2
        previous_defect = 0
        for action in range(first_action, actions):
            if kind == _REGION_FAMILY:
                k = int(action_k[action])
                region_offset = region2_offset_for_count(0, k, raw_fever_fill, n + k + 2)
                if region_offset < 1:
                    continue
                offset = region_offset + k
                forced = k - 1
            else:
                offset = int(later_fill[action])
                forced = int(later_forced[action]) if kind == _PERFECT_FAMILY else int(later_activation_forced[action])
                if kind == _LATE_FAMILY and forced < 0:
                    continue
            defect = forced - 2 * offset
            if offset == previous_offset + 1 and defect == previous_defect:
                families[count - 1, 3] = offset
            else:
                families[count, 0] = kind
                families[count, 1] = defect
                families[count, 2] = offset
                families[count, 3] = offset
                count += 1
            previous_offset = offset
            previous_defect = defect
    return families[:count]


@njit(cache=True, nogil=True, inline="always")
def _body_end_shifts(end: int, activation: int, edge_e: int, is_region: bool, shift):
    """Per-end (body_fever, normal_great, fever_great) shifts for one body activation packet (`shift`: `_RegionShift`)."""
    bf_sh = end - activation
    if is_region:
        fg_run_hi = end if end < shift.great_end else shift.great_end
        overlap_fg = fg_run_hi - shift.fg_run_lo if fg_run_hi > shift.fg_run_lo else 0
        ng_sh = shift.normal_base - overlap_fg
        fg_sh = overlap_fg + shift.act_extra + (end - edge_e if end > edge_e else 0)
    else:
        ng_sh = shift.normal_base
        fg_sh = shift.kind + (end - edge_e if end > edge_e else 0)
    return bf_sh, ng_sh, fg_sh


@njit(cache=True, nogil=True)
def _body_tails_scalar(n: int, offset: int, reachable, ends, pair_epoch: int, bit_epoch: int):
    """O(n) scalar body DP for all-Perfect zero-Great geometries (Timeline Precise and non_fever_base == 0).
    Every body state has at most one (ng=0, fg=0) row, avoiding queue, packet, pair-table and cone allocations."""
    perfect_valid = ends.perfect_valid
    perfect_e = ends.perfect_e
    perfect_exit_e = ends.perfect_exit_e
    cap = (n - 98) if n > 100 else 1
    body_values = np.empty((cap, 3), dtype=np.uint64)
    body_values[0, 0] = 0
    body_values[0, 1] = 0
    body_values[0, 2] = 0
    body_starts = np.zeros(n + 1, dtype=np.int32)
    body_counts = np.zeros(n + 1, dtype=np.int32)
    body_counts[n] = 1
    cursor = 1
    states = 0
    generated = 0
    retained = 1
    for state in range(n - 1, 99, -1):
        if not reachable[state]:
            continue
        states += 1
        activation = state + offset
        if activation < n and perfect_valid[activation] != 0:
            edge_e = int(perfect_e[activation])
            lo_e = int(perfect_exit_e[activation])
            if edge_e < lo_e:
                lo_e = edge_e
            best_bf = -1
            if lo_e == edge_e:
                if body_counts[lo_e] > 0:
                    best_bf = int(body_values[body_starts[lo_e], 0]) + lo_e - activation
            else:
                for end in range(lo_e, edge_e + 1):
                    if body_counts[end] > 0:
                        cand = int(body_values[body_starts[end], 0]) + end - activation
                        if cand > best_bf:
                            best_bf = cand
            if best_bf >= 0:
                generated += 1
                body_starts[state] = cursor
                body_values[cursor, 0] = np.uint64(best_bf)
                body_values[cursor, 1] = np.uint64(0)
                body_values[cursor, 2] = np.uint64(0)
                cursor += 1
        body_counts[state] = 1
        retained += 1
    return body_values, body_starts, body_counts, states, generated, retained, 1, pair_epoch, bit_epoch


@njit(cache=True, nogil=True)
def _body_tails(n: int, families, reachable, region, ends, scratch):
    """The tail frontier of every reachable body state, states n - 1 down to 100: rows (body fever, body Greats, fever
    Greats) of `body_values` (uint64[cap, 3]), addressed per state by `body_starts`/`body_counts` (int32[n + 1]).
    State n holds the zero tail of a play that never activates again, and a state with no candidate shares it.
    `scratch` is a `_BodyScratch` carrying the admitted pair/Fenwick workspaces and geometry bounds.

    Returns (body_values, body_starts, body_counts, states evaluated, rows generated, rows retained, the largest
    frontier, updated pair_epoch, updated bit_epoch)."""
    pair_mod, max_eg_width = scratch.pair_mod, scratch.max_eg_width
    best_fever_by_pair, pair_stamp, touched_pair, pair_epoch = (
        scratch.pairs.values, scratch.pairs.stamps, scratch.pairs.touched, scratch.pairs.epoch
    )
    bit_values, bit_stamps, bit_epoch, sort_bits = (
        scratch.fenwick.values, scratch.fenwick.stamps, scratch.fenwick.epoch, scratch.fenwick.sort_bits
    )
    family_count = families.shape[0]
    if (
        family_count == 1
        and families[0, 0] == _PERFECT_FAMILY
        and families[0, 2] == families[0, 3]
        and families[0, 1] == -2 * families[0, 2]
        and max_eg_width == 0
    ):
        return _body_tails_scalar(n, int(families[0, 2]), reachable, ends, pair_epoch, bit_epoch)
    perfect_valid, late_valid = ends.perfect_valid, ends.late_valid
    perfect_e, late_e = ends.perfect_e, ends.late_e
    eg_perfect_e, eg_late_e = ends.eg_perfect_e, ends.eg_late_e
    perfect_exit_e, late_exit_e = ends.perfect_exit_e, ends.late_exit_e
    key_starts, key_rows = region.key_starts, region.key_rows
    perfect_end_by_hit, great_end_by_hit = region.perfect_end_by_hit, region.great_end_by_hit

    body_values = np.empty((1024, 3), dtype=np.uint64)
    body_values[0, 0] = 0
    body_values[0, 1] = 0
    body_values[0, 2] = 0
    body_starts = np.zeros(n + 1, dtype=np.int32)
    body_counts = np.zeros(n + 1, dtype=np.int32)
    body_counts[n] = 1
    cursor = 1
    queue = np.empty((max(1, family_count), 16, 4), dtype=np.int64)
    heads = np.zeros(max(1, family_count), dtype=np.int64)
    tails = np.zeros(max(1, family_count), dtype=np.int64)
    next_push = np.full(max(1, family_count), n - 1, dtype=np.int64)
    packet = np.empty((64, 3), dtype=np.int64)
    kept = np.empty((1024, 4), dtype=np.int64)
    cone_cap = 64
    cone_scores = np.empty((cone_cap, 8), dtype=np.float64)
    cone_sums = np.empty(cone_cap, dtype=np.float64)
    cone_order = np.empty(cone_cap, dtype=np.int64)
    cone_meta = np.empty((cone_cap, 3), dtype=np.int64)
    cone_mask = np.empty(cone_cap, dtype=np.uint8)
    states = 0
    generated = 0
    retained = 1
    largest = 1
    max_queue_fg = 0
    pair_size = best_fever_by_pair.shape[0]
    for state in range(n - 1, 99, -1):
        if not reachable[state]:
            continue
        for family in range(family_count):
            kind, defect, first_offset = families[family, 0], families[family, 1], families[family, 2]
            newest = state + families[family, 3]
            head = heads[family]
            tail_end = tails[family]
            while head < tail_end and queue[family, head, 3] > newest:
                head += 1
            heads[family] = head
            first_push = min(next_push[family], newest - first_offset) + first_offset
            next_push[family] = state - 1
            for activation in range(first_push, state + first_offset - 1, -1):
                if activation >= n:
                    continue
                run_start, great_end = 0, 0
                if kind == _REGION_FAMILY:
                    k = 2 * first_offset + defect + 1
                    run_start = activation - k + 1
                    section_start = activation - first_offset + 1
                    key = -1
                    for candidate in range(key_starts[activation], key_starts[activation + 1]):
                        if (
                            key_rows[candidate, _ROW_LATE_HIT] >= 0
                            and key_rows[candidate, _KEY_FIRST_SECTION] <= section_start
                            and section_start <= key_rows[candidate, _KEY_LAST_SECTION]
                        ):
                            key = candidate
                            break
                    if key < 0:
                        continue
                    edge_e, eg_e = region_edge(
                        n, activation, key_rows[key, _ROW_LATE_HIT], key_rows[key, _ROW_PERFECT_HIT], perfect_end_by_hit,
                        great_end_by_hit,
                    )
                    if edge_e < 0:
                        continue
                    great_end = key_rows[key, _ROW_GREAT_END]
                    lo_e = min(late_exit_e[activation], edge_e)
                elif perfect_valid[activation] == 0:
                    continue
                elif kind == _PERFECT_FAMILY:
                    edge_e, eg_e = perfect_e[activation], eg_perfect_e[activation]
                    lo_e = min(perfect_exit_e[activation], edge_e)
                else:
                    if late_valid[activation] == 0:
                        continue
                    edge_e, eg_e = late_e[activation], eg_late_e[activation]
                    if not late_edge_extends(perfect_e[activation], edge_e, eg_e, eg_perfect_e[activation]):
                        continue
                    lo_e = min(late_exit_e[activation], edge_e)

                if lo_e == eg_e:
                    need = int(body_counts[lo_e])
                    if need <= 0:
                        continue
                    n_ends, only_end = 1, lo_e
                else:
                    need, n_ends, only_end = 0, 0, lo_e
                    for end in range(lo_e, eg_e + 1):
                        c_end = int(body_counts[end])
                        if c_end > 0:
                            need += c_end
                            n_ends += 1
                            only_end = end
                    if need == 0:
                        continue
                if need > packet.shape[0]:
                    packet = _rows_ensure(packet, 0, need)
                is_region = kind == _REGION_FAMILY
                if is_region:
                    bg_lo = run_start if run_start > 100 else 100
                    bg_hi = great_end if great_end < n else n
                    body_great_run = bg_hi - bg_lo if bg_hi > bg_lo else 0
                    act_extra = 1 if (activation < run_start or activation >= great_end) else 0
                    fg_run_lo = activation if activation > run_start else run_start
                    normal_base = 2 * activation + body_great_run - 2 * first_offset
                else:
                    act_extra, fg_run_lo, normal_base = 0, 0, 2 * activation + defect
                reg_info = _RegionShift(kind, normal_base, act_extra, fg_run_lo, great_end)
                if n_ends == 1:
                    bf_sh, ng_sh, fg_sh = _body_end_shifts(only_end, activation, edge_e, is_region, reg_info)
                    st = int(body_starts[only_end])
                    for tail in range(need):
                        tfg = np.int64(body_values[st + tail, 2])
                        packet[tail, 0] = np.int64(body_values[st + tail, 0]) + bf_sh
                        packet[tail, 1] = np.int64(body_values[st + tail, 1]) - tfg + ng_sh
                        packet[tail, 2] = tfg + fg_sh
                    rows = need
                else:
                    written = 0
                    for end in range(lo_e, eg_e + 1):
                        cnt = int(body_counts[end])
                        if cnt <= 0:
                            continue
                        bf_sh, ng_sh, fg_sh = _body_end_shifts(end, activation, edge_e, is_region, reg_info)
                        st = int(body_starts[end])
                        for tail in range(cnt):
                            tfg = np.int64(body_values[st + tail, 2])
                            packet[written, 0] = np.int64(body_values[st + tail, 0]) + bf_sh
                            packet[written, 1] = np.int64(body_values[st + tail, 1]) - tfg + ng_sh
                            packet[written, 2] = tfg + fg_sh
                            written += 1
                    rows = _points_skyline(packet, 0, written)
                write = head
                if rows == 1:
                    p0, p1, p2 = packet[0, 0], packet[0, 1], packet[0, 2]
                    for queued in range(head, tail_end):
                        if p0 >= queue[family, queued, 0] and p1 <= queue[family, queued, 1] and p2 <= queue[family, queued, 2]:
                            continue
                        if write != queued:
                            queue[family, write, 0] = queue[family, queued, 0]
                            queue[family, write, 1] = queue[family, queued, 1]
                            queue[family, write, 2] = queue[family, queued, 2]
                            queue[family, write, 3] = queue[family, queued, 3]
                        write += 1
                else:
                    max_p0, min_p1, min_p2 = packet[0, 0], packet[0, 1], packet[0, 2]
                    for p in range(1, rows):
                        if packet[p, 0] > max_p0:
                            max_p0 = packet[p, 0]
                        if packet[p, 1] < min_p1:
                            min_p1 = packet[p, 1]
                        if packet[p, 2] < min_p2:
                            min_p2 = packet[p, 2]
                    for queued in range(head, tail_end):
                        q0, q1, q2 = queue[family, queued, 0], queue[family, queued, 1], queue[family, queued, 2]
                        dominated = False
                        if q0 <= max_p0 and q1 >= min_p1 and q2 >= min_p2:
                            for p in range(rows):
                                if packet[p, 0] >= q0 and packet[p, 1] <= q1 and packet[p, 2] <= q2:
                                    dominated = True
                                    break
                        if not dominated:
                            if write != queued:
                                queue[family, write, 0] = q0
                                queue[family, write, 1] = q1
                                queue[family, write, 2] = q2
                                queue[family, write, 3] = queue[family, queued, 3]
                            write += 1
                if write + rows > queue.shape[1]:
                    for queued in range(head, write):
                        queue[family, queued - head, 0] = queue[family, queued, 0]
                        queue[family, queued - head, 1] = queue[family, queued, 1]
                        queue[family, queued - head, 2] = queue[family, queued, 2]
                        queue[family, queued - head, 3] = queue[family, queued, 3]
                    write -= head
                    head = 0
                    if write + rows > queue.shape[1]:
                        capacity = queue.shape[1]
                        while capacity < write + rows:
                            capacity *= 2
                        grown = np.empty((queue.shape[0], capacity, 4), dtype=np.int64)
                        grown[:, : queue.shape[1]] = queue
                        queue = grown
                for p in range(rows):
                    fg_p = packet[p, 2]
                    queue[family, write, 0] = packet[p, 0]
                    queue[family, write, 1] = packet[p, 1]
                    queue[family, write, 2] = fg_p
                    queue[family, write, 3] = activation
                    if fg_p > max_queue_fg:
                        max_queue_fg = int(fg_p)
                    write += 1
                heads[family] = head
                tails[family] = write
                tail_end = write

        states += 1
        total_live = 0
        only_fam = -1
        for f_i in range(family_count):
            cnt_f = tails[f_i] - heads[f_i]
            if cnt_f > 0:
                total_live += cnt_f
                only_fam = f_i
        frontier = 1
        if total_live == 1:
            generated += 1
            r_idx = heads[only_fam]
            normal_great = queue[only_fam, r_idx, 1] - 2 * state
            if normal_great >= 0:
                fever_great = queue[only_fam, r_idx, 2]
                if fever_great < 0 or fever_great >= pair_mod:
                    raise ValueError("FG response body skyline fever-great exceeded pair radix")
                if normal_great * pair_mod + fever_great >= pair_size:
                    raise ValueError("FG response body skyline pair bound was too small")
                if cursor + 1 > body_values.shape[0]:
                    body_values = _rows_ensure(body_values, cursor, 1)
                body_starts[state] = cursor
                body_values[cursor, 0] = np.uint64(queue[only_fam, r_idx, 0])
                body_values[cursor, 1] = np.uint64(normal_great + fever_great)
                body_values[cursor, 2] = np.uint64(fever_great)
                cursor += 1
        elif total_live > 1:
            pair_epoch += 1
            live_mod = max_queue_fg + 1 if max_queue_fg < pair_mod else pair_mod
            touched, read = touch_body_rows(
                queue, heads, tails, state, (live_mod, pair_epoch), pair_stamp, best_fever_by_pair, touched_pair
            )
            generated += read
            if touched > 0:
                if touched > kept.shape[0]:
                    kept = _rows_ensure(kept, 0, touched)
                if live_mod > 1:
                    bit_epoch += 1
                frontier = _reduce_touched_pairs_inplace(
                    live_mod,
                    touched_pair,
                    touched,
                    best_fever_by_pair,
                    _FenwickWorkspace(bit_values, bit_stamps, bit_epoch, sort_bits),
                    kept,
                )
                if frontier >= 2:
                    if frontier > cone_cap:
                        while cone_cap < frontier:
                            cone_cap *= 2
                        cone_scores = np.empty((cone_cap, 8), dtype=np.float64)
                        cone_sums = np.empty(cone_cap, dtype=np.float64)
                        cone_order = np.empty(cone_cap, dtype=np.int64)
                        cone_meta = np.empty((cone_cap, 3), dtype=np.int64)
                        cone_mask = np.empty(cone_cap, dtype=np.uint8)
                    frontier = _body_cone_filter_buf(
                        kept, frontier, cone_scores, cone_sums, cone_order, cone_meta, cone_mask
                    )
                if cursor + frontier > body_values.shape[0]:
                    body_values = _rows_ensure(body_values, cursor, frontier)
                body_starts[state] = cursor
                for row in range(frontier):
                    fg_v = kept[row, 2]
                    body_values[cursor + row, 0] = np.uint64(kept[row, 0])
                    body_values[cursor + row, 1] = np.uint64(kept[row, 1] + fg_v)
                    body_values[cursor + row, 2] = np.uint64(fg_v)
                cursor += frontier
        body_counts[state] = frontier
        retained += frontier
        largest = max(largest, frontier)
    return body_values, body_starts, body_counts, states, generated, retained, largest, pair_epoch, bit_epoch
