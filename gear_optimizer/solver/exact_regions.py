"""Pincer region tightening, subdivision and streaming."""

from __future__ import annotations

from collections.abc import Callable
from math import comb

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import MAX_STAT

from .exact_base import _max_phi
from .exact_bnb import (
    _FG_SEED_CHUNK,
    _FG_STREAM_CHUNK,
    _MAX_SPLIT_DEPTH,
    _MAX_VERTICES,
    _NO_TIMING,
    _PROBE_CHUNK,
    _SUB_BINS,
    _WIDE_SLACK,
    DualState,
    great_cost,
)
from .exact_cuts import _add_pincer_cuts, active_cuts
from .exact_dfs import _timing_grid, _walk_pieces
from .exact_dual import _eval_10p_caps_batch, _reduce_dual_space, stat_bounds
from .gem_search import _shape_value
from .projection import EMPTY, ProjectionGate
from .search_contracts import PincerScanResult, next_surface_id


def _filter_fg_dual(dual: DualState, u_mm: np.ndarray, box: tuple[int, int, int, int]) -> DualState | None:
    """Drop items that cannot reach ANY surviving exact FG `(ft, ff)` cell in `u_mm` or `box` (e.g. `stat=999` items when `(160,160)` has `FG == Base`)."""
    if u_mm.shape[0] == 0:
        return None
    items6, starts, gems6, fixed6 = dual.space
    _lo_cm, hi_cm, _lo_fm, hi_fm = box
    neg_inf = -(1 << 30)
    max_ff_at = np.full(MAX_STAT + 1, neg_inf, dtype=np.int64)
    fts, ffs = u_mm[:, 0], u_mm[:, 2]
    eff_ff = np.where(ffs >= MAX_STAT, 1 << 30, ffs).astype(np.int64)
    np.maximum.at(max_ff_at, np.minimum(fts, MAX_STAT), eff_ff)
    np.maximum.accumulate(max_ff_at[::-1], out=max_ff_at[::-1])
    sub = items6[:, :5] + np.repeat(_other_slot_minima(dual.space), np.diff(starts), axis=0)
    keep_mask = sub[:, 4] <= max_ff_at[np.clip(sub[:, 3], 0, MAX_STAT)]
    if hi_cm < MAX_STAT:
        keep_mask &= sub[:, 1] <= hi_cm
    if hi_fm < MAX_STAT:
        keep_mask &= sub[:, 2] <= hi_fm
    if keep_mask.all():
        return dual
    counts = np.add.reduceat(keep_mask, starts[:7])
    if counts[6] < 3 or not counts[:6].all():
        return None
    k_items = items6[keep_mask]
    k_orig = dual.orig_ids[keep_mask]
    k_starts = np.r_[0, counts.cumsum()]
    space = k_items, k_starts, gems6, fixed6
    return DualState(space, k_orig, _reduce_dual_space(space, k_orig, signed=True), dual.gear_rank, dual.mini_sig,
                     *stat_bounds(space), dual.init_values, dual.init_prices)


@jit(inline="always")
def _corner_covers(eu, gu, ev, gv, lo_v, cost):
    for j in range(4):
        de = eu[j] - ev[j]
        if de != 0.0:
            de -= 1.0e-6 * (abs(eu[j]) + abs(ev[j]))
        if de < 0.0:
            return False
        dg = gv[j] - gu[j]
        if dg != 0.0:
            dg -= 1.0e-6 * (abs(gv[j]) + abs(gu[j]))
        if lo_v * de + cost * dg < 0.0:
            return False
    return True


@jit(nopython=True, cache=True)
def _pincer_frontier(eff, great, mm, combo, fever, box, threshold, cost):
    """Compact same-cell proof surfaces in O(N) using an L1-resident 16-surface window.

    Checks the stack top first (O(1) fast path) and eliminates non-adjacent dominated surfaces
    within the cell without allocating O(N) scratch buffers.
    """
    c0, c1, f0, f1 = combo[box[0]], combo[box[1]], fever[box[2]], fever[box[3]]
    n_mm = len(mm)
    keep = np.empty(n_mm, dtype=np.int64)
    # 16-entry L1-resident window of precomputed 4-corner (eff, great) values for the active cell.
    win_e = np.empty((16, 4), dtype=np.float64)
    win_g = np.empty((16, 4), dtype=np.float64)
    win_lo = np.empty(16, dtype=np.float64)
    cur_e = np.empty(4, dtype=np.float64)
    cur_g = np.empty(4, dtype=np.float64)
    n = 0
    wlen = 0
    cell_ft = -1
    cell_ff = -1
    for i in range(n_mm):
        ft_i, ff_i = mm[i, 0], mm[i, 2]
        if ft_i != cell_ft or ff_i != cell_ff:
            cell_ft, cell_ff = ft_i, ff_i
            wlen = 0
        ei, gi = eff[i], great[i]
        cur_e[0] = _shape_value(ei, c0, f0)
        cur_e[1] = _shape_value(ei, c0, f1)
        cur_e[2] = _shape_value(ei, c1, f0)
        cur_e[3] = _shape_value(ei, c1, f1)
        cur_g[0] = _shape_value(gi, c0, f0)
        cur_g[1] = _shape_value(gi, c0, f1)
        cur_g[2] = _shape_value(gi, c1, f0)
        cur_g[3] = _shape_value(gi, c1, f1)
        lo_i = max(0.0, (threshold - 2.0) / max(1.0, cur_e[3] * 1.00002) - 0.1)
        # Fast path: check stack top first (eliminates most dominated surfaces in 1 comparison).
        if wlen > 0:
            top = wlen - 1
            if win_e[top, 3] >= cur_e[3] - 1.0e-6 * (abs(win_e[top, 3]) + abs(cur_e[3])):
                if _corner_covers(win_e[top], win_g[top], cur_e, cur_g, lo_i, cost):
                    continue
        covered = False
        base = n - wlen
        out_w = 0
        for p in range(wlen):
            if not covered and win_e[p, 3] >= cur_e[3] - 1.0e-6 * (abs(win_e[p, 3]) + abs(cur_e[3])):
                if _corner_covers(win_e[p], win_g[p], cur_e, cur_g, lo_i, cost):
                    covered = True
            keep_p = covered
            if not keep_p:
                if cur_e[3] < win_e[p, 3] - 1.0e-6 * (abs(cur_e[3]) + abs(win_e[p, 3])):
                    keep_p = True
                else:
                    keep_p = not _corner_covers(cur_e, cur_g, win_e[p], win_g[p], win_lo[p], cost)
            if keep_p:
                if out_w != p:
                    keep[base + out_w] = keep[base + p]
                    win_e[out_w] = win_e[p]
                    win_g[out_w] = win_g[p]
                    win_lo[out_w] = win_lo[p]
                out_w += 1
        n = base + out_w
        wlen = out_w
        if not covered:
            keep[n] = i
            n += 1
            if wlen == 16:
                for p in range(15):
                    win_e[p] = win_e[p + 1]
                    win_g[p] = win_g[p + 1]
                    win_lo[p] = win_lo[p + 1]
                wlen = 15
            win_e[wlen] = cur_e
            win_g[wlen] = cur_g
            win_lo[wlen] = lo_i
            wlen += 1
    return keep[:n]


def _remap_wpt(v_wpt: np.ndarray, alive: np.ndarray) -> None:
    """Remap active worst-point surface indices in-place after boolean compaction `arr = arr[alive]`."""
    old_to_new = np.cumsum(alive, dtype=np.int32) - 1
    in_bounds = (v_wpt[:, 0] >= 0) & (v_wpt[:, 0] < alive.shape[0])
    v_wpt[in_bounds, 0] = old_to_new[v_wpt[in_bounds, 0]]


def _pincer_pieces(vor_out: PincerScanResult) -> tuple:
    # The grid is valid only for cells from this scan and its score floor.
    assert vor_out.subboxes is not None
    b_sl, b_cp, b_mn, b_pmn, cells = vor_out.subboxes
    timing = _timing_grid(cells) if len(cells) else _NO_TIMING
    return vor_out.slacks, vor_out.limits, vor_out.minima, b_sl, b_cp, b_mn, b_pmn, timing


def _stream_fg_pieces(
    pieces: tuple[tuple, tuple[np.ndarray, np.ndarray], np.ndarray, tuple, bool],
    chunk_size: int, threshold: Callable[[], float], evaluate: Callable[[np.ndarray], None], max_phi: float,
    gate: ProjectionGate = EMPTY, rebuild_gate: Callable[[], ProjectionGate] | None = None,
) -> None:
    """Reduce remaining slack only by the rise above the active slab and board floor."""
    def score_chunk(rows: np.ndarray) -> float:
        before = threshold()
        evaluate(rows)
        return (threshold() - before) / max_phi if max_phi > 0.0 else 0.0

    _walk_pieces(pieces, chunk_size, score_chunk, gate=gate, rebuild_gate=rebuild_gate)


def _fg_dual_seed_chunk(dual: DualState, prices: np.ndarray, bounds: tuple) -> np.ndarray:
    """Try promising leaves first. These private bounds never certify a region or change its proof."""
    v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing = bounds
    diag = np.diag(v_sl)
    best = int(np.argmax(diag))
    wide = diag[best] > _WIDE_SLACK
    if wide:
        # Search the top third of the remaining slack across all pieces.
        drop = diag[best] * (2.0 / 3.0)
        v_sl, b_sl = v_sl - drop, b_sl - drop
    else:
        v_sl = v_sl.copy()
        v_sl[np.arange(len(diag)) != best] = -1.0e18
    pieces = v_sl, v_cp, v_pmn, b_sl, b_cp, b_mn, b_pmn, timing
    # A wide band needs every live row before we can use it. Narrow seeds take a bounded prefix.
    rows, done = _walk_pieces(
        (dual.space, (dual.orig_ids, dual.mini_sig), prices, pieces, True), _FG_SEED_CHUNK,
        raw_limit=None if wide else _FG_SEED_CHUNK,
    )
    # An overflowing band is biased toward the first pieces. Split it instead of scoring a partial sample.
    return rows if done or not wide else rows[:0]


@jit(nopython=True, cache=True)
def timing_seeds(space, ids, prices):
    """Keep one high-value legal loadout per timing bucket for exact rescoring.

    Clipping intermediate sums can merge signed paths. Only seed diversity
    depends on these buckets, never feasibility or the proof floor.
    """
    items, starts, _, fixed = space
    n = MAX_STAT + 1
    best = np.full((10, n, n), -np.inf)
    picks = np.empty((10, n, n, 9), np.int32)
    # Each FT row ends just past its largest reachable FF. Gaps stay at -inf.
    stop = np.zeros((10, n), np.int32)
    t, f = min(MAX_STAT, max(0, fixed[3])), min(MAX_STAT, max(0, fixed[4]))
    stop[0, t] = f + 1
    best[0, t, f] = 0.0
    for slot in range(7):
        for i in range(starts[slot], starts[slot + 1]):
            row = items[i]
            value = row[5] + prices[0] * row[0] + prices[1] * row[1] + prices[2] * row[2]
            # Descending pick counts prevent a mini from being taken twice.
            for depth in range(8 if slot == 6 else slot, slot - 1, -1):
                for ft in range(n):
                    t = min(MAX_STAT, max(0, ft + row[3]))
                    for ff in range(stop[depth, ft]):
                        f = min(MAX_STAT, max(0, ff + row[4]))
                        score = best[depth, ft, ff] + value
                        if score > best[depth + 1, t, f]:
                            stop[depth + 1, t] = max(stop[depth + 1, t], f + 1)
                            best[depth + 1, t, f] = score
                            for k in range(depth):
                                picks[depth + 1, t, f, k] = picks[depth, ft, ff, k]
                            picks[depth + 1, t, f, depth] = ids[i]
    flat_best = best[9].ravel()
    live = np.flatnonzero(np.isfinite(flat_best))
    if not len(live):
        return np.empty((0, 9), np.int32)
    order = live[np.argsort(-flat_best[live])]
    flat_picks = picks[9].reshape(n * n, 9)
    out = np.empty((len(order), 9), np.int32)
    for k in range(len(order)):
        idx = order[k]
        for c in range(9):
            out[k, c] = flat_picks[idx, c]
    return out


def _other_slot_minima(space: tuple) -> np.ndarray:
    """Lower bounds on contributions from all picks other than one fixed item in each slot."""
    items, starts, _, fixed = space
    mins = np.minimum.reduceat(items[:, :5], starts[:7], axis=0)
    minis = np.partition(items[starts[6]:, :5], 2, axis=0)
    mins[6] = minis[:3].sum(axis=0)
    others = fixed[:5] + mins.sum(axis=0) - mins
    others[6] += minis[:2].sum(axis=0)
    return others


def _best_mini_cells(space: tuple, u_mm: np.ndarray, prices: np.ndarray) -> np.ndarray:
    """Isolate cells that can host the most valuable mini, so the rest can drop it before the first scan."""
    items, starts, _, _ = space
    minis = items[starts[6]:]
    best = minis[np.argmax(minis[:, 5] + minis[:, :5] @ prices)]
    ft, ff = np.minimum(MAX_STAT, best[3:5] + _other_slot_minima(space)[6, 3:5])
    return (u_mm[:, 0] >= ft) & (u_mm[:, 2] >= ff)


def _split_fg_children(region, dual, prices, witness):
    """Separate a dual winner from the endpoint it overshoots, or bisect the widest axis."""
    eff, great, mm, box = region
    items, starts, _, _ = dual.space
    other = _other_slot_minima(dual.space)
    worth = items[:, 5] + items[:, :5] @ prices
    picks = [a + np.argmax(worth[a:b]) for a, b in zip(starts[:6], starts[1:7], strict=True)]
    picks.extend(starts[6] + np.argpartition(-worth[starts[6]:], 2)[:3])
    u, cm, fm = witness
    target = cm, fm, mm[u, 0], mm[u, 2]
    ft, ff = mm[:, 0], mm[:, 2]
    lo, hi = (*box[::2], ft.min(), ff.min()), (*box[1::2], ft.max(), ff.max())
    best = 0
    for slot, i in enumerate(picks):
        need = items[i, 1:5] + other[min(slot, 6), 1:5]
        for d, value in enumerate(need):
            stat = min(MAX_STAT, int(value))
            gain = max(1, int(items[i, 5])) * (stat - int(target[d]))
            if lo[d] < stat <= hi[d] and gain > best:
                best, axis, mid = gain, d, stat - 1
    if not best:
        axis = max((2, 3, 0, 1), key=lambda d: hi[d] - lo[d])
        if hi[axis] - lo[axis] < 4:
            return None
        mid = (int(lo[axis]) + int(hi[axis])) // 2
    if axis >= 2:
        left = (ft, ff)[axis - 2] <= mid
        return tuple((eff[mask], great[mask], mm[mask], box) for mask in (left, ~left))
    lower, upper = list(box), list(box)
    lower[2 * axis + 1], upper[2 * axis] = mid, mid + 1
    return (eff, great, mm, tuple(lower)), (eff, great, mm, tuple(upper))


def _pool_exceeds(space: tuple, limit: int) -> bool:
    starts = space[1]
    total = comb(int(starts[7] - starts[6]), 3)
    if total > limit:
        return True
    for s in range(6):
        total *= max(1, int(starts[s + 1] - starts[s]))
        if total > limit:
            return True
    return False


def _split_boundary_children(region):
    """Peel a mixed clamped boundary (`== MAX_STAT`) on CM, FT, or FF away from the unsaturated interior
    so the interior child unlocks signed-price Pincer cuts and inverse FG projection (FM == MAX_STAT is
    handled natively by `projection.build`)."""
    eff, great, mm, box = region
    if box[0] < MAX_STAT <= box[1]:
        return (eff, great, mm, (box[0], MAX_STAT - 1, box[2], box[3])), (
            eff, great, mm, (MAX_STAT, box[1], box[2], box[3]),
        )
    for col in (0, 2):
        interior = mm[:, col] < MAX_STAT
        if interior.any() and not interior.all():
            return (eff[interior], great[interior], mm[interior], box), (
                eff[~interior], great[~interior], mm[~interior], box,
            )
    return None


def _cut_stride(box: tuple[int, int, int, int], n_u: int) -> int:
    width = min(box[1] - box[0], box[3] - box[2])
    if width >= 128 or (width >= 64 and n_u > 16384):
        return 8
    if width >= 24:
        return 4
    return 2 if width >= 8 else 1


def _inherit_pincer_cuts(
    base_n: int, pincer: tuple, slacks: np.ndarray,
) -> tuple:
    """Pass the strongest active cuts to each child."""
    n = len(slacks)
    if n <= base_n:
        return pincer
    active = active_cuts(slacks, base_n)
    extra = active[:12] if len(active) else np.arange(max(base_n, n - 8), n)
    keep = np.concatenate((np.arange(base_n), extra))
    return tuple(column[keep] for column in pincer)


def _probe_stride(box: tuple[int, int, int, int]) -> int:
    return 2 if (box[1] - box[0] >= 4 and box[3] - box[2] >= 4) else 1


def _solve_fg_region(region, dual, base_pincer, curves, ops, stream_chunk, depth, surface_id=0):
    """Partition the root, then reprice only the remaining gear of each child."""
    sh_e, sh_g, u_mm, box = region
    if depth == 0:
        fits = _best_mini_cells(dual.space, u_mm, base_pincer[0][0])
        if 0 < fits.sum() < len(fits) / 2:
            for side in (fits, ~fits):
                child = sh_e[side], sh_g[side], u_mm[side], box
                _solve_fg_region(child, dual, base_pincer, curves, ops, stream_chunk, 1)
            return
    else:
        filtered = _filter_fg_dual(dual, u_mm, box)
        if filtered is None:
            return
        if filtered is not dual:
            dual = filtered
            pp_box = (int(dual.min_s[0]), int(dual.max_s[0]))
            b_ve, b_vf = _eval_10p_caps_batch(dual.signed.space, curves.f64["Perfect Points"], pp_box, dual.max_pre_pp, *base_pincer[:2])
            base_pincer = (base_pincer[0], base_pincer[1], b_ve, b_vf)
    split = _search_fg_region(region, dual, base_pincer, curves, ops, stream_chunk, depth, surface_id)
    if split is None:
        return
    children, child_pincer, surfaces, sid = split
    # Give the higher combo multiplier the first chance to raise the initial board floor.
    if depth == 0 and children[0][3][0] < children[1][3][0]:
        children = children[::-1]
    for idx, child in enumerate(children):
        child_sid = sid if idx == 0 and child[0] is surfaces else 0
        _solve_fg_region(child, dual, child_pincer, curves, ops, stream_chunk, depth + 1, child_sid)


def _search_fg_region(region, dual, base_pincer, curves, ops, stream_chunk, depth, surface_id):
    """Tighten one region, then split or exhaust its surviving pieces."""
    sh_e, sh_g, u_mm, cur_box = region
    pp_box = int(dual.min_s[0]), int(dual.max_s[0])
    run_pincer, current_tk, eval_fg_fresh, project = ops
    points = curves.f64["Perfect Points"]
    root_base_n = min(11, len(base_pincer[0]))
    d_bounds = (great_cost(points[pp_box[0]]), int(dual.min_s[3]), int(dual.min_s[4]))
    lams, mus, ve, vf = base_pincer
    pending_wins: list[tuple[int, ...]] = []
    bounds, last_stride = None, 0
    cur_sid = surface_id or next_surface_id()

    def scan(do_sub: bool, stride: int) -> PincerScanResult | None:
        nonlocal sh_e, sh_g, u_mm, cur_box, bounds, last_stride, cur_sid, span_stride
        # Only consecutive cut scans extend the same dual on the same aligned grid.
        spans_mode = 0 if do_sub or stride < 4 else 1 + int(stride == span_stride)
        span_stride = stride if spans_mode else 0
        last_stride = stride
        next_sid = 0 if do_sub else next_surface_id()
        result = run_pincer(
            (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box,
            (do_sub, stride), d_bounds,
            (cur_sid, next_sid, spans_mode),
        )
        cur_box, alive = result.box, result.alive
        assert alive is not None
        if cur_box[0] > cur_box[1] or not np.any(alive):
            return None
        bounds = _pincer_pieces(result) if do_sub else None
        if not np.all(alive):
            _remap_wpt(result.witnesses, alive)
            sh_e, sh_g, u_mm = sh_e[alive], sh_g[alive], u_mm[alive]
            cur_sid = next_sid or next_surface_id()
        elif next_sid:
            cur_sid = next_sid
        return result

    def flush_wins() -> None:
        if pending_wins:
            eval_fg_fresh(np.asarray(pending_wins, dtype=np.int32))
            pending_wins.clear()

    def traverse(exact: bool, stream: bool = False) -> bool:
        nonlocal p_out
        if bounds is None or (exact and last_stride > 1):
            p_out = scan(True, 1 if exact else _probe_stride(cur_box))
            if p_out is None:
                return True
        assert bounds is not None
        pieces = dual.space, (dual.orig_ids, dual.mini_sig), lams + mus, bounds, True
        if stream:
            assert p_out is not None and p_out.subboxes is not None
            proj_region = sh_e, sh_g, u_mm, p_out.subboxes[-1]
            gate = project(proj_region, dual)
            rebuild = (lambda: project(proj_region, dual)) if gate[0].size else None
            _stream_fg_pieces(pieces, stream_chunk, current_tk, eval_fg_fresh, _max_phi(sh_e, cur_box, curves), gate, rebuild)
            return True
        # Without a projection gate, probing at high slack overflows raw_limit and discards every row.
        if float(np.diag(bounds[0]).max()) > 85.0 and current_tk() > 0.0:
            return False
        capacity = min(stream_chunk, _PROBE_CHUNK if last_stride > 1 else _FG_STREAM_CHUNK)
        rows, done = _walk_pieces(pieces, capacity, raw_limit=capacity)
        if done and len(rows):
            eval_fg_fresh(rows)
        return done

    for restart in range(3):
        area = (cur_box[1] - cur_box[0] + 1) * (cur_box[3] - cur_box[2] + 1)
        direct_exact = depth > 0 and len(sh_e) <= 32 and area <= 3500
        st0 = 1 if direct_exact else _cut_stride(cur_box, len(sh_e))
        if restart == 0 and d_bounds[0] >= 0:
            max_cost = great_cost(points[pp_box[1]])
            keep = _pincer_frontier(sh_e, sh_g, u_mm, curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"], cur_box, current_tk(), max_cost)
            if len(keep) < len(sh_e):
                sh_e, sh_g, u_mm = sh_e[keep], sh_g[keep], u_mm[keep]
                cur_sid = next_surface_id()
        span_stride = 0
        p_out = scan(st0 == 1, st0)
        if p_out is None:
            return
        cut_keys: set[tuple[int, ...]] = set()
        prev_max_sl, probed_nj = 1.0e18, 0

        while True:
            max_sl = float(np.diag(p_out.slacks).max())
            empty = max_sl <= -1.0e17
            if empty and last_stride == 1:
                return
            if max_sl > _WIDE_SLACK and max_sl > prev_max_sl * 0.99 and current_tk() > 0.0:
                flush_wins()
                if restart < 2 and last_stride > 1:
                    p_out = scan(True, 1)
                    if p_out is None:
                        return
                break
            last_slack, prev_max_sl = prev_max_sl, max_sl
            ready_probe = (
                empty or current_tk() <= 0.0 or lams.shape[0] >= _MAX_VERTICES
                or (max_sl <= 55.0 and (probed_nj == 0 or lams.shape[0] >= probed_nj + 6))
            )
            if ready_probe:
                flush_wins()
                if lams.shape[0] >= _MAX_VERTICES and max_sl > _WIDE_SLACK and depth < _MAX_SPLIT_DEPTH and current_tk() > 0.0:
                    break
                if traverse(empty or len(lams) >= _MAX_VERTICES):
                    return
                probed_nj = len(lams)
                if lams.shape[0] >= _MAX_VERTICES:
                    break
            if max_sl <= _WIDE_SLACK and max_sl >= last_slack and last_stride > 1:
                flush_wins()
                if traverse(True):
                    return
                break
            lams, mus, ve, vf, dual_wins, added = _add_pincer_cuts(
                dual, curves, pp_box, u_mm, (lams, mus, ve, vf), p_out, cut_keys,
            )
            pending_wins.extend(dual_wins)
            if dual_wins and (len(pending_wins) >= 16 or current_tk() <= 0.0):
                flush_wins()
            if added == 0:
                flush_wins()
                if max_sl <= _WIDE_SLACK and traverse(True):
                    return
                break
            next_st = min(last_stride, _cut_stride(cur_box, len(sh_e)))
            p_out = scan(direct_exact and next_st == 1, next_st)
            if p_out is None:
                return

        flush_wins()
        old_tk = current_tk()
        if restart < 2 and bounds is not None and last_stride == 1:
            seeds = _fg_dual_seed_chunk(dual, lams + mus, bounds)
            if len(seeds):
                eval_fg_fresh(seeds)
            if current_tk() > old_tk + 1.0:
                lams, mus, ve, vf = _inherit_pincer_cuts(root_base_n, (lams, mus, ve, vf), p_out.slacks)
                continue
            # A stalled seed leaves the exact timing proof valid. Exhaust small regions without further splits.
            if len(sh_e) <= _SUB_BINS and np.diag(p_out.slacks).max() <= _WIDE_SLACK:
                traverse(True, stream=True)
                return
            # Bridge Pincer's Lagrangian integrality gap: when a deep/narrow region stalls at high slack
            # with exact subboxes already computed, hand off directly to discrete-DP projection if a gate builds.
            if depth >= 1 and len(sh_e) <= 32 and p_out.subboxes is not None:
                proj_region = sh_e, sh_g, u_mm, p_out.subboxes[-1]
                gate = project(proj_region, dual)
                if gate[0].size:
                    pieces = dual.space, (dual.orig_ids, dual.mini_sig), lams + mus, bounds, True
                    _stream_fg_pieces(
                        pieces, stream_chunk, current_tk, eval_fg_fresh,
                        _max_phi(sh_e, cur_box, curves), gate, lambda: project(proj_region, dual),
                    )
                    return
        break

    if depth < _MAX_SPLIT_DEPTH:
        if last_stride > 1 and np.diag(p_out.slacks).max() <= -1.0e17:
            p_out = scan(False, 1)
            if p_out is None:
                return
        wm = int(np.argmax(np.diag(p_out.slacks)))
        children = _split_fg_children((sh_e, sh_g, u_mm, cur_box), dual, lams[wm] + mus[wm], p_out.witnesses[wm])
        if children is not None:
            child_pincer = _inherit_pincer_cuts(root_base_n, (lams, mus, ve, vf), p_out.slacks)
            return children, child_pincer, sh_e, cur_sid

    if depth < _MAX_SPLIT_DEPTH + 4 and _pool_exceeds(dual.space, max(stream_chunk, _FG_STREAM_CHUNK)):
        boundary = _split_boundary_children((sh_e, sh_g, u_mm, cur_box))
        if boundary is not None:
            child_pincer = _inherit_pincer_cuts(root_base_n, (lams, mus, ve, vf), p_out.slacks)
            return boundary, child_pincer, sh_e, cur_sid

    traverse(True, stream=True)
