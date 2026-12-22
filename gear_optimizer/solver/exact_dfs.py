"""Resumable multi-vertex Depth First Search and timing grid."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from .exact_bnb import _FG_SEED_CHUNK, _SUB_BINS
from .lagrangian_dual import EMPTY_MINIS, rank_mini, row_worth

# --- 1. Resumable Chunked Multi-Vertex DFS (Base & FG Pincer) ------------------------------------------------


@jit(nopython=True, cache=True)
def _piece_bounds(items, starts, tot_prices):
    n_items, n_j = items.shape[0], tot_prices.shape[0]
    worth = np.empty((n_items, n_j), dtype=np.float64)
    for i in range(n_items):
        for j in range(n_j):
            worth[i, j] = row_worth(items[i], tot_prices[j])

    m0, m1 = starts[6], starts[7]
    gear_max = np.empty((6, n_j), dtype=np.float64)
    for s in range(6):
        s0, s1 = starts[s], starts[s + 1]
        for j in range(n_j):
            gear_max[s, j] = worth[s0:s1, j].max()

    mini_best = np.empty((n_j, 3), dtype=np.float64)
    mini_idx = np.empty((n_j, 3), dtype=np.int64)
    for j in range(n_j):
        top = EMPTY_MINIS
        for i in range(m0, m1):
            top = rank_mini(top, worth[i, j], i)
        mini_best[j], mini_idx[j] = top
    return worth, gear_max, mini_best, mini_idx


@jit(nopython=True, cache=True)
def _active_piece_items(starts, bounds, slacks):
    worth, gear_max, mini_best, mini_idx = bounds
    lim = slacks + 1.0e-7
    n_j = lim.size
    order = np.empty(worth.shape[0], dtype=np.int64)
    compact = np.zeros_like(starts)
    w = 0
    for s in range(6):
        for i in range(starts[s], starts[s + 1]):
            for j in range(n_j):
                if gear_max[s, j] - worth[i, j] > lim[j]:
                    break
            else:
                order[w] = i
                w += 1
        if w == compact[s]:
            return None
        compact[s + 1] = w

    mini_top3 = np.empty(n_j, dtype=np.float64)
    for j in range(n_j):
        mini_top3[j] = mini_best[j, 0] + mini_best[j, 1] + mini_best[j, 2]
    for i in range(starts[6], starts[7]):
        for j in range(n_j):
            f1, f2, f3 = mini_best[j]
            i1, i2 = mini_idx[j, 0], mini_idx[j, 1]
            # Sum in descending worth order, as in the full piece ceiling.
            v = worth[i, j]
            best = (v + f2) + f3 if i == i1 else (f1 + v) + f3 if i == i2 else (f1 + f2) + v
            if mini_top3[j] - best > lim[j]:
                break
        else:
            order[w] = i
            w += 1
    if w - compact[6] < 3:
        return None
    compact[7] = w
    return compact, order[:w], mini_top3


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
    active = _active_piece_items(starts, bounds, slacks)
    if active is None:
        return None
    starts, order, mini_top3 = active
    worth, gear_max, _, _ = bounds
    n_j = worth.shape[1]
    m0, m1 = starts[6], starts[7]
    n_mini = m1 - m0
    for s in range(6):
        s0, s1 = starts[s], starts[s + 1]
        slot = order[s0:s1]
        order[s0:s1] = slot[np.argsort(-worth[slot, primary_j])]

    m_order = order[m0:m1]
    for a in range(1, n_mini):
        cur = m_order[a]
        cw, cs, cid = worth[cur, primary_j], mini_sigs[orig_ids[cur]], orig_ids[cur]
        b = a - 1
        while b >= 0:
            prev = m_order[b]
            pw, ps, pid = worth[prev, primary_j], mini_sigs[orig_ids[prev]], orig_ids[prev]
            if pw < cw - 1e-12 or (abs(pw - cw) <= 1e-12 and (ps > cs or (ps == cs and pid > cid))):
                m_order[b + 1] = prev
                b -= 1
            else:
                break
        m_order[b + 1] = cur

    gear_short = np.empty((m0, n_j), dtype=np.float64)
    gear_oid = np.empty(m0, dtype=np.int32)
    gear_st = np.empty((m0, 5), dtype=np.int32)
    for s in range(6):
        for pos in range(starts[s], starts[s + 1]):
            it = order[pos]
            gear_oid[pos], gear_st[pos] = orig_ids[it], items[it, :5]
            for j in range(n_j):
                d_v = gear_max[s, j] - worth[it, j]
                gear_short[pos, j] = d_v if d_v > 0.0 else 0.0

    mini_w = np.empty((n_mini, n_j), dtype=np.float64)
    mini_sig = np.empty(n_mini, dtype=np.int32)
    mini_oid = np.empty(n_mini, dtype=np.int32)
    mini_st = np.empty((n_mini, 5), dtype=np.int32)
    for k in range(n_mini):
        it = order[m0 + k]
        mini_oid[k], mini_sig[k] = orig_ids[it], mini_sigs[orig_ids[it]]
        mini_st[k], mini_w[k] = items[it, :5], worth[it]

    suf1 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    suf2 = np.full((n_mini + 1, n_j), -1.0e18, dtype=np.float64)
    for j in range(n_j):
        b1 = b2 = -1.0e18
        for k in range(n_mini - 1, -1, -1):
            v = mini_w[k, j]
            if v > b1:
                b2, b1 = b1, v
            elif v > b2:
                b2 = v
            suf1[k, j], suf2[k, j] = b1, b1 + b2

    suf_min = np.zeros((7, 5), dtype=np.int32)
    suffix_ff = _suffix_ff(starts, gear_st, mini_st, min_ft, mini_first)
    msuf1 = np.empty((n_mini + 1, 5), dtype=np.int32)
    msuf2 = np.empty((n_mini + 1, 5), dtype=np.int32)
    for d in range(5):
        a = b = c = 1 << 30
        for k in range(n_mini - 1, -1, -1):
            v = mini_st[k, d]
            if v < a:
                c, b, a = b, a, v
            elif v < b:
                c, b = b, v
            elif v < c:
                c = v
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
        (gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid),
        (gear_st, mini_st, suf_min, suffix_ff, msuf1, msuf2),
    )


@jit(inline="always")
def _pen5(pos_prices, j, ov):
    return (
        pos_prices[j, 0] * ov[0]
        + pos_prices[j, 1] * ov[1]
        + pos_prices[j, 2] * ov[2]
        + pos_prices[j, 3] * ov[3]
        + pos_prices[j, 4] * ov[4]
    )


@jit(nopython=True, cache=True)
def _timing_grid(cells):
    """Invert live timing cells once, preserving each cell's own pre-gem floors and joint budget."""
    gain = STAT_GEM_GAIN_FEVER
    size = MAX_STAT + gain + 1
    grid = np.full((size, size, 5), GEM_BUDGET + MAX_STAT + 1, dtype=np.int16)
    for ft, ff, pre_ft, pre_ff, cm0, fm0, cm1, fm1 in cells:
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
def _subbox_ok(f_st, leaf_sh, pos_prices, primary, sub_lim, sub_cp, sub_mn, sub_pmn, hard_ftff):
    n_sub, n_j = sub_lim.shape[0], leaf_sh.shape[0]
    if n_sub == 0:
        return True
    f0, f1, f2, f3, f4 = f_st[0], f_st[1], f_st[2], f_st[3], f_st[4]
    pp0, pp1, pp2, pp3, pp4 = (
        pos_prices[primary, 0], pos_prices[primary, 1], pos_prices[primary, 2],
        pos_prices[primary, 3], pos_prices[primary, 4],
    )
    leaf_p = leaf_sh[primary]
    for sb in range(n_sub):
        if f3 < sub_pmn[sb, 0] or f4 < sub_pmn[sb, 1]:
            continue
        if (sub_cp[sb, 1] < MAX_STAT and f1 > sub_cp[sb, 1]) or (sub_cp[sb, 2] < MAX_STAT and f2 > sub_cp[sb, 2]):
            continue
        if hard_ftff and ((sub_cp[sb, 3] < MAX_STAT and f3 > sub_cp[sb, 3]) or (sub_cp[sb, 4] < MAX_STAT and f4 > sub_cp[sb, 4])):
            continue
        need = 0
        if f1 < sub_mn[sb, 0]:
            need += (sub_mn[sb, 0] - f1 + STAT_GEM_GAIN_NORMAL - 1) // STAT_GEM_GAIN_NORMAL
        if f2 < sub_mn[sb, 1]:
            need += (sub_mn[sb, 1] - f2 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if f3 < sub_mn[sb, 2]:
            need += (sub_mn[sb, 2] - f3 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if f4 < sub_mn[sb, 3]:
            need += (sub_mn[sb, 3] - f4 + STAT_GEM_GAIN_FEVER - 1) // STAT_GEM_GAIN_FEVER
        if need > GEM_BUDGET:
            continue
        o0 = float(f0 - sub_cp[sb, 0]) if f0 > sub_cp[sb, 0] else 0.0
        o1 = float(f1 - sub_cp[sb, 1]) if f1 > sub_cp[sb, 1] else 0.0
        o2 = float(f2 - sub_cp[sb, 2]) if f2 > sub_cp[sb, 2] else 0.0
        o3 = float(f3 - sub_cp[sb, 3]) if f3 > sub_cp[sb, 3] else 0.0
        o4 = float(f4 - sub_cp[sb, 4]) if f4 > sub_cp[sb, 4] else 0.0
        if leaf_p + pp0 * o0 + pp1 * o1 + pp2 * o2 + pp3 * o3 + pp4 * o4 > sub_lim[sb, primary]:
            continue
        ok = True
        for j in range(n_j):
            if j == primary:
                continue
            if (
                leaf_sh[j]
                + pos_prices[j, 0] * o0
                + pos_prices[j, 1] * o1
                + pos_prices[j, 2] * o2
                + pos_prices[j, 3] * o3
                + pos_prices[j, 4] * o4
                > sub_lim[sb, j]
            ):
                ok = False
                break
        if ok:
            return True
    return False


def _init_dfs_state(fixed5: np.ndarray, n_j: int) -> tuple:
    stats = np.zeros((10, 5), dtype=np.int32)
    stats[0] = fixed5
    return (
        np.zeros(1, dtype=np.int64), np.zeros(9, dtype=np.int64), np.zeros(9, dtype=np.int64),
        np.zeros((10, n_j), dtype=np.float64), stats,
    )


@jit(inline="always")
def _sorted_minis(a, b, c):
    if b < a:
        a, b = b, a
    if c < b:
        b, c = c, b
    return min(a, b), max(a, b), c


@jit(nopython=True, cache=True)
def _dfs_piece_chunk(starts, tables, stat_tables, piece_ctx, sub_ctx, state, out_genomes, probe_left):
    """Visit minis once per FG piece, before the six gear slots. Base retains gear-first order."""
    gear_short, gear_oid, mini_w, mini_top3, suf1, suf2, mini_sig, mini_oid = tables
    gear_st, mini_st, suf_min, suffix_ff, msuf1, msuf2 = stat_tables
    prices, slacks, caps, pre, primary, is_fg, timing = piece_ctx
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

        ok = True
        for d in range(5):
            stats[nd, d] = stats[depth, d] + item[d]
            excess = stats[nd, d] + remaining[d] - caps[d]
            if excess > 0 and caps[d] < MAX_STAT and (d == 1 or d == 2 or (is_fg and d >= 3)):
                ok = False
                break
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
            if value + _pen5(prices, j, ov) > lim[j]:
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
        if not _subbox_ok(stats[9], used[9], prices, primary, sub_lim, sub_cp, sub_mn, sub_pmn, is_fg):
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


# --- 2. Shared Helpers: Cutting Planes, Region Splitting, Capless Streaming ----------------------------------


# Only one future per walk. The reader never mutates the DFS state or the other buffer.
_prefetch = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dfs")


def _walk_pieces(
    space: tuple, identities: tuple[np.ndarray, np.ndarray], tot_prices: np.ndarray,
    vor_pieces: tuple, is_fg: bool, chunk_size: int, on_chunk: Callable[[np.ndarray], float] | None = None,
    *, raw_limit: int | None = None,
) -> tuple[np.ndarray, bool]:
    """Return unconsumed rows and whether the search finished. A consumer drains every completed chunk."""
    orig_ids, mini_sig = identities
    written = 0
    v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing = vor_pieces
    items6, starts, _gems6, fixed6 = space
    fixed5 = fixed6[:5].astype(np.int32)
    buf = np.empty((chunk_size, 9), dtype=np.int32)
    probe_left = np.array([raw_limit] if raw_limit is not None else [], dtype=np.int64)
    spare = None
    slack_drop = 0.0
    bounds = None
    pos_prices = np.ascontiguousarray(np.maximum(tot_prices, 0.0), dtype=np.float64)
    order = list(range(len(v_sl)))
    if is_fg and on_chunk is not None:
        # Give unexplored pieces a chance to tighten the floor before revisiting the largest gap.
        order.append(order.pop(int(np.argmax(np.diag(v_sl)))))
    for m in order:
        if v_sl[m, m] - slack_drop <= -1.0e17:
            continue
        b0, b1 = m * _SUB_BINS, (m + 1) * _SUB_BINS
        act_b = np.flatnonzero(b_sl[b0:b1, m] > -1.0e17)
        if act_b.size == 0:
            continue
        if bounds is None:
            bounds = _piece_bounds(items6, starts, tot_prices)
        m_sl = v_sl[m] - slack_drop
        prepared = _prep_piece_tables(items6, starts, orig_ids, mini_sig, bounds, m, m_sl, (v_pmn[m, 0], is_fg))
        if prepared is None:
            continue
        compact, tables, stat_tables = prepared
        state = _init_dfs_state(fixed5, tot_prices.shape[0])
        m_bsl = b_sl[b0 + act_b] - slack_drop
        m_bcp, m_bmn, m_bpm = b_cp[b0 + act_b], b_mn[b0 + act_b], b_pmn[b0 + act_b]
        def advance(out, slacks, sub_slacks):
            return _dfs_piece_chunk(
                compact, tables, stat_tables,
                (pos_prices, slacks, v_cp[m], v_pmn[m], m, is_fg, timing),
                (sub_slacks, m_bcp, m_bmn, m_bpm), state, out, probe_left,
            )

        pending = None
        while True:
            if pending is None:
                w, done = advance(buf[written:], m_sl, m_bsl)
            else:
                w, done = pending.result()
                pending = None
            written += w
            if on_chunk is None:
                if done:
                    break
                return buf[:written], False
            # Batch small remainders after the first improvement, but apply bulk scores before the next piece.
            if written and (written == chunk_size or (is_fg and (slack_drop == 0.0 or written >= _FG_SEED_CHUNK))):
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
