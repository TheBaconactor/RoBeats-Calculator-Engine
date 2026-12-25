"""Tighten a Pincer region, certify its timing cells and exhaust the remaining candidates."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np

from gear_optimizer.core.jit_setup import jit
from gear_optimizer.rules import MAX_STAT

from .exact_base import _max_phi
from .exact_bnb import _SUB_BINS, _NO_TIMING, _SUB_SIDE, DualState, great_cost
from .exact_cuts import _add_pincer_cuts
from .exact_dfs import _timing_grid, _walk_pieces
from .exact_dual import _reduce_dual_space, stat_bounds
from .gem_search import _shape_value
from .projection import EMPTY
from .search_contracts import FG_MAX_BATCH, INACTIVE_SLACK, MAX_VORONOI_VERTICES, Box, PincerScanResult, next_surface_id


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
                     *stat_bounds(space), dual.init_values, dual.init_prices, dual.seed_pool)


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
    x, y = _shape_value(a, c, f), _shape_value(b, c, f)
    return x - y - 1.e-6 * (abs(x) + abs(y))


@jit(inline="always")
def _covers_shape(eff, great, u, v, bounds, threshold, cost):
    # Relax the required power using the extractor's padded peak and zero Great cost.
    # B Δeff - cost Δgreat is bilinear at this floor. A nonnegative slope keeps it
    # nonnegative at higher B, even as child prices range from zero to cost.
    c0, c1, f0, f1 = bounds
    peak = _shape_value(eff[v], c1, f1)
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
    chunk_size: int, threshold: Callable[[], float], evaluate: Callable[[np.ndarray], None], max_phi: float, gate: tuple = EMPTY,
) -> None:
    """Reduce remaining slack only by the rise above the active slab and board floor."""
    def score_chunk(rows: np.ndarray) -> float:
        before = threshold()
        evaluate(rows)
        return (threshold() - before) / max_phi if max_phi > 0.0 else 0.0

    _walk_pieces(pieces, chunk_size, score_chunk, gate=gate)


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


def _fever_bands(result: PincerScanResult) -> list[Box]:
    """Visit the most promising FM bin first. The other bins form a lower and an upper interval."""
    assert result.subboxes is not None
    slacks, caps, mins, _, _ = result.subboxes
    n = len(result.slacks)
    diag = np.diagonal(slacks.reshape(n, _SUB_BINS, n), axis1=0, axis2=2)
    bins, vertices = np.where(diag > INACTIVE_SLACK)
    fm = bins % _SUB_SIDE
    peak = fm[np.argmax(diag[bins, vertices])]
    groups = (fm == peak, fm < peak, fm > peak)
    areas = []
    for mask in groups:
        if mask.any():
            ids = vertices[mask] * _SUB_BINS + bins[mask]
            x0, y0 = mins[ids, :2].min(axis=0)
            x1, y1 = caps[ids, 1:3].max(axis=0)
            areas.append((int(x0), int(x1), int(y0), int(y1)))
    return areas if len(areas) > 1 else []


def _geom_stride(box: tuple[int, int, int, int], cap: int) -> int:
    """Monotonic power-of-2 stride in `1..min(cap, _SUB_SIDE)` keeping at least `_SUB_SIDE` tiles per side."""
    width = min(box[1] - box[0], box[3] - box[2])
    stride = 1
    while stride < cap and width >= 2 * _SUB_SIDE * stride:
        stride *= 2
    return stride


def _solve_fg_region(region, dual: DualState, pincer, curves, ops, stream_chunk: int, surface_id: int):
    """Coarse scans supply cuts. Only a unit scan supplies bounds for enumeration."""
    eff, great, mm, box = region
    scan, floor, score, project = ops
    points = curves.f64["Perfect Points"]
    pp_box = int(dual.min_s[0]), int(dual.max_s[0])
    bounds = great_cost(points[pp_box[0]]), int(dual.min_s[3]), int(dual.min_s[4])
    if bounds[0] >= 0:
        keep = _pincer_frontier(
            eff, great, mm, curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"],
            box, floor(), great_cost(points[pp_box[1]]),
        )
        if len(keep) < len(eff):
            eff, great, mm = eff[keep], great[keep], mm[keep]
            surface_id = next_surface_id()

    seen = set()
    stride, previous_stride, previous = _geom_stride(box, _SUB_SIDE), 0, np.inf
    while True:
        exact = stride == 1
        next_id = 0 if exact else next_surface_id()
        spans = 0 if exact else 1 + int(stride == previous_stride)
        result = scan((eff, great, mm), pincer, box, stride, bounds, (surface_id, next_id, spans))
        box, alive = result.box, result.alive
        assert alive is not None
        if box[0] > box[1] or not alive.any():
            return
        if not alive.all():
            if not exact:
                _remap_wpt(result.witnesses, alive)
            eff, great, mm = eff[alive], great[alive], mm[alive]
            surface_id = next_id or next_surface_id()
        elif next_id:
            surface_id = next_id
        if exact:
            break
        slack = np.diag(result.slacks).max()
        previous_stride = stride
        if slack >= previous or len(pincer[0]) == MAX_VORONOI_VERTICES:
            stride = 1
            continue
        previous = slack
        *pincer, winners, added = _add_pincer_cuts(dual, curves, pp_box, mm, pincer, result, seen)
        if winners:
            score(np.asarray(winners, dtype=np.int32))
        stride = _geom_stride(box, stride) if added else 1

    prices = pincer[0] + pincer[1]

    def pieces(out):
        return dual.space, (dual.orig_ids, dual.mini_sig), prices, _pincer_pieces(out), True

    def stream(proof, surfaces, out):
        assert out.subboxes is not None
        gate = project((*surfaces, out.subboxes[-1]), dual)
        _stream_fg_pieces(proof, stream_chunk, floor, score, _max_phi(surfaces[0], out.box, curves), gate)

    def probe(proof):
        size = min(stream_chunk, FG_MAX_BATCH)
        rows, done = _walk_pieces(proof, size, raw_limit=size)
        if len(rows):
            score(rows)
        return done

    proof = pieces(result)
    before = floor()
    if probe(proof):
        return

    assert result.subboxes is not None
    bands = _fever_bands(result) if len(result.subboxes[-1]) > 1 and dual.pool_size > FG_MAX_BATCH else []
    if not bands and floor() == before:
        stream(proof, (eff, great, mm), result)
        return
    for area in bands or [box]:
        out = scan((eff, great, mm), pincer, area, 1, bounds, (surface_id, 0, 0))
        alive = out.alive
        assert alive is not None
        if not alive.any():
            continue
        proof = pieces(out)
        if bands and probe(proof):
            continue
        stream(proof, (eff[alive], great[alive], mm[alive]), out)
