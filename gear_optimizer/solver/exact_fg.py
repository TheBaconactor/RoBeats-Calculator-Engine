"""Force Greats proof and ranking."""

from __future__ import annotations

from math import ceil

import numpy as np

from gear_optimizer.frontier.fg_cache_types import FgResponseFrontierScoringBundle
from gear_optimizer.frontier.timeline_producer import TimelineFrontierGridPayload
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.rules import GEM_BUDGET, STAT_GEM_GAIN_FEVER, STAT_GEM_GAIN_NORMAL

from .exact_bnb import (
    _FG_STREAM_CHUNK,
    _PROBE_CHUNK,
    DualState,
    ExactFgSolve,
    FgSearchContext,
)
from .exact_dual import (
    _PINCER_K_MAX,
    _eval_10p_caps_batch,
    _fg_dual_ceiling_jit,
    _precompute_pincer_costs,
)
from .exact_fg_scoring import (
    _fresh_eff_with_keys,
    _prepare_fg_seed_state,
    _rank_fg,
    _score_and_record_fg,
    _seed_fg_eligible,
)
from .exact_regions import _filter_fg_dual, _pincer_dual_seed, _pool_cardinality, _solve_fg_region
from .loadout_selection import LoadoutSelection
from .search_contracts import FgExtractRequest, PincerDual, PincerScanRequest, next_surface_id
from .search_inputs import SearchInputs


def _fg_dual_ceiling(sh_e: np.ndarray, u_mm: np.ndarray, box: tuple[int, int, int, int], base_lams: np.ndarray, base_ve: np.ndarray, curves: StatCurves) -> float:
    """Fast scale-invariant upper bound on FG #1 in the filtered FG space (immune to eliminated custom-item outliers)."""
    if sh_e.shape[0] == 0 or box[0] > box[1]:
        return 0.0
    nn = np.all(base_lams >= 0.0, axis=1)
    return float(
        _fg_dual_ceiling_jit(
            sh_e, u_mm, box, base_lams[nn], base_ve[nn, GEM_BUDGET],
            curves.f64["Combo Multiplier"], curves.f64["Fever Multiplier"],
        )
    )


def _init_pincer_dual(dual: DualState, points: np.ndarray, pp_box: tuple[int, int]):
    """Build 5-axis Step-Up costs and initial Pincer vertices (including signed gem-zeroing vertices)."""
    gems6 = dual.space[2]
    cost_e, cost_f, w_ov_m_ff, w_ov_m_ft = _precompute_pincer_costs(points, pp_box[0], gems6, _PINCER_K_MAX)
    z_cm, z_fm = -float(gems6[1, 5]) / STAT_GEM_GAIN_NORMAL, -float(gems6[2, 5]) / STAT_GEM_GAIN_FEVER
    z_ft, z_ff = -float(gems6[3, 5]) / STAT_GEM_GAIN_FEVER, -float(gems6[4, 5]) / STAT_GEM_GAIN_FEVER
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
    base_ve, base_vf = _eval_10p_caps_batch(dual.signed.space, points, pp_box, dual.max_pre_pp, base_lams, base_mus)
    return (cost_e, cost_f, float(w_ov_m_ff), float(w_ov_m_ft)), (base_lams, base_mus, base_ve, base_vf)


def solve_fg_exact(
    inputs: SearchInputs,
    selection: LoadoutSelection,
    frontiers: tuple[FgResponseFrontierScoringBundle, TimelineFrontierGridPayload],
    *,
    limit: int,
    context: FgSearchContext,
    stream_chunk: int = _FG_STREAM_CHUNK,
) -> ExactFgSolve:
    """Find provably optimal `#1..#limit` eligible Force Greats loadouts (`FG > Base`) via GPU Pincer BnC."""
    bundle, payload = frontiers
    dual = context.dual
    timed, curves = inputs.timed_song, inputs.curves
    gear_rank, mini_sig = dual.gear_rank, dual.mini_sig
    evaluators, eff_tables = context, (gear_rank, mini_sig)
    base_eff, fg_state = _prepare_fg_seed_state(selection, dual, context.evaluate_fg, limit)
    elig, all_fg, scored_eff, _checked_floor, tk_box = fg_state

    total_notes = timed.fg_inputs.total_notes
    notes = (min(total_notes, 100), max(0, total_notes - 100))
    margin = float(total_notes) + 4.0
    mn, mx = dual.min_s.tolist(), dual.max_s.tolist()
    pp_box, cmfm_box, ftff_box = (mn[0], mx[0]), (mn[1], mx[1], mn[2], mx[2]), (mn[3], mx[3], mn[4], mx[4])
    points = curves.f64["Perfect Points"]
    c_pp = (2.0 / 3.0) * float(points[pp_box[0]]) - 150.0

    def extract_at(thresh: float, ext_dual: tuple[np.ndarray, np.ndarray] | None = None, surface_id: int = 0) -> tuple:
        d_pair = ext_dual if ext_dual is not None else (dual.init_values, dual.init_prices)
        return context.extract_fg(FgExtractRequest(
            bundle, timed.timeline_key, payload, inputs.ftff_shortlist, notes, cmfm_box, ftff_box, d_pair, thresh, c_pp,
            shortlist_token=inputs.shortlist_token, surface_id=surface_id,
        ))

    cached_zero: tuple | None = None
    cached_zero_sid = 0
    if len(elig) == 0:
        cached_zero_sid = next_surface_id()
        cached_zero = extract_at(0.0, surface_id=cached_zero_sid)
        if cached_zero[0].shape[0] == 0:
            return _rank_fg(all_fg, elig, base_eff, limit, 0)
    if len(elig) < limit:
        _seed_fg_eligible(inputs, selection, evaluators, eff_tables, fg_state, limit, neighbors=dual.signed.neighbors)
        if len(elig) < limit and cached_zero is None:
            cached_zero_sid = next_surface_id()
            cached_zero = extract_at(0.0, surface_id=cached_zero_sid)
            if cached_zero[0].shape[0] == 0:
                return _rank_fg(all_fg, elig, base_eff, limit, ceil(tk_box[0]))

    fg_dual = dual
    if cached_zero is not None:
        filtered = _filter_fg_dual(dual, cached_zero[2], cached_zero[3])
        if filtered is None:
            return _rank_fg(all_fg, elig, base_eff, limit, ceil(tk_box[0]))
        fg_dual = filtered
        mn, mx = fg_dual.min_s.tolist(), fg_dual.max_s.tolist()
        pp_box = (mn[0], mx[0])
        c_pp = (2.0 / 3.0) * float(points[pp_box[0]]) - 150.0

    (cost_e, cost_f, w_ov_m_ff, w_ov_m_ft), base_pincer = _init_pincer_dual(fg_dual, points, pp_box)
    base_lams, base_mus, base_ve, base_vf = base_pincer

    # Only a threshold actually used to prune can hide a refill candidate. The last
    # complete probe may raise the board after the search has already proved a lower floor.
    proof_floor = 0.0

    def eff_tk() -> float:
        nonlocal proof_floor
        proof_floor = max(slab_t, tk_box[0])
        return proof_floor

    def eval_fg_fresh(genomes: np.ndarray) -> None:
        eff_tk()
        keep_idx, keep_ek = _fresh_eff_with_keys(genomes, gear_rank, mini_sig, scored_eff)
        if not keep_idx:
            return
        floor_i = int(tk_box[0] + 0.5) if len(elig) >= limit else 0
        _score_and_record_fg(genomes[keep_idx], evaluators, eff_tables, fg_state, floor_i, limit, inputs, keep_ek)

    large_pool = _pool_cardinality(inputs.slot_count) > min(_PROBE_CHUNK, stream_chunk)
    seed_ref = 0.0
    if len(elig) < limit and large_pool:
        base1 = float(selection.scores[0]) if selection.scores.shape[0] > 0 else 0.0
        seed_ref = _fg_dual_ceiling(cached_zero[0], cached_zero[2], cached_zero[3], base_lams, base_ve, curves) if cached_zero is not None else base1
        seed_ref = seed_ref if seed_ref > 0.0 else base1
        if cached_zero is not None:
            _pincer_dual_seed(
                seed_ref, cached_zero,
                lambda surf, bx, th: context.pincer_scan(PincerScanRequest(
                    timed.timeline_key, payload, surf, PincerDual(base_lams, base_mus, base_ve, base_vf, cost_e, cost_f),
                    bx, th, c_pp, margin, mn[3], mn[4], w_ov_m_ff, w_ov_m_ft,
                    do_sub=False, want_alive=False, stride=4, do_timing=False,
                    surface_id=cached_zero_sid,
                )),
                fg_dual, points, pp_box, base_lams,
                (
                    lambda arr: _score_and_record_fg(arr, evaluators, eff_tables, fg_state, 0, limit, inputs),
                    lambda: _seed_fg_eligible(inputs, selection, evaluators, eff_tables, fg_state, limit, neighbors=dual.signed.neighbors),
                    lambda: len(elig), limit,
                ),
            )

    slabs = (
        [tk_box[0]] if (len(elig) >= limit or not large_pool)
        else ([seed_ref * f for f in (0.92, 0.80, 0.65, 0.45, 0.20) if seed_ref > 0.0] + [0.0])
    )
    for slab_t in slabs:
        if len(elig) >= limit and tk_box[0] >= slab_t and slab_t > 0.0 and len(slabs) > 1:
            break
        t_start = eff_tk()
        ext_pair = (np.ascontiguousarray(base_ve[:, GEM_BUDGET], dtype=np.float64), base_lams)
        if t_start == 0.0 and cached_zero is not None:
            sh_e0, sh_g0, u_mm0, fg_cmfm = cached_zero
            reg_sid = cached_zero_sid
        else:
            reg_sid = next_surface_id()
            sh_e0, sh_g0, u_mm0, fg_cmfm = extract_at(t_start, ext_pair, surface_id=reg_sid)
        if sh_e0.shape[0] > 0:
            reg_dual, reg_pincer, reg_pp = fg_dual, base_pincer, pp_box
            reg_costs = (cost_e, cost_f, w_ov_m_ff, w_ov_m_ft)
            if cached_zero is None:
                filtered = _filter_fg_dual(fg_dual, u_mm0, fg_cmfm)
                if filtered is None:
                    continue
                if filtered is not fg_dual:
                    reg_dual = filtered
                    reg_pp = (int(reg_dual.min_s[0]), int(reg_dual.max_s[0]))
                    reg_costs, reg_pincer = _init_pincer_dual(reg_dual, points, reg_pp)
            def run_pincer(surf, d4, bx, flags, bounds, gpu_state):
                cost_elem, cost_free, ff_weight, ft_weight = reg_costs
                pp_cost, min_ft, min_ff = bounds
                do_sub, want_alive, stride, timing = flags
                lam, mu, elem, free = d4
                surf_id, next_sid, spans_mode = gpu_state
                return context.pincer_scan(PincerScanRequest(
                    timed.timeline_key, payload, surf, PincerDual(lam, mu, elem, free, cost_elem, cost_free), bx,
                    eff_tk(), pp_cost, margin, min_ft, min_ff, ff_weight, ft_weight,
                    do_sub=do_sub, want_alive=want_alive, stride=stride, do_timing=timing,
                    surface_id=surf_id, next_surface_id=next_sid, gpu_spans_mode=spans_mode,
                ))

            _solve_fg_region(
                (sh_e0, sh_g0, u_mm0, fg_cmfm), reg_dual, reg_pincer, curves, reg_pp,
                (run_pincer, eff_tk, eval_fg_fresh), stream_chunk, 0, surface_id=reg_sid,
            )
        if len(elig) >= limit and tk_box[0] >= slab_t:
            break

    return _rank_fg(all_fg, elig, base_eff, limit, ceil(proof_floor))
