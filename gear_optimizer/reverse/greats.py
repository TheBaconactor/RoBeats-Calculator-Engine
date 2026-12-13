"""Plays with Greats: what the Casual score tells of them, and from a search's rows to stat lines.

A Great costs the Compete score a loss that depends on the line and the Casual score a loss that does not: 100 or 300
points in the body, 51 to 300 at a head note. So a Casual score tells how many Greats lie in the head and, near enough,
where: a class. The rest runs backwards from the score on the GPU (gpu_lines). FT + FF follow from Gear Power, a diagonal of
cells instead of all of them.

Cost: O(G * S + sum(W log C + D_g * S)) from R rows (G contiguous runs) to lines over S distinct (p3, p4) slopes,
O(R + H') explanation costs, O(H') 8-bit radix grouping, O(H^2 + K) listed 3-head sets, and O(H * h^2 * dL) span DP.
"""

from __future__ import annotations

import math

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import MAX_STAT

_AXIS = MAX_STAT + 1
_STAT_AXIS = _AXIS + 1
HEAD_LISTED = 3
_LISTED_SETS = 1 << 12
_HEAD_SPANNED = 16
CLASS_COLUMNS = 9
_SUM_WORDS = (2 * MAX_STAT + 1 + 63) // 64
ROW_COLUMNS = 8
NOTE_COST = 1.0
FAR_COST = 6.0


@jit(nopython=True, cache=True)
def _listed_head(sorted_losses, count, target, out):
    """Every set of `count` <= 3 head notes whose losses sum into target (lowest, highest), into out as sorted rows of notes,
    -1 past them; returns the rows, out's rows + 1 when more exist. sorted_losses: (losses sorted ascending, note indices)."""
    s_loss, s_idx = sorted_losses
    low, high = target
    head, cap = s_loss.shape[0], out.shape[0]
    found = 0
    if count == 1:
        first, last = np.searchsorted(s_loss, low), np.searchsorted(s_loss, high, side="right")
        if last - first > cap:
            return cap + 1
        for i in range(first, last):
            out[found, 0], out[found, 1], out[found, 2] = s_idx[i], -1, -1
            found += 1
        return found
    a_start, a_end = (-1, 0) if count == 2 else (0, head - 2)
    for a in range(a_start, a_end):
        la = s_loss[a] if a >= 0 else 0
        if a >= 0 and (la + s_loss[a + 1] + s_loss[a + 2] > high):
            break
        if a >= 0 and (la + s_loss[head - 2] + s_loss[head - 1] < low):
            continue
        l_ptr, r_ptr = head, head - 1
        for b in range(a + 1, head - 1):
            rem_lo, rem_hi = low - la - s_loss[b], high - la - s_loss[b]
            while r_ptr > b and s_loss[r_ptr] > rem_hi:
                r_ptr -= 1
            if r_ptr <= b:
                break
            while l_ptr - 1 > b and s_loss[l_ptr - 1] >= rem_lo:
                l_ptr -= 1
            c_lo = max(l_ptr, b + 1)
            if c_lo <= r_ptr:
                if found + (r_ptr - c_lo + 1) > cap:
                    return cap + 1
                ia, ib = (s_idx[a] if a >= 0 else head), s_idx[b]
                for c in range(c_lo, r_ptr + 1):
                    n0, n1, n2 = ia, ib, s_idx[c]
                    if n0 > n1:
                        n0, n1 = n1, n0
                    if n1 > n2:
                        n1, n2 = n2, n1
                    if n0 > n1:
                        n0, n1 = n1, n0
                    out[found, 0], out[found, 1], out[found, 2] = n0, n1, (-1 if a < 0 else n2)
                    found += 1
    return found


@jit(nopython=True, cache=True)
def _position_spans(losses, count, top):
    """For every set size up to `count` and reachable sum of head losses up to top, fewest and most summed 1-based positions."""
    fewest = np.full((count + 1, top + 1), 1 << 30, dtype=np.int64)
    most = np.full((count + 1, top + 1), -1, dtype=np.int64)
    lo = np.full(count + 1, top + 1, dtype=np.int64)
    hi = np.full(count + 1, -1, dtype=np.int64)
    fewest[0, 0] = most[0, 0] = lo[0] = hi[0] = 0
    for k in range(losses.shape[0]):
        loss = int(losses[k])
        for used in range(min(k, count - 1), -1, -1):
            t_lo, t_hi = lo[used], min(hi[used], top - loss)
            if t_lo > t_hi:
                continue
            n_lo, n_hi = lo[used + 1], hi[used + 1]
            for total in range(t_hi, t_lo - 1, -1):
                m = most[used, total]
                if m >= 0:
                    nt = total + loss
                    fewest[used + 1, nt] = min(fewest[used + 1, nt], fewest[used, total] + k + 1)
                    most[used + 1, nt] = max(most[used + 1, nt], m + k + 1)
                    n_lo, n_hi = min(n_lo, nt), max(n_hi, nt)
            lo[used + 1], hi[used + 1] = n_lo, n_hi
    return fewest, most


def casual_classes(casual: tuple[float, float], timelines: list[tuple[int, np.ndarray]], greats: int, listed_up_to: int) -> np.ndarray:
    """Where a play with this many Greats can have them, for a Casual score within casual: rows (head Greats, body Greats,
    fewest and most summed head positions, the head notes when listed: up to listed_up_to of them, none where no surface has
    head fever and only the sum of positions matters; then the lowest and highest Casual loss of the head). timelines: per
    Casual timeline, its score with no Greats and what a Great costs at each head note there. A body Great costs 100 outside
    the Casual fever, 300 inside."""
    casual_low, casual_high = casual
    if not (casual_low <= casual_high):
        return np.empty((0, CLASS_COLUMNS), dtype=np.int64)
    rows: set[tuple[int, ...]] = set()
    listed = np.empty((_LISTED_SETS, 3), dtype=np.int64)
    sorted_memo: dict[bytes, tuple[np.ndarray, np.ndarray]] = {}
    listed_memo: dict[tuple[bytes, int, int, int], list[list[int]] | None] = {}
    spans: dict[bytes, tuple[np.ndarray, np.ndarray]] = {}
    wider: dict[tuple[int, int], list[int]] = {}
    max_head = min(greats, _HEAD_SPANNED)
    for clean, losses in timelines:
        max_loss = int(losses.max()) if losses.shape[0] else 0
        max_total_loss = greats * max(300, max_loss)
        score_low, score_high = max(casual_low, float(clean - max_total_loss)), min(casual_high, float(clean))
        if score_low > score_high:
            continue
        lost_low = max(0, int(np.ceil(clean - score_high)))
        lost_high = min(max_total_loss, int(np.floor(clean - score_low)))
        if lost_low > lost_high:
            continue
        key: bytes | None = None
        for head in range(max_head + 1):
            body = greats - head
            head_cap = head * max_loss
            for inside in range(body + 1):
                low = lost_low - 100 * (body - inside) - 300 * inside
                high = lost_high - 100 * (body - inside) - 300 * inside
                if high < 0:
                    break  # more of them inside leave the head less still
                if head == 0:
                    if low <= 0:
                        rows.add((0, body, 0, 0, -1, -1, -1, 0, 0))
                    continue
                if head <= listed_up_to:
                    clamped_low, clamped_high = max(low, 0), min(high, head_cap)
                    if clamped_low > clamped_high:
                        continue
                    key = key or losses.tobytes()
                    lkey = (key, head, clamped_low, clamped_high)
                    if lkey not in listed_memo:
                        if key not in sorted_memo:
                            order = np.argsort(losses, kind="stable")
                            sorted_memo[key] = (losses[order], order)
                        found = _listed_head(sorted_memo[key], head, (clamped_low, clamped_high), listed)
                        listed_memo[lkey] = listed[:found].tolist() if found <= listed.shape[0] else None
                    cached_rows = listed_memo[lkey]
                    if cached_rows is not None:
                        for row in cached_rows:
                            total = sum(note + 1 for note in row if note >= 0)
                            rows.add((head, body, total, total, *row, 0, 0))
                        continue
                key = key or losses.tobytes()
                if key not in spans:
                    spans[key] = _position_spans(losses, max_head, int(max_head * max_loss))
                fewest, most = spans[key][0][head], spans[key][1][head]
                s_lo, s_hi = max(low, 0), min(high, most.shape[0] - 1)
                if s_lo <= s_hi:
                    sub_most = most[s_lo : s_hi + 1]
                    hits = np.flatnonzero(sub_most >= 0)
                    if hits.shape[0]:
                        wide = wider.setdefault((head, body), [1 << 30, -1, 1 << 30, -1])
                        wide[0], wide[1] = min(wide[0], int(fewest[s_lo + hits].min())), max(wide[1], int(sub_most[hits].max()))
                        wide[2], wide[3] = min(wide[2], s_lo + int(hits[0])), max(wide[3], s_lo + int(hits[-1]))
    for (head, body), (first, last, low, high) in wider.items():
        rows.add((head, body, first, last, -1, -1, -1, low, high))
    return np.asarray(sorted(rows), dtype=np.int64).reshape(-1, CLASS_COLUMNS)


@jit(nopython=True, cache=True)
def cell_sums(cell_start, cells):
    """Per surface, as a bit set, the FT + FF of its cells."""
    bits = np.zeros((cell_start.shape[0] - 1, _SUM_WORDS), dtype=np.int64)
    for u in range(cell_start.shape[0] - 1):
        for k in range(cell_start[u], cell_start[u + 1]):
            total = cells[k] // _AXIS + cells[k] % _AXIS
            bits[u, total >> 6] |= 1 << (total & 63)
    return bits


@jit(nopython=True, cache=True)
def build_pattern_sigs(pattern_words, pids, classes, narrow_from):
    """Per head pattern in pids, collapse broad [0:narrow_from) and narrow [narrow_from:C) classes by (held, body, h1, P0, P1)."""
    k_pats, n_cls = pids.shape[0], classes.shape[0]
    pat_spans = np.empty((k_pats, 3), dtype=np.int32)
    meta = np.empty((k_pats * n_cls, 4), dtype=np.int32)
    head = np.empty((k_pats * n_cls, 4), dtype=np.int32)
    cls_ids = np.empty(k_pats * n_cls, dtype=np.int32)
    ht_key, ht_sig = np.empty(16384, dtype=np.int64), np.empty(16384, dtype=np.int32)
    ht_stamp = np.zeros(16384, dtype=np.int32)
    cls_sig, sig_counts = np.empty(n_cls, dtype=np.int32), np.empty(n_cls, dtype=np.int32)
    stamp = sig_off = 0
    for i in range(k_pats):
        pid = pids[i]
        m_lo = np.uint64(pattern_words[pid, 0]) | (np.uint64(pattern_words[pid, 1]) << np.uint64(32))
        m_hi = np.uint64(pattern_words[pid, 2]) | (np.uint64(pattern_words[pid, 3]) << np.uint64(32))
        cls_base, cls_local, b_start = i * n_cls, 0, sig_off
        for part in range(2):
            first, last = (0, narrow_from) if part == 0 else (narrow_from, n_cls)
            n = last - first
            stamp += 1
            n_sigs = 0
            for j in range(n):
                k = first + j
                held, body = int(classes[k, 0]), int(classes[k, 1])
                if held > 0 and classes[k, 4] < 0:
                    s = n_sigs
                    n_sigs += 1
                    sig_counts[s] = 1
                    meta[sig_off + s, 0], meta[sig_off + s, 1] = held, body
                    head[sig_off + s, 0], head[sig_off + s, 1] = -1, 0
                    head[sig_off + s, 2], head[sig_off + s, 3] = classes[k, 2], classes[k, 3]
                else:
                    h1 = p1 = 0
                    for pl in range(held):
                        note = int(classes[k, 4 + pl])
                        in_f = (m_lo >> np.uint64(note)) if note < 64 else (m_hi >> np.uint64(note - 64))
                        if in_f & np.uint64(1):
                            h1 += 1
                            p1 += note + 1
                    p0 = int(classes[k, 2]) - p1
                    key = (np.int64(held) << 40) | (np.int64(body) << 24) | (np.int64(h1) << 20) | (np.int64(p0) << 10) | np.int64(p1)
                    slot = int((np.uint64(key) * np.uint64(0x9E3779B97F4A7C15)) >> np.uint64(50)) & 16383
                    while ht_stamp[slot] == stamp and ht_key[slot] != key:
                        slot = (slot + 1) & 16383
                    if ht_stamp[slot] != stamp:
                        s = n_sigs
                        n_sigs += 1
                        ht_stamp[slot], ht_key[slot], ht_sig[slot] = stamp, key, s
                        sig_counts[s] = 1
                        meta[sig_off + s, 0], meta[sig_off + s, 1] = held, body
                        head[sig_off + s, 0], head[sig_off + s, 1] = held - h1, h1
                        head[sig_off + s, 2], head[sig_off + s, 3] = p0, p1
                    else:
                        s = ht_sig[slot]
                        sig_counts[s] += 1
                cls_sig[j] = s
            for s in range(n_sigs):
                c = sig_counts[s]
                meta[sig_off + s, 2], meta[sig_off + s, 3] = cls_local, cls_local + c
                sig_counts[s] = cls_local
                cls_local += c
            for j in range(n):
                s = cls_sig[j]
                cls_ids[cls_base + sig_counts[s]] = first + j
                sig_counts[s] += 1
            sig_off += n_sigs
            if part == 0:
                b_end = sig_off
        pat_spans[i, 0], pat_spans[i, 1], pat_spans[i, 2] = b_start, b_end, sig_off
    return pat_spans, meta[:sig_off], head[:sig_off], cls_ids


@jit(nopython=True, cache=True)
def radix_sort_pairs(keys, values):
    """Stable 8-bit LSB radix sort of (uint64 keys, int32 values) in place; returns the sorted (keys, values) buffers."""
    n = keys.shape[0]
    if n <= 1:
        return keys, values
    counts = np.zeros((8, 256), dtype=np.int64)
    ordered, prev = True, keys[0]
    for i in range(n):
        k = keys[i]
        if k < prev:
            ordered = False
        prev = k
        for p in range(8):
            counts[p, (k >> np.uint64(p * 8)) & np.uint64(255)] += 1
    if ordered:
        return keys, values
    k_src, v_src = keys, values
    k_dst, v_dst = np.empty(n, dtype=np.uint64), np.empty(n, dtype=np.int32)
    for p in range(8):
        shift = np.uint64(p * 8)
        skip, total = False, 0
        for b in range(256):
            c = counts[p, b]
            if c == n:
                skip = True
                break
            counts[p, b] = total
            total += c
        if skip:
            continue
        for i in range(n):
            k = k_src[i]
            d = (k >> shift) & np.uint64(255)
            pos = counts[p, d]
            counts[p, d] = pos + 1
            k_dst[pos], v_dst[pos] = k, v_src[i]
        k_src, k_dst = k_dst, k_src
        v_src, v_dst = v_dst, v_src
    return k_src, v_src


def float64_sort_keys(values: np.ndarray) -> np.ndarray:
    """Order-preserving uint64 keys for finite float64 values."""
    bits = np.ascontiguousarray(values + 0.0, dtype=np.float64).view(np.uint64)
    return bits ^ np.where(bits >> np.uint64(63), np.uint64(0xFFFFFFFFFFFFFFFF), np.uint64(0x8000000000000000))


@jit(nopython=True, cache=True)
def _first_of_sum_ft(cells, first, last, total, ft_lo):
    """Where cells[first : last], sorted by (FT + FF, FT), reaches (total, ft_lo)."""
    while first < last:
        middle = (first + last) >> 1
        ft = cells[middle] // _AXIS
        s = ft + cells[middle] % _AXIS
        if s < total or (s == total and ft < ft_lo):
            first = middle + 1
        else:
            last = middle
    return first


@jit(nopython=True, cache=True)
def cell_lines(rows, power, points, cells_of, ceiling, max_rows):
    """Factored (key, (group << 6) | vertex) pairs for contiguous (surface, CM, FM, base, stat) runs whose walked surface
    reaches them under the vertices, grouping vertices by distinct (p3, p4) slopes and narrowing FT to [lo, hi] when Gear Power
    is known. Returns (keys, group_vertex, grp_start, written: max_rows + 1 when capped)."""
    bands, cell_start, cells = cells_of
    values, prices = ceiling
    n = rows.shape[0]
    grp_start = np.empty(n + 1, dtype=np.int64)
    n_groups = 0
    if n > 0:
        grp_start[0], n_groups = 0, 1
        for r in range(1, n):
            if rows[r, 0] != rows[r - 1, 0] or rows[r, 1] != rows[r - 1, 1] or rows[r, 2] != rows[r - 1, 2] or rows[r, 3] != rows[r - 1, 3] or rows[r, 6] != rows[r - 1, 6]:
                grp_start[n_groups] = r
                n_groups += 1
    grp_start[n_groups] = n
    grp_start = grp_start[: n_groups + 1]
    m = values.shape[0]
    g_of = np.empty(m, dtype=np.int64)
    gp3, gp4 = np.empty(m, dtype=np.float64), np.empty(m, dtype=np.float64)
    ns = 0
    for j in range(m):
        p3, p4 = prices[j, 3], prices[j, 4]
        at = -1
        for s in range(ns):
            if gp3[s] == p3 and gp4[s] == p4:
                at = s
                break
        if at < 0:
            at = ns
            gp3[ns], gp4[ns] = p3, p4
            ns += 1
        g_of[j] = at
    gslope = gp4[:ns] - gp3[:ns]
    s_val, s_idx = np.empty(ns, dtype=np.float64), np.empty(ns, dtype=np.int64)
    cap = min(max(n_groups * 2, 1024), max_rows) if max_rows > 0 else 0
    out_keys, out_gv = np.empty(cap, dtype=np.uint64), np.empty(cap, dtype=np.int32)
    found = 0
    prev_cm, prev_fm, any_tie = -1, -1, False
    for g in range(n_groups):
        r0 = grp_start[g]
        u, cm, fm, base, stat = rows[r0, 0], rows[r0, 1], rows[r0, 2], rows[r0, 3], rows[r0, 6]
        total = -1
        if stat >= 0:
            left = power - 5 * (cm + fm + stat) - 2 * (base - int(points[stat]))
            if left < 0 or left % 5:
                continue
            total = left // 5
        if cm != prev_cm or fm != prev_fm:
            prev_cm, prev_fm, any_tie = cm, fm, False
            s_val[:] = 1.0e18
            for j in range(m):
                s = g_of[j]
                val = values[j] - prices[j, 1] * cm - prices[j, 2] * fm
                if val < s_val[s]:
                    if s_val[s] - val <= 1.0e-11:
                        any_tie = True
                    s_val[s], s_idx[s] = val, j
        lo, hi = 0, MAX_STAT
        if total >= 0:
            lo, hi = max(0, total - MAX_STAT), min(MAX_STAT, total)
            for s in range(ns):
                a, b = s_val[s] - gp4[s] * total, gslope[s]
                if b > 1.0e-12:
                    lo = max(lo, int(math.ceil((base - a - 1.0e-8) / b)))
                elif b < -1.0e-12:
                    hi = min(hi, int(math.floor((base - a - 1.0e-8) / b)))
                elif a + max(b * lo, b * hi) < base - 1.0e-8:
                    lo = hi + 1
                if lo > hi:
                    break
            if lo > hi:
                continue
        key_cm_fm, stat_p1 = (cm * _AXIS + fm) * _AXIS, stat + 1
        for walked in range(bands[u, 0], bands[u, 1]):
            end = cell_start[walked + 1]
            k = cell_start[walked] if total < 0 else _first_of_sum_ft(cells, cell_start[walked], end, total, lo)
            while k < end:
                ft, ff = cells[k] // _AXIS, cells[k] % _AXIS
                if total >= 0 and (ft + ff != total or ft > hi):
                    break
                k += 1
                lowest, v = 1.0e18, 0
                for s in range(ns):
                    bound = s_val[s] - gp3[s] * ft - gp4[s] * ff
                    if bound < lowest or (bound == lowest and s_idx[s] < v):
                        lowest, v = bound, s_idx[s]
                        if lowest < base:
                            break
                if lowest >= base:
                    if any_tie:
                        lowest, v = 1.0e18, 0
                        for j in range(m):
                            bound = values[j] - prices[j, 1] * cm - prices[j, 2] * fm - prices[j, 3] * ft - prices[j, 4] * ff
                            if bound < lowest:
                                lowest, v = bound, j
                    if found == max_rows:
                        return out_keys, out_gv, grp_start, found + 1
                    if found == out_keys.shape[0]:
                        next_cap = min(out_keys.shape[0] * 2, max_rows)
                        gk, gv2 = np.empty(next_cap, dtype=np.uint64), np.empty(next_cap, dtype=np.int32)
                        gk[:found], gv2[:found] = out_keys, out_gv
                        out_keys, out_gv = gk, gv2
                    out_keys[found] = np.uint64(((((key_cm_fm + ft) * _AXIS + ff) * _STAT_AXIS + stat_p1) << 16) + base)
                    out_gv[found] = np.int32((g << 6) | v)
                    found += 1
    return out_keys[:found], out_gv[:found], grp_start, found


@jit(nopython=True, cache=True)
def group_lines(keys, gv, rows, grp_start):
    """From sorted (keys, group_vertex) build unique stat-line targets, 1D int32 held group ids, and per-target spans."""
    n = keys.shape[0]
    held_groups = np.empty(n, dtype=np.int32)
    if n == 0:
        return np.empty((0, 8), dtype=np.int64), held_groups, np.empty((0, 2), dtype=np.int64)
    unique, prev = 1, keys[0]
    for i in range(n):
        held_groups[i] = gv[i] >> np.int32(6)
        if keys[i] != prev:
            unique += 1
            prev = keys[i]
    targets, spans = np.empty((unique, 8), dtype=np.int64), np.empty((unique, 2), dtype=np.int64)
    t, prev = 0, np.uint64(0)
    for i in range(n):
        k = keys[i]
        if i == 0 or k != prev:
            if t > 0:
                spans[t - 1, 1] = i
            spans[t, 0] = i
            q = int(k >> np.uint64(16))
            stat, q = (q % _STAT_AXIS) - 1, q // _STAT_AXIS
            ff, q = q % _AXIS, q // _AXIS
            ft, q = q % _AXIS, q // _AXIS
            fm, cm = q % _AXIS, q // _AXIS
            targets[t, 0] = rows[grp_start[int(held_groups[i])], 0]
            targets[t, 1], targets[t, 2], targets[t, 3], targets[t, 4] = cm, fm, ft, ff
            targets[t, 5], targets[t, 6], targets[t, 7] = int(k & np.uint64(65535)), int(gv[i] & np.int32(63)), stat
            t += 1
            prev = k
    spans[t - 1, 1] = n
    return targets, held_groups, spans


@jit(nopython=True, cache=True)
def _log_binom_pre(picked, total, log_p, log_q, log_factorial):
    return log_factorial[total] - log_factorial[picked] - log_factorial[total - picked] + picked * log_p + (total - picked) * log_q


@jit(nopython=True, cache=True)
def explanation_costs(held_groups, rows_of, classes, targets_of, tables, out):
    """Into out, per line of targets_of (targets, spans), how far-fetched the likeliest play behind it is, in nats.
    Separating per-group Great-placement log-likelihood from target cell mismatch lowers O(H) to O(R + H')."""
    rows, grp_start = rows_of
    targets, spans = targets_of
    chart_fever, body_fever, body_total, head_len, log_factorial = tables
    n_groups = grp_start.shape[0] - 1
    grp_bf = np.empty(n_groups, dtype=np.int64)
    grp_b1, grp_b2 = np.zeros(n_groups, dtype=np.float64), np.zeros(n_groups, dtype=np.float64)
    has_classes = classes.shape[0] > 0
    body_den, notes = max(body_total, 1), max(body_total + head_len, 1)
    p_head = min(max(head_len / notes, 1.0e-3), 0.999)
    lp_head, lq_head = math.log(p_head), math.log(1.0 - p_head)
    for g in range(n_groups):
        first, last = grp_start[g], grp_start[g + 1]
        bf = body_fever[rows[first, 0]]
        grp_bf[g] = bf
        if has_classes:
            p_bf = min(max(bf / body_den, 1.0e-3), 0.999)
            lp_bf, lq_bf = math.log(p_bf), math.log(1.0 - p_bf)
            best_val, best_b1, best_b2 = 1.0e18, 0.0, 0.0
            for r in range(first, last):
                head, body = classes[rows[r, 4], 0], classes[rows[r, 4], 1]
                b1 = _log_binom_pre(rows[r, 7], body, lp_bf, lq_bf, log_factorial)
                b2 = _log_binom_pre(head, head + body, lp_head, lq_head, log_factorial)
                if -b1 - b2 < best_val:
                    best_val, best_b1, best_b2 = -b1 - b2, b1, b2
            grp_b1[g], grp_b2[g] = best_b1, best_b2
    for t in range(spans.shape[0]):
        cf, best = chart_fever[targets[t, 3] * _AXIS + targets[t, 4]], 1.0e18
        for k in range(spans[t, 0], spans[t, 1]):
            g = held_groups[k]
            cost = min(NOTE_COST * abs(grp_bf[g] - cf), FAR_COST)
            if has_classes:
                cost -= grp_b1[g]
                cost -= grp_b2[g]
            best = min(best, cost)
        out[t] = best


@jit(nopython=True, cache=True)
def great_points_fit(found, greats, held_groups, rows_of, spans, out):
    """Into out, per found loadout (its target at column 16), whether a row of its line has its Great points."""
    rows, grp_start = rows_of
    for r in range(found.shape[0]):
        wanted, hit = greats[r], False
        for k in range(spans[found[r, 16], 0], spans[found[r, 16], 1]):
            g = held_groups[k]
            for j in range(grp_start[g], grp_start[g + 1]):
                if rows[j, 5] == wanted:
                    hit = True
                    break
            if hit:
                break
        out[r] = hit


@jit(nopython=True, cache=True)
def band_surfaces(surfaces, relief, sums, band, body_total):
    """Per head pattern every body fever count within `band` of a walked surface: most Greats do not move a timeline, and a
    few move it a few notes. Returns (pattern, body fever, relief, FT + FF bits, per surface the first and last + 1 walked
    surface in its band, and the fewest notes its body fever lies off a cell's chart-time timeline there); walked surfaces come
    sorted by pattern, then body fever. surfaces: (pattern, body fever, cell_start, cells, per cell its chart-time body fever)."""
    pattern, body_fever, cell_start, cells, chart_fever = surfaces
    walked = pattern.shape[0]
    if band == 0:
        strictly_ordered = True
        for u in range(1, walked):
            if pattern[u] == pattern[u - 1] and body_fever[u] <= body_fever[u - 1]:
                strictly_ordered = False
                break
        if strictly_ordered:
            bands = np.empty((walked, 2), dtype=np.int64)
            off = np.full(walked, body_total + 1, dtype=np.int64)
            for u in range(walked):
                bands[u, 0], bands[u, 1] = u, u + 1
                bf = body_fever[u]
                for k in range(cell_start[u], cell_start[u + 1]):
                    off[u] = min(off[u], abs(bf - chart_fever[cells[k]]))
            return pattern.copy(), body_fever.copy(), relief.copy(), sums.copy(), bands, off
    total = 0
    first = 0
    while first < walked:
        last = first
        while last + 1 < walked and pattern[last + 1] == pattern[first]:
            last += 1
        total += min(body_fever[last] + band, body_total) - max(body_fever[first] - band, 0) + 1
        first = last + 1
    out_pattern = np.empty(total, dtype=np.int32)
    out_body = np.empty(total, dtype=np.int32)
    out_relief = np.full((total, relief.shape[1]), -1.0e18)
    out_sums = np.zeros((total, sums.shape[1]), dtype=np.int64)
    bands = np.empty((total, 2), dtype=np.int64)
    off = np.full(total, body_total + 1, dtype=np.int64)
    at = first = 0
    while first < walked:
        last = first
        while last + 1 < walked and pattern[last + 1] == pattern[first]:
            last += 1
        low, high = first, first
        for body in range(max(body_fever[first] - band, 0), min(body_fever[last] + band, body_total) + 1):
            while low <= last and body_fever[low] < body - band:
                low += 1
            while high <= last and body_fever[high] <= body + band:
                high += 1
            out_pattern[at], out_body[at] = pattern[first], body
            bands[at, 0], bands[at, 1] = low, high
            for u in range(low, high):
                out_relief[at] = np.maximum(out_relief[at], relief[u])
                out_sums[at] |= sums[u]
            for k in range(cell_start[low], cell_start[high]):
                off[at] = min(off[at], abs(body - chart_fever[cells[k]]))
            at += 1
        first = last + 1
    kept = bands[:, 1] > bands[:, 0]
    return out_pattern[kept], out_body[kept], out_relief[kept], out_sums[kept], bands[kept], off[kept]


@jit(nopython=True, cache=True)
def head_witness(gear, casual, count, targets, out):
    """Into out `count` head notes that lose exactly targets[0] of the score and targets[1]..targets[2] of the Casual score;
    returns whether some set does. gear: each note's score loss, negative where the note is barred; casual: its Casual loss.
    A depth-first walk pruned by exact suffix sums on sorted gear losses and suffix bounds on casual, 2^20 steps at the most."""
    wanted, casual_low, casual_high = targets
    if count == 0:
        return wanted == 0 and casual_low <= 0 <= casual_high
    keep = np.flatnonzero(gear >= 0)
    m = keep.shape[0]
    if m < count:
        return False
    order = keep[np.argsort(gear[keep])]
    g, c = gear[order], casual[order]
    g_pref = np.zeros(m + 1, dtype=np.int64)
    c_lo, c_hi = np.empty(m, dtype=np.int64), np.empty(m, dtype=np.int64)
    for i in range(m):
        g_pref[i + 1] = g_pref[i] + g[i]
    c_lo[m - 1], c_hi[m - 1] = c[m - 1], c[m - 1]
    for i in range(m - 2, -1, -1):
        c_lo[i], c_hi[i] = min(c[i], c_lo[i + 1]), max(c[i], c_hi[i + 1])
    stack = np.zeros(count + 1, dtype=np.int64)
    depth = steps = position = gear_sum = casual_sum = 0
    while steps < 1 << 20:
        steps += 1
        if depth == count:
            if gear_sum == wanted and casual_low <= casual_sum <= casual_high:
                for d in range(count):
                    out[d] = order[stack[d]]
                return True
            depth -= 1
            position = stack[depth] + 1
            gear_sum -= g[stack[depth]]
            casual_sum -= c[stack[depth]]
            continue
        left = count - depth
        if (
            position + left > m
            or gear_sum + g_pref[position + left] - g_pref[position] > wanted
            or gear_sum + g_pref[m] - g_pref[m - left] < wanted
            or casual_sum + left * c_lo[position] > casual_high
            or casual_sum + left * c_hi[position] < casual_low
        ):
            if depth == 0:
                return False
            depth -= 1
            position = stack[depth] + 1
            gear_sum -= g[stack[depth]]
            casual_sum -= c[stack[depth]]
            continue
        stack[depth] = position
        gear_sum += g[position]
        casual_sum += c[position]
        depth += 1
        position += 1
    return False
