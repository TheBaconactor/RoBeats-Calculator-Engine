"""Activation masks, hits and lane-prefix reachability."""

from collections import namedtuple

import numpy as np
from numba import njit

# What a head state's candidates read: every body state's tail frontier (rows of `body_values`, addressed per state by
# body_starts / body_counts) and the frontiers of the head states already built (rows of `head_pool`, addressed by
# head_state_start / head_state_count) for the first `head_limit` states.
_HeadTables = namedtuple(
    "_HeadTables",
    ["body_values", "body_starts", "body_counts", "head_pool", "head_state_start", "head_state_count", "head_limit"],
)
# A group's region table (region_core_table) and one fever time's end of every hit token on the Perfect and the Great
# floor.
RegionTables = namedtuple(
    "RegionTables", ["head_starts", "head_rows", "key_starts", "key_rows", "perfect_end_by_hit", "great_end_by_hit"]
)
# Every note's earliest (floor) and latest (candidate) Perfect and Great hit, and its earliest late-Great hit.
HitTimes = namedtuple(
    "HitTimes",
    [
        "perfect_floor_timestamps",
        "perfect_candidate_timestamps",
        "great_floor_timestamps",
        "great_candidate_timestamps",
        "late_great_floor_timestamps",
    ],
)
# One fever time's per-activation tables: whether a note has a reachable Perfect / late-Great activation hit
# (`*_valid` != 0), the ends its latest such hit reaches on the Perfect floor (`perfect_e`, `late_e`) and on the Great
# floor (`eg_perfect_e`, `eg_late_e`: its early-Great reach), clamped to (activation, n], and the earliest end a
# Perfect / late-Great activation can exit at (`perfect_exit_e`, `late_exit_e`; its ends are every e from there to
# its early-Great reach).
ActivationEnds = namedtuple(
    "ActivationEnds",
    [
        "perfect_valid",
        "late_valid",
        "perfect_e",
        "late_e",
        "eg_perfect_e",
        "eg_late_e",
        "perfect_exit_e",
        "late_exit_e",
    ],
)
# Song-invariant per-activation region-2 cores shared across every fill group of one song (song_region_cores):
# great_end (int32[n], note index or -1), late_token/perfect_token (int32[n], kind * n + note or -1),
# hit (float32[n], seconds), flags (uint8[n], bit 0: hit & later notes legal, bit 1: Greats before activation legal).
SongRegionCores = namedtuple("SongRegionCores", ["great_end", "late_token", "perfect_token", "hit", "flags"])
# Stamped dense (normal Greats, fever Greats) -> best body-fever table shared by a worker thread:
# values/stamps/touched are int32[>= (n + 1) * pair_mod]; epoch is the monotonic int stamp (reset past 1 << 30).
_PairWorkspace = namedtuple("_PairWorkspace", ["values", "stamps", "touched", "epoch"])
# Stamped 1-based Fenwick prefix-max workspace over fever Greats + reusable 64K-bit sort scratch:
# values/stamps are int32[>= n + 2]; epoch is the monotonic int stamp; sort_bits is zeroed uint64[1024].
_FenwickWorkspace = namedtuple("_FenwickWorkspace", ["values", "stamps", "epoch", "sort_bits"])
# Body-DP scratch bundle passed to `_body_tails`: admitted pair_mod (int <= n + 1), prepass max_eg_width (int notes),
# and sliced `_PairWorkspace` / `_FenwickWorkspace` views.
_BodyScratch = namedtuple("_BodyScratch", ["pair_mod", "max_eg_width", "pairs", "fenwick"])
# Per-state bounds for `_points_frontier`: candidate count m, total chart notes n, interned pattern count, head slice
# [lo_pos, hi_pos) in [0, 100], and whether m == 0 emits the zero surface row.
_FrontierBounds = namedtuple("_FrontierBounds", ["m", "n", "patterns", "lo_pos", "hi_pos", "empty_is_zero"])
# Per-activation body shift parameters passed to `_body_end_shifts`: family kind, state-shifted normal_base,
# act_extra (0/1), fg_run_lo = max(activation, run_start), and forced-Great great_end (note indices).
_RegionShift = namedtuple("_RegionShift", ["kind", "normal_base", "act_extra", "fg_run_lo", "great_end"])
# Song tokens ``kind * n + note_index`` name every value activation-hit selection can return (chart / Perfect /
# Great / capped Perfect / capped Great); the song-wide endpoint tables are indexed by them directly.
_REGION_HIT_CHART = 0
_REGION_HIT_PERFECT = 1
_REGION_HIT_GREAT = 2
_REGION_HIT_PERFECT_CAPPED = 3
_REGION_HIT_GREAT_CAPPED = 4
_EXACT_LANE_SIGNATURE_MAX_WORD_CELLS = 16_777_216
# The kinds of a body state's activation families (packet_families). A late-Great activation is itself one fever Great.
_PERFECT_FAMILY = 0
_LATE_FAMILY = 1
_REGION_FAMILY = 2
# Columns of a region table's rows (region_core_table). A head row holds a run's offset and activation, a key row the
# section starts a run of its activation holds at; both end with the run's Great end and the song tokens of its
# late-Great and Perfect activation hits (-1: it has none).
_HEAD_OFFSET = 0
_HEAD_ACTIVATION = 1
_KEY_FIRST_SECTION = 0
_KEY_LAST_SECTION = 1
_ROW_GREAT_END = 2
_ROW_LATE_HIT = 3
_ROW_PERFECT_HIT = 4


@njit(cache=True, nogil=True)
def _mask_segment(start: int, end: int, offset: int) -> np.uint64:
    lo = max(start, offset)
    hi = min(end, offset + 64)
    if hi <= lo:
        return np.uint64(0)
    width = hi - lo
    if width >= 64:
        return np.uint64(0xFFFFFFFFFFFFFFFF)
    return ((np.uint64(1) << np.uint64(width)) - np.uint64(1)) << np.uint64(lo - offset)


@njit(cache=True, nogil=True)
def _range_mask(start: int, end: int, n: int):
    start_i = max(0, min(min(start, n), 100))
    end_i = max(0, min(min(end, n), 100))
    return _mask_segment(start_i, end_i, 0), _mask_segment(start_i, end_i, 64)


@njit(cache=True, nogil=True)
def _body_count(start: int, end: int, n: int) -> np.uint64:
    body_start = max(start, 100)
    body_end = min(end, n)
    if body_end <= body_start:
        return np.uint64(0)
    return np.uint64(body_end - body_start)


@njit(cache=True, nogil=True)
def _single_head_mask(idx: int, n: int):
    if idx < 0 or idx >= min(n, 100):
        return np.uint64(0), np.uint64(0)
    if idx < 64:
        return np.uint64(1) << np.uint64(idx), np.uint64(0)
    return np.uint64(0), np.uint64(1) << np.uint64(idx - 64)


@njit(cache=True, nogil=True)
def pack_edge(
    n: int, fever_start: int, fever_end: int, great_start: int, great_end: int, activation_great_idx: int
):
    fever_lo, fever_hi = _range_mask(fever_start, fever_end, n)
    great_lo, great_hi = _range_mask(great_start, great_end, n)
    if activation_great_idx >= 0:
        activation_lo, activation_hi = _single_head_mask(activation_great_idx, n)
        great_lo = great_lo | activation_lo
        great_hi = great_hi | activation_hi
    body_great = _body_count(great_start, great_end, n)
    body_fever_great = _body_count(max(fever_start, great_start), min(fever_end, great_end), n)
    if (
        activation_great_idx >= max(100, fever_start)
        and activation_great_idx < min(fever_end, n)
        and (activation_great_idx < great_start or activation_great_idx >= great_end)
    ):
        body_great += np.uint64(1)
        body_fever_great += np.uint64(1)
    return (
        fever_lo,
        fever_hi,
        great_lo,
        great_hi,
        _body_count(fever_start, fever_end, n),
        body_great,
        body_fever_great,
    )


@njit(cache=True, nogil=True)
def pack_edge_eg(
    n: int,
    fever_start: int,
    fever_end: int,
    great_start: int,
    great_end: int,
    activation_great_idx: int,
    early_great_start: int,
    early_great_end: int,
):
    """`pack_edge` plus the early-Great tail [early_great_start, early_great_end): notes pulled into the fever only as
    Greats at a section end. They are in fever and Great, so they join the Great head mask and add to both body_great
    and body_fever_great. The tail is disjoint from the forced-Great run [great_start, great_end) (forced Greats
    precede the activation), so nothing is counted twice."""
    fever_lo, fever_hi, great_lo, great_hi, body_fever, body_great, body_fever_great = pack_edge(
        n, fever_start, fever_end, great_start, great_end, activation_great_idx
    )
    if early_great_end > early_great_start:
        eg_lo, eg_hi = _range_mask(early_great_start, early_great_end, n)
        great_lo = great_lo | eg_lo
        great_hi = great_hi | eg_hi
        eg_body = _body_count(early_great_start, early_great_end, n)
        body_great = body_great + eg_body
        # The early-Great tail lies inside [fever_start, fever_end) by construction, so every
        # tail note is also a fever note -> the overlap equals the tail's body count.
        body_fever_great = body_fever_great + _body_count(
            max(fever_start, early_great_start), min(fever_end, early_great_end), n
        )
    return (fever_lo, fever_hi, great_lo, great_hi, body_fever, body_great, body_fever_great)


@njit(cache=True, nogil=True)
def _latest_activation_hit(
    activation_idx: int,
    window,
    timestamps,
    perfect_candidate_timestamps,
    great_candidate_timestamps,
    run,
    section_end: int,
    hit_hi_token: int,
):
    hit_lo, hit_hi = window
    great_start, great_count = run
    a = activation_idx
    n = min(section_end, timestamps.shape[0])
    if a < 0 or a >= n:
        return 0.0, 0, -1
    lo = hit_lo
    cap = hit_hi
    cap_token = hit_hi_token
    if lo > cap:
        return 0.0, 0, -1

    great_lo = max(0, min(great_start, n))
    great_hi = min(n, great_lo + max(0, great_count))
    for j in range(a + 1, n):
        if float(timestamps[j]) >= cap:
            break
        label_hi = great_candidate_timestamps[j] if great_lo <= j < great_hi else perfect_candidate_timestamps[j]
        capped = float(label_hi) - 1.0e-6
        if capped < cap:
            cap = capped
            in_great_run = great_lo <= j < great_hi
            kind = _REGION_HIT_GREAT_CAPPED if in_great_run else _REGION_HIT_PERFECT_CAPPED
            cap_token = kind * timestamps.shape[0] + j
        if cap < lo:
            return 0.0, 0, -1
    return cap, 1, int(cap_token)


@njit(cache=True, nogil=True)
def late_edge_extends(edge_e: int, activation_e: int, activation_eg_e: int, edge_eg_e: int) -> bool:
    """Whether the late-Great activation edge carries content the Perfect edge cannot: a strictly
    longer perfect-floor extent OR, on extent ties, a strictly longer early-Great (great-floor)
    reach -- the late hit pushes the fever end further, pulling boundary notes in as fever-Greats
    the Perfect edge's window cannot reach (record 16.33: +337.5 oracle witness). When both tie,
    skipping the late edge stays lossless (its surfaces are the Perfect edge's plus a strictly
    costlier activation Great). The two early-Great (great-floor) extended ends arrive precomputed
    (clamped, `_clamped_end` semantics): `activation_eg_e` at the late-Great hit,
    `edge_eg_e` at the Perfect hit. They are only read when 0 <= activation_e <= edge_e -- both
    edges valid -- so callers may pass any deterministic value on the invalid paths."""
    if activation_e < 0:
        return False
    if activation_e > edge_e:
        return True
    return activation_eg_e > edge_eg_e


@njit(cache=True, nogil=True)
def perfect_activation_hit_for_run(
    activation_idx: int,
    timestamps,
    perfect_candidate_timestamps,
    great_candidate_timestamps,
    great_start: int,
    great_count: int,
    section_end: int,
):
    a = activation_idx
    n = min(section_end, timestamps.shape[0])
    if a < 0 or a >= n:
        return 0.0, 0, -1
    chart = float(timestamps[a])
    perfect = float(perfect_candidate_timestamps[a])
    lo = chart if chart < perfect else perfect
    hi = perfect if perfect > chart else chart
    return _latest_activation_hit(
        a,
        (lo, hi),
        timestamps,
        perfect_candidate_timestamps,
        great_candidate_timestamps,
        (great_start, great_count),
        n,
        (_REGION_HIT_PERFECT if perfect > chart else _REGION_HIT_CHART) * timestamps.shape[0] + a,
    )


@njit(cache=True, nogil=True)
def late_great_activation_hit_for_run(
    activation_idx: int,
    timestamps,
    perfect_candidate_timestamps,
    great_candidate_timestamps,
    late_great_floor_timestamps,
    great_start: int,
    great_count: int,
    section_end: int,
):
    a = activation_idx
    n = min(section_end, timestamps.shape[0])
    if a < 0 or a >= n:
        return 0.0, 0, -1
    hit_lo = float(late_great_floor_timestamps[a])
    hit_hi = float(great_candidate_timestamps[a])
    return _latest_activation_hit(
        a,
        (hit_lo, hit_hi),
        timestamps,
        perfect_candidate_timestamps,
        great_candidate_timestamps,
        (great_start, great_count),
        n,
        _REGION_HIT_GREAT * timestamps.shape[0] + a,
    )


@njit(cache=True, nogil=True)
def activation_hit_tables(
    n: int, timestamps, perfect_candidate_timestamps, great_candidate_timestamps, late_great_floor_timestamps
):
    perfect_hit = np.zeros(n, dtype=np.float64)
    perfect_valid = np.zeros(n, dtype=np.int8)
    late_hit = np.zeros(n, dtype=np.float64)
    late_valid = np.zeros(n, dtype=np.int8)
    for activation in range(n):
        hit, valid, _token = perfect_activation_hit_for_run(
            activation, timestamps, perfect_candidate_timestamps, great_candidate_timestamps, activation, 0, n
        )
        perfect_hit[activation] = float(hit)
        perfect_valid[activation] = np.int8(valid)
        hit, valid, _token = late_great_activation_hit_for_run(
            activation,
            timestamps,
            perfect_candidate_timestamps,
            great_candidate_timestamps,
            late_great_floor_timestamps,
            activation,
            1,
            n,
        )
        late_hit[activation] = float(hit)
        late_valid[activation] = np.int8(valid)
    return perfect_hit, perfect_valid, late_hit, late_valid


@njit(cache=True, nogil=True)
def fill_crossing_run(start: int, great_run_start: int, k: int, fever_fill_denom: float, n: int):
    run_lo = max(great_run_start, start)
    run_hi = min(great_run_start + k, n)
    idx = start + int(np.ceil(fever_fill_denom)) - 1
    if run_hi <= run_lo or idx < run_lo:
        return (idx, 0) if idx < n else (-1, 0)
    count = run_hi - run_lo
    perfects_before = run_lo - start
    idx = max(run_lo, run_lo - 1 + int(np.ceil(2.0 * (fever_fill_denom - float(perfects_before)))))
    if idx < run_hi:
        return (idx, 1) if idx < n else (-1, 0)
    idx = run_hi - 1 + int(np.ceil(fever_fill_denom - float(perfects_before) - 0.5 * float(count)))
    return (idx, 0) if idx < n else (-1, 0)


@njit(cache=True, nogil=True)
def region2_offset_for_count(start: int, count: int, fever_fill_denom: float, n: int) -> int:
    if count <= 0 or start >= n:
        return -1
    # Let x = run_start - section_start and m = count. The activation is the m-th Great in the run iff
    # x + 0.5*(m-1) < denom <= x + 0.5*m. That half-open interval of width 0.5 contains at most one integer x.
    if fever_fill_denom <= 0.0 or not np.isfinite(fever_fill_denom):
        raise ValueError("fever_fill_denom must be finite and > 0")
    # Guard before float-to-int conversion so legal finite values above int64 range return cleanly.
    if fever_fill_denom > float(n):
        return -1
    lo = int(np.ceil(fever_fill_denom - 0.5 * float(count)))
    hi = int(np.ceil(fever_fill_denom - 0.5 * float(count - 1))) - 1
    if lo < 1 or lo != hi or start + lo + count - 1 >= n:
        return -1
    return lo


@njit(cache=True, nogil=True)
def region2_k_scan_stop(action_count: int, fever_fill_denom: float) -> int:
    if action_count <= 0:
        return 0
    if fever_fill_denom <= 0.0 or not np.isfinite(fever_fill_denom):
        raise ValueError("fever_fill_denom must be finite and > 0")
    # Compare before multiplying by 2 so huge finite denominators cannot overflow to infinity.
    if fever_fill_denom >= 0.5 * float(action_count - 1):
        return action_count
    return min(action_count, max(1, int(np.ceil(2.0 * fever_fill_denom)) + 1))


@njit(cache=True, nogil=True)
def _lane_prefix_signature_reachable(
    a: int,
    activation_hit_timestamp: float,
    hit_times,
    lanes,
    section,
    run,
    activation_is_great: int,
    target,
) -> bool:
    """Exact exceptional-path test for one score-bearing prefix signature.

    When timing windows force a cross-lane swap, each lane still contributes one chart-order prefix. This packed DP
    decides the exact pair ``(event count, Great count)``; full lane-ID equality owns identity.
    """
    start, end = section
    g0, g1 = run
    target_count, target_great = target
    perfect_floor, perfect_candidates, great_floor, great_candidates, _late_great_floor = hit_times
    section_length = end - start
    if target_count < 0 or target_count > section_length - 1 or target_great < 0 or target_great > target_count:
        return False
    if lanes.shape[0] < end:
        raise ValueError("FG lane-prefix signature lanes are not aligned")

    word_count = (target_great + 64) // 64
    word_cells = (target_count + 1) * word_count
    if word_cells <= 0 or word_cells > _EXACT_LANE_SIGNATURE_MAX_WORD_CELLS:
        raise MemoryError("FG exact lane-prefix signature DP exceeds its fail-loud capacity")
    reachable = np.zeros((target_count + 1, word_count), dtype=np.uint64)
    merged = np.empty_like(reachable)
    reachable[0, 0] = np.uint64(1)

    unique_lanes = np.empty(max(1, section_length), dtype=np.int64)
    unique_count = 0
    for note_idx in range(start, end):
        lane_id = np.int64(lanes[note_idx])
        found = False
        for lane_idx in range(unique_count):
            if unique_lanes[lane_idx] == lane_id:
                found = True
                break
        if not found:
            unique_lanes[unique_count] = lane_id
            unique_count += 1

    activation_lane = np.int64(lanes[a])
    prefix_greats = np.empty(section_length + 1, dtype=np.int32)
    h_a = np.float32(activation_hit_timestamp)
    for lane_idx in range(unique_count):
        lane_id = unique_lanes[lane_idx]
        note_count = 0
        minimum_count = 0
        maximum_count = -1
        activation_position = -1
        head_note_count = 0
        target_head_count = 0
        lane_clock = -np.inf
        prefix_greats[0] = 0
        for note_idx in range(start, end):
            if np.int64(lanes[note_idx]) != lane_id:
                continue
            is_great = (g0 <= note_idx < g1) or (note_idx == a and activation_is_great != 0)
            low = great_floor[note_idx] if is_great else perfect_floor[note_idx]
            high = great_candidates[note_idx] if is_great else perfect_candidates[note_idx]
            lane_clock = max(lane_clock, float(low))
            if lane_clock > float(high):
                raise ValueError("FG lane label windows cannot realize chart-order full combo")
            if high < h_a:
                minimum_count = note_count + 1
            if low > h_a and maximum_count < 0:
                maximum_count = note_count
            if note_idx == a:
                activation_position = note_count
            if note_idx < 100:
                head_note_count += 1
                if note_idx < a:
                    target_head_count += 1
            prefix_greats[note_count + 1] = prefix_greats[note_count] + (1 if is_great else 0)
            note_count += 1
        if maximum_count < 0:
            maximum_count = note_count
        if minimum_count > maximum_count:
            return False

        option_start, option_end = minimum_count, maximum_count
        if lane_id == activation_lane:
            if activation_position < 0:
                raise ValueError("FG activation note is absent from its exact lane")
            if not (minimum_count <= activation_position <= maximum_count):
                return False
            option_start = option_end = activation_position
        option_start = max(option_start, target_head_count)
        if target_head_count < head_note_count:
            option_end = min(option_end, target_head_count)
        if option_start > option_end:
            return False

        merged[:] = np.uint64(0)
        for option_count in range(option_start, option_end + 1):
            option_great = int(prefix_greats[option_count])
            if option_count > target_count or option_great > target_great:
                continue
            word_shift = option_great // 64
            bit_shift = option_great % 64
            for prior_count in range(target_count - option_count + 1):
                output_count = prior_count + option_count
                for source_word in range(word_count):
                    bits = reachable[prior_count, source_word]
                    if bits == np.uint64(0):
                        continue
                    output_word = source_word + word_shift
                    if output_word < word_count:
                        merged[output_count, output_word] |= bits << np.uint64(bit_shift)
                    if bit_shift != 0 and output_word + 1 < word_count:
                        merged[output_count, output_word + 1] |= bits >> np.uint64(64 - bit_shift)
        reachable, merged = merged, reachable

    return bool(reachable[target_count, target_great // 64] & (np.uint64(1) << np.uint64(target_great % 64)))


@njit(cache=True, nogil=True)
def _fill_window_holds(denom: float, preactivation_count: int, great_before: int, activation_is_great: bool) -> bool:
    """Whether the bar fills on the activation: `preactivation_count` notes of the section precede it, `great_before`
    of them Greats (half a fill unit each), and the activation adds a unit as a Perfect and half as a Great."""
    fill_before = 0.5 * float(2 * preactivation_count - great_before)
    return fill_before < denom and denom <= fill_before + (0.5 if activation_is_great else 1.0)


@njit(cache=True, nogil=True)
def _later_notes_allow(a: int, h_a, timestamps, perfect_candidate_timestamps, great_candidate_timestamps, run) -> bool:
    """Whether every note after activation `a` can stay at or after its hit `h_a`. Candidate highs are per note (aware
    of held tails), so only the later notes whose chart time is still before the hit are read: once a chart time is
    at or past it, the judgment windows put that note's high there too. run = (Great run start, Great run end, the
    section's end)."""
    g0, g1, end = run
    for j in range(a + 1, end):
        if timestamps[j] >= h_a:
            break
        label_high = great_candidate_timestamps[j] if g0 <= j < g1 else perfect_candidate_timestamps[j]
        if label_high < h_a:
            return False
    return True


@njit(cache=True, nogil=True)
def activation_reachable_contiguous_run(
    a: int,
    activation_hit_timestamp: float,
    timestamps,
    hit_times,
    lanes,
    denom: float,
    bounds,
    activation_great_i: int,
) -> bool:
    start, end, great_start, great_count = bounds
    perfect_floor, perfect_candidates, great_floor, great_candidates, _late_great_floor = hit_times
    if start < 0 or end < start or not (start <= a < end):
        return False
    if denom <= 0.0 or not np.isfinite(denom):
        raise ValueError("fever_fill_denom must be finite and > 0")
    total = perfect_candidates.shape[0]
    if end > total:
        return False
    if (
        timestamps.shape[0] < total
        or perfect_floor.shape[0] < total
        or great_floor.shape[0] < total
        or great_candidates.shape[0] < total
        or lanes.shape[0] < total
    ):
        raise ValueError("FG activation reachability timing arrays are not aligned")
    if denom > float(end - start):
        return False

    g0 = max(start, great_start)
    g1 = max(g0, min(end, great_start + great_count))
    h_a = np.float32(activation_hit_timestamp)
    activation_is_great = activation_great_i != 0 or (g0 <= a < g1)
    activation_low = great_floor[a] if activation_is_great else perfect_floor[a]
    activation_high = great_candidates[a] if activation_is_great else perfect_candidates[a]
    if h_a < activation_low or h_a > activation_high:
        return False

    preactivation_count = a - start
    great_before = max(0, min(a, g1) - g0)
    if not _fill_window_holds(denom, preactivation_count, great_before, activation_is_great):
        return False

    # Both floor streams are monotone prefix maxima, so checking the last row of each constant-label segment is
    # necessary and sufficient for every chart-prefix note to have a legal hit <= h_a.
    chart_prefix_legal = True
    perfect_before_end = min(a, g0)
    if perfect_before_end > start and perfect_floor[perfect_before_end - 1] > h_a:
        chart_prefix_legal = False
    great_before_end = min(a, g1)
    if great_before_end > g0 and great_floor[great_before_end - 1] > h_a:
        chart_prefix_legal = False
    if a > g1 and perfect_floor[a - 1] > h_a:
        chart_prefix_legal = False

    if chart_prefix_legal and _later_notes_allow(a, h_a, timestamps, perfect_candidates, great_candidates, (g0, g1, end)):
        return True

    return _lane_prefix_signature_reachable(
        a, float(h_a), hit_times, lanes, (start, end), (g0, g1), 1 if activation_is_great else 0,
        (preactivation_count, great_before),
    )


@njit(cache=True, nogil=True)
def minimal_reachable_region_great_end(
    a: int, section_start: int, run_start: int, raw_fever_fill: float, timestamps, hit_times, lanes, n: int
):
    _pf, perfect_candidates, _gf, great_candidates, late_great_floor = hit_times
    hit_hi = great_candidates[a]
    max_great_end = a + 1
    while max_great_end < n and perfect_candidates[max_great_end] < hit_hi:
        max_great_end += 1
    for great_end in range(a + 1, max_great_end + 1):
        hit, valid, token = late_great_activation_hit_for_run(
            a, timestamps, perfect_candidates, great_candidates, late_great_floor, run_start, great_end - run_start, n
        )
        if valid == 0:
            continue
        if activation_reachable_contiguous_run(
            a, hit, timestamps, hit_times, lanes, raw_fever_fill, (section_start, n, run_start, great_end - run_start), 1
        ):
            return great_end, token
    return -1, -1


@njit(cache=True, nogil=True)
def _clamped_end(n: int, activation_idx: int, raw_end_idx: int) -> int:
    edge_e = raw_end_idx
    if edge_e <= activation_idx:
        edge_e = activation_idx + 1
    if edge_e > n:
        edge_e = n
    return edge_e


@njit(cache=True, nogil=True)
def _rows_ensure(values, used: int, extra: int):
    """Room for `extra` more rows in a (cap, w) row store, which doubles until they fit; rows [0, used) are kept, so
    offsets into them stay valid."""
    need = used + extra
    cap = values.shape[0]
    if need <= cap:
        return values
    while cap < need:
        cap *= 2
    grown = np.empty((cap, values.shape[1]), dtype=values.dtype)
    grown[:used] = values[:used]
    return grown
