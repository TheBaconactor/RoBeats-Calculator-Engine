"""Tests for Unified Exact Voronoi Multi-Vertex Dual-Ceiling Branch-and-Bound (`gear_optimizer.solver.exact_bnb`).

Verifies mathematical soundness against brute-force enumeration for BOTH Base and Force Greats (1-color & 2-color songs,
empty gear slots, < 3 minis, identical-signature minis, and > 160 custom gear stats).
"""

from __future__ import annotations

from itertools import combinations, product

import numpy as np
import pytest

from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
from gear_optimizer.frontier.timeline_cache import build_timeline_payload
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.solver.base_stats import COLOR_TO_STAT_INDEX
from gear_optimizer.solver.exact_bnb import ExactCallbacks, select_top_effective, solve_base_exact, solve_fg_exact
from gear_optimizer.solver.fg_scoring import score_fg_base_components
from gear_optimizer.solver.ftff_combos import ftff_shortlist, reachable_ftff_keys
from gear_optimizer.solver.gem_search import GemMemo, gem_winners
from gear_optimizer.solver.genetic_pipeline import GaInputs
from gear_optimizer.solver.scoring.fever_solver import _base_surface_pool
from tests.exact_bnb_support import cpu_seed_and_polish, cpu_voronoi_scanner
from tests.fg_cache_support import ensure_cache, load_scoring_bundle
from tests.songs_support import make_song


def _cpu_eval_factory(inputs: GaInputs):
    """Exact CPU float64 evaluator matching GPU eval_genomes' (results, base_stats) contract."""
    song = inputs.timed_song
    curves = inputs.curves
    chart = song.chart
    p_idx = COLOR_TO_STAT_INDEX[chart.primary]
    s_idx = COLOR_TO_STAT_INDEX[chart.secondary]
    cols = [0, 1, 2, p_idx, s_idx, 3, 4]
    pool = _base_surface_pool(song, curves)
    total_notes = int(chart.total_notes)
    notes = (min(total_notes, 100), max(0, total_notes - 100))

    def evaluate(genomes: np.ndarray, min_floor: int, on_submitted):
        if on_submitted is not None:
            on_submitted()
        totals10 = inputs.base_fixed_stats_arr[None, :] + inputs.item_stats[genomes].sum(axis=1)
        base7 = np.ascontiguousarray(totals10[:, cols], dtype=np.int32)
        floors = np.full(genomes.shape[0], min_floor, dtype=np.int64) if min_floor > 0 else None
        winners = gem_winners(
            base7, pool, colors=(chart.primary, chart.secondary, chart.primary), curves=curves, notes=notes, floors=floors
        )
        res = np.zeros((genomes.shape[0], 7), dtype=np.int32)
        for i, w in enumerate(winners):
            if w is None or w.inner_row[0] < min_floor:
                res[i, 0] = -1
            else:
                sc, _surf, pp, cm, fm, elem = w.inner_row
                res[i] = (sc, w.ft, w.ff, pp, cm, fm, elem)
        return res, base7

    return evaluate


def _synthetic_inputs(
    primary: str,
    secondary: str,
    *,
    mode: str = "precise",
    high_custom_stat: bool = False,
    empty_slot0: bool = False,
    n_minis: int = 7,
    n_notes: int = 140,
) -> tuple[GaInputs, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(42)
    timestamps = tuple(np.round(np.linspace(0.2, 24.0, n_notes), 3).tolist())
    song = make_song(timestamps, mode=mode, name="ExactBnB Synthetic", difficulty="Hard", primary=primary, secondary=secondary)
    curves = stat_curves()

    rows = [np.zeros(10, dtype=np.int32)]
    slot_start = np.zeros(9, dtype=np.int32)
    slot_count = np.zeros(9, dtype=np.int32)
    gear_counts = [0 if empty_slot0 else 3, 2, 2, 2, 2, 2]
    for s, cnt in enumerate(gear_counts):
        slot_start[s] = len(rows) if cnt > 0 else 0
        slot_count[s] = cnt
        for k in range(cnt):
            r = rng.integers(0, 45, size=10, dtype=np.int32)
            r[5:10] = rng.integers(10, 95, size=5, dtype=np.int32)
            if high_custom_stat and s == 1 and k == 0:
                r[0], r[1], r[3] = 350, 220, 210  # stats > MAX_STAT=160
            rows.append(r)

    m_start = len(rows) if n_minis > 0 else 0
    for s in (6, 7, 8):
        slot_start[s] = m_start
        slot_count[s] = n_minis
    for k in range(n_minis):
        if k == 2 and n_minis >= 4:
            rows.append(rows[-1].copy())  # exact duplicate mini signature to test symmetry breaking
        else:
            r = rng.integers(0, 35, size=10, dtype=np.int32)
            r[5:10] = rng.integers(5, 80, size=5, dtype=np.int32)
            rows.append(r)

    item_stats = np.asarray(rows, dtype=np.int32)
    fixed = np.zeros(10, dtype=np.int32)
    fixed[0] = 10
    fixed[COLOR_TO_STAT_INDEX[primary]] = 20
    c_flags = build_color_flags(primary, secondary, primary)
    payload = build_timeline_payload(song, curves)
    inputs = GaInputs(
        timed_song=song,
        curves=curves,
        color_flags=c_flags,
        num_runs=5,
        item_stats=item_stats,
        slot_start=slot_start,
        slot_count=slot_count,
        base_fixed_stats_arr=fixed,
        ftff_shortlist=ftff_shortlist(payload, reach=reachable_ftff_keys(item_stats, slot_start, slot_count, fixed), color_flags=c_flags),
    )
    gear_rank = np.arange(item_stats.shape[0], dtype=np.int32)
    mini_sig = np.arange(item_stats.shape[0], dtype=np.int32)
    if n_minis >= 4:
        mini_sig[m_start + 2] = mini_sig[m_start + 1]
    return inputs, gear_rank, mini_sig


def _all_legal_genomes(inputs: GaInputs) -> np.ndarray:
    gear_choices = [
        [0] if inputs.slot_count[s] == 0 else list(range(int(inputs.slot_start[s]), int(inputs.slot_start[s] + inputs.slot_count[s])))
        for s in range(6)
    ]
    n_m = int(inputs.slot_count[6])
    mini_ids = list(range(int(inputs.slot_start[6]), int(inputs.slot_start[6]) + n_m))
    if n_m < 3:
        mini_combos = [tuple(sorted([0] * (3 - n_m) + mini_ids))]
    else:
        mini_combos = list(combinations(mini_ids, 3))
    return np.asarray([(*g, *m) for g in product(*gear_choices) for m in mini_combos], dtype=np.int32)


@pytest.mark.parametrize(
    ("primary", "secondary", "mode", "high_custom_stat", "empty_slot0", "n_minis"),
    [
        ("Rush", "Chill", "precise", False, False, 7),
        ("Beat", "Beat", "precise", False, False, 7),
        ("Flow", "Vibe", "non-precise", False, False, 7),
        ("Rush", "Chill", "precise", True, False, 7),
        ("Vibe", "Vibe", "precise", False, True, 7),
        ("Rush", "Chill", "precise", False, False, 2),
        ("Rush", "Chill", "precise", False, False, 1),
        ("Rush", "Chill", "precise", False, False, 0),
    ],
)
def test_exact_bnb_matches_bruteforce_top_k(primary, secondary, mode, high_custom_stat, empty_slot0, n_minis):
    inputs, gear_rank, mini_sig = _synthetic_inputs(
        primary, secondary, mode=mode, high_custom_stat=high_custom_stat, empty_slot0=empty_slot0, n_minis=n_minis
    )
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    limit = 15
    bf_sel = select_top_effective(all_genomes, bf_res, bf_st, gear_rank, mini_sig, limit)

    submitted_calls: list[int] = []
    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, limit),
        voronoi_scan=cpu_voronoi_scanner(inputs.curves),
    )
    exact = solve_base_exact(
        inputs, payload, (gear_rank, mini_sig), evaluate, limit=limit,
        on_submitted=lambda: submitted_calls.append(1), callbacks=callbacks,
    )
    assert exact.certified_top1 is True
    assert exact.certified_top_k is True
    assert submitted_calls == [1]
    assert exact.selection.best_score == bf_sel.best_score
    np.testing.assert_array_equal(exact.selection.scores, bf_sel.scores)


@pytest.mark.parametrize(("primary", "secondary"), [("Rush", "Chill"), ("Beat", "Beat")])
def test_exact_fg_matches_bruteforce_top_k(tmp_path, primary, secondary):
    inputs, gear_rank, mini_sig = _synthetic_inputs(primary, secondary, mode="precise", n_minis=5, n_notes=45)
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)
    limit = 10

    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    # Brute-force FG score every legal loadout in the pool (deduplicated by effective loadout).
    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    bf_fg_rows = score_fg_base_components(
        base_components=bf_st, song=inputs.timed_song, curves=inputs.curves,
        selected_color=primary, scoring_bundle=bundle, memo=GemMemo(),
    )
    bf_fg_by_eff: dict[tuple[int, ...], int] = {}
    for g, st in zip(all_genomes.tolist(), bf_st.tolist(), strict=True):
        eff_k = (*sorted(gear_rank[g[:6]].tolist()), *sorted(mini_sig[g[6:9]].tolist()))
        sc = int(bf_fg_rows[tuple(st)].inner_row[0])
        if sc > bf_fg_by_eff.get(eff_k, -1):
            bf_fg_by_eff[eff_k] = sc
    bf_top_fg = sorted(bf_fg_by_eff.values(), reverse=True)[:limit]

    scanner = cpu_voronoi_scanner(inputs.curves)
    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, limit),
        voronoi_scan=scanner,
    )
    exact_base = solve_base_exact(inputs, payload, (gear_rank, mini_sig), evaluate, limit=limit, callbacks=callbacks)
    seed_fg = score_fg_base_components(
        base_components=exact_base.selection.base_stats, song=inputs.timed_song, curves=inputs.curves,
        selected_color=primary, scoring_bundle=bundle, memo=GemMemo(),
    )

    for dual_ctx in (exact_base.dual, None):
        exact_fg = solve_fg_exact(
            inputs, exact_base.selection, seed_fg, (bundle, payload),
            selected_color=primary, memo=GemMemo(), limit=limit, context=(dual_ctx, scanner),
        )
        assert exact_fg.certified_top1 is True
        assert exact_fg.certified_top_k is True
        got_by_eff: dict[tuple[int, ...], int] = {}
        for g, st in zip(exact_base.selection.genomes.tolist(), exact_base.selection.base_stats.tolist(), strict=True):
            eff_k = (*sorted(gear_rank[g[:6]].tolist()), *sorted(mini_sig[g[6:9]].tolist()))
            got_by_eff[eff_k] = max(got_by_eff.get(eff_k, -1), int(exact_fg.fg_rows[tuple(st)].inner_row[0]))
        for st_key, g in exact_fg.outside_genomes:
            eff_k = (*sorted(gear_rank[list(g[:6])].tolist()), *sorted(mini_sig[list(g[6:9])].tolist()))
            got_by_eff[eff_k] = max(got_by_eff.get(eff_k, -1), int(exact_fg.fg_rows[st_key].inner_row[0]))
        assert sorted(got_by_eff.values(), reverse=True)[:limit] == bf_top_fg
