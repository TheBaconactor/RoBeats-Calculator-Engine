"""Plays with Greats: what the Casual score tells of them, and from a search's rows to stat lines.

A Great costs the Compete score a loss that depends on the line and the Casual score a loss that does not: 100 or 300
points in the body, 51 to 300 at a head note. So a Casual score tells how many Greats lie in the head and, near enough,
where: a class. The rest runs backwards from the score on the GPU (gpu_lines). FT + FF follow from Gear Power, a diagonal of
cells instead of all of them.

For R rows, G cell walks, C cells per surface and V vertices, candidate work is O(R + G (log C + C V)) for a single surface.
"""

from __future__ import annotations

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import MAX_STAT

_AXIS = MAX_STAT + 1
# Greats listed note by note in a class, and the sets of notes a count may list; a class with more holds their count and the span
# of their positions.
HEAD_LISTED = 3
_LISTED_SETS = 1 << 12
# The most Greats a class puts in the head.
_HEAD_SPANNED = 16
from gear_optimizer.domain.reverse import CLASS_COLUMNS
_SUM_WORDS = (2 * MAX_STAT + 1 + 63) // 64
NOTE_COST = 1.0
FAR_COST = 6.0


@jit(nopython=True, cache=True)
def _listed_head(losses, count, target, out):
    """List up to three distinct notes in loss order. Both ends of the last note's window
    move only left as the middle loss rises. Return capacity + 1 if the set is too large."""
    order = np.argsort(losses)
    costs = losses[order]
    low, high = target
    n, found = len(costs), 0
    for a in range(0 if count == 3 else -1, n if count == 3 else 0):
        left = right = n
        for b in range(a + 1 if count >= 2 else -1, n if count >= 2 else 0):
            paid = (costs[a] if a >= 0 else 0) + (costs[b] if b >= 0 else 0)
            while right > b + 1 and costs[right - 1] + paid > high:
                right -= 1
            if right <= b + 1:
                break
            while left > b + 1 and costs[left - 1] + paid >= low:
                left -= 1
            for c in range(max(left, b + 1), right):
                if found == len(out):
                    return found + 1
                out[found] = (order[c], order[b] if b >= 0 else -1, order[a] if a >= 0 else -1)
                found += 1
    return found


@jit(nopython=True, cache=True)
def _position_spans(losses, count, top):
    """For every set size up to `count` and every sum of head losses up to top, the fewest and the most summed 1-based
    positions, a walk over the notes; the most is negative where no set sums to it."""
    fewest = np.full((count + 1, top + 1), 1 << 30, dtype=np.int64)
    most = np.full((count + 1, top + 1), -1, dtype=np.int64)
    fewest[0, 0], most[0, 0] = 0, 0
    low, high = int(losses.min()), int(losses.max())
    for k, loss in enumerate(losses):
        for used in range(min(k, count - 1), -1, -1):
            for total in range(min(top - loss, used * high), used * low - 1, -1):
                if most[used, total] >= 0:
                    fewest[used + 1, total + loss] = min(fewest[used + 1, total + loss], fewest[used, total] + k + 1)
                    most[used + 1, total + loss] = max(most[used + 1, total + loss], most[used, total] + k + 1)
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
    seen: set[tuple[bytes, int, int, int]] = set()
    spans: dict[bytes, tuple[np.ndarray, np.ndarray]] = {}
    wider: dict[tuple[int, int], list[int]] = {}
    for clean, losses in timelines:
        max_loss = int(losses.max()) if losses.shape[0] else 0
        lower, upper = max(casual_low, clean - greats * max(300, max_loss)), min(clean, casual_high)
        if lower > upper:
            continue
        lost_low, lost_high = int(np.ceil(clean - upper)), int(np.floor(clean - lower))
        key = losses.tobytes()
        limit = min(greats, _HEAD_SPANNED, len(losses))
        for head in range(limit + 1):
            body = greats - head
            for paid in range(100 * body, min(lost_high, 300 * body) + 1, 200):
                low, high = max(lost_low - paid, 0), min(lost_high - paid, head * max_loss)
                if low > high or (key, head, low, high) in seen:
                    continue
                seen.add((key, head, low, high))
                if head == 0:
                    rows.add((0, body, 0, 0, -1, -1, -1, 0, 0))
                    break
                if head <= listed_up_to:
                    found = _listed_head(losses, head, (low, high), listed)
                    if found <= len(listed):
                        listed[:found, :head].sort(axis=1)
                        for a, b, c in listed[:found].tolist():
                            total = a + b + c + 3
                            rows.add((head, body, total, total, a, b, c, 0, 0))
                        continue
                if key not in spans:
                    spans[key] = _position_spans(losses, limit, limit * max_loss)
                fewest, most = spans[key][0][head], spans[key][1][head]
                hits = np.flatnonzero(most[low:high + 1] >= 0) + low
                if hits.size:
                    wide = wider.setdefault((head, body), [1 << 30, -1, 1 << 30, -1])
                    wide[0], wide[1] = min(wide[0], int(fewest[hits].min())), max(wide[1], int(most[hits].max()))
                    wide[2], wide[3] = min(wide[2], hits[0]), max(wide[3], hits[-1])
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
def _cell_sum(cell):
    return cell // _AXIS + cell % _AXIS


@jit(nopython=True, cache=True)
def _first_of_sum(cells, first, last, total):
    """Where cells[first : last], sorted by FT + FF, reaches this sum."""
    while first < last:
        middle = (first + last) >> 1
        if _cell_sum(cells[middle]) < total:
            first = middle + 1
        else:
            last = middle
    return first


@jit(nopython=True, cache=True)
def cell_lines(rows, power, points, cells_of, ceiling, max_rows):
    """One key and (first row, stop row, vertex) per cell of a consecutive run.
    The budget counts the original row-major hits, including every repeated row."""
    bands, cell_start, cells = cells_of
    values, prices = ceiling
    capacity = min(max(1024, 2 * len(rows)), max_rows)
    keys, refs = np.empty(capacity, dtype=np.int64), np.empty((capacity, 3), dtype=np.int32)
    r = found = used = 0
    while r < len(rows):
        start, first = found, r
        u, cm, fm, base, stat = rows[r, 0], rows[r, 1], rows[r, 2], rows[r, 3], rows[r, 6]
        r += 1
        # A cell is unique within a surface but can repeat across a band. Keep those ties in row order.
        if bands[u, 1] == bands[u, 0] + 1:
            while r < len(rows) and (rows[r, 0], rows[r, 1], rows[r, 2], rows[r, 3], rows[r, 6]) == (u, cm, fm, base, stat):
                r += 1
        total = -1
        if stat >= 0:
            left = power - 5 * (cm + fm + stat) - 2 * (base - int(points[stat]))
            if left < 0 or left % 5:
                continue
            total = left // 5
        for walked in range(bands[u, 0], bands[u, 1]):
            k = cell_start[walked] if total < 0 else _first_of_sum(cells, cell_start[walked], cell_start[walked + 1], total)
            while k < cell_start[walked + 1] and (total < 0 or _cell_sum(cells[k]) == total):
                ft, ff = cells[k] // _AXIS, cells[k] % _AXIS
                k += 1
                lowest, vertex = 1.0e18, 0
                for j in range(values.shape[0]):
                    bound = values[j] - prices[j, 1] * cm - prices[j, 2] * fm - prices[j, 3] * ft - prices[j, 4] * ff
                    if bound < lowest:
                        lowest, vertex = bound, j
                        if lowest < base:
                            break
                if lowest >= base:
                    if used + found - start == max_rows:
                        return keys[:found], refs[:found], max_rows, False
                    if found == capacity:
                        capacity = min(2 * capacity, max_rows)
                        larger, spans = np.empty(capacity, dtype=np.int64), np.empty((capacity, 3), dtype=np.int32)
                        larger[:found], spans[:found] = keys, refs
                        keys, refs = larger, spans
                    cell = cells[k - 1]
                    keys[found] = ((((cm * _AXIS + fm) * _AXIS**2 + cell) * (_AXIS + 1) + stat + 1) << 16) + base
                    refs[found, 0], refs[found, 1], refs[found, 2] = first, first + 1, vertex
                    found += 1
        width = found - start
        if width and r > first + 1:
            full, extra = divmod(max_rows - used, width)
            if full < r - first:
                refs[start:found, 1] = first + full
                refs[start:start + extra, 1] += 1
                return keys[:found], refs[:found], max_rows, False
            refs[start:found, 1] = r
        used += width * (r - first)
    return keys[:found], refs[:found], used, True


@jit(nopython=True, cache=True)
def _log_binomial(picked, total, chance, log_factorial):
    return (
        log_factorial[total] - log_factorial[picked] - log_factorial[total - picked]
        + picked * np.log(chance) + (total - picked) * np.log(1.0 - chance)
    )


@jit(nopython=True, cache=True)
def group_lines(keys, refs, order, rows, classes, tables, count):
    """Expand only supporting row IDs in stable scan order. Evaluate each explanation at its actual chart cell."""
    chart_fever, body_fever, body_total, head_len, log_factorial = tables
    head_share = min(max(head_len / max(body_total + head_len, 1), 1.0e-3), 0.999)
    unique = min(len(order), 1)
    for k in range(1, len(order)):
        unique += keys[order[k]] != keys[order[k - 1]]
    targets = np.empty((unique, 8), dtype=np.int32)
    spans = np.empty((unique, 2), dtype=np.int32)
    plays = np.full(unique, 1.0e18)
    ids = np.empty(count, dtype=np.int32)
    t, at = -1, 0
    for k, i in enumerate(order):
        first, stop, vertex = refs[i]
        cell = (keys[i] >> 16) // (_AXIS + 1) % (_AXIS**2)
        if k == 0 or keys[i] != keys[order[k - 1]]:
            t += 1
            row = rows[first]
            targets[t] = (row[0], row[1], row[2], np.int32(cell // _AXIS), np.int32(cell % _AXIS), row[3], vertex, row[6])
            spans[t, 0] = at
        bf = body_fever[rows[first, 0]]
        distance = min(NOTE_COST * abs(bf - chart_fever[cell]), FAR_COST)
        for r in range(first, stop):
            ids[at] = r
            at += 1
            cost = distance
            if len(classes):
                head, body = classes[rows[r, 4], 0], classes[rows[r, 4], 1]
                cost -= _log_binomial(rows[r, 7], body, min(max(bf / max(body_total, 1), 1.0e-3), 0.999), log_factorial)
                cost -= _log_binomial(head, head + body, head_share, log_factorial)
            plays[t] = min(plays[t], cost)
        spans[t, 1] = at
    return targets, plays, ids, spans


@jit(nopython=True, cache=True)
def great_points_fit(found, greats, row_ids, rows, spans, out):
    """Into out, per found loadout (its target at column 16), whether a row of its line has its Great points."""
    for r in range(found.shape[0]):
        first, last = spans[found[r, 16], 0], spans[found[r, 16], 1]
        out[r] = False
        for k in range(first, last):
            if rows[row_ids[k], 5] == greats[r]:
                out[r] = True
                break


@jit(nopython=True, cache=True)
def band_surfaces(surfaces, relief, sums, band, body_total):
    """Per head pattern every body fever count within `band` of a walked surface: most Greats do not move a timeline, and a
    few move it a few notes. Returns (pattern, body fever, relief, FT + FF bits, per surface the first and last + 1 walked
    surface in its band, and the fewest notes its body fever lies off a cell's chart-time timeline there); walked surfaces come
    sorted by pattern, then body fever. surfaces: (pattern, body fever, cell_start, cells, per cell its chart-time body fever)."""
    pattern, body_fever, cell_start, cells, chart_fever = surfaces
    walked = pattern.shape[0]
    if band == 0:
        bands = np.empty((walked, 2), dtype=np.int64)
        off = np.full(walked, body_total + 1, dtype=np.int64)
        for u in range(walked):
            bands[u, 0], bands[u, 1] = u, u + 1
            for k in range(cell_start[u], cell_start[u + 1]):
                off[u] = min(off[u], abs(body_fever[u] - chart_fever[cells[k]]))
        return pattern, body_fever, relief, sums, bands, off
    # Count the union of the sorted intervals without allocating the gaps between them.
    total = 0
    for u in range(walked):
        start = max(body_fever[u] - band, 0)
        if u and pattern[u] == pattern[u - 1]:
            start = max(start, body_fever[u - 1] + band + 1)
        total += max(0, min(body_total, body_fever[u] + band) - start + 1)
    out_pattern = np.empty(total, dtype=np.int32)
    out_body = np.empty(total, dtype=np.int32)
    out_relief = np.full((total, relief.shape[1]), -np.inf, dtype=np.float32)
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
            if low == high:
                continue
            out_pattern[at], out_body[at] = pattern[first], body
            bands[at, 0], bands[at, 1] = low, high
            for u in range(low, high):
                for j in range(relief.shape[1]):
                    out_relief[at, j] = max(out_relief[at, j], relief[u, j])
                out_sums[at] |= sums[u]
            for k in range(cell_start[low], cell_start[high]):
                off[at] = min(off[at], abs(body - chart_fever[cells[k]]))
            at += 1
        first = last + 1
    return out_pattern, out_body, out_relief, out_sums, bands, off


@jit(nopython=True, cache=True)
def head_witness(gear, casual, count, targets, out):
    """Into out `count` head notes that lose exactly targets[0] of the score and targets[1]..targets[2] of the Casual score;
    returns whether some set does. gear: each note's score loss, negative where the note is barred; casual: its Casual loss,
    non-decreasing along the notes. A depth-first walk that a set's sum bounds cut, 2^20 steps at the most."""
    wanted, casual_low, casual_high = targets
    head = gear.shape[0]
    stack = np.zeros(count + 1, dtype=np.int64)
    depth = position = gear_sum = casual_sum = 0
    for _ in range(1 << 20):
        left = count - depth
        if not left and gear_sum == wanted and casual_low <= casual_sum <= casual_high:
            out[:count] = stack[:count]
            return True
        if not left or position + left > head or casual_sum + left * casual[position] > casual_high:
            if depth == 0:
                return False
            depth -= 1
            position = stack[depth] + 1
            gear_sum -= gear[stack[depth]]
            casual_sum -= casual[stack[depth]]
            continue
        if casual_sum + left * casual[head - 1] < casual_low or gear[position] < 0:
            position += 1
            continue
        stack[depth] = position
        gear_sum += gear[position]
        casual_sum += casual[position]
        depth += 1
        position += 1
    return False
