"""Song-invariant region cores and reachability."""

import numpy as np
from numba import njit

from .producer_activation import (
    _HEAD_ACTIVATION,
    _HEAD_OFFSET,
    _KEY_FIRST_SECTION,
    _KEY_LAST_SECTION,
    _ROW_GREAT_END,
    _ROW_LATE_HIT,
    _ROW_PERFECT_HIT,
    SongRegionCores,
    _clamped_end,
    _fill_window_holds,
    _later_notes_allow,
    _rows_ensure,
    activation_reachable_contiguous_run,
    fill_crossing_run,
    late_edge_extends,
    late_great_activation_hit_for_run,
    minimal_reachable_region_great_end,
    perfect_activation_hit_for_run,
    region2_k_scan_stop,
    region2_offset_for_count,
)


@njit(cache=True, nogil=True)
def has_shifted_head_region(section_start: int, raw_fever_fill: float) -> int:
    return 1 if section_start < 99 and int(np.ceil(raw_fever_fill)) > 1 else 0


@njit(cache=True, nogil=True)
def region_core_candidate_capacity(n: int, region_action_count: int, action_k, raw_fever_fill: float) -> int:
    """Exact count of offsets that can reach the region-core producer (allocation bound only)."""
    region_k_stop = region2_k_scan_stop(region_action_count, raw_fever_fill)
    if raw_fever_fill <= 0.0 or not np.isfinite(raw_fever_fill):
        raise ValueError("raw_fever_fill must be finite and > 0")
    if raw_fever_fill > float(n):
        return 0
    shifted_sections = min(99, n + 1) if int(np.ceil(raw_fever_fill)) > 1 else 0
    candidate_count = shifted_sections * region_action_count
    for action_idx in range(region_k_stop):
        k = int(action_k[action_idx])
        region_offset = region2_offset_for_count(0, k, raw_fever_fill, n)
        if region_offset < 1:
            continue
        section_count = max(0, n - region_offset - k + 1)
        candidate_count += section_count
        if region_offset == 1:
            candidate_count -= min(shifted_sections, section_count)
    if candidate_count > (n + 1) * max(1, region_action_count) * 2:
        raise ValueError("FG region-core candidate capacity exceeds its exhaustive bound")
    return candidate_count


@njit(cache=True, nogil=True)
def _region_run_core(n: int, section_start: int, offset: int, k: int, raw_fever_fill: float, timestamps, hit_times, lanes):
    """The core of the run of `k` forced Greats from `section_start` + `offset`, by the general route: its fill
    crossing, its minimal reachable Great end, its capped activation hits and the lane-aware reachability of its
    activation. Returns (activation, Great end, late-Great hit token, Perfect hit token), a token -1 where the run has
    no such hit, or activation -1 when the run is not valid."""
    run_start = section_start + offset
    activation, is_great = fill_crossing_run(section_start, run_start, k, raw_fever_fill, n)
    if activation < 0:
        return -1, -1, -1, -1
    perfect_candidates, great_candidates = hit_times.perfect_candidate_timestamps, hit_times.great_candidate_timestamps
    if is_great != 0:
        great_end, late_token = minimal_reachable_region_great_end(
            activation, section_start, run_start, raw_fever_fill, timestamps, hit_times, lanes, n
        )
        if great_end < 0:
            return -1, -1, -1, -1
        _hit, _valid, perfect_token = perfect_activation_hit_for_run(
            activation, timestamps, perfect_candidates, great_candidates, run_start, great_end - run_start, n
        )
        return activation, great_end, late_token, perfect_token
    great_end = min(n, run_start + k)
    if great_end <= run_start:
        return -1, -1, -1, -1
    perfect_hit, perfect_valid, perfect_token = perfect_activation_hit_for_run(
        activation, timestamps, perfect_candidates, great_candidates, run_start, great_end - run_start, n
    )
    if perfect_valid == 0 or not activation_reachable_contiguous_run(
        activation,
        float(perfect_hit),
        timestamps,
        hit_times,
        lanes,
        raw_fever_fill,
        (section_start, n, run_start, great_end - run_start),
        0,
    ):
        return -1, -1, -1, -1
    return activation, great_end, -1, perfect_token


@njit(cache=True, nogil=True)
def region_edge(n: int, activation: int, late_hit_id: int, perfect_hit_id: int, perfect_end_by_hit, great_end_by_hit):
    """A region run's edge at one fever time, from the ends its hits reach: (base end, early-Great end), both clamped
    to (activation, n], or (-1, -1) when the run has no edge there. `perfect_hit_id` is the token of its Perfect
    activation hit (-1: none), `late_hit_id` that of its late-Great activation hit (-1: a Perfect crosses the fill). A
    late-Great activation is kept only where it carries more than the Perfect one (late_edge_extends)."""
    perfect_e, perfect_eg_e = -1, -1
    if perfect_hit_id >= 0:
        perfect_e = _clamped_end(n, activation, int(perfect_end_by_hit[perfect_hit_id]))
        perfect_eg_e = _clamped_end(n, activation, int(great_end_by_hit[perfect_hit_id]))
    if late_hit_id < 0:
        return perfect_e, perfect_eg_e
    late_e = _clamped_end(n, activation, int(perfect_end_by_hit[late_hit_id]))
    late_eg_e = _clamped_end(n, activation, int(great_end_by_hit[late_hit_id]))
    if perfect_e >= 0 and not late_edge_extends(perfect_e, late_e, late_eg_e, perfect_eg_e):
        return -1, -1
    return late_e, late_eg_e


@njit(cache=True, nogil=True)
def song_region_cores(timestamps, hit_times):
    """Per-activation region-2 core values that depend only on the song, shared across every fill group.

    For each activation note: its first Great end with a valid late-Great hit (-1: none), its late-Great and Perfect
    hit tokens, its hit timestamp (float32), whether the hit and later notes are legal, and whether the Greats before
    it are legal."""
    n = timestamps.shape[0]
    great_floor = hit_times.great_floor_timestamps
    perfect_candidates = hit_times.perfect_candidate_timestamps
    great_candidates = hit_times.great_candidate_timestamps
    late_great_floor = hit_times.late_great_floor_timestamps
    core_great_end = np.full(n, -1, dtype=np.int32)
    core_late_token = np.full(n, -1, dtype=np.int32)
    core_perfect_token = np.full(n, -1, dtype=np.int32)
    core_hit = np.zeros(n, dtype=np.float32)
    core_flags = np.zeros(n, dtype=np.uint8)  # bit 1: legal, bit 2: greats_before_legal
    for activation in range(n):
        hit_high = great_candidates[activation]
        last_great_end = activation + 1
        while last_great_end < n and perfect_candidates[last_great_end] < hit_high:
            last_great_end += 1
        great_end = -1
        hit, late_token = 0.0, -1
        for candidate in range(activation + 1, last_great_end + 1):
            hit, valid, late_token = late_great_activation_hit_for_run(
                activation, timestamps, perfect_candidates, great_candidates, late_great_floor, activation,
                candidate - activation, n,
            )
            if valid != 0:
                great_end = candidate
                break
        if great_end < 0:
            continue
        h_a = np.float32(hit)
        legal = not (h_a < great_floor[activation] or h_a > great_candidates[activation]) and _later_notes_allow(
            activation, h_a, timestamps, perfect_candidates, great_candidates, (activation, great_end, n)
        )
        greats_before_legal = activation == 0 or not (great_floor[activation - 1] > h_a)
        _hit, _valid, perfect_token = perfect_activation_hit_for_run(
            activation, timestamps, perfect_candidates, great_candidates, activation, great_end - activation, n
        )
        core_great_end[activation] = great_end
        core_late_token[activation] = late_token
        core_perfect_token[activation] = perfect_token
        core_hit[activation] = h_a
        core_flags[activation] = np.uint8((1 if legal else 0) | (2 if greats_before_legal else 0))
    return SongRegionCores(core_great_end, core_late_token, core_perfect_token, core_hit, core_flags)


@njit(cache=True, nogil=True)
def _region_core_table(action_k, raw_fever_fill: float, timestamps, hit_times, lanes, song_cores):
    """Compiled region-core builder reusing precomputed `song_region_cores` across all fill groups of one song.

    When all region-2 runs advance `run_reach` by 1 and every activation's fast-path prefix test holds across its
    valid run range (the 95%+ common case outside the first 100 head sections), the entire run loop collapses to one
    O(1) key interval instead of O(K) per activation."""
    n = timestamps.shape[0]
    actions = action_k.shape[0]
    if lanes.shape[0] != n:
        raise ValueError("FG region-core lane rows must match n")
    if raw_fever_fill <= 0.0 or not np.isfinite(raw_fever_fill):
        raise ValueError("raw_fever_fill must be finite and > 0")
    head_limit = min(n, 100)
    head_starts = np.zeros(head_limit + 2, dtype=np.int64)
    key_starts = np.zeros(n + 1, dtype=np.int64)
    if raw_fever_fill > float(n):
        return head_starts, np.empty((0, 5), dtype=np.int32), key_starts, np.empty((0, 5), dtype=np.int32)
    perfect_floor = hit_times.perfect_floor_timestamps
    perfect_candidates, great_candidates = hit_times.perfect_candidate_timestamps, hit_times.great_candidate_timestamps
    core_great_end = song_cores.great_end
    core_late_token = song_cores.late_token
    core_perfect_token = song_cores.perfect_token
    core_hit = song_cores.hit
    core_flags = song_cores.flags
    first_later_section = int(np.ceil(raw_fever_fill)) + 1

    run_action = np.empty(actions, dtype=np.int64)
    run_k = np.empty(actions, dtype=np.int64)
    run_reach = np.empty(actions, dtype=np.int64)
    run_fills = np.empty(actions, dtype=np.bool_)
    runs = 0
    unit_runs = True
    for action in range(region2_k_scan_stop(actions, raw_fever_fill)):
        k = int(action_k[action])
        offset = region2_offset_for_count(0, k, raw_fever_fill, n + k + 2)
        if offset < 1:
            continue
        reach = offset + k - 1
        fills = _fill_window_holds(raw_fever_fill, reach, k - 1, True)
        if not fills:
            unit_runs = False
        if runs > 0 and (reach != run_reach[runs - 1] + 1 or k < run_k[runs - 1]):
            unit_runs = False
        run_action[runs] = action
        run_k[runs] = k
        run_reach[runs] = reach
        run_fills[runs] = fills
        runs += 1
    if runs == 0:
        unit_runs = False
    max_section = int(np.floor(float(n) - raw_fever_fill))
    while max_section >= 0 and raw_fever_fill > float(n - max_section):
        max_section -= 1
    while max_section + 1 < n and not (raw_fever_fill > float(n - (max_section + 1))):
        max_section += 1

    keys = np.empty((n + 64, 6), dtype=np.int32)
    key_count = 0
    head_runs = np.full(((head_limit + 1) * max(1, runs), 3), -1, dtype=np.int32)
    first_reach = run_reach[0] if runs > 0 else 0
    last_k = run_k[runs - 1] if runs > 0 else 0
    for activation in range(n):
        great_end = int(core_great_end[activation])
        if great_end < 0:
            continue
        late_token = int(core_late_token[activation])
        perfect_token = int(core_perfect_token[activation])
        h_a = core_hit[activation]
        flags = core_flags[activation]
        legal = (flags & np.uint8(1)) != 0
        greats_before_legal = (flags & np.uint8(2)) != 0

        if unit_runs and legal and (greats_before_legal or last_k < 2):
            r_hi = activation - first_reach
            if r_hi >= runs:
                r_hi = runs - 1
            r_lo = activation - first_reach - max_section
            if r_lo < 0:
                r_lo = 0
            if r_lo <= r_hi:
                min_sec = activation - run_reach[r_hi]
                if min_sec > head_limit and not (perfect_floor[activation - run_k[r_lo]] > h_a):
                    if key_count == keys.shape[0]:
                        keys = _rows_ensure(keys, key_count, 1)
                    keys[key_count, 0] = activation
                    keys[key_count, 1] = min_sec
                    keys[key_count, 2] = activation - run_reach[r_lo]
                    keys[key_count, 3] = great_end
                    keys[key_count, 4] = late_token
                    keys[key_count, 5] = perfect_token
                    key_count += 1
                    continue

        open_key = -1
        for run in range(runs):
            section_start = activation - run_reach[run]
            if section_start < 0:
                continue
            k = run_k[run]
            run_start = activation - k + 1
            if (
                legal
                and run_fills[run]
                and not (raw_fever_fill > float(n - section_start))
                and not (perfect_floor[run_start - 1] > h_a)
                and (k < 2 or greats_before_legal)
            ):
                run_great_end, run_late, run_perfect = great_end, late_token, perfect_token
            else:
                run_great_end, run_late = minimal_reachable_region_great_end(
                    activation, section_start, run_start, raw_fever_fill, timestamps, hit_times, lanes, n
                )
                if run_great_end < 0:
                    continue
                _hit, _valid, run_perfect = perfect_activation_hit_for_run(
                    activation, timestamps, perfect_candidates, great_candidates, run_start, run_great_end - run_start, n
                )
            if section_start <= head_limit and (section_start == 0 or section_start >= first_later_section):
                head_runs[section_start * runs + run, 0] = run_great_end
                head_runs[section_start * runs + run, 1] = run_late
                head_runs[section_start * runs + run, 2] = run_perfect
            if (
                open_key >= 0
                and keys[open_key, 3] == run_great_end
                and keys[open_key, 4] == run_late
                and keys[open_key, 5] == run_perfect
                and keys[open_key, 1] - 1 <= section_start <= keys[open_key, 2] + 1
            ):
                keys[open_key, 1] = min(keys[open_key, 1], section_start)
                keys[open_key, 2] = max(keys[open_key, 2], section_start)
                continue
            if key_count == keys.shape[0]:
                keys = _rows_ensure(keys, key_count, 1)
            keys[key_count, 0] = activation
            keys[key_count, 1] = section_start
            keys[key_count, 2] = section_start
            keys[key_count, 3] = run_great_end
            keys[key_count, 4] = run_late
            keys[key_count, 5] = run_perfect
            open_key = key_count
            key_count += 1

    head = np.empty((256, 5), dtype=np.int32)
    head_count = 0
    last_shifted_key = np.full(n, -1, dtype=np.int32)
    for section_start in range(head_limit + 1):
        head_starts[section_start] = head_count
        if 0 < section_start < first_later_section:
            continue
        run = 0
        for action in range(actions):
            k = int(action_k[action])
            region_offset = -1
            if run < runs and run_action[run] == action:
                if section_start + run_reach[run] < n:
                    region_offset = run_reach[run] - k + 1
                    if head_runs[section_start * runs + run, 0] >= 0:
                        if head_count == head.shape[0]:
                            head = _rows_ensure(head, head_count, 1)
                        head[head_count, _HEAD_OFFSET] = region_offset
                        head[head_count, _HEAD_ACTIVATION] = section_start + run_reach[run]
                        head[head_count, _ROW_GREAT_END] = head_runs[section_start * runs + run, 0]
                        head[head_count, _ROW_LATE_HIT] = head_runs[section_start * runs + run, 1]
                        head[head_count, _ROW_PERFECT_HIT] = head_runs[section_start * runs + run, 2]
                        head_count += 1
                run += 1
            if has_shifted_head_region(section_start, raw_fever_fill) == 0 or region_offset == 1:
                continue
            activation, great_end, late_token, perfect_token = _region_run_core(
                n, section_start, 1, k, raw_fever_fill, timestamps, hit_times, lanes
            )
            if activation < 0:
                continue
            if head_count == head.shape[0]:
                head = _rows_ensure(head, head_count, 1)
            head[head_count, _HEAD_OFFSET] = 1
            head[head_count, _HEAD_ACTIVATION] = activation
            head[head_count, _ROW_GREAT_END] = great_end
            head[head_count, _ROW_LATE_HIT] = late_token
            head[head_count, _ROW_PERFECT_HIT] = perfect_token
            head_count += 1
            key = last_shifted_key[activation]
            if (
                key >= 0
                and keys[key, 3] == great_end
                and keys[key, 4] == late_token
                and keys[key, 5] == perfect_token
                and section_start <= keys[key, 2] + 1
            ):
                keys[key, 2] = section_start
                continue
            if key_count == keys.shape[0]:
                keys = _rows_ensure(keys, key_count, 1)
            keys[key_count, 0] = activation
            keys[key_count, 1] = section_start
            keys[key_count, 2] = section_start
            keys[key_count, 3] = great_end
            keys[key_count, 4] = late_token
            keys[key_count, 5] = perfect_token
            last_shifted_key[activation] = key_count
            key_count += 1
    head_starts[head_limit + 1] = head_count

    for key in range(key_count):
        key_starts[keys[key, 0] + 1] += 1
    for activation in range(n):
        key_starts[activation + 1] += key_starts[activation]
    key_rows = np.empty((key_count, 5), dtype=np.int32)
    next_row = key_starts[:n].copy()
    for key in range(key_count):
        row = next_row[keys[key, 0]]
        next_row[keys[key, 0]] = row + 1
        for column in range(5):
            key_rows[row, column] = keys[key, column + 1]
    return head_starts, head[:head_count].copy(), key_starts, key_rows


def region_core_table(action_k, raw_fever_fill: float, timestamps, hit_times, lanes, song_cores=None):
    """The region runs of one (fill, non-Fever base) group: head rows for section starts <= 100 and key rows per
    activation. Pass precomputed `song_cores` from `song_region_cores` to share per-activation work across groups."""
    if song_cores is None:
        song_cores = song_region_cores(timestamps, hit_times)
    return _region_core_table(action_k, raw_fever_fill, timestamps, hit_times, lanes, song_cores)


@njit(cache=True, nogil=True)
def reachability_prepass(n: int, first_activations, runs, ends, forced_timing: int, region):
    """The states a play can reach at one fever time, as a mask over the fever ends 0 .. n (n is always reached), and
    the largest early-Great width of an activation that reaches one.

    A fever ends past its activation, so when the notes are taken in ascending order every state before a note is
    final by the time the note is tried as an activation. Forward reach intervals [lo, hi] with lo > activation are
    accumulated in O(1) via a difference array, giving strict O(n + D) work regardless of early-exit width.
    Returns (reachable, width)."""
    perfect_run_starts, perfect_run_ends, late_run_starts, late_run_ends = runs
    for run in range(perfect_run_starts.shape[0]):
        if perfect_run_starts[run] < 0:
            raise ValueError("FG Perfect fill runs must be nonnegative")
    for run in range(late_run_starts.shape[0]):
        if late_run_starts[run] < 0:
            raise ValueError("FG late-Great fill runs must be nonnegative")
    perfect_valid, late_valid = ends.perfect_valid, ends.late_valid
    perfect_e, late_e = ends.perfect_e, ends.late_e
    eg_perfect_e, eg_late_e = ends.eg_perfect_e, ends.eg_late_e
    perfect_exit_e, late_exit_e = ends.perfect_exit_e, ends.late_exit_e
    key_starts, key_rows = region.key_starts, region.key_rows
    perfect_end_by_hit, great_end_by_hit = region.perfect_end_by_hit, region.great_end_by_hit

    reachable = np.zeros(n + 1, dtype=np.bool_)
    reachable[n] = True
    reached = np.zeros(n + 2, dtype=np.int64)
    diff = np.zeros(n + 2, dtype=np.int32)
    cover = 0
    width = 0
    for activation in range(n):
        cover += diff[activation]
        if cover > 0:
            reachable[activation] = True
        reached[activation + 1] = reached[activation] + reachable[activation]
        perfect_reached = (first_activations[activation] & 1) != 0
        if not perfect_reached:
            for run in range(perfect_run_starts.shape[0]):
                newest = activation - perfect_run_starts[run]
                if newest >= 0 and reached[newest + 1] > reached[max(0, activation - perfect_run_ends[run])]:
                    perfect_reached = True
                    break
        if perfect_reached and perfect_valid[activation] != 0:
            edge_e, eg_e = perfect_e[activation], eg_perfect_e[activation]
            lo = min(perfect_exit_e[activation], edge_e)
            hi = max(edge_e, eg_e)
            if lo > activation:
                diff[lo] += 1
                diff[hi + 1] -= 1
            else:
                for end in range(lo, hi + 1):
                    reachable[end] = True
            if eg_e - edge_e > width:
                width = eg_e - edge_e
        if forced_timing == 0:
            continue
        late_reached = (first_activations[activation] & 2) != 0
        if not late_reached:
            for run in range(late_run_starts.shape[0]):
                newest = activation - late_run_starts[run]
                if newest >= 0 and reached[newest + 1] > reached[max(0, activation - late_run_ends[run])]:
                    late_reached = True
                    break
        if late_reached and late_valid[activation] != 0:
            edge_e, eg_e = late_e[activation], eg_late_e[activation]
            if perfect_valid[activation] == 0 or late_edge_extends(
                perfect_e[activation], edge_e, eg_e, eg_perfect_e[activation]
            ):
                lo = min(late_exit_e[activation], edge_e)
                hi = max(edge_e, eg_e)
                if lo > activation:
                    diff[lo] += 1
                    diff[hi + 1] -= 1
                else:
                    for end in range(lo, hi + 1):
                        reachable[end] = True
                if eg_e - edge_e > width:
                    width = eg_e - edge_e
        for key in range(key_starts[activation], key_starts[activation + 1]):
            first_section = key_rows[key, _KEY_FIRST_SECTION]
            if first_section > 0 and reached[key_rows[key, _KEY_LAST_SECTION]] == reached[first_section - 1]:
                continue
            late_hit = key_rows[key, _ROW_LATE_HIT]
            edge_e, eg_e = region_edge(
                n, activation, late_hit, key_rows[key, _ROW_PERFECT_HIT], perfect_end_by_hit, great_end_by_hit
            )
            if edge_e < 0:
                continue
            lo = min(perfect_exit_e[activation] if late_hit < 0 else late_exit_e[activation], edge_e)
            if lo > activation:
                diff[lo] += 1
                diff[eg_e + 1] -= 1
            else:
                for end in range(lo, eg_e + 1):
                    reachable[end] = True
            if eg_e - edge_e > width:
                width = eg_e - edge_e
    return reachable, width
