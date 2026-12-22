"""Head entries and state points."""

import numpy as np
from numba import njit

from .producer_activation import (
    _HEAD_ACTIVATION,
    _HEAD_OFFSET,
    _ROW_GREAT_END,
    _ROW_LATE_HIT,
    _ROW_PERFECT_HIT,
    _range_mask,
    _rows_ensure,
    _single_head_mask,
    late_edge_extends,
    pack_edge,
    pack_edge_eg,
)
from .producer_body import _points_skyline
from .producer_region import region_edge


@njit(cache=True, nogil=True, inline="always")
def _add_entry(entries, count: int, activation: int, section_ends, run, activation_great_idx: int) -> int:
    """Write one activation section into reserved rows: (activation, base end, earliest early end, early-Great reach,
    Great run start, Great run end, the activation's own Great or -1). Its ends are base_e, every e in
    [exit_e, base_e) and every e in (base_e, eg_e]."""
    base_e, exit_e, eg_e = section_ends
    great_start, great_end = run
    entries[count, 0] = activation
    entries[count, 1] = base_e
    entries[count, 2] = min(exit_e, base_e)
    entries[count, 3] = eg_e
    entries[count, 4] = great_start
    entries[count, 5] = great_end
    entries[count, 6] = activation_great_idx
    return count + 1


@njit(cache=True, nogil=True)
def _section_entries(
    entries, count: int, section, fills, forced, activation_forced, ends, use_forced_great_timing_i: int
):
    """Every action's activation sections for one section starting at `section_start` (activation = state + fill):
    the Perfect activation and, when it carries more than that edge (see late_edge_extends), the late-Great
    one."""
    n, action_count, state, section_start = section
    entries = _rows_ensure(entries, int(count), 2 * action_count)
    prev_fill = -1
    prev_edge_e = -1
    prev_activation_fill = -1
    prev_activation_e = -1
    prev_activation_prefix = -1
    for action_idx in range(action_count):
        fill = int(fills[action_idx])
        activation = state + fill
        if activation >= n:
            break
        if activation < section_start:
            continue
        forced_count = int(forced[action_idx])
        # forced_count < 0 = region-3 sentinel from the compaction: the forced run would swallow or pre-cross the
        # Perfect activation; the normal edge (and its early-Great extension) must not exist. Late-activation
        # variants gate separately on their own sentinel.
        if int(ends.perfect_valid[activation]) == 0 or forced_count < 0:
            edge_e = -1
        else:
            edge_e = int(ends.perfect_e[activation])
        if edge_e >= 0 and (fill != prev_fill or edge_e != prev_edge_e):
            prev_fill = fill
            prev_edge_e = edge_e
            count = _add_entry(
                entries,
                count,
                activation,
                (edge_e, int(ends.perfect_exit_e[activation]), int(ends.eg_perfect_e[activation])),
                (section_start, min(n, section_start + forced_count)),
                -1,
            )
        prefix_forced = int(activation_forced[action_idx])
        activation_e = -1
        if use_forced_great_timing_i != 0 and prefix_forced >= 0:
            if int(ends.late_valid[activation]) != 0:
                activation_e = int(ends.late_e[activation])
        if not late_edge_extends(
            edge_e, activation_e, int(ends.eg_late_e[activation]), int(ends.eg_perfect_e[activation])
        ):
            continue
        if (
            fill == prev_activation_fill
            and activation_e == prev_activation_e
            and prefix_forced == prev_activation_prefix
        ):
            continue
        prev_activation_fill = fill
        prev_activation_e = activation_e
        prev_activation_prefix = prefix_forced
        count = _add_entry(
            entries,
            count,
            activation,
            (activation_e, int(ends.late_exit_e[activation]), int(ends.eg_late_e[activation])),
            (section_start, min(n, section_start + prefix_forced)),
            activation,
        )
    return entries, int(count)


@njit(cache=True, nogil=True)
def _region2_entries(entries, count: int, n: int, section_start: int, region, perfect_exit_e, late_exit_e):
    """The region-run activation sections of one head section start (a forced-Great run moves the activation): the
    region table's head rows for `section_start`, each finished for this fever time (its ends and early-Great
    reach)."""
    head_starts, head_rows = region.head_starts, region.head_rows
    entries = _rows_ensure(entries, count, head_starts[section_start + 1] - head_starts[section_start])
    for row in range(head_starts[section_start], head_starts[section_start + 1]):
        activation = int(head_rows[row, _HEAD_ACTIVATION])
        late_hit = int(head_rows[row, _ROW_LATE_HIT])
        edge_e, eg_e = region_edge(
            n, activation, late_hit, int(head_rows[row, _ROW_PERFECT_HIT]), region.perfect_end_by_hit,
            region.great_end_by_hit,
        )
        if edge_e < 0:
            continue
        exit_e = perfect_exit_e if late_hit < 0 else late_exit_e
        count = _add_entry(
            entries,
            count,
            activation,
            (edge_e, int(exit_e[activation]), eg_e),
            (section_start + int(head_rows[row, _HEAD_OFFSET]), int(head_rows[row, _ROW_GREAT_END])),
            activation if late_hit >= 0 else -1,
        )
    return entries, count


@njit(cache=True, nogil=True, inline="always")
def mask_hash(w0, w1, w2, w3):
    h = w0 * np.uint64(0x9E3779B97F4A7C15)
    h = (h ^ (h >> np.uint64(29)) ^ w1) * np.uint64(0xBF58476D1CE4E5B9)
    h = (h ^ (h >> np.uint64(31)) ^ w2) * np.uint64(0x94D049BB133111EB)
    h = (h ^ (h >> np.uint64(29)) ^ w3) * np.uint64(0x9E3779B97F4A7C15)
    return h ^ (h >> np.uint64(32))


@njit(cache=True, nogil=True, inline="always")
def _intern_reserved(slots, masks, patterns: int, w0, w1, w2, w3):
    """Id of the head-mask pattern (w0..w3) in an open-addressing table with room for one more pattern; a new pattern
    gets the next id. Returns (id, patterns)."""
    cap = slots.shape[0]
    slot = np.int64(mask_hash(w0, w1, w2, w3) & np.uint64(cap - 1))
    while True:
        pid = int(slots[slot])
        if pid < 0:
            slots[slot] = patterns
            masks[patterns, 0] = w0
            masks[patterns, 1] = w1
            masks[patterns, 2] = w2
            masks[patterns, 3] = w3
            return patterns, patterns + 1
        if masks[pid, 0] == w0 and masks[pid, 1] == w1 and masks[pid, 2] == w2 and masks[pid, 3] == w3:
            return pid, patterns
        slot = (slot + 1) & (cap - 1)


@njit(cache=True, nogil=True)
def _pattern_id(slots, masks, patterns: int, w0, w1, w2, w3):
    """`_intern_reserved` on tables that grow as needed. Returns (slots, masks, id, patterns)."""
    if 2 * (patterns + 1) > slots.shape[0]:
        cap = 2 * slots.shape[0]
        slots = np.full(cap, -1, dtype=np.int64)
        for pid in range(patterns):
            slot = np.int64(
                mask_hash(masks[pid, 0], masks[pid, 1], masks[pid, 2], masks[pid, 3]) & np.uint64(cap - 1)
            )
            while slots[slot] >= 0:
                slot = (slot + 1) & (cap - 1)
            slots[slot] = pid
    if patterns >= masks.shape[0]:
        grown = np.empty((2 * masks.shape[0], 4), dtype=np.uint64)
        grown[:patterns] = masks[:patterns]
        masks = grown
    pid, patterns = _intern_reserved(slots, masks, patterns, w0, w1, w2, w3)
    return slots, masks, pid, patterns


@njit(cache=True, nogil=True)
def _entry_end_points(points, m: int, slots, masks, patterns: int, edge, end_e: int, head):
    """The candidates of one edge ending at `end_e`, joined with that state's tail frontier: body tail points, the
    terminal state (the edge alone), or a head state's rows (their masks combine with the edge's)."""
    body_values, body_starts, body_counts, head_pool, head_state_start, head_state_count, head_limit = head
    if end_e >= 100 or end_e >= int(head_limit):
        slots, masks, pid, patterns = _pattern_id(slots, masks, patterns, edge[0], edge[1], edge[2], edge[3])
        bf0 = np.int64(edge[4])
        ng0 = np.int64(edge[5]) - np.int64(edge[6])
        fg0 = np.int64(edge[6])
        if end_e >= 100:
            tails = int(body_counts[end_e])
            start = int(body_starts[end_e])
            points = _rows_ensure(points, m, tails)
            for idx in range(tails):
                points[m, 0] = bf0 + np.int64(body_values[start + idx, 0])
                points[m, 1] = ng0 + np.int64(body_values[start + idx, 1]) - np.int64(body_values[start + idx, 2])
                points[m, 2] = fg0 + np.int64(body_values[start + idx, 2])
                points[m, 3] = pid
                m += 1
        else:
            points = _rows_ensure(points, m, 1)
            points[m, 0] = bf0
            points[m, 1] = ng0
            points[m, 2] = fg0
            points[m, 3] = pid
            m += 1
        return points, m, slots, masks, int(patterns)
    start = int(head_state_start[end_e])
    rows = int(head_state_count[end_e])
    points = _rows_ensure(points, m, rows)
    for idx in range(rows):
        row = start + idx
        slots, masks, pid, patterns = _pattern_id(
            slots,
            masks,
            patterns,
            edge[0] | head_pool[row, 0],
            edge[1] | head_pool[row, 1],
            edge[2] | head_pool[row, 2],
            edge[3] | head_pool[row, 3],
        )
        bg = np.int64(edge[5]) + np.int64(head_pool[row, 5])
        bfg = np.int64(edge[6]) + np.int64(head_pool[row, 6])
        points[m, 0] = np.int64(edge[4]) + np.int64(head_pool[row, 4])
        points[m, 1] = bg - bfg
        points[m, 2] = bfg
        points[m, 3] = pid
        m += 1
    return points, m, slots, masks, int(patterns)


@njit(cache=True, nogil=True, inline="always")
def _pattern_dominates(masks, q: int, p: int) -> bool:
    """Whether head pattern q can dominate pattern p: equal fever/Great overlap, q's fever mask a superset and its
    Great mask a subset of p's (a same-pattern pair qualifies)."""
    return (
        (masks[q, 0] & masks[q, 2]) == (masks[p, 0] & masks[p, 2])
        and (masks[q, 1] & masks[q, 3]) == (masks[p, 1] & masks[p, 3])
        and (masks[p, 0] & ~masks[q, 0]) == 0
        and (masks[p, 1] & ~masks[q, 1]) == 0
        and (masks[q, 2] & ~masks[p, 2]) == 0
        and (masks[q, 3] & ~masks[p, 3]) == 0
    )


@njit(cache=True, nogil=True, inline="always")
def _int_slot(slot_key, key: int, cap: int) -> int:
    """The slot of a non-negative key in an open-addressing table (`slot_key` = -1 when empty): the slot holding it,
    else the empty slot where it goes."""
    slot = np.int64((np.uint64(key) * np.uint64(0x9E3779B97F4A7C15)) >> np.uint64(32)) & (cap - 1)
    while slot_key[slot] >= 0 and slot_key[slot] != key:
        slot = (slot + 1) & (cap - 1)
    return slot


@njit(cache=True, nogil=True)
def _state_points(entries, count: int, n: int, head, scratch):
    """All candidate points (body fever, normal Greats, fever Greats, pattern id) of one state's activation sections.

    Sections whose activation and ends all lie in the body with constant Great overlap are grouped by their
    (exit, early-Great) window pair: dominated group members are dropped in-place (insertion sort when <= 32), and
    each window copies single-end tail slices directly or reduces multi-end slices via `_points_skyline`.
    Returns (points, m, patterns, slots, masks, arena)."""
    points, slots, masks, arena = scratch
    width = n + 2
    rows = max(1, count)
    cap = slots.shape[0]
    while cap < 2 * rows:
        cap *= 2
    if cap != slots.shape[0]:
        slots = np.empty(cap, dtype=np.int64)
    slots[:] = -1
    if masks.shape[0] < rows:
        masks = np.empty((rows, 4), dtype=np.uint64)
    patterns = 0
    info = np.empty((rows, 4), dtype=np.int64)
    table_cap = 16
    while table_cap < 2 * rows:
        table_cap *= 2
    table_key = np.full(table_cap, -1, dtype=np.int64)
    table_head = np.empty(table_cap, dtype=np.int64)
    group_slots = np.empty(rows, dtype=np.int64)
    members = np.empty(rows, dtype=np.int64)
    member_key = np.empty(rows, dtype=np.int64)
    member_radix = n + 2
    groups = 0
    prev_pid = -1
    for idx in range(count):
        info[idx, 0] = -1
        activation, base_e, lo_e, eg_e = entries[idx, 0], entries[idx, 1], entries[idx, 2], entries[idx, 3]
        great_start, great_end, agi = entries[idx, 4], entries[idx, 5], entries[idx, 6]
        if activation < 100 or lo_e < 100:
            continue
        run_lo = max(int(activation), int(great_start), 100)
        overlap_base = max(0, min(int(base_e), int(great_end), n) - run_lo)
        if max(0, min(int(lo_e), int(great_end), n) - run_lo) != overlap_base:
            continue
        if eg_e > base_e and max(0, min(int(eg_e), int(great_end), n) - run_lo) != overlap_base:
            continue
        if great_start < 100 and great_end > great_start:
            great_lo, great_hi = _range_mask(int(great_start), int(great_end), n)
        else:
            great_lo, great_hi = np.uint64(0), np.uint64(0)
        if 0 <= agi < 100:
            act_lo, act_hi = _single_head_mask(int(agi), n)
            great_lo |= act_lo
            great_hi |= act_hi
        bg_lo = great_start if great_start > 100 else 100
        bg_hi = great_end if great_end < n else n
        body_great = bg_hi - bg_lo if bg_hi > bg_lo else 0
        edge_ng = body_great - overlap_base
        edge_fg = overlap_base
        if agi >= activation and agi < min(base_e, n) and (agi < great_start or agi >= great_end):
            edge_fg += 1
        if (
            prev_pid >= 0
            and masks[prev_pid, 0] == np.uint64(0)
            and masks[prev_pid, 1] == np.uint64(0)
            and masks[prev_pid, 2] == great_lo
            and masks[prev_pid, 3] == great_hi
        ):
            pid = prev_pid
        else:
            pid, patterns = _intern_reserved(slots, masks, patterns, np.uint64(0), np.uint64(0), great_lo, great_hi)
        prev_pid = pid
        key = (lo_e * width + base_e) * width + (eg_e if eg_e > base_e else 0)
        info[idx, 0] = pid
        info[idx, 1] = edge_ng
        info[idx, 2] = edge_fg
        info[idx, 3] = -1
        slot = _int_slot(table_key, int(key), table_cap)
        if table_key[slot] < 0:
            table_key[slot] = key
            group_slots[groups] = slot
            groups += 1
        else:
            info[idx, 3] = table_head[slot]
        table_head[slot] = idx
    body_values, body_starts, body_counts = head.body_values, head.body_starts, head.body_counts
    m = 0
    for group in range(groups):
        first = table_head[group_slots[group]]
        member_count = 0
        idx = first
        while idx >= 0:
            members[member_count] = idx
            member_key[member_count] = info[idx, 1] * member_radix + info[idx, 2]
            member_count += 1
            idx = info[idx, 3]
        if member_count > 1:
            if member_count <= 32:
                for i in range(1, member_count):
                    mi = members[i]
                    ki = member_key[i]
                    j = i - 1
                    while j >= 0 and member_key[j] > ki:
                        members[j + 1] = members[j]
                        member_key[j + 1] = member_key[j]
                        j -= 1
                    members[j + 1] = mi
                    member_key[j + 1] = ki
            else:
                member_order = np.argsort(member_key[:member_count])
                tmp_members = members[:member_count].copy()
                for i in range(member_count):
                    members[i] = tmp_members[member_order[i]]
            for apos in range(member_count):
                a_idx = members[apos]
                if info[a_idx, 0] < 0:
                    continue
                a_activation = entries[a_idx, 0]
                a_normal = info[a_idx, 1]
                a_fever = info[a_idx, 2]
                for bpos in range(member_count):
                    b_idx = members[bpos]
                    if info[b_idx, 1] > a_normal:
                        break
                    if (
                        b_idx != a_idx
                        and info[b_idx, 0] >= 0
                        and entries[b_idx, 0] <= a_activation
                        and info[b_idx, 2] <= a_fever
                        and _pattern_dominates(masks, info[b_idx, 0], info[a_idx, 0])
                    ):
                        info[a_idx, 0] = -2
                        break
        lo_e = int(entries[first, 2])
        base_e = int(entries[first, 1])
        eg_e = int(entries[first, 3])
        all_rows = 0
        for half in range(2 if eg_e > base_e else 1):
            w_lo = lo_e if half == 0 else base_e + 1
            w_hi = base_e if half == 0 else eg_e
            fg_base = -1 if half == 0 else base_e
            if w_lo == w_hi:
                need = int(body_counts[w_lo])
                n_ends, only_end = (1, w_lo) if need > 0 else (0, w_lo)
            else:
                need, n_ends, only_end = 0, 0, w_lo
                for end_e in range(w_lo, w_hi + 1):
                    tails = int(body_counts[end_e])
                    if tails > 0:
                        need += tails
                        n_ends += 1
                        only_end = end_e
            if need <= 0:
                continue
            if all_rows + need > arena.shape[0]:
                arena = _rows_ensure(arena, all_rows, need)
            if n_ends == 1:
                fg_sh = 0 if fg_base < 0 else only_end - fg_base
                st = int(body_starts[only_end])
                for tail in range(need):
                    tfg = np.int64(body_values[st + tail, 2])
                    arena[all_rows + tail, 0] = np.int64(body_values[st + tail, 0]) + only_end
                    arena[all_rows + tail, 1] = np.int64(body_values[st + tail, 1]) - tfg
                    arena[all_rows + tail, 2] = tfg + fg_sh
                all_rows += need
            else:
                written = all_rows
                for end_e in range(w_lo, w_hi + 1):
                    tails = int(body_counts[end_e])
                    if tails <= 0:
                        continue
                    fg_sh = 0 if fg_base < 0 else end_e - fg_base
                    st = int(body_starts[end_e])
                    for tail in range(tails):
                        tfg = np.int64(body_values[st + tail, 2])
                        arena[written, 0] = np.int64(body_values[st + tail, 0]) + end_e
                        arena[written, 1] = np.int64(body_values[st + tail, 1]) - tfg
                        arena[written, 2] = tfg + fg_sh
                        written += 1
                all_rows = _points_skyline(arena, all_rows, written)
        idx = first
        while idx >= 0:
            if info[idx, 0] >= 0:
                activation = entries[idx, 0]
                pid, ng, fg = info[idx, 0], info[idx, 1], info[idx, 2]
                if m + all_rows > points.shape[0]:
                    points = _rows_ensure(points, m, all_rows)
                for row in range(all_rows):
                    points[m, 0] = arena[row, 0] - activation
                    points[m, 1] = arena[row, 1] + ng
                    points[m, 2] = arena[row, 2] + fg
                    points[m, 3] = pid
                    m += 1
            idx = info[idx, 3]
    for idx in range(count):
        if info[idx, 0] != -1:
            continue
        activation, base_e, lo_e, eg_e = entries[idx, 0], entries[idx, 1], entries[idx, 2], entries[idx, 3]
        great_start, great_end, agi = entries[idx, 4], entries[idx, 5], entries[idx, 6]
        points, m, slots, masks, patterns = _entry_end_points(
            points,
            m,
            slots,
            masks,
            patterns,
            pack_edge(n, int(activation), int(base_e), int(great_start), int(great_end), int(agi)),
            int(base_e),
            head,
        )
        for end_e in range(int(base_e) + 1, int(eg_e) + 1):
            edge = pack_edge_eg(
                n, int(activation), end_e, int(great_start), int(great_end), int(agi), int(base_e), end_e
            )
            points, m, slots, masks, patterns = _entry_end_points(
                points, m, slots, masks, patterns, edge, end_e, head
            )
        for end_e in range(int(lo_e), int(base_e)):
            edge = pack_edge(n, int(activation), end_e, int(great_start), int(great_end), int(agi))
            points, m, slots, masks, patterns = _entry_end_points(
                points, m, slots, masks, patterns, edge, end_e, head
            )
    return points, int(m), int(patterns), slots, masks, arena
