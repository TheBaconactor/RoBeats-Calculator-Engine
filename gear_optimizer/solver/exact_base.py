"""Exact Base Voronoi branch and cut."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np

from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.gamedata import StatCurves

from .exact_bnb import _NO_TIMING, _SUB_BINS, BatchEvaluator, DualState, ExactBaseSolve, ExactCallbacks
from .exact_cuts import _add_base_cuts
from .exact_dfs import _walk_pieces
from .exact_dual import (
    _build_priced_space,
    _clip_cmfm_box,
    _extract_base_surfaces,
    _initial_dual,
    _reduce_dual_space,
)
from .loadout_selection import genome_keys, select_top_effective
from .search_contracts import MAX_GENOMES, MAX_VORONOI_VERTICES, SLACK_UNIT
from .search_inputs import SearchInputs


def _max_phi(shapes: np.ndarray, box: tuple[int, int, int, int], curves: StatCurves) -> float:
    if shapes.shape[0] == 0 or box[0] > box[1]:
        return 1.0
    c_hi = float(curves.f64["Combo Multiplier"][box[1]])
    f_hi = float(curves.f64["Fever Multiplier"][box[3]])
    return float(((shapes[:, 0] * c_hi + shapes[:, 2]) * f_hi + (shapes[:, 1] * c_hi + shapes[:, 3])).max())


def _base_pieces(space, curves, boxes, surfaces, dual, scan, threshold):
    """Tighten the dual before starting DFS. The final scan supplies all piece and sub-box bounds."""
    shapes, starts, ft, ff = surfaces
    # Every dual constraint must hold for one common cell, including on multi-cell surfaces.
    if len(shapes) != len(ft):
        shapes = np.repeat(shapes, np.diff(starts), axis=0)
    mm = np.column_stack((ft, ft, ff, ff))
    pp_box, box = boxes
    box = _clip_cmfm_box(shapes, dual, box, curves, threshold)
    if box[0] > box[1]:
        return None
    values, prices, relief = dual
    vor = scan((shapes, mm), relief, (values, prices), box, (threshold, False))
    cut_cells = set()
    previous = np.inf
    while vor[3][0] <= vor[3][1]:
        slack = np.diag(vor[0]).max()
        if vor[4] is not None and (slack >= previous or len(prices) == MAX_VORONOI_VERTICES):
            break
        previous = slack
        values, prices, relief, added = _add_base_cuts(
            space, curves, pp_box, (ft, ff), (values, prices, relief), vor[:2], cut_cells,
        )
        if not added and vor[4] is not None:
            break
        vor = scan((shapes, mm), relief, (values, prices), vor[3], (threshold, True))
    else:
        return None
    assert vor[4] is not None
    n = len(prices)
    zeros = np.zeros((n * _SUB_BINS, 2), dtype=np.int32)
    pieces = (vor[0], vor[2], zeros[:n], *vor[4], zeros, _NO_TIMING)
    return prices, pieces, _max_phi(shapes, vor[3], curves)


def solve_base_exact(
    inputs: SearchInputs,
    payload: TimelineFrontierGridPayload,
    effective: tuple[np.ndarray, np.ndarray],
    evaluate_batch: BatchEvaluator,
    *,
    limit: int,
    on_submitted: Callable[[], None] | None = None,
    callbacks: ExactCallbacks,
    stream_chunk: int = MAX_GENOMES,
) -> ExactBaseSolve:
    """Find provably optimal `#1..#limit` Base loadouts via capless GPU Voronoi Branch-and-Cut."""
    gear_rank, mini_sig = effective
    if inputs.cached_dual is not None:
        space, orig_ids, min_s, max_s, max_pre_pp, nn, signed = inputs.cached_dual
    else:
        space, orig_ids, min_s, max_s, max_pre_pp = _build_priced_space(inputs)
        nn = _reduce_dual_space(space, orig_ids, signed=False)
        signed = None
    mn, mx = min_s.tolist(), max_s.tolist()
    used_n = int(payload.frontier_pool_used)
    pool_arrays = (
        payload.grid_frontier_body_fever_pool[0, :used_n],
        payload.grid_frontier_body_normal_pool[0, :used_n],
        payload.grid_frontier_head_coeffs_pool[0, :used_n],
    )
    surface_pack = _extract_base_surfaces(
        payload.grid_frontier_offset[0], payload.grid_frontier_count[0], pool_arrays, (mn[3], mx[3], mn[4], mx[4])
    )
    boxes = (mn[0], mx[0]), (mn[1], mx[1], mn[2], mx[2])
    init_vals, init_prcs, init_rel, winners = _initial_dual(nn.space, nn.orig_ids, inputs.curves, surface_pack, boxes)

    all_g, all_r, all_s = callbacks.seed_and_polish(np.asarray(winners, dtype=np.int32), on_submitted)
    n_eval = all_g.shape[0]
    sel = select_top_effective(all_g, all_r, all_s, gear_rank, mini_sig, limit)
    seen_g = set(genome_keys(all_g))

    def current_tk() -> float:
        return float(sel.scores[-1]) - SLACK_UNIT if sel.scores.shape[0] >= limit else 0.0

    def eval_fresh(genomes: np.ndarray) -> float:
        nonlocal sel, n_eval
        fresh = []
        for i, key in enumerate(genome_keys(genomes)):
            if key not in seen_g:
                seen_g.add(key)
                fresh.append(i)
        if not fresh:
            return 0.0
        old_tk = current_tk()
        f_arr = genomes[fresh]
        eval_floor = int(sel.scores[-1]) if sel.scores.shape[0] >= limit else 0
        f_r, f_s = evaluate_batch(f_arr, eval_floor, None)
        n_eval += f_arr.shape[0]
        sel = select_top_effective(
            np.vstack([sel.genomes, f_arr]), np.vstack([sel.results, f_r]), np.vstack([sel.base_stats, f_s]),
            gear_rank, mini_sig, limit,
        )
        new_tk = current_tk()
        return max(0.0, (new_tk - old_tk) / max_phi) if new_tk > old_tk and max_phi > 0.0 else 0.0

    proof = _base_pieces(
        nn.space, inputs.curves, boxes, surface_pack, (init_vals, init_prcs, init_rel), callbacks.voronoi_scan, current_tk(),
    )
    if proof is not None:
        prices, pieces, max_phi = proof
        _walk_pieces((space, (orig_ids, mini_sig), prices, pieces, False), stream_chunk, eval_fresh)
    if signed is None:
        signed = _reduce_dual_space(space, orig_ids, signed=True)
    dual = DualState(space, orig_ids, signed, gear_rank, mini_sig, min_s, max_s, max_pre_pp, init_vals, init_prcs)
    return ExactBaseSolve(sel, dual, n_eval)
