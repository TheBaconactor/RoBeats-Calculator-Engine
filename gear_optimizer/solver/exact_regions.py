"""Pincer region tightening, subdivision and streaming."""

from __future__ import annotations

from collections.abc import Callable
from math import comb

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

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
)
from .exact_cuts import _add_pincer_cuts, active_cuts
from .exact_dfs import _timing_grid, _walk_pieces
from .exact_dual import (
    _eval_10p_caps_batch,
    _reduce_dual_space,
)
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
    min_s, max_s = fixed6[:5].copy(), fixed6[:5].copy()
    for s in range(6):
        sp = k_items[k_starts[s] : k_starts[s + 1], :5]
        min_s += sp.min(axis=0)
        max_s += sp.max(axis=0)
    ms = np.partition(k_items[k_starts[6] :, :5], (2, -3), axis=0)
    min_s += ms[0] + ms[1] + ms[2]
    max_s += ms[-1] + ms[-2] + ms[-3]
    gains = np.array([STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_FEVER], dtype=np.int64)
    space = (k_items, k_starts, gems6, fixed6)
    return DualState(
        space, k_orig, _reduce_dual_space(space, k_orig, signed=True), dual.gear_rank, dual.mini_sig,
        np.clip(min_s, 0, MAX_STAT), np.clip(max_s + GEM_BUDGET * gains, 0, MAX_STAT),
        int(max_s[0]), dual.init_values, dual.init_prices,
    )





@jit(nopython=True, cache=True)
def _pincer_frontier(eff, great, mm, combo, fever, box, threshold, cost):
    """Compact same-cell proof surfaces only. Exact scoring keeps every pattern and its tie order."""
    bounds = combo[box[0]], combo[box[1]], fever[box[2]], fever[box[3]]
    keep = np.empty(len(mm), dtype=np.int64)
    n = 0
    for i in range(len(mm)):
        covered = False
        while n:
            k = keep[n - 1]
            if mm[k, 0] != mm[i, 0] or mm[k, 2] != mm[i, 2]:
                break
            covered = _covers_shape(eff, great, k, i, bounds, threshold, cost)
            if covered or not _covers_shape(eff, great, i, k, bounds, threshold, cost):
                break
            n -= 1
        if not covered:
            keep[n] = i
            n += 1
    return keep[:n]


@jit(inline="always")
def _shape_gap(shape, u, v, c, f):
    a, b = shape[u], shape[v]
    if a[0] == b[0] and a[1] == b[1] and a[2] == b[2] and a[3] == b[3]:
        return 0.0
    x = (a[0] * c + a[2]) * f + a[1] * c + a[3]
    y = (b[0] * c + b[2]) * f + b[1] * c + b[3]
    return x - y - 1.e-6 * (abs(x) + abs(y))


@jit(inline="always")
def _covers_shape(eff, great, u, v, bounds, threshold, cost):
    # Relax the required power using the extractor's padded peak and zero Great cost.
    # B Δeff - cost Δgreat is bilinear at this floor. A nonnegative slope keeps it
    # nonnegative at higher B, even as child prices range from zero to cost.
    c0, c1, f0, f1 = bounds
    a = eff[v]
    peak = (a[0] * c1 + a[2]) * f1 + a[1] * c1 + a[3]
    lo = max(0.0, (threshold - 2.0) / max(1.0, peak * 1.00002) - 0.1)
    for c in (c0, c1):
        for f in (f0, f1):
            gain = _shape_gap(eff, u, v, c, f)
            if gain < 0.0 or lo * gain + cost * _shape_gap(great, v, u, c, f) < 0.0:
                return False
    return True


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
    chunk_size: int, threshold: Callable[[], float], evaluate: Callable[[np.ndarray], None], max_phi: float
) -> None:
    """Reduce remaining slack only by the rise above the active slab and board floor."""
    def score_chunk(rows: np.ndarray) -> float:
        before = threshold()
        evaluate(rows)
        return (threshold() - before) / max_phi if max_phi > 0.0 else 0.0

    _walk_pieces(*pieces, chunk_size, score_chunk)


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
        dual.space, (dual.orig_ids, dual.mini_sig), prices, pieces, True, _FG_SEED_CHUNK,
        raw_limit=None if wide else _FG_SEED_CHUNK,
    )
    # An overflowing band is biased toward the first pieces. Split it instead of scoring a partial sample.
    return rows if done or not wide else rows[:0]


def _pool_cardinality(slot_count: np.ndarray) -> int:
    n = 1
    for s in range(6):
        c = int(slot_count[s])
        if c > 1:
            n *= c
    m = int(slot_count[6])
    return n * comb(m, 3)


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
    best[0, min(MAX_STAT, max(0, fixed[3])), min(MAX_STAT, max(0, fixed[4]))] = 0.0
    for slot in range(7):
        for i in range(starts[slot], starts[slot + 1]):
            row = items[i]
            value = row[5] + prices[0] * row[0] + prices[1] * row[1] + prices[2] * row[2]
            # Descending pick counts prevent a mini from being taken twice.
            for depth in range(8 if slot == 6 else slot, slot - 1, -1):
                for ft in range(n):
                    for ff in range(n):
                        if best[depth, ft, ff] == -np.inf:
                            continue
                        t = min(MAX_STAT, max(0, ft + row[3]))
                        f = min(MAX_STAT, max(0, ff + row[4]))
                        score = best[depth, ft, ff] + value
                        if score > best[depth + 1, t, f]:
                            best[depth + 1, t, f] = score
                            for k in range(depth):
                                picks[depth + 1, t, f, k] = picks[depth, ft, ff, k]
                            picks[depth + 1, t, f, depth] = ids[i]
    return picks[9].reshape(n * n, 9)[np.isfinite(best[9].ravel())]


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


def _pick_violated_split(
    dual: DualState,
    tot_p: np.ndarray,
    cur_box: tuple[int, int, int, int],
    u_mm: np.ndarray,
    wpt: tuple[int, int, int],
) -> tuple[int, int] | None:
    """General integer-programming violated-item branching: find `(axis, mid)` (`axis` in 1=CM, 2=FM, 3=FT, 4=FF)
    where a dual-winning item `i` forces `min_stat_d(i) > target_d`, so splitting `coord <= mid` vs `coord > mid`
    provably eliminates `i` in the left child via `_filter_fg_dual` and removes the fake worst point from the right."""
    items6, starts, _, _ = dual.space
    others = _other_slot_minima(dual.space)
    worths = items6[:, 5].astype(np.float64) + items6[:, :5] @ tot_p
    win: list[tuple[int, int]] = []
    for s in range(6):
        s0, s1 = int(starts[s]), int(starts[s + 1])
        win.append((s, s0 + int(np.argmax(worths[s0:s1]))))
    m0, m1 = int(starts[6]), int(starts[7])
    top3 = np.argpartition(-worths[m0:m1], min(2, m1 - m0 - 1))[:3]
    for k in top3.tolist():
        win.append((6, m0 + k))

    bu, bcm, bfm = wpt
    t_vals = (bcm, bfm, int(u_mm[bu, 0]), int(u_mm[bu, 2]))
    lo_hi = (
        (cur_box[0], cur_box[1]),
        (cur_box[2], cur_box[3]),
        (int(u_mm[:, 0].min()), int(u_mm[:, 0].max())),
        (int(u_mm[:, 2].min()), int(u_mm[:, 2].max())),
    )
    best_score, best_split = 0.0, None
    for s, idx in win:
        req = others[s] + items6[idx, :5]
        item_gain = max(1.0, float(items6[idx, 5]))
        for d in range(1, 5):
            lo_d, hi_d = lo_hi[d - 1]
            t_d = t_vals[d - 1]
            sv = min(MAX_STAT, int(req[d]))
            if lo_d < sv <= hi_d and sv > t_d:
                sc = item_gain * float(sv - t_d)
                if sc > best_score:
                    best_score = sc
                    best_split = (d, sv - 1)
    return best_split


def _split_fg_children(
    sh_e: np.ndarray,
    sh_g: np.ndarray,
    u_mm: np.ndarray,
    cur_box: tuple[int, int, int, int],
    dual: DualState,
    tot_p: np.ndarray,
    wpt: tuple[int, int, int],
) -> tuple[tuple, tuple] | None:
    """Partition an FG region into two disjoint, exhaustive children (violated-item split first, else widest axis)."""
    vsplit = _pick_violated_split(dual, tot_p, cur_box, u_mm, wpt)
    if vsplit is None:
        ft, ff = u_mm[:, 0], u_mm[:, 2]
        spans = (int(np.ptp(ft)), int(np.ptp(ff)), cur_box[1] - cur_box[0], cur_box[3] - cur_box[2])
        if max(spans) < 4:
            return None
        widest = spans.index(max(spans))
        axis = (3, 4, 1, 2)[widest]
        mid = (int(ft.min()), int(ff.min()), cur_box[0], cur_box[2])[widest] + spans[widest] // 2
    else:
        axis, mid = vsplit
    if axis >= 3:
        left = u_mm[:, 2 * (axis - 3)] <= mid
        return (sh_e[left], sh_g[left], u_mm[left], cur_box), (sh_e[~left], sh_g[~left], u_mm[~left], cur_box)
    lo_cm, hi_cm, lo_fm, hi_fm = cur_box
    if axis == 1:
        return (sh_e, sh_g, u_mm, (lo_cm, mid, lo_fm, hi_fm)), (sh_e, sh_g, u_mm, (mid + 1, hi_cm, lo_fm, hi_fm))
    return (sh_e, sh_g, u_mm, (lo_cm, hi_cm, lo_fm, mid)), (sh_e, sh_g, u_mm, (lo_cm, hi_cm, mid + 1, hi_fm))


def _cut_stride(box: tuple[int, int, int, int], n_u: int) -> int:
    width = min(box[1] - box[0], box[3] - box[2])
    if width >= 128 or (width >= 64 and n_u > 16384):
        return 8
    if width >= 24:
        return 4
    return 2 if width >= 8 else 1


def _inherit_pincer_cuts(
    base_n: int,
    pincer: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    v_sl: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Keep the base vertices plus up to 12 active learned parent cuts so split children do not restart from scratch."""
    lams, mus, ve, vf = pincer
    n_j = lams.shape[0]
    if n_j <= base_n:
        return pincer
    act = active_cuts(v_sl, base_n)
    pick = act[:12] if act.size else np.arange(max(base_n, n_j - 8), n_j)
    keep = np.concatenate((np.arange(base_n), pick))
    return lams[keep], mus[keep], ve[keep], vf[keep]


def _probe_stride(box: tuple[int, int, int, int]) -> int:
    return 2 if (box[1] - box[0] >= 4 and box[3] - box[2] >= 4) else 1


def _solve_fg_region(
    region: tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]],
    dual: DualState,
    base_pincer: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    curves: StatCurves,
    pp_box: tuple[int, int],
    ops: tuple[Callable, Callable[[], float], Callable[[np.ndarray], None]],
    stream_chunk: int,
    depth: int,
    *,
    surface_id: int = 0,
) -> None:
    """Partition the root or reprice the feasible items of a child before scanning."""
    sh_e, sh_g, u_mm, box = region
    if depth == 0:
        fits = _best_mini_cells(dual.space, u_mm, base_pincer[0][0])
        if 0 < fits.sum() < len(fits) / 2:
            for side in (fits, ~fits):
                child = sh_e[side], sh_g[side], u_mm[side], box
                _solve_fg_region(child, dual, base_pincer, curves, pp_box, ops, stream_chunk, 1, surface_id=0)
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
    _search_fg_region(region, dual, base_pincer, curves, pp_box, ops, stream_chunk, depth, surface_id=surface_id)


def _search_fg_region(
    region: tuple[np.ndarray, np.ndarray, np.ndarray, tuple[int, int, int, int]],
    dual: DualState,
    base_pincer: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    curves: StatCurves,
    pp_box: tuple[int, int],
    ops: tuple[Callable, Callable[[], float], Callable[[np.ndarray], None]],
    stream_chunk: int, depth: int,
    *,
    surface_id: int = 0,
) -> None:
    """Tighten one region, then split or exhaust its surviving pieces."""
    sh_e, sh_g, u_mm, cur_box = region
    run_pincer, current_tk, eval_fg_fresh = ops
    points = curves.f64["Perfect Points"]
    root_base_n = min(11, len(base_pincer[0]))
    d_bounds = ((2.0 / 3.0) * float(points[pp_box[0]]) - 150.0, int(dual.min_s[3]), int(dual.min_s[4]))
    lams, mus, ve, vf = base_pincer
    pending_wins: list[tuple[int, ...]] = []
    p_out: PincerScanResult | None = None
    bounds, last_stride = None, 0
    cur_sid = surface_id if surface_id else next_surface_id()
    gpu_spans_ready = False

    def scan(do_sub: bool, stride: int) -> PincerScanResult | None:
        nonlocal sh_e, sh_g, u_mm, cur_box, bounds, last_stride, cur_sid, gpu_spans_ready
        # Only consecutive cut scans extend the same dual on the same aligned grid.
        if do_sub or stride < 4:
            spans_mode = 0
            gpu_spans_ready = False
        elif not gpu_spans_ready or stride != last_stride:
            spans_mode = 1
        else:
            spans_mode = 2
        last_stride = stride
        next_sid = 0 if do_sub else next_surface_id()
        result = run_pincer(
            (sh_e, sh_g, u_mm), (lams, mus, ve, vf), cur_box,
            (do_sub, True, stride, do_sub and stride == 1), d_bounds,
            (cur_sid, next_sid, spans_mode),
        )
        narrower, alive = result.box, result.alive
        assert alive is not None
        if narrower[0] > narrower[1] or not np.any(alive):
            return None
        gpu_spans_ready = spans_mode != 0
        cur_box = narrower
        bounds = _pincer_pieces(result) if do_sub else None
        if not np.all(alive):
            _remap_wpt(result.witnesses, alive)
            sh_e, sh_g, u_mm = sh_e[alive], sh_g[alive], u_mm[alive]
            cur_sid = next_sid if next_sid else next_surface_id()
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
            _stream_fg_pieces(pieces, stream_chunk, current_tk, eval_fg_fresh, _max_phi(sh_e, cur_box, curves))
            return True
        capacity = min(stream_chunk, _PROBE_CHUNK if last_stride > 1 else _FG_STREAM_CHUNK)
        rows, done = _walk_pieces(*pieces, capacity, raw_limit=capacity)
        if done and len(rows):
            eval_fg_fresh(rows)
        return done

    for restart in range(3):
        init_sub = len(sh_e) <= 2048 and (cur_box[1] - cur_box[0] + 1) * (cur_box[3] - cur_box[2] + 1) <= 3500
        st0 = _probe_stride(cur_box) if init_sub else _cut_stride(cur_box, len(sh_e))
        if restart == 0 and d_bounds[0] >= 0:
            max_cost = (2.0 / 3.0) * float(points[pp_box[1]]) - 150.0
            keep = _pincer_frontier(sh_e, sh_g, u_mm, curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"], cur_box, current_tk(), max_cost)
            if len(keep) < len(sh_e):
                sh_e, sh_g, u_mm = sh_e[keep], sh_g[keep], u_mm[keep]
                cur_sid = next_surface_id()
        gpu_spans_ready = False
        p_out = scan(init_sub, st0)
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
                probed_nj = lams.shape[0]
                if lams.shape[0] >= _MAX_VERTICES:
                    break
            if max_sl <= _WIDE_SLACK and max_sl >= last_slack and last_stride > 1:
                flush_wins()
                if traverse(True):
                    return
                break
            lams, mus, ve, vf, dual_wins, added = _add_pincer_cuts(
                dual.signed.space, dual.signed.orig_ids, curves, pp_box, u_mm,
                (lams, mus, ve, vf), p_out.cut_inputs, (8, dual.max_pre_pp, cut_keys),
            )
            pending_wins.extend(dual_wins)
            if dual_wins and (len(pending_wins) >= 16 or current_tk() <= 0.0):
                flush_wins()
            if added == 0:
                flush_wins()
                if max_sl <= _WIDE_SLACK and traverse(True):
                    return
                break
            p_out = scan(False, _cut_stride(cur_box, len(sh_e)))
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
        break

    if depth < _MAX_SPLIT_DEPTH:
        assert p_out is not None
        if last_stride > 1 and np.diag(p_out.slacks).max() <= -1.0e17:
            p_out = scan(False, 1)
            if p_out is None:
                return
        wm = int(np.argmax(np.diag(p_out.slacks)))
        surface, cm, fm = p_out.witnesses[wm].tolist()
        children = _split_fg_children(sh_e, sh_g, u_mm, cur_box, dual, lams[wm] + mus[wm], (surface, cm, fm))
        if children is not None:
            # Give the higher combo multiplier the first chance to raise the initial board floor.
            if depth == 0 and children[0][3][0] < children[1][3][0]:
                children = children[::-1]
            child_pincer = _inherit_pincer_cuts(root_base_n, (lams, mus, ve, vf), p_out.slacks)
            for idx, child in enumerate(children):
                child_sid = cur_sid if (idx == 0 and child[0] is sh_e) else 0
                _solve_fg_region(
                    child, dual, child_pincer, curves, pp_box, ops, stream_chunk, depth + 1, surface_id=child_sid,
                )
            return

    traverse(True, stream=True)
