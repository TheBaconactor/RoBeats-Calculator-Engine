"""Force Greats proof and ranking."""

from __future__ import annotations

import numpy as np

from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.gamedata import COMBO_RAMP_NOTES
from gear_optimizer.rules import GEM_BUDGET

from .exact_bnb import (
    DualState,
    ExactFgSolve,
    FgSearchContext,
    great_cost,
)
from .exact_dual import (
    _eval_10p_caps_batch,
    _precompute_pincer_costs,
)
from .exact_fg_scoring import FgBoard
from .exact_regions import _filter_fg_dual, _solve_fg_region, timing_seeds
from .loadout_selection import LoadoutSelection
from .projection import build
from .search_contracts import VORONOI_PINCER_K, FgExtractRequest, PincerDual, PincerScanRequest, next_surface_id
from .search_inputs import SearchInputs


def _init_pincer_dual(dual: DualState, points: np.ndarray):
    """Build 5-axis Step-Up costs and initial Pincer vertices (including signed gem-zeroing vertices)."""
    gems6 = dual.space[2]
    pp_box = int(dual.min_s[0]), int(dual.max_s[0])
    costs = _precompute_pincer_costs(points, pp_box[0], gems6, VORONOI_PINCER_K)
    z_cm, z_fm, z_ft, z_ff = -gems6[1:5, 5] / gems6.diagonal()[1:5]
    pp0 = float(dual.init_prices[0, 0])
    base_lams = np.vstack((
        dual.init_prices,
        np.array([
            [0.0, 0.0, 0.0, 0.0, 0.0],
            [pp0, z_cm, z_fm, 0.0, 0.0],
            [pp0, z_cm, z_fm, z_ft, z_ff],
            [0.0, z_cm, z_fm, z_ft, z_ff],
        ], dtype=np.float64),
    ))
    base_mus = np.zeros_like(base_lams)
    caps = _eval_10p_caps_batch(dual.signed.space, points, pp_box, dual.max_pre_pp, base_lams, base_mus)
    return costs, (base_lams, base_mus, *caps)


def solve_fg_exact(
    inputs: SearchInputs,
    selection: LoadoutSelection,
    frontiers: tuple[FgResponseFrontierScoringBundle, TimelineFrontierGridPayload],
    *,
    limit: int,
    context: FgSearchContext,
) -> ExactFgSolve:
    """Find provably optimal `#1..#limit` eligible Force Greats loadouts (`FG > Base`) via GPU Pincer BnC."""
    bundle, payload = frontiers
    dual = context.dual
    timed, curves = inputs.timed_song, inputs.curves
    board = FgBoard(selection, context, limit)
    total_notes = timed.fg_inputs.total_notes
    notes = (min(total_notes, COMBO_RAMP_NOTES), max(0, total_notes - COMBO_RAMP_NOTES))
    margin = float(total_notes) + 4.0
    mn, mx = dual.min_s.tolist(), dual.max_s.tolist()
    cmfm_box, ftff_box = (mn[1], mx[1], mn[2], mx[2]), (mn[3], mx[3], mn[4], mx[4])
    points = curves.f64["Perfect Points"]

    if not board.cutoff and board.eligible:
        board.expand(selection, dual.signed.neighbors)

    # Extract once. An incomplete board needs all feasible timing cells. A full
    # board can use the tighter signed dual and its current score floor.
    proof_floor = board.cutoff
    if proof_floor:
        costs, pincer = _init_pincer_dual(dual, points)
        prices, _, caps, _ = pincer
        extract_prices = np.ascontiguousarray(caps[:, GEM_BUDGET]), prices
    else:
        extract_prices = dual.init_values, dual.init_prices
    sid = next_surface_id()
    region = context.extract_fg(FgExtractRequest(
        bundle, timed.timeline_key, payload, inputs.ftff_shortlist, notes, cmfm_box, ftff_box, extract_prices,
        board.floor, great_cost(float(points[int(dual.min_s[0])])), shortlist_token=inputs.shortlist_token, surface_id=sid,
    ))
    pool = _filter_fg_dual(dual, region[2], region[3])
    if pool is None:
        return board.result(proof_floor)
    # Improvements confined to off-board seeds can leave a weak cutoff even on a full page.
    if not proof_floor or board.base.isdisjoint(board.eligible):
        board.score(timing_seeds(pool.signed.space, pool.signed.orig_ids, dual.init_prices[0]))
        board.expand(selection, dual.signed.neighbors)
    if not proof_floor or pool is not dual:
        costs, pincer = _init_pincer_dual(pool, points)

    def floor() -> float:
        # A final batch can improve the board after the last bound used for pruning.
        nonlocal proof_floor
        proof_floor = board.cutoff
        return board.floor

    def project(subregion, pool):
        return build(subregion, pool, payload, curves, floor())

    def run_pincer(surf, d4, bx, stride, bounds, gpu_state):
        current, next_sid = gpu_state
        lams, mus, ve, vf = d4
        c_pp, min_ft, min_ff = bounds
        cost_e, cost_f, w_ov_ff, w_ov_ft = costs
        return context.pincer_scan(PincerScanRequest(
            timed.timeline_key, payload, surf, PincerDual(lams, mus, ve, vf, cost_e, cost_f), bx,
            floor(), c_pp, margin, min_ft, min_ff, w_ov_ff, w_ov_ft,
            do_sub=stride == 1, want_alive=True, stride=stride, do_timing=stride == 1,
            surface_id=current, next_surface_id=next_sid,
        ))

    _solve_fg_region(region, pool, pincer, curves, (run_pincer, floor, board.score, project), sid)
    return board.result(proof_floor)
