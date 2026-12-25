"""Force Greats proof and ranking."""

from __future__ import annotations

from math import ceil, comb, prod

import numpy as np

from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.rules import GEM_BUDGET

from .exact_bnb import (
    _FG_STREAM_CHUNK,
    _PROBE_CHUNK,
    DualState,
    ExactFgSolve,
    FgSearchContext,
    great_cost,
)
from .exact_dual import (
    _PINCER_K_MAX,
    _eval_10p_caps_batch,
    _fg_dual_ceiling_jit,
    _precompute_pincer_costs,
)
from .exact_fg_scoring import (
    FgSearchState,
    _fresh_eff_with_keys,
    _prepare_fg_seed_state,
    _rank_fg,
    _record_fg_winners,
    _refresh_tk,
    _score_and_record_fg,
    _seed_fg_eligible,
)
from .exact_regions import _filter_fg_dual, _solve_fg_region, timing_seeds
from .loadout_selection import LoadoutSelection
from .projection import build
from .search_contracts import FgExtractRequest, PincerDual, PincerScanRequest, next_surface_id
from .search_inputs import SearchInputs


def _init_pincer_dual(dual: DualState, points: np.ndarray):
    """Build 5-axis Step-Up costs and initial Pincer vertices (including signed gem-zeroing vertices)."""
    gems6 = dual.space[2]
    pp_box = int(dual.min_s[0]), int(dual.max_s[0])
    costs = _precompute_pincer_costs(points, pp_box[0], gems6, _PINCER_K_MAX)
    z_cm, z_fm, z_ft, z_ff = -gems6[1:5, 5] / gems6.diagonal()[1:5]
    base_lams = np.vstack((
        dual.init_prices,
        np.array([
            [0.0, 0.0, 0.0, 0.0, 0.0],
            [0.8, 1.5, 1.5, 0.8, 0.8],
            [0.8, z_cm, z_fm, 0.0, 0.0],
            [0.8, z_cm, z_fm, z_ft, z_ff],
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
    stream_chunk: int = _FG_STREAM_CHUNK,
    prior_state: FgSearchState | None = None,
) -> ExactFgSolve:
    """Find provably optimal `#1..#limit` eligible Force Greats loadouts (`FG > Base`) via GPU Pincer BnC."""
    bundle, payload = frontiers
    dual = context.dual
    timed, curves = inputs.timed_song, inputs.curves
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    eff_tables = gear_rank, mini_sig
    if prior_state is not None and (prior_state.all_fg or prior_state.elig):
        from .base_stats import unpack_totals
        from .loadout_selection import effective_keys

        base_keys = effective_keys(selection.genomes, gear_rank, mini_sig)
        base_eff = set(base_keys)
        prior_inelig = prior_state.materialize_ineligible()
        fg_state = FgSearchState(
            elig=dict(prior_state.elig),
            all_fg=dict(prior_state.all_fg),
            scored_eff=base_eff | set(prior_state.elig.keys()) | prior_inelig,
            ineligible_eff=set(prior_inelig),
            ineligible_count=len(prior_inelig),
            checked_floor=dict(prior_state.checked_floor),
        )
        _refresh_tk(fg_state, limit)
        # Re-record Base selection from cached `all_fg` in case Pass 1's tighter cutoff skipped rows below tk.
        _record_fg_winners(
            (selection.genomes, selection.results, selection.base_stats),
            zip(base_keys, unpack_totals(selection.base_stats), strict=True),
            fg_state,
            int(fg_state.tk + 0.5),
            limit,
        )
    else:
        base_eff, fg_state = _prepare_fg_seed_state(selection, dual, context.evaluate_fg, limit)
    elig, all_fg, scored_eff = fg_state.elig, fg_state.all_fg, fg_state.scored_eff

    total_notes = timed.fg_inputs.total_notes
    notes = (min(total_notes, 100), max(0, total_notes - 100))
    margin = float(total_notes) + 4.0
    mn, mx = dual.min_s.tolist(), dual.max_s.tolist()
    cmfm_box, ftff_box = (mn[1], mx[1], mn[2], mx[2]), (mn[3], mx[3], mn[4], mx[4])
    points = curves.f64["Perfect Points"]

    def extract_at(thresh, d_pair, surface_id):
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
    counts = inputs.slot_count.tolist()
    pool_size = prod(max(1, c) for c in counts[:6]) * comb(counts[6], 3)
    large_pool = pool_size > min(_PROBE_CHUNK, stream_chunk)
    if len(elig) < limit:
        cached_zero_sid = next_surface_id()
        cached_zero = extract_at(0.0, (dual.init_values, dual.init_prices), cached_zero_sid)
        filtered = _filter_fg_dual(dual, cached_zero[2], cached_zero[3])
        if filtered is None:
            return _rank_fg(all_fg, elig, base_eff, limit, ceil(fg_state.tk), fg_state)
        fg_dual = filtered

        # Without an eligible Base center, swaps can fill the board at a low
        # score. Still seed across timing pairs before starting the proof.
        if not elig:
            expand_neighbors()
        if large_pool:
            before = len(elig)
            seeds = timing_seeds(fg_dual.signed.space, fg_dual.signed.orig_ids, dual.init_prices[0])
            # Partition into ~4096-row strided waves so wave 0 samples every (FT, FF) worth band and sets `tk`
            # immediately for waves 1+, with zero extra GPU batch splits (FG_MAX_BATCH = 4096).
            n_waves = max(1, (len(seeds) + 4095) // 4096)
            for wave in range(n_waves):
                chunk = np.ascontiguousarray(seeds[wave::n_waves])
                floor_i = int(fg_state.tk + 0.5) if len(elig) >= limit else 0
                _score_and_record_fg(chunk, context, eff_tables, fg_state, floor_i, limit, inputs)
            if len(elig) > before:
                expand_neighbors()

    base_costs, base_pincer = _init_pincer_dual(fg_dual, points)
    base_lams, _, base_ve, _ = base_pincer

    # Only a threshold actually used to prune can hide a refill candidate. The last
    # complete probe may raise the board after the search has already proved a lower floor.
    proof_floor = 0.0

    def eff_tk() -> float:
        nonlocal proof_floor
        proof_floor = max(slab_t, fg_state.tk)
        return proof_floor

    def project(region, pool):
        return build(region, pool, payload, curves, eff_tk())

    def eval_fg_fresh(genomes: np.ndarray) -> None:
        eff_tk()
        keep_idx, keep_ek = _fresh_eff_with_keys(genomes, gear_rank, mini_sig, scored_eff)
        if not keep_idx:
            return
        floor_i = int(fg_state.tk + 0.5) if len(elig) >= limit else 0
        _score_and_record_fg(genomes[keep_idx], context, eff_tables, fg_state, floor_i, limit, inputs, keep_ek)

    slabs = [fg_state.tk]
    if len(elig) < limit and large_pool and cached_zero is not None:
        nn = np.all(base_lams >= 0, axis=1)
        seed_ref = _fg_dual_ceiling_jit(cached_zero[0], cached_zero[2], cached_zero[3], base_lams[nn],
                                       base_ve[nn, GEM_BUDGET], curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"])
        if seed_ref <= 0.0 and selection.scores.size:
            seed_ref = float(selection.scores[0])
        slabs = [seed_ref * f for f in (0.92, 0.80, 0.65, 0.45, 0.20) if seed_ref > 0.0] + [0.0]
    ext_pair = np.ascontiguousarray(base_ve[:, GEM_BUDGET]), base_lams
    for slab_t in slabs:
        if len(elig) >= limit and fg_state.tk >= slab_t and slab_t > 0.0 and len(slabs) > 1:
            break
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
            cost_e, cost_f, w_ov_m_ff, w_ov_m_ft = costs

            def run_pincer(surf, d4, bx, flags, bounds, gpu_state):
                sub, stride = flags
                sid, next_sid, mode = gpu_state
                lams, mus, elem_caps, free_caps = d4
                c_pp, min_ft, min_ff = bounds
                return context.pincer_scan(PincerScanRequest(
                    timed.timeline_key, payload, surf,
                    PincerDual(lams, mus, elem_caps, free_caps, cost_e, cost_f),
                    bx, eff_tk(), c_pp, margin, min_ft, min_ff, w_ov_m_ff, w_ov_m_ft,
                    do_sub=sub, want_alive=True, stride=stride, do_timing=sub and stride == 1,
                    surface_id=sid, next_surface_id=next_sid, gpu_spans_mode=mode,
                ))

            ops = run_pincer, eff_tk, eval_fg_fresh, project
            _solve_fg_region(region, pool, pincer, curves, ops, stream_chunk, 0, reg_sid)
        if len(elig) >= limit and fg_state.tk >= slab_t:
            break

    if prior_state is not None:
        prior_state.elig.update(fg_state.elig)
        prior_state.all_fg.update(fg_state.all_fg)
        prior_state.ineligible_eff.update(fg_state.ineligible_eff)
        prior_state.ineligible_chunks.extend(fg_state.ineligible_chunks)
        prior_state.ineligible_count = fg_state.ineligible_count
        for key, fl in fg_state.checked_floor.items():
            if fl < prior_state.checked_floor.get(key, 1 << 60):
                prior_state.checked_floor[key] = fl
    return _rank_fg(all_fg, elig, base_eff, limit, ceil(proof_floor), fg_state)
