"""Force Greats proof and ranking."""

from __future__ import annotations

from math import ceil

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
    _PINCER_K_MAX,
    _eval_10p_caps_batch,
    _precompute_pincer_costs,
)
from .exact_fg_scoring import (
    _fresh_eff_with_keys,
    _prepare_fg_seed_state,
    _rank_fg,
    _score_and_record_fg,
    _seed_fg_eligible,
)
from .exact_regions import _filter_fg_dual, _solve_fg_region, timing_seeds
from .loadout_selection import LoadoutSelection
from .projection import build
from .search_contracts import FG_MAX_BATCH, FgExtractRequest, PincerDual, PincerScanRequest, next_surface_id
from .search_inputs import SearchInputs


def _init_pincer_dual(dual: DualState, points: np.ndarray):
    """Build 5-axis Step-Up costs and initial Pincer vertices (including signed gem-zeroing vertices)."""
    gems6 = dual.space[2]
    pp_box = int(dual.min_s[0]), int(dual.max_s[0])
    costs = _precompute_pincer_costs(points, pp_box[0], gems6, _PINCER_K_MAX)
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
    stream_chunk: int = FG_MAX_BATCH,
) -> ExactFgSolve:
    """Find provably optimal `#1..#limit` eligible Force Greats loadouts (`FG > Base`) via GPU Pincer BnC."""
    bundle, payload = frontiers
    dual = context.dual
    timed, curves = inputs.timed_song, inputs.curves
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    eff_tables = gear_rank, mini_sig
    base_eff, fg_state = _prepare_fg_seed_state(selection, dual, context.evaluate_fg, limit)
    elig, all_fg, scored_eff, _checked_floor, tk_box = fg_state

    total_notes = timed.fg_inputs.total_notes
    notes = (min(total_notes, COMBO_RAMP_NOTES), max(0, total_notes - COMBO_RAMP_NOTES))
    margin = float(total_notes) + 4.0
    mn, mx = dual.min_s.tolist(), dual.max_s.tolist()
    cmfm_box, ftff_box = (mn[1], mx[1], mn[2], mx[2]), (mn[3], mx[3], mn[4], mx[4])
    points = curves.f64["Perfect Points"]

    def extract_at(thresh, d_pair, surface_id):
        assert fg_dual is not None
        c_pp = great_cost(float(points[int(fg_dual.min_s[0])]))
        return context.extract_fg(FgExtractRequest(
            bundle, timed.timeline_key, payload, inputs.ftff_shortlist, notes, cmfm_box, ftff_box, d_pair, thresh, c_pp,
            shortlist_token=inputs.shortlist_token, surface_id=surface_id,
        ))

    cached_zero: tuple | None = None
    cached_zero_sid = 0

    def expand_neighbors() -> None:
        _seed_fg_eligible(inputs, selection, context, eff_tables, fg_state, limit, neighbors=dual.signed.neighbors)

    if 0 < len(elig) < limit:
        expand_neighbors()
    fg_dual = dual
    large_pool = dual.pool_size > stream_chunk
    if len(elig) < limit:
        cached_zero_sid = next_surface_id()
        cached_zero = extract_at(0.0, (dual.init_values, dual.init_prices), cached_zero_sid)
        fg_dual = _filter_fg_dual(dual, cached_zero[2], cached_zero[3])
        if fg_dual is None:
            return _rank_fg(all_fg, elig, base_eff, limit, ceil(tk_box[0]))

        # Without an eligible Base center, swaps can fill the board at a low
        # score. Still seed across timing pairs before starting the proof.
        if not elig:
            expand_neighbors()
        if large_pool:
            before = len(elig)
            seeds = timing_seeds(fg_dual.signed.space, fg_dual.signed.orig_ids, dual.init_prices[0])
            _score_and_record_fg(seeds, context, eff_tables, fg_state, 0, limit, inputs)
            if len(elig) > before:
                expand_neighbors()

    base_costs, base_pincer = _init_pincer_dual(fg_dual, points)
    base_lams, _, base_ve, _ = base_pincer

    # Only a threshold actually used to prune can hide a refill candidate. The last
    # complete probe may raise the board after the search has already proved a lower floor.
    proof_floor = 0.0

    def eff_tk() -> float:
        nonlocal proof_floor
        proof_floor = max(slab_t, tk_box[0])
        return proof_floor

    def project(region, pool):
        return build(region, pool, payload, curves, eff_tk())

    def eval_fg_fresh(genomes: np.ndarray) -> None:
        eff_tk()
        keep_idx, keep_ek = _fresh_eff_with_keys(genomes, gear_rank, mini_sig, scored_eff)
        if not keep_idx:
            return
        floor_i = ceil(tk_box[0])
        _score_and_record_fg(genomes[keep_idx], context, eff_tables, fg_state, floor_i, limit, inputs, keep_ek)

    # Until the board fills, the last retained Base score is a useful first target.
    # Only the real board floor can close the proof.
    slabs = (float(selection.scores[-1]), 0.0) if large_pool and len(elig) < limit and len(selection.scores) else (0.0,)
    ext_pair = np.ascontiguousarray(base_ve[:, GEM_BUDGET]), base_lams
    for slab_t in slabs:
        t_start = eff_tk()
        if t_start == 0.0 and cached_zero is not None:
            region, reg_sid = cached_zero, cached_zero_sid
        else:
            reg_sid = next_surface_id()
            region = extract_at(t_start, ext_pair, reg_sid)
        if len(region[0]):
            pool = fg_dual if region is cached_zero else _filter_fg_dual(fg_dual, region[2], region[3])
            if pool is None:
                continue
            costs, pincer = (base_costs, base_pincer) if pool is fg_dual else _init_pincer_dual(pool, points)

            def run_pincer(surf, d4, bx, stride, bounds, gpu_state):
                sid, next_sid, mode = gpu_state
                lams_d, mus_d, ve_d, vf_d = d4
                c_pp_b, min_ft_b, min_ff_b = bounds
                cost_e, cost_f, w_ov_ff, w_ov_ft = costs
                return context.pincer_scan(PincerScanRequest(
                    timed.timeline_key, payload, surf, PincerDual(lams_d, mus_d, ve_d, vf_d, cost_e, cost_f), bx,
                    eff_tk(), c_pp_b, margin, min_ft_b, min_ff_b, w_ov_ff, w_ov_ft,
                    do_sub=stride == 1, want_alive=True, stride=stride, do_timing=stride == 1,
                    surface_id=sid, next_surface_id=next_sid, gpu_spans_mode=mode,
                ))

            ops = run_pincer, eff_tk, eval_fg_fresh, project
            _solve_fg_region(region, pool, pincer, curves, ops, stream_chunk, reg_sid)
        if len(elig) >= limit and tk_box[0] >= slab_t:
            break

    return _rank_fg(all_fg, elig, base_eff, limit, ceil(proof_floor))
