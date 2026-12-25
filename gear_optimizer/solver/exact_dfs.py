"""Resumable multi-vertex Depth First Search and timing grid."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from .exact_bnb import _FG_SEED_CHUNK, _SUB_BINS
from .lagrangian_dual import EMPTY_MINIS, price_stats, rank_mini, row_worth
from .projection import EMPTY, ProjectionGate, possible


class PieceTables(NamedTuple):
    gear_short: np.ndarray
    gear_oid: np.ndarray
    mini_w: np.ndarray
    mini_top3: np.ndarray
    suf1: np.ndarray
    suf2: np.ndarray
    mini_sig: np.ndarray
    mini_oid: np.ndarray


class StatTables(NamedTuple):
    gear_st: np.ndarray
    mini_st: np.ndarray
    suf_min: np.ndarray
    suffix_ff: np.ndarray
    msuf1: np.ndarray
    msuf2: np.ndarray


class PieceContext(NamedTuple):
    prices: np.ndarray
    slacks: np.ndarray
    caps: np.ndarray
    pre: np.ndarray
    primary: int
    is_fg: bool
    timing: np.ndarray
    gate: ProjectionGate


class SubboxContext(NamedTuple):
    slacks: np.ndarray
    caps: np.ndarray
    minima: np.ndarray
    pre_min: np.ndarray


class DfsState(NamedTuple):
    cursor: np.ndarray
    pos: np.ndarray
    chosen: np.ndarray
    used: np.ndarray
    stats: np.ndarray


@jit(nopython=True, cache=True)
def _piece_bounds(items, starts, tot_prices):
    n_items, n_j = items.shape[0], tot_prices.shape[0]
    worth = np.empty((n_items, n_j), dtype=np.float64)
    for i in range(n_items):
        for j in range(n_j):
            worth[i, j] = row_worth(items[i], tot_prices[j])

    m0, m1 = starts[6], starts[7]
    # Charge each selectable item once, across every price vector and piece.
    loss = np.empty_like(worth)
    mini_best, mini_idx = np.empty((n_j, 3)), np.empty((n_j, 3), np.int64)
    for j in range(n_j):
        for s in range(6):
            a, b = starts[s], starts[s + 1]
            best = worth[a:b, j].max()
            for i in range(a, b):
                loss[i, j] = best - worth[i, j]
        top = EMPTY_MINIS
        for i in range(m0, m1):
            top = rank_mini(top, worth[i, j], i)
        mini_best[j], mini_idx[j] = top
        (a1, a2, a3), (i1, i2, i3) = top
        for i in range(m0, m1):
            # The best triple containing i has the first two minis plus i, unless i is already in the top three.
            loss[i, j] = 0.0 if i == i1 or i == i2 or i == i3 else (a1 + a2 + a3) - (a1 + a2 + worth[i, j])
    return worth, loss, mini_best, mini_idx


@jit(nopython=True, cache=True)
def _suffix_ff(starts, gear, minis, min_ft, mini_first):
    """Best remaining FF per FT deficit in traversal order, relaxing negative FT and prefix exclusions."""
    width = min(MAX_STAT, max(0, min_ft)) + 1
    ff = np.full((10, width), -(1 << 50), dtype=np.int64)
    ff[9, 0] = 0
    gear_start, mini_start = (3, 0) if mini_first else (0, 6)
    for depth in range(8, -1, -1):
        if depth == mini_start:
            # Read each smaller cardinality before updating it, so each mini contributes at most once.
            for item in minis:
                ft = max(0, item[3])
                for d in range(depth, depth + 3):
                    for need in range(width):
                        ff[d, need] = max(ff[d, need], item[4] + ff[d + 1, max(0, need - ft)])
        slot = depth - gear_start
        if depth and 0 <= slot < 6:
            for item in gear[starts[slot] : starts[slot + 1]]:
                ft = max(0, item[3])
                for need in range(width):
                    ff[depth, need] = max(ff[depth, need], item[4] + ff[depth + 1, max(0, need - ft)])
    return ff


@jit(nopython=True, cache=True)
def _prep_piece_tables(items, starts, orig_ids, mini_sigs, bounds, primary_j, slacks, timing):
    """Compact a piece's eligible items and build suffix lookahead over them."""
    min_ft, mini_first = timing
    worth, loss, best, _ = bounds
    n_j = len(slacks)
    limit = slacks + 1.0e-7
    order = np.empty(len(items), np.int64)
    compact = np.zeros_like(starts)
    w = 0
    for s in range(7):
        for i in range(starts[s], starts[s + 1]):
            for j in range(n_j):
                if loss[i, j] > limit[j]:
                    break
            else:
                order[w] = i
                w += 1
        if w - compact[s] < (3 if s == 6 else 1):
            return None
        compact[s + 1] = w
    starts, order = compact, order[:w]
    m0 = starts[6]
    n_mini = w - m0
    for s in range(6):
        s0, s1 = starts[s], starts[s + 1]
        slot = order[s0:s1]
        order[s0:s1] = slot[np.argsort(-worth[slot, primary_j])]

    m_order = order[m0:]
    # Sort minis in O(M log M) by descending worth, then refine only near-equal worth runs by (sig, orig_id).
    m_order[:] = m_order[np.argsort(-worth[m_order, primary_j])]
    a = 0
    while a < n_mini:
        b = a + 1
        w0 = worth[m_order[a], primary_j]
        while b < n_mini and abs(worth[m_order[b], primary_j] - w0) <= 1e-12:
            b += 1
        for i in range(a + 1, b):
            cur = m_order[i]
            cs, cid = mini_sigs[orig_ids[cur]], orig_ids[cur]
            j = i - 1
            while j >= a:
                prev = m_order[j]
                ps, pid = mini_sigs[orig_ids[prev]], orig_ids[prev]
                if ps > cs or (ps == cs and pid > cid):
                    m_order[j + 1] = prev
                    j -= 1
                else:
                    break
            m_order[j + 1] = cur
        a = b

    gear, minis = order[:m0], order[m0:]
    gear_oid, mini_oid = orig_ids[gear], orig_ids[minis]
    gear_short, mini_w = loss[gear], worth[minis]
    gear_st, mini_st = items[gear, :5].astype(np.int32), items[minis, :5].astype(np.int32)
    mini_sig = mini_sigs[mini_oid]
    mini_top3 = best[:, 0] + best[:, 1] + best[:, 2]
    suf1 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    suf2 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    for j in range(n_j):
        b1 = b2 = -1.0e18
        for k in range(n_mini - 1, -1, -1):
            v = mini_w[k, j]
            b1, b2 = max(b1, v), max(b2, min(b1, v))
            suf1[k, j], suf2[k, j] = b1, b1 + b2

    suf_min = np.zeros((7, 5), dtype=np.int32)
    suffix_ff = _suffix_ff(starts, gear_st, mini_st, min_ft, mini_first)
    msuf1 = np.empty((n_mini + 1, 5), dtype=np.int32)
    msuf2 = np.empty((n_mini + 1, 5), dtype=np.int32)
    for d in range(5):
        a = b = c = 1 << 30
        for k in range(n_mini - 1, -1, -1):
            v = mini_st[k, d]
            a, v = min(a, v), max(a, v)
            b, c = min(b, v), min(c, max(b, v))
            msuf1[k, d], msuf2[k, d] = a, a + b
        if not mini_first:
            suf_min[6, d] = a + b + c
        for s in range(5, -1, -1):
            col = gear_st[starts[s] : starts[s + 1], d]
            suf_min[s, d] = suf_min[s + 1, d] + col.min()
    if mini_first:
        msuf1[:n_mini] += suf_min[0]
        msuf2[:n_mini] += suf_min[0]

    return (
        starts,
        PieceTables(gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid),
        StatTables(gear_st, mini_st, suf_min, suffix_ff, msuf1, msuf2),
    )


@jit(nopython=True, cache=True)
def _timing_grid(cells):
    """Invert live timing cells once, preserving each cell's own pre-gem floors and joint budget.

    Uses an exact O(L^2) backward DP for interior uniform-floor cells when their span fits inside GEM_BUDGET,
    falling back to cell-by-cell fill only for boundary/non-uniform/wide-span cells (bit-identical output).
    """
    gain = STAT_GEM_GAIN_FEVER
    size = MAX_STAT + gain + 1
    inf = np.int16(GEM_BUDGET + MAX_STAT + 1)
    grid = np.full((size, size, 5), inf, dtype=np.int16)
    n_cells = len(cells)
    if n_cells == 0:
        return grid

    # Identify the minimum pre-gem floors and interior span for the O(L^2) uniform-floor DP fast path.
    base_pft = cells[0, 2]
    base_pff = cells[0, 3]
    max_ft = -1
    max_ff = -1
    dp_count = 0
    for idx in range(n_cells):
        pft, pff = cells[idx, 2], cells[idx, 3]
        if pft < base_pft:
            base_pft = pft
        if pff < base_pff:
            base_pff = pff
    low_t = max(-gain, base_pft)
    low_f = max(-gain, base_pff)
    for idx in range(n_cells):
        ft, ff, pft, pff = cells[idx, 0], cells[idx, 1], cells[idx, 2], cells[idx, 3]
        if 0 < ft < MAX_STAT and 0 < ff < MAX_STAT and pft == base_pft and pff == base_pff:
            dp_count += 1
            if ft > max_ft:
                max_ft = ft
            if ff > max_ff:
                max_ff = ff

    use_dp = (
        dp_count >= 16
        and ((max_ft - low_t) // gain + (max_ff - low_f) // gain) <= GEM_BUDGET
    )
    if use_dp:
        for idx in range(n_cells):
            ft, ff, pft, pff, cm0, fm0, cm1, fm1 = cells[idx]
            if 0 < ft < MAX_STAT and 0 < ff < MAX_STAT and pft == base_pft and pff == base_pff:
                row = grid[ft + gain, ff + gain]
                row[0] = np.int16(0)
                if cm0 < row[1]:
                    row[1] = np.int16(cm0)
                if fm0 < row[2]:
                    row[2] = np.int16(fm0)
                if -cm1 < row[3]:
                    row[3] = np.int16(-cm1)
                if -fm1 < row[4]:
                    row[4] = np.int16(-fm1)
        for t in range(max_ft, low_t - 1, -1):
            ti = t + gain
            ti_next = ti + gain
            has_t = t + gain <= max_ft
            for f in range(max_ff, low_f - 1, -1):
                fi = f + gain
                fi_next = fi + gain
                if has_t:
                    n0 = grid[ti_next, fi, 0] + np.int16(1)
                    if n0 < grid[ti, fi, 0]:
                        grid[ti, fi, 0] = n0
                    for k in range(1, 5):
                        v = grid[ti_next, fi, k]
                        if v < grid[ti, fi, k]:
                            grid[ti, fi, k] = v
                if f + gain <= max_ff:
                    n0 = grid[ti, fi_next, 0] + np.int16(1)
                    if n0 < grid[ti, fi, 0]:
                        grid[ti, fi, 0] = n0
                    for k in range(1, 5):
                        v = grid[ti, fi_next, k]
                        if v < grid[ti, fi, k]:
                            grid[ti, fi, k] = v

    for idx in range(n_cells):
        ft, ff, pre_ft, pre_ff, cm0, fm0, cm1, fm1 = cells[idx]
        if use_dp and 0 < ft < MAX_STAT and 0 < ff < MAX_STAT and pre_ft == base_pft and pre_ff == base_pff:
            continue
        # Interior stats preserve their residue. At either clamp all residues can reach the cell.
        dt = 1 if ft == 0 or ft == MAX_STAT else gain
        df = 1 if ff == 0 or ff == MAX_STAT else gain
        for t in range(ft, max(-gain, pre_ft) - 1, -dt):
            spent = (ft - t + gain - 1) // gain if ft else 0
            low = max(-gain, pre_ff)
            if ff:
                low = max(low, ff - gain * (GEM_BUDGET - spent))
            for f in range(ff, low - 1, -df):
                need = spent + ((ff - f + gain - 1) // gain if ff else 0)
                row = grid[t + gain, f + gain]
                row[0] = min(row[0], need)
                row[1], row[2] = min(row[1], cm0), min(row[2], fm0)
                row[3], row[4] = min(row[3], -cm1), min(row[4], -fm1)
    return grid


@jit(inline="always")
def _timing_ok(stats, grid):
    gain = STAT_GEM_GAIN_FEVER
    # A negative representative of the same residue can only save gems.
    ft = stats[3] % gain - gain if stats[3] < 0 else min(stats[3], MAX_STAT)
    ff = stats[4] % gain - gain if stats[4] < 0 else min(stats[4], MAX_STAT)
    row = grid[ft + gain, ff + gain]
    if (-row[3] < MAX_STAT and stats[1] > -row[3]) or (-row[4] < MAX_STAT and stats[2] > -row[4]):
        return False
    need_cm = (max(0, row[1] - stats[1]) + STAT_GEM_GAIN_NORMAL - 1) // STAT_GEM_GAIN_NORMAL
    need_fm = (max(0, row[2] - stats[2]) + gain - 1) // gain
    return row[0] + need_cm + need_fm <= GEM_BUDGET


@jit(inline="always")
def _subbox_ok(stats, loss, prices, primary, limits, bounds, hard_ftff):
    caps, minima, floors = bounds
    for sb in range(len(limits)):
        if stats[3] < floors[sb, 0] or stats[4] < floors[sb, 1]:
            continue
        cap = caps[sb]
        if (cap[1] < MAX_STAT and stats[1] > cap[1]) or (cap[2] < MAX_STAT and stats[2] > cap[2]):
            continue
        if hard_ftff and ((cap[3] < MAX_STAT and stats[3] > cap[3]) or (cap[4] < MAX_STAT and stats[4] > cap[4])):
            continue
        need = 0
        for d in range(1, 5):
            gain = STAT_GEM_GAIN_NORMAL if d == 1 else STAT_GEM_GAIN_FEVER
            need += (max(0, minima[sb, d - 1] - stats[d]) + gain - 1) // gain
        if need > GEM_BUDGET:
            continue
        excess = (max(0., stats[0]-cap[0]), max(0., stats[1]-cap[1]), max(0., stats[2]-cap[2]),
                  max(0., stats[3]-cap[3]), max(0., stats[4]-cap[4]))
        if price_stats(excess, prices[primary], loss[primary]) > limits[sb, primary]:
            continue
        for j in range(len(loss)):
            if j != primary and price_stats(excess, prices[j], loss[j]) > limits[sb, j]:
                break
        else:
            return True
    return False


@jit(inline="always")
def _sorted_minis(a, b, c):
    a, b = min(a, b), max(a, b)
    b, c = min(b, c), max(b, c)
    return min(a, b), max(a, b), c


@jit(nopython=True, cache=True)
def _dfs_piece_chunk(starts, tables, stat_tables, piece_ctx, sub_ctx, state, out_genomes, probe_left):
    """Visit minis once per FG piece, before the six gear slots. Base retains gear-first order."""
    gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid = tables
    gear_st, mini_st, suf_min, suffix_ff, msuf1, msuf2 = stat_tables
    prices, slacks, caps, pre, primary, is_fg, timing, gate = piece_ctx
    sub_sl, sub_cp, sub_mn, sub_pmn = sub_ctx
    cursor, pos, chosen, used, stats = state
    depth = cursor[0]
    gear_start, mini_start = (3, 0) if is_fg else (0, 6)
    lim, sub_lim = slacks + 1.0e-7, sub_sl + 1.0e-7
    p_lim = lim[primary]
    n_mini = len(mini_oid)
    ov = np.empty(5, dtype=np.float64)
    written = 0
    after_minis = suf_min[0] if is_fg else np.zeros(5, dtype=np.int32)
    while depth >= 0:
        at, nd = pos[depth], depth + 1
        slot, pick = depth - gear_start, depth - mini_start
        is_mini = 0 <= pick < 3
        if is_mini:
            # The next consecutive minis maximize remaining primary worth in this sorted suffix.
            if at >= n_mini - 2 + pick:
                depth -= 1
                continue
            i0 = chosen[6] if pick else at
            i1 = chosen[7] if pick == 2 else at + 1 - pick
            i2 = at + 2 - pick
            best = mini_w[i0, primary] + mini_w[i1, primary] + mini_w[i2, primary]
            if mini_top3[primary] - best > p_lim - used[mini_start, primary]:
                depth -= 1
                continue
            pos[depth] = at + 1
            if at > (chosen[5 + pick] + 1 if pick else 0) and mini_sig[at] == mini_sig[at - 1]:
                continue
            chosen[6 + pick] = at
            item = mini_st[at]
            remaining = msuf2[at + 1] if pick == 0 else msuf1[at + 1] if pick == 1 else after_minis
        else:
            if at >= starts[slot + 1] or used[depth, primary] + gear_short[at, primary] > p_lim:
                depth -= 1
                continue
            pos[depth] = at + 1
            chosen[slot] = gear_oid[at]
            item, remaining = gear_st[at], suf_min[slot + 1]

        for d in range(5):
            stats[nd, d] = stats[depth, d] + item[d]
        if gate[0].size and nd >= 3:
            loss = (
                mini_top3[0] - mini_w[i0, 0] - mini_w[i1, 0] - mini_w[i2, 0]
                if is_mini else used[depth, 0] + gear_short[at, 0]
            )
            if not possible(gate, nd - 3, stats[nd], loss, prices[0, 0]):
                continue
        ok, penalized = True, False
        for d in range(5):
            excess = stats[nd, d] + remaining[d] - caps[d]
            if excess > 0 and caps[d] < MAX_STAT and (d == 1 or d == 2 or (is_fg and d >= 3)):
                ok = False
                break
            penalized |= excess > 0
            ov[d] = max(0.0, float(excess))
        if not ok:
            continue
        need = max(0, pre[0] - stats[nd, 3])
        if nd == 9 and need > 0:
            continue
        if stats[nd, 4] + suffix_ff[nd, min(suffix_ff.shape[1] - 1, need)] < pre[1]:
            continue
        # Mini losses are relative to the best whole triple, never added to a partial triple loss.
        for j in range(len(lim)):
            if is_mini:
                loss = mini_top3[j] - mini_w[i0, j]
                if pick == 0:
                    loss -= suf2[at + 1, j]
                elif pick == 1:
                    loss = loss - mini_w[i1, j] - suf1[at + 1, j]
                else:
                    loss = loss - mini_w[i1, j] - mini_w[i2, j]
                value = used[mini_start, j] + loss
            else:
                value = used[depth, j] + gear_short[at, j]
            if (value + price_stats(ov, prices[j]) if penalized else value) > lim[j]:
                ok = False
                break
            used[nd, j] = value
        if not ok:
            continue
        if nd < 9:
            if gear_start <= nd < gear_start + 6:
                pos[nd] = starts[nd - gear_start]
            else:
                pos[nd] = 0 if nd == mini_start else at + 1
            depth = nd
            continue
        live = not timing.size or _timing_ok(stats[9], timing)
        if not live and not probe_left.size:
            continue
        if not _subbox_ok(stats[9], used[9], prices, primary, sub_lim, (sub_cp, sub_mn, sub_pmn), is_fg):
            continue
        # Charge a probe for each raw candidate. A selective filter must not turn a probe into a full search.
        if probe_left.size:
            if probe_left[0] == 0:
                return written, False
            probe_left[0] -= 1
            if not live:
                continue
        if written >= len(out_genomes):
            cursor[0], pos[depth] = depth, at
            return written, False
        out_genomes[written, :6] = chosen[:6]
        out_genomes[written, 6], out_genomes[written, 7], out_genomes[written, 8] = _sorted_minis(
            mini_oid[chosen[6]], mini_oid[chosen[7]], mini_oid[chosen[8]]
        )
        written += 1
    cursor[0] = -1
    return written, True


# Only one future per walk. The reader never mutates the DFS state or the other buffer.
_prefetch = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dfs")


def _walk_pieces(
    pieces: tuple, chunk_size: int, on_chunk: Callable[[np.ndarray], float] | None = None,
    *, raw_limit: int | None = None, gate: ProjectionGate = EMPTY,
) -> tuple[np.ndarray, bool]:
    """Return unconsumed rows and whether the search finished. A consumer drains every completed chunk."""
    space, (orig_ids, mini_sig), tot_prices, vor_pieces, is_fg = pieces
    written = 0
    v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing = vor_pieces
    items6, starts, _gems6, fixed6 = space
    buf = np.empty((chunk_size, 9), dtype=np.int32)
    probe_left = np.array([raw_limit] if raw_limit is not None else [], dtype=np.int64)
    spare = None
    slack_drop = 0.0
    order = list(range(len(v_sl)))
    if gate[0].size:
        # The projection bounds the whole region. Walk its outer envelope once,
        # then require every price and stat constraint of one original subbox.
        live = np.flatnonzero(np.diag(v_sl) > -1e17)
        if not live.size:
            return buf[:0], True
        bins = live[:, None] * _SUB_BINS + np.arange(_SUB_BINS)
        active = bins[b_sl[bins, live[:, None]] > -1e17]
        v_sl = v_sl[live].max(axis=0, keepdims=True)
        v_cp = v_cp[live].max(axis=0, keepdims=True)
        v_pmn = v_pmn[live].min(axis=0, keepdims=True)
        order = [0]
    elif is_fg and on_chunk is not None:
        order.append(order.pop(int(np.argmax(np.diag(v_sl)))))
    bounds = None
    pos_prices = np.ascontiguousarray(np.maximum(tot_prices, 0.0), dtype=np.float64)
    for m in order:
        if not gate[0].size:
            if v_sl[m, m] - slack_drop <= -1e17:
                continue
            start = m * _SUB_BINS
            active = start + np.flatnonzero(b_sl[start : start + _SUB_BINS, m] > -1e17)
        if not active.size:
            continue
        if bounds is None:
            bounds = _piece_bounds(items6, starts, tot_prices)
        m_sl = v_sl[m] - slack_drop
        prepared = _prep_piece_tables(items6, starts, orig_ids, mini_sig, bounds, m, m_sl, (v_pmn[m, 0], is_fg))
        if prepared is None:
            continue
        compact, tables, stat_tables = prepared
        stats = np.zeros((10, 5), np.int32)
        stats[0] = fixed6[:5]
        state = DfsState(
            np.zeros(1, np.int64), np.zeros(9, np.int64), np.zeros(9, np.int64),
            np.zeros((10, len(tot_prices))), stats,
        )
        m_bsl = b_sl[active] - slack_drop
        sub_cp, sub_mn, sub_pmn = b_cp[active], b_mn[active], b_pmn[active]

        def advance(out, slacks, sub_slacks):
            return _dfs_piece_chunk(
                compact, tables, stat_tables,
                PieceContext(pos_prices, slacks, v_cp[m], v_pmn[m], m, is_fg, timing, gate),
                SubboxContext(sub_slacks, sub_cp, sub_mn, sub_pmn), state, out, probe_left,
            )

        pending = None
        while True:
            w, done = advance(buf[written:], m_sl, m_bsl) if pending is None else pending.result()
            pending = None
            written += w
            if on_chunk is None and not done:
                return buf[:written], False
            # Batch small remainders after the first improvement, but apply bulk scores before the next piece.
            if on_chunk is not None and written and (written == chunk_size or (is_fg and (slack_drop == 0.0 or written >= _FG_SEED_CHUNK))):
                current = buf[:written]
                if not done:
                    # The previous floor is conservative. Only chunk k+2 sees an improvement in k.
                    if spare is None:
                        spare = np.empty_like(buf)
                    buf, spare = spare, buf
                    pending = _prefetch.submit(advance, buf, m_sl, m_bsl)
                delta = on_chunk(current)
                written = 0
                if delta > 0.0:
                    slack_drop += delta
                    m_sl = m_sl - delta
                    m_bsl = m_bsl - delta
            if done:
                break
    if on_chunk is not None and written:
        on_chunk(buf[:written])
        written = 0
    return buf[:written], True
