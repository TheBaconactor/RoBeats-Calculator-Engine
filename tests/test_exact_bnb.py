"""Tests for Capless Exact Voronoi & GPU Pincer Branch-and-Cut (`gear_optimizer.solver.exact_bnb`).

Verifies mathematical soundness against brute-force enumeration for BOTH Base and Force Greats:
- multi-seed Base top-K effective leaderboard identity (1-color & 2-color, precise & non-precise, empty gear slots,
  duplicate mini signatures, > 160 custom gear stats, and pools smaller than `limit`);
- multi-seed eligible FG leaderboard (`FG > Base`) identity through the full Pincer + 10-price dual;
- explicit counterexample where every Base top-K loadout is non-eligible (`FG == Base`) while true FG winners score
  strictly below Base `#K`;
- small streaming batches and exact rescans after a floor increase against exhaustive brute force;
- end-to-end `@pytest.mark.gpu` brute-force parity through the real production GPU callbacks.
"""

from __future__ import annotations

from itertools import combinations, product

import numpy as np
import pytest

from gear_optimizer.core.color_flags import build_color_flags
from gear_optimizer.data.loadout_equivalence import effective_mini_signature
from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
from gear_optimizer.frontier.timeline_cache import build_timeline_payload
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.pipeline.pools import initialize_pools
from gear_optimizer.solver.base_stats import COLOR_TO_STAT_INDEX
from gear_optimizer.solver.exact_bnb import ExactCallbacks, FgSearchContext
from gear_optimizer.solver.search_contracts import PincerScanResult
from gear_optimizer.solver.loadout_selection import select_top_effective
from gear_optimizer.solver.exact_base import solve_base_exact
from gear_optimizer.solver.exact_fg import solve_fg_exact
from gear_optimizer.solver.fg_scoring import score_fg_base_components
from gear_optimizer.solver.ftff_combos import ftff_shortlist, reachable_ftff_keys
from gear_optimizer.solver.gem_search import GemMemo, gem_winners
from gear_optimizer.solver.item_registry import ItemRegistry
from gear_optimizer.solver.loadout_selection import effective_tables
from gear_optimizer.solver.search_inputs import SearchInputs
from gear_optimizer.solver.scoring.fever_solver import _base_surface_pool
from tests.exact_bnb_support import (
    cpu_fg_pincer_extractor,
    cpu_seed_and_polish,
    cpu_voronoi_pincer_scanner,
    cpu_voronoi_scanner,
)
from tests.fg_cache_support import ensure_cache, load_scoring_bundle
from tests.items_support import make_gear, make_song_mini
from tests.songs_support import make_song


def _eff_key(genome: list[int] | tuple[int, ...], gear_rank: np.ndarray, mini_sig: np.ndarray) -> tuple[int, ...]:
    return (*sorted(gear_rank[list(genome[:6])].tolist()), *sorted(mini_sig[list(genome[6:9])].tolist()))


def _assert_ranked_leaderboard_matches(
    got_by_eff: dict[tuple[int, ...], int], bf_by_eff: dict[tuple[int, ...], int], limit: int
) -> None:
    """Assert exact top-`limit` scores AND exact effective-loadout identities (allowing deterministic tie subsets)."""
    bf_scores = sorted(bf_by_eff.values(), reverse=True)[:limit]
    got_scores = sorted(got_by_eff.values(), reverse=True)[:limit]
    assert got_scores == bf_scores
    if not bf_scores:
        return
    cutoff = bf_scores[-1]
    bf_strict = {ek: sc for ek, sc in bf_by_eff.items() if sc > cutoff}
    got_strict = {ek: sc for ek, sc in got_by_eff.items() if sc > cutoff}
    assert got_strict == bf_strict
    bf_ties = {ek for ek, sc in bf_by_eff.items() if sc == cutoff}
    got_ties = {ek for ek, sc in got_by_eff.items() if sc == cutoff}
    assert got_ties <= bf_ties
    assert len(got_strict) + len(got_ties) >= len(bf_scores)


def _cpu_eval_factory(inputs: SearchInputs):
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
            base7,
            pool,
            colors=(chart.primary, chart.secondary, chart.primary),
            curves=curves,
            notes=notes,
            floors=floors,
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
    seed: int = 42,
    mode: str = "precise",
    high_custom_stat: bool = False,
    empty_slot0: bool = False,
    n_minis: int = 7,
    n_notes: int = 140,
    gear_counts: tuple[int, ...] | None = None,
    burst_chart: bool = False,
) -> tuple[SearchInputs, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    if burst_chart:
        # Slow intro followed by a dense burst so delaying Fever by a Great genuinely beats Base on real FG surfaces.
        ts = np.concatenate([np.linspace(0.2, 12.0, 22), np.linspace(12.25, 16.5, 38)])
        timestamps = tuple(np.round(ts, 3).tolist())
    else:
        timestamps = tuple(np.round(np.linspace(0.2, 24.0, n_notes), 3).tolist())
    song = make_song(
        timestamps,
        mode=mode,
        name=f"ExactBnB Synthetic {seed}",
        difficulty="Hard",
        primary=primary,
        secondary=secondary,
    )
    curves = stat_curves()

    rows = [np.zeros(10, dtype=np.int32)]
    slot_start = np.zeros(9, dtype=np.int32)
    slot_count = np.zeros(9, dtype=np.int32)
    counts = list(gear_counts) if gear_counts is not None else [0 if empty_slot0 else 3, 2, 2, 2, 2, 2]
    for s, cnt in enumerate(counts):
        slot_start[s] = len(rows) if cnt > 0 else 0
        slot_count[s] = cnt
        for k in range(cnt):
            r = rng.integers(0, 45, size=10, dtype=np.int32)
            if burst_chart:
                r[3:5] = rng.integers(0, 4, size=2, dtype=np.int32)
                if s == 0 and k == 0:
                    r[4] = 115  # reaches high-FF FG-eligible cells for Vibe/FF-colored songs too
            r[5:10] = rng.integers(10, 95, size=5, dtype=np.int32)
            if high_custom_stat and s == 1 and k == 0:
                r[0], r[1], r[3] = 350, 220, 210  # stats > MAX_STAT=160
            rows.append(r)

    m_start = len(rows)
    for s in (6, 7, 8):
        slot_start[s] = m_start
        slot_count[s] = n_minis
    for k in range(n_minis):
        if k == 2 and n_minis >= 4:
            rows.append(rows[-1].copy())  # exact duplicate mini signature to test symmetry breaking
        else:
            r = rng.integers(0, 35, size=10, dtype=np.int32)
            if burst_chart:
                r[3:5] = rng.integers(0, 5, size=2, dtype=np.int32)
            r[5:10] = rng.integers(5, 80, size=5, dtype=np.int32)
            rows.append(r)

    item_stats = np.asarray(rows, dtype=np.int32)
    fixed = np.zeros(10, dtype=np.int32)
    fixed[0] = 10
    fixed[COLOR_TO_STAT_INDEX[primary]] = 20
    c_flags = build_color_flags(primary, secondary, primary)
    payload = build_timeline_payload(song, curves)
    inputs = SearchInputs(
        timed_song=song,
        curves=curves,
        color_flags=c_flags,
        item_stats=item_stats,
        slot_start=slot_start,
        slot_count=slot_count,
        base_fixed_stats_arr=fixed,
        ftff_shortlist=ftff_shortlist(
            payload, reach=reachable_ftff_keys(item_stats, slot_start, slot_count, fixed), color_flags=c_flags
        ),
    )
    gear_rank = np.arange(item_stats.shape[0], dtype=np.int32)
    mini_sig = np.arange(item_stats.shape[0], dtype=np.int32)
    if n_minis >= 4:
        mini_sig[m_start + 2] = mini_sig[m_start + 1]
    return inputs, gear_rank, mini_sig


def _all_legal_genomes(inputs: SearchInputs) -> np.ndarray:
    gear_choices = [
        [0]
        if inputs.slot_count[s] == 0
        else list(range(int(inputs.slot_start[s]), int(inputs.slot_start[s] + inputs.slot_count[s])))
        for s in range(6)
    ]
    n_m = int(inputs.slot_count[6])
    mini_ids = list(range(int(inputs.slot_start[6]), int(inputs.slot_start[6]) + n_m))
    mini_combos = list(combinations(mini_ids, 3))
    return np.asarray([(*g, *m) for g in product(*gear_choices) for m in mini_combos], dtype=np.int32)


def _eligible_fg_map(
    genomes: np.ndarray,
    base_scores: np.ndarray,
    base_stats: np.ndarray,
    fg_rows: dict,
    gear_rank: np.ndarray,
    mini_sig: np.ndarray,
) -> dict[tuple[int, ...], int]:
    """Eligible FG leaderboard map (`eff_key -> max fg_score`) strictly requiring `FG > Base`."""
    out: dict[tuple[int, ...], int] = {}
    for g, bsc, st in zip(genomes.tolist(), base_scores.tolist(), base_stats.tolist(), strict=True):
        w = fg_rows.get(tuple(st))
        if w is None:
            continue
        fsc = int(w.inner_row[0])
        if fsc > int(bsc):
            ek = _eff_key(g, gear_rank, mini_sig)
            if fsc > out.get(ek, -1):
                out[ek] = fsc
    return out


def _collect_exact_fg_eligible(
    exact_base, exact_fg, gear_rank: np.ndarray, mini_sig: np.ndarray
) -> dict[tuple[int, ...], int]:
    out = _eligible_fg_map(
        exact_base.selection.genomes,
        exact_base.selection.scores,
        exact_base.selection.base_stats,
        exact_fg.fg_rows,
        gear_rank,
        mini_sig,
    )
    out_g, out_r, out_s = exact_fg.outside_loadouts
    if out_g.shape[0] > 0:
        for ek, sc in _eligible_fg_map(out_g, out_r[:, 0], out_s, exact_fg.fg_rows, gear_rank, mini_sig).items():
            if sc > out.get(ek, -1):
                out[ek] = sc
    return out


@pytest.mark.parametrize(
    ("seed", "primary", "secondary", "mode", "high_custom_stat", "empty_slot0", "n_minis", "limit"),
    [
        (42, "Rush", "Chill", "precise", False, False, 7, 15),
        (7, "Rush", "Chill", "precise", False, False, 7, 15),
        (1337, "Beat", "Beat", "precise", False, False, 7, 15),
        (42, "Flow", "Vibe", "non-precise", False, False, 7, 15),
        (42, "Rush", "Chill", "precise", True, False, 7, 15),
        (7, "Vibe", "Vibe", "precise", False, True, 7, 15),
        # Pool smaller than `limit` (only 16 total loadouts < 51): certifies exhaustively at T = 0.
        (7, "Rush", "Chill", "precise", False, False, 3, 51),
    ],
)
def test_exact_bnb_matches_bruteforce_top_k(
    seed, primary, secondary, mode, high_custom_stat, empty_slot0, n_minis, limit
):
    gear_counts = (2, 2, 2, 2, 1, 1) if limit == 51 else None
    inputs, gear_rank, mini_sig = _synthetic_inputs(
        primary,
        secondary,
        seed=seed,
        mode=mode,
        high_custom_stat=high_custom_stat,
        empty_slot0=empty_slot0,
        n_minis=n_minis,
        gear_counts=gear_counts,
    )
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    bf_sel = select_top_effective(all_genomes, bf_res, bf_st, gear_rank, mini_sig, limit)
    bf_by_eff = {
        _eff_key(g, gear_rank, mini_sig): int(sc)
        for g, sc in zip(bf_sel.genomes.tolist(), bf_sel.scores.tolist(), strict=True)
    }

    submitted_calls: list[int] = []
    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, limit),
        voronoi_scan=cpu_voronoi_scanner(inputs.curves),
    )
    exact = solve_base_exact(
        inputs,
        payload,
        (gear_rank, mini_sig),
        evaluate,
        limit=limit,
        on_submitted=lambda: submitted_calls.append(1),
        callbacks=callbacks,
    )
    assert submitted_calls == [1]
    got_by_eff = {
        _eff_key(g, gear_rank, mini_sig): int(sc)
        for g, sc in zip(exact.selection.genomes.tolist(), exact.selection.scores.tolist(), strict=True)
    }
    _assert_ranked_leaderboard_matches(got_by_eff, bf_by_eff, limit)


def test_exact_top51_search_matches_unpruned_pool_enumeration(tmp_path):
    slots = ["Hat", "Neck", "Face", "Shirt", "Back", "Pants"]
    gears = {}
    for slot in slots:
        stats = {"Perfect Points": 15, "Combo Multiplier": 8, "Fever Multiplier": 6, "Rush": 10, "Chill": 5}
        if slot == "Hat":
            stats["Fever Time"], stats["Fever Fill Rate"] = 135, 15
        gears[f"{slot} Gear"] = make_gear(f"{slot} Gear", slot=slot, **stats)
    weak_hat = dict(gears["Hat Gear"].stats) | {
        "Perfect Points": 8,
        "Combo Multiplier": 4,
        "Fever Multiplier": 3,
        "Rush": 5,
        "Chill": 2,
    }
    gears["Weak Hat"] = make_gear("Weak Hat", slot="Hat", **weak_hat)
    gears["Third Hat"] = make_gear("Third Hat", slot="Hat", **(weak_hat | {"Perfect Points": 7}))
    minis = [
        make_song_mini(
            f"Mini {k}",
            **{
                "Perfect Points": 20 + k,
                "Combo Multiplier": 10 + k,
                "Fever Multiplier": 8 + k,
                "Rush": 20 + k,
                "Chill": 8 + k,
            },
        )
        for k in range(6)
    ]

    ts = np.concatenate([np.linspace(0.2, 4.0, 6), np.linspace(4.2, 5.16, 8)])
    timestamps = tuple(np.round(ts, 3).tolist())
    song = make_song(
        timestamps, mode="precise", name="Exact Pool Oracle", difficulty="Hard", primary="Rush", secondary="Chill"
    )
    curves = stat_curves()
    payload = build_timeline_payload(song, curves)
    flags = build_color_flags("Rush", "Chill", "Rush")
    fixed = np.zeros(10, dtype=np.int32)
    fixed[0], fixed[COLOR_TO_STAT_INDEX["Rush"]] = 10, 20

    def built_inputs(gear_pool, mini_pool):
        registry = ItemRegistry(gear_pool, mini_pool, slots)
        arrays = registry.to_gpu_arrays()
        inputs = SearchInputs(
            timed_song=song,
            curves=curves,
            color_flags=flags,
            item_stats=arrays["item_stats"],
            slot_start=arrays["slot_start"],
            slot_count=arrays["slot_count"],
            base_fixed_stats_arr=fixed,
            ftff_shortlist=ftff_shortlist(
                payload,
                reach=reachable_ftff_keys(arrays["item_stats"], arrays["slot_start"], arrays["slot_count"], fixed),
                color_flags=flags,
            ),
        )
        return inputs, registry, *effective_tables(registry, "Rush", "Chill")

    def named_key(registry, genome):
        items = registry.decode_genome(genome)
        return (
            *sorted(item.name for item in items[:6]),
            *sorted(effective_mini_signature(item.stats, "Rush", "Chill", "Rush") for item in items[6:9]),
        )

    def keyed_eligible(genomes, base_scores, base_stats, fg_rows, registry):
        out = {}
        for genome, base_score, stats in zip(genomes.tolist(), base_scores.tolist(), base_stats.tolist(), strict=True):
            winner = fg_rows.get(tuple(stats))
            if winner is None or int(winner.inner_row[0]) <= int(base_score):
                continue
            key = named_key(registry, genome)
            out[key] = max(int(winner.inner_row[0]), out.get(key, -1))
        return out

    oracle_pool = {slot: [gears[f"{slot} Gear"]] for slot in slots}
    oracle_pool["Hat"] += [gears["Weak Hat"], gears["Third Hat"]]
    oracle_inputs, oracle_registry, oracle_gear_rank, oracle_mini_sig = built_inputs(oracle_pool, minis)
    production_pool, production_minis = initialize_pools(gears, minis, "Rush", slots, s_color="Chill")
    production_inputs, production_registry, production_gear_rank, production_mini_sig = built_inputs(
        production_pool, production_minis
    )
    limit = 51

    oracle_evaluate = _cpu_eval_factory(oracle_inputs)
    all_genomes = _all_legal_genomes(oracle_inputs)
    assert len(all_genomes) == 60
    bf_res, bf_stats = oracle_evaluate(all_genomes, 0, None)
    bf_sel = select_top_effective(all_genomes, bf_res, bf_stats, oracle_gear_rank, oracle_mini_sig, limit)
    bf_base = {
        named_key(oracle_registry, genome): int(score)
        for genome, score in zip(bf_sel.genomes.tolist(), bf_sel.scores.tolist(), strict=True)
    }

    production_evaluate = _cpu_eval_factory(production_inputs)
    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(
            production_inputs, production_evaluate, production_gear_rank, production_mini_sig, limit
        ),
        voronoi_scan=cpu_voronoi_scanner(curves),
    )
    exact_base = solve_base_exact(
        production_inputs,
        payload,
        (production_gear_rank, production_mini_sig),
        production_evaluate,
        limit=limit,
        callbacks=callbacks,
    )
    got_base = {
        named_key(production_registry, genome): int(score)
        for genome, score in zip(
            exact_base.selection.genomes.tolist(), exact_base.selection.scores.tolist(), strict=True
        )
    }
    _assert_ranked_leaderboard_matches(got_base, bf_base, limit)

    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(song, curves)
        bundle = load_scoring_bundle(song, curves)
    bf_fg_rows = score_fg_base_components(
        base_components=bf_stats, song=song, curves=curves, selected_color="Rush", scoring_bundle=bundle, memo=GemMemo()
    )
    bf_fg = keyed_eligible(all_genomes, bf_res[:, 0], bf_stats, bf_fg_rows, oracle_registry)
    assert len(bf_fg) == len(all_genomes)

    fg_memo = GemMemo()

    def cpu_fg(bc, floors):
        return score_fg_base_components(
            base_components=bc,
            song=song,
            curves=curves,
            selected_color="Rush",
            scoring_bundle=bundle,
            floors=floors,
            memo=fg_memo,
        )

    exact_fg = solve_fg_exact(
        production_inputs,
        exact_base.selection,
        (bundle, payload),
        limit=limit,
        context=_reference_context(
            exact_base.dual,
            cpu_voronoi_pincer_scanner(curves, payload),
            cpu_fg_pincer_extractor(curves),
            production_evaluate,
            cpu_fg,
        ),
    )
    got_fg = keyed_eligible(
        exact_base.selection.genomes,
        exact_base.selection.scores,
        exact_base.selection.base_stats,
        exact_fg.fg_rows,
        production_registry,
    )
    outside_genomes, outside_results, outside_stats = exact_fg.outside_loadouts
    for key, score in keyed_eligible(
        outside_genomes, outside_results[:, 0], outside_stats, exact_fg.fg_rows, production_registry
    ).items():
        got_fg[key] = max(score, got_fg.get(key, -1))
    _assert_ranked_leaderboard_matches(got_fg, bf_fg, limit)


@pytest.mark.parametrize(
    ("seed", "primary", "secondary"),
    [(42, "Rush", "Chill"), (7, "Beat", "Beat"), (1337, "Flow", "Vibe")],
)
def test_exact_fg_eligible_leaderboard_matches_bruteforce(tmp_path, seed, primary, secondary):
    inputs, gear_rank, mini_sig = _synthetic_inputs(
        primary, secondary, seed=seed, mode="precise", n_minis=5, burst_chart=True
    )
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)
    limit = 10

    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    bf_fg_rows = score_fg_base_components(
        base_components=bf_st,
        song=inputs.timed_song,
        curves=inputs.curves,
        selected_color=primary,
        scoring_bundle=bundle,
        memo=GemMemo(),
    )
    bf_elig = _eligible_fg_map(all_genomes, bf_res[:, 0], bf_st, bf_fg_rows, gear_rank, mini_sig)
    assert len(bf_elig) > 0  # non-vacuous eligible FG leaderboard

    scanner = cpu_voronoi_scanner(inputs.curves)
    pincer = cpu_voronoi_pincer_scanner(inputs.curves, payload)
    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, limit),
        voronoi_scan=scanner,
    )
    exact_base = solve_base_exact(inputs, payload, (gear_rank, mini_sig), evaluate, limit=limit, callbacks=callbacks)
    fg_memo = GemMemo()

    def cpu_fg(bc, fl):
        return score_fg_base_components(
            base_components=bc,
            song=inputs.timed_song,
            curves=inputs.curves,
            selected_color=primary,
            scoring_bundle=bundle,
            floors=fl,
            memo=fg_memo,
        )

    exact_fg = solve_fg_exact(
        inputs,
        exact_base.selection,
        (bundle, payload),
        limit=limit,
        context=_reference_context(exact_base.dual, pincer, cpu_fg_pincer_extractor(inputs.curves), evaluate, cpu_fg),
    )
    got_elig = _collect_exact_fg_eligible(exact_base, exact_fg, gear_rank, mini_sig)
    _assert_ranked_leaderboard_matches(got_elig, bf_elig, limit)


def test_fg_eligibility_finds_winner_below_ineligible_base_top_k(tmp_path, monkeypatch):
    """Counterexample regression: Base top-K loadouts are all non-eligible (`FG == Base`) and score ABOVE every
    eligible FG loadout (`Base(C) < FG(C) < Base(#K)`). The solver must never prune C by Base `#K`."""
    ts = np.concatenate([np.linspace(0.2, 12.0, 22), np.linspace(12.25, 16.5, 38)])
    timestamps = tuple(np.round(ts, 3).tolist())
    song = make_song(
        timestamps, mode="precise", name="FG Counterexample", difficulty="Hard", primary="Rush", secondary="Chill"
    )
    curves = stat_curves()
    payload = build_timeline_payload(song, curves)
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(song, curves)
        bundle = load_scoring_bundle(song, curves)

    # Probe the song's real FG frontier to find a (ft, ff) cell where FG > Base and one where FG == Base.
    p_idx, s_idx = COLOR_TO_STAT_INDEX["Rush"], COLOR_TO_STAT_INDEX["Chill"]
    probes = np.asarray(
        [[80, 60, 60, 120, 80, ft, ff] for ft in range(0, 161, 10) for ff in range(0, 161, 10)], dtype=np.int32
    )
    fg_probe = score_fg_base_components(
        base_components=probes, song=song, curves=curves, selected_color="Rush", scoring_bundle=bundle, memo=GemMemo()
    )
    pool = _base_surface_pool(song, curves)
    base_probe = gem_winners(probes, pool, colors=("Rush", "Chill", "Rush"), curves=curves, notes=(60, 0))
    win_cell = next(
        (int(row[5]), int(row[6]))
        for row, bw in zip(probes.tolist(), base_probe, strict=True)
        if int(fg_probe[tuple(row)].inner_row[0]) > int(bw.inner_row[0])
    )
    # Find a high-element cell where FG == Base so top-2 Base loadouts are strictly non-eligible.
    hi_probes = np.asarray(
        [[80, 60, 60, 280, 0, ft, ff] for ft in (160, 150, 140, 0) for ff in (160, 150, 140, 0)], dtype=np.int32
    )
    hi_fg = score_fg_base_components(
        base_components=hi_probes,
        song=song,
        curves=curves,
        selected_color="Rush",
        scoring_bundle=bundle,
        memo=GemMemo(),
    )
    hi_base = gem_winners(hi_probes, pool, colors=("Rush", "Chill", "Rush"), curves=curves, notes=(60, 0))
    no_fg_cell = next(
        (int(row[5]), int(row[6]))
        for row, bw in zip(hi_probes.tolist(), hi_base, strict=True)
        if int(hi_fg[tuple(row)].inner_row[0]) == int(bw.inner_row[0])
    )
    # Build a pool with 2 non-eligible high-Base items (high element at `no_fg_cell` -> Base >> C and FG == Base)
    # and 1 lower-Base FG-eligible item C at `win_cell` scoring Base(C) < FG(C) < Base(#2).
    rows = [np.zeros(10, dtype=np.int32)]
    hi1 = np.zeros(10, dtype=np.int32)
    hi1[p_idx] = 280
    hi1[0] = 80
    hi1[1] = 60
    hi1[2] = 60
    hi1[3], hi1[4] = no_fg_cell
    hi2 = hi1.copy()
    hi2[p_idx] = 260
    lo_c = np.zeros(10, dtype=np.int32)
    lo_c[p_idx] = 120
    lo_c[s_idx] = 80
    lo_c[0] = 80
    lo_c[1] = 60
    lo_c[2] = 60
    lo_c[3], lo_c[4] = win_cell
    rows.extend([hi1, hi2, lo_c])
    slot_start = np.array([1, 4, 5, 6, 7, 8, 9, 9, 9], dtype=np.int32)
    slot_count = np.array([3, 1, 1, 1, 1, 1, 3, 3, 3], dtype=np.int32)
    for _ in range(8):
        rows.append(np.zeros(10, dtype=np.int32))
    item_stats = np.asarray(rows, dtype=np.int32)
    fixed = np.zeros(10, dtype=np.int32)
    c_flags = build_color_flags("Rush", "Chill", "Rush")
    inputs = SearchInputs(
        timed_song=song,
        curves=curves,
        color_flags=c_flags,
        item_stats=item_stats,
        slot_start=slot_start,
        slot_count=slot_count,
        base_fixed_stats_arr=fixed,
        ftff_shortlist=ftff_shortlist(
            payload, reach=reachable_ftff_keys(item_stats, slot_start, slot_count, fixed), color_flags=c_flags
        ),
    )
    gear_rank = np.arange(item_stats.shape[0], dtype=np.int32)
    mini_sig = np.arange(item_stats.shape[0], dtype=np.int32)
    evaluate = _cpu_eval_factory(inputs)
    scanner = cpu_voronoi_scanner(curves)
    limit = 2

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    bf_fg_rows = score_fg_base_components(
        base_components=bf_st, song=song, curves=curves, selected_color="Rush", scoring_bundle=bundle, memo=GemMemo()
    )
    bf_elig = _eligible_fg_map(all_genomes, bf_res[:, 0], bf_st, bf_fg_rows, gear_rank, mini_sig)

    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, limit), voronoi_scan=scanner
    )
    exact_base = solve_base_exact(inputs, payload, (gear_rank, mini_sig), evaluate, limit=limit, callbacks=callbacks)
    # Prove the counterexample preconditions: Base top-2 has 0 eligible loadouts, and true FG #1 < Base #2!
    elig_in_base_top2 = _eligible_fg_map(
        exact_base.selection.genomes,
        exact_base.selection.scores,
        exact_base.selection.base_stats,
        bf_fg_rows,
        gear_rank,
        mini_sig,
    )
    assert len(elig_in_base_top2) == 0
    assert len(bf_elig) == 1
    assert max(bf_elig.values()) < int(exact_base.selection.scores[-1])

    pincer = cpu_voronoi_pincer_scanner(curves, payload)
    fg_memo = GemMemo()

    def cpu_fg(bc, fl):
        return score_fg_base_components(
            base_components=bc,
            song=song,
            curves=curves,
            selected_color="Rush",
            scoring_bundle=bundle,
            floors=fl,
            memo=fg_memo,
        )

    exact_fg = solve_fg_exact(
        inputs,
        exact_base.selection,
        (bundle, payload),
        limit=limit,
        context=_reference_context(exact_base.dual, pincer, cpu_fg_pincer_extractor(inputs.curves), evaluate, cpu_fg),
    )
    got_elig = _collect_exact_fg_eligible(exact_base, exact_fg, gear_rank, mini_sig)
    _assert_ranked_leaderboard_matches(got_elig, bf_elig, limit)

    # A single swap fills a one-place board. With no eligible Base center, the
    # large-pool search must still sample timing pairs before proving the board.
    from dataclasses import replace

    from gear_optimizer.solver import exact_fg as search

    sampled = []
    timing_seeds = search.timing_seeds

    def record_seeds(*args):
        seeds = timing_seeds(*args)
        sampled.extend(seeds.tolist())
        return seeds

    monkeypatch.setattr(search, "timing_seeds", record_seeds)
    dual = replace(exact_base.dual, seed_pool=tuple(a[:0] for a in exact_base.dual.seed_pool))
    board = solve_fg_exact(
        inputs, exact_base.selection, (bundle, payload), limit=1,
        context=_reference_context(dual, pincer, cpu_fg_pincer_extractor(curves), evaluate, cpu_fg),
    )
    assert sampled
    _assert_ranked_leaderboard_matches(_collect_exact_fg_eligible(exact_base, board, gear_rank, mini_sig), bf_elig, 1)


def test_base_stream_size_does_not_restart_the_search(monkeypatch):
    """A full buffer must submit candidates and resume the same proof, even without a score floor."""
    inputs, rank, sig = _synthetic_inputs("Rush", "Chill", n_minis=3, n_notes=80, gear_counts=(2,) * 6)
    # Keep low-FT and low-FF alternatives on the same scoring surface.
    inputs.item_stats[:, 3:5] //= 16
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    reach = reachable_ftff_keys(inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr)
    inputs.ftff_shortlist = ftff_shortlist(payload, reach=reach, color_flags=inputs.color_flags)
    evaluate = _cpu_eval_factory(inputs)
    genomes = _all_legal_genomes(inputs)
    limit = len(genomes)
    expected = select_top_effective(genomes, *evaluate(genomes, 0, None), rank, sig, limit)
    seed = cpu_seed_and_polish(inputs, evaluate, rank, sig, limit)
    scan = cpu_voronoi_scanner(inputs.curves)

    def run(size):
        monkeypatch.setattr("gear_optimizer.solver.exact_base.MAX_GENOMES", size)
        scans, batches = [], []

        def count_scan(surfaces, relief, vertices, box, params):
            # Every price vector must refer to the same reachable FT/FF pair.
            _, bounds = surfaces
            np.testing.assert_array_equal(bounds[:, ::2], bounds[:, 1::2])
            np.testing.assert_allclose(relief, -bounds[:, ::2] @ vertices[1][:, 3:5].T)
            scans.append((box, params, len(vertices[0])))
            return scan(surfaces, relief, vertices, box, params)

        def score(rows, floor, submitted):
            batches.append(len(rows))
            return evaluate(rows, floor, submitted)

        result = solve_base_exact(
            inputs,
            payload,
            (rank, sig),
            score,
            limit=limit,
            callbacks=ExactCallbacks(seed_and_polish=seed, voronoi_scan=count_scan),
        )
        np.testing.assert_array_equal(result.selection.genomes, expected.genomes)
        np.testing.assert_array_equal(result.selection.results, expected.results)
        assert batches and max(batches) <= size
        return scans, sum(batches)

    wide_scans, count = run(limit * 32)
    assert count > 3
    assert run(3) == (wide_scans, count)


@pytest.mark.parametrize(
    ("seed", "minis", "chunk", "scans"),
    [(42, 6, 3, 5), (2, 6, 3, 4), (2, 6, 64, 4), (42, 8, 3, 4), (42, 6, 256, 1), (2, 6, 256, 1)],
)
def test_chunked_streaming_and_fever_bands_match_bruteforce(tmp_path, monkeypatch, seed, minis, chunk, scans):
    """Check an unchanged floor, a successful probe and disjoint fever bands against exhaustive search."""
    inputs, gear_rank, mini_sig = _synthetic_inputs(
        "Rush", "Chill", seed=seed, mode="precise", n_minis=minis, burst_chart=True
    )
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)
    limit = 15

    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    bf_sel = select_top_effective(all_genomes, bf_res, bf_st, gear_rank, mini_sig, limit)
    bf_base_by_eff = {
        _eff_key(g, gear_rank, mini_sig): int(sc)
        for g, sc in zip(bf_sel.genomes.tolist(), bf_sel.scores.tolist(), strict=True)
    }
    bf_fg_rows = score_fg_base_components(
        base_components=bf_st,
        song=inputs.timed_song,
        curves=inputs.curves,
        selected_color="Rush",
        scoring_bundle=bundle,
        memo=GemMemo(),
    )
    bf_fg_elig = _eligible_fg_map(all_genomes, bf_res[:, 0], bf_st, bf_fg_rows, gear_rank, mini_sig)
    assert len(bf_fg_elig) > 0

    scanner = cpu_voronoi_scanner(inputs.curves)
    scan = cpu_voronoi_pincer_scanner(inputs.curves, payload)
    exact_scans = []

    def pincer(timeline, surfaces, prices, box, params, spans):
        sub, _, stride, timing = params[7:]
        result = scan(timeline, surfaces, prices, box, params, spans)
        if sub and stride == 1:
            exact_scans.append((params[0], timing, box, len(prices[0]), result[-1]))
        return result

    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, gear_rank, mini_sig, limit), voronoi_scan=scanner
    )

    monkeypatch.setattr("gear_optimizer.solver.exact_base.MAX_GENOMES", 16)
    monkeypatch.setattr("gear_optimizer.solver.exact_regions.FG_MAX_BATCH", chunk)
    exact_base = solve_base_exact(
        inputs, payload, (gear_rank, mini_sig), evaluate, limit=limit, callbacks=callbacks
    )
    got_base_by_eff = {
        _eff_key(g, gear_rank, mini_sig): int(sc)
        for g, sc in zip(exact_base.selection.genomes.tolist(), exact_base.selection.scores.tolist(), strict=True)
    }
    _assert_ranked_leaderboard_matches(got_base_by_eff, bf_base_by_eff, limit)

    fg_memo = GemMemo()

    def cpu_fg(bc, fl):
        return score_fg_base_components(
            base_components=bc,
            song=inputs.timed_song,
            curves=inputs.curves,
            selected_color="Rush",
            scoring_bundle=bundle,
            floors=fl,
            memo=fg_memo,
        )

    # On seed 2 the larger prefix contains enough new winners to raise the floor.
    exact_fg = solve_fg_exact(
        inputs,
        exact_base.selection,
        (bundle, payload),
        limit=limit,
        context=_reference_context(exact_base.dual, pincer, cpu_fg_pincer_extractor(inputs.curves), evaluate, cpu_fg),
    )
    got_fg_elig = _collect_exact_fg_eligible(exact_base, exact_fg, gear_rank, mini_sig)
    _assert_ranked_leaderboard_matches(got_fg_elig, bf_fg_elig, limit)
    assert len(exact_scans) == scans
    assert all(scan[1] for scan in exact_scans)
    if scans > 2:
        # An interior peak leaves two neighboring bands, an edge peak one. Cover every live subbox once.
        first, refined, *children = exact_scans
        if chunk == 64:
            assert refined[0] > first[0]
        else:
            assert refined[0] == first[0]
        assert refined[3] > first[3]
        assert all(child[3] == refined[3] for child in children)
        bands = [child[2] for child in children]
        slacks, caps, minima, _, _ = refined[-1]
        active = np.any(slacks > -1e18, axis=1)
        assert active.any()
        for low, high in zip(minima[active], caps[active], strict=True):
            assert sum(
                x0 <= low[0] <= high[1] <= x1 and y0 <= low[1] <= high[2] <= y1 for x0, x1, y0, y1 in bands
            ) == 1


@pytest.mark.gpu
@pytest.mark.parametrize("n_minis", [3, 5])
def test_gpu_exact_bnb_and_fg_match_bruteforce_end_to_end(tmp_path, n_minis):
    """End-to-end production GPU parity: runs solve_base_exact and solve_fg_exact through the real GPU callbacks
    (`eval_genomes`, `eval_seed_and_polish`, `voronoi_scan`, `voronoi_pincer_scan`, `eval_fg_batch`) vs brute force."""
    from gear_optimizer.gpu.fg_scoring import eval_fg_batch
    from gear_optimizer.gpu.fg_extract import extract_fg_pincer_gpu
    from gear_optimizer.gpu.exact_search import eval_genomes, eval_seed_and_polish, voronoi_pincer_scan, voronoi_scan

    inputs, gear_rank, mini_sig = _synthetic_inputs(
        "Rush", "Chill", seed=1337, mode="precise", n_minis=n_minis, burst_chart=True
    )
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    cpu_eval = _cpu_eval_factory(inputs)
    limit = 10

    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = cpu_eval(all_genomes, 0, None)
    bf_sel = select_top_effective(all_genomes, bf_res, bf_st, gear_rank, mini_sig, limit)
    bf_base_by_eff = {
        _eff_key(g, gear_rank, mini_sig): int(sc)
        for g, sc in zip(bf_sel.genomes.tolist(), bf_sel.scores.tolist(), strict=True)
    }
    bf_fg_rows = score_fg_base_components(
        base_components=bf_st,
        song=inputs.timed_song,
        curves=inputs.curves,
        selected_color="Rush",
        scoring_bundle=bundle,
        memo=GemMemo(),
    )
    bf_fg_elig = _eligible_fg_map(all_genomes, bf_res[:, 0], bf_st, bf_fg_rows, gear_rank, mini_sig)
    assert len(bf_fg_elig) > 0

    def never_abort():
        return False

    def gpu_eval(genomes, min_floor, on_sub):
        return eval_genomes(inputs, genomes, never_abort, min_floor=min_floor, on_submitted=on_sub)

    def gpu_seed(centers, on_sub):
        return eval_seed_and_polish(inputs, centers, never_abort, on_submitted=on_sub)

    def gpu_scan(surfaces, relief, vertices, box, params):
        return voronoi_scan(surfaces, relief, vertices, box, params, never_abort)

    def gpu_pincer(request):
        return voronoi_pincer_scan(request, never_abort)

    exact_base = solve_base_exact(
        inputs,
        payload,
        (gear_rank, mini_sig),
        gpu_eval,
        limit=limit,
        callbacks=ExactCallbacks(seed_and_polish=gpu_seed, voronoi_scan=gpu_scan),
    )
    got_base_by_eff = {
        _eff_key(g, gear_rank, mini_sig): int(sc)
        for g, sc in zip(exact_base.selection.genomes.tolist(), exact_base.selection.scores.tolist(), strict=True)
    }
    _assert_ranked_leaderboard_matches(got_base_by_eff, bf_base_by_eff, limit)

    def gpu_fg(bc, fl):
        return eval_fg_batch(bc, inputs.timed_song, "Rush", bundle, floors=fl, abort_requested=never_abort)

    def gpu_extract(request):
        return extract_fg_pincer_gpu(request, never_abort)

    from gear_optimizer.gpu.exact_search import eval_base_then_fg

    def gpu_bulk(rows, floor):
        return eval_base_then_fg(inputs, rows, bundle, floor, never_abort)

    exact_fg = solve_fg_exact(
        inputs,
        exact_base.selection,
        (bundle, payload),
        limit=limit,
        context=FgSearchContext(exact_base.dual, gpu_pincer, gpu_extract, gpu_fg, gpu_bulk),
    )
    got_fg_elig = _collect_exact_fg_eligible(exact_base, exact_fg, gear_rank, mini_sig)
    _assert_ranked_leaderboard_matches(got_fg_elig, bf_fg_elig, limit)


def test_fg_unsorted_gear_rank_across_slots_matches_bruteforce(tmp_path):
    """Unsorted gear ranks must still identify the same eligible loadout in Base and FG."""
    inputs, gear_rank, mini_sig = _synthetic_inputs(
        "Rush", "Chill", seed=42, mode="precise", n_minis=5, burst_chart=True
    )
    # Reverse gear_rank so every valid loadout has strictly descending `gear_rank[g[:6]]`.
    rev_rank = (int(gear_rank.max()) - gear_rank).astype(np.int32)
    payload = build_timeline_payload(inputs.timed_song, inputs.curves)
    evaluate = _cpu_eval_factory(inputs)
    limit = 10

    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(inputs.timed_song, inputs.curves)
        bundle = load_scoring_bundle(inputs.timed_song, inputs.curves)

    all_genomes = _all_legal_genomes(inputs)
    bf_res, bf_st = evaluate(all_genomes, 0, None)
    bf_fg_rows = score_fg_base_components(
        base_components=bf_st,
        song=inputs.timed_song,
        curves=inputs.curves,
        selected_color="Rush",
        scoring_bundle=bundle,
        memo=GemMemo(),
    )
    bf_elig = _eligible_fg_map(all_genomes, bf_res[:, 0], bf_st, bf_fg_rows, rev_rank, mini_sig)
    assert len(bf_elig) >= limit

    callbacks = ExactCallbacks(
        seed_and_polish=cpu_seed_and_polish(inputs, evaluate, rev_rank, mini_sig, limit),
        voronoi_scan=cpu_voronoi_scanner(inputs.curves),
    )
    exact_base = solve_base_exact(inputs, payload, (rev_rank, mini_sig), evaluate, limit=limit, callbacks=callbacks)
    fg_memo = GemMemo()

    def cpu_fg(bc, fl):
        return score_fg_base_components(
            base_components=bc,
            song=inputs.timed_song,
            curves=inputs.curves,
            selected_color="Rush",
            scoring_bundle=bundle,
            floors=fl,
            memo=fg_memo,
        )

    exact_fg = solve_fg_exact(
        inputs,
        exact_base.selection,
        (bundle, payload),
        limit=limit,
        context=_reference_context(
            exact_base.dual,
            cpu_voronoi_pincer_scanner(inputs.curves, payload),
            cpu_fg_pincer_extractor(inputs.curves),
            evaluate,
            cpu_fg,
        ),
    )
    got_elig = _collect_exact_fg_eligible(exact_base, exact_fg, rev_rank, mini_sig)
    _assert_ranked_leaderboard_matches(got_elig, bf_elig, limit)


def test_signed_vertex_and_dfs_keep_the_first_three_distinct_minis_on_a_tie():
    from gear_optimizer.solver.exact_dfs import _piece_bounds
    from gear_optimizer.solver.lagrangian_dual import NO_FIXED_STATS, eval_vertex

    starts = np.array([0, 2, 3, 4, 5, 6, 7, 12], dtype=np.int64)
    items = np.zeros((12, 7), dtype=np.int64)
    items[:, 2] = np.arange(len(items))
    items[7:, 5] = [1, 3, 2, 3, 4]
    items[7:, 1] = [0, 2, 0, 2, 4]  # Weighted worths 2, 4, 4, 4, 4.
    gems = np.zeros((7, 7), dtype=np.int64)
    gems[:, 1] = 1  # Every gem has negative worth. None should contribute.
    prices = np.array([0.0, -1.0, 0.0, 0.0, 0.0])
    used, winners = np.empty(5), np.empty(9, dtype=np.int64)
    value = eval_vertex((items, starts, gems, NO_FIXED_STATS), np.array([4., 4.]), (0, 1), prices, used, winners, True)
    assert value == 16
    np.testing.assert_array_equal(winners, [0, 2, 3, 4, 5, 6, 8, 9, 10])
    np.testing.assert_array_equal(used, items[winners, :5].sum(axis=0))
    _, _, best, indices = _piece_bounds(items, starts, prices[None, :])
    np.testing.assert_array_equal(best[0], [4, 4, 4])
    np.testing.assert_array_equal(indices[0], [8, 9, 10])


def test_reduced_dual_pools_preserve_exact_caps():
    from gear_optimizer.solver.exact_dual import _eval_10p_caps_batch, _reduce_dual_space
    from gear_optimizer.solver.lagrangian_dual import eval_vertex

    rng = np.random.default_rng(819)
    slot = rng.integers(-20, 50, (14, 6))
    dominated = slot[0] - 1
    weaker_elem = slot[0].copy()
    weaker_elem[5] -= 2
    rows = np.vstack((dominated, weaker_elem, *(slot[0] for _ in range(4)), slot, slot[0] + 1))
    starts = np.arange(8, dtype=np.int64) * len(rows)
    items = np.concatenate([rows + index for index in range(7)])
    ids = np.arange(1, len(items) + 1, dtype=np.int32)
    full = (items, starts, rng.integers(0, 5, (6, 6)), np.zeros(6, dtype=np.int64))
    nn = _reduce_dual_space(full, ids, signed=False)
    signed = _reduce_dual_space(full, ids, signed=True)
    for reduced in (nn, signed):
        assert len(reduced.orig_ids) < len(ids)
        np.testing.assert_array_equal(reduced.space[0], items[reduced.orig_ids - 1])
    points = stat_curves().f64["Perfect Points"]
    pp_box = (0, 160)
    used, win = np.empty(5), np.empty(9, dtype=np.int64)
    for prices in np.vstack((np.zeros(5), np.eye(5), rng.uniform(0, 8, (32, 5)))):
        want = eval_vertex(full, points, pp_box, prices, used, win)
        got = eval_vertex(nn.space, points, pp_box, prices, used, win)
        assert np.float64(got).tobytes() == np.float64(want).tobytes()
    lams = np.vstack((np.zeros(5), rng.uniform(-8, 8, (32, 5))))
    mus = np.vstack((np.zeros(5), rng.uniform(0, 3, (32, 5))))
    want = _eval_10p_caps_batch(full, points, pp_box, 130, lams, mus)
    got = _eval_10p_caps_batch(signed.space, points, pp_box, 130, lams, mus)
    assert [a.tobytes() for a in got] == [a.tobytes() for a in want]


def test_piece_compaction_respects_every_vertex_and_distinct_minis():
    from gear_optimizer.solver.exact_dfs import _piece_bounds, _prep_piece_tables

    starts = np.array([0, 2, 3, 4, 5, 6, 7, 12], dtype=np.int64)
    ids = np.arange(starts[-1], dtype=np.int32)
    items = np.zeros((len(ids), 6), dtype=np.int64)
    items[1, 0] = -4
    items[7:, :2] = [[5, 1], [4, 4], [3, 5], [1, 3], [0, 0]]
    prices = np.eye(5)[:2].copy()
    bounds = _piece_bounds(items, starts, prices)

    compact, tables, _ = _prep_piece_tables(items, starts, ids, ids, bounds, 1, np.array([1.0, 2.0]), (0, False))
    np.testing.assert_array_equal(compact, [0, 1, 2, 3, 4, 5, 6, 9])
    np.testing.assert_array_equal(tables[1], [0, 2, 3, 4, 5, 6])
    np.testing.assert_array_equal(tables[7], [9, 8, 7])
    np.testing.assert_array_equal(tables[3], [12, 12])
    assert _prep_piece_tables(items, starts, ids, ids, bounds, 1, np.array([0.0, 0.0]), (0, False)) is None


@pytest.mark.parametrize("ft_penalty", [0, -5])
def test_piece_timing_bounds_match_distinct_mini_and_gear_completions(ft_penalty):
    from gear_optimizer.solver.exact_dfs import _piece_bounds, _prep_piece_tables

    # The only mini with FT displaces one of the three highest FF minis.
    starts = np.array([0, 1, 2, 3, 4, 5, 7, 12], dtype=np.int64)
    items = np.zeros((starts[-1], 6), dtype=np.int64)
    items[5:, 3:5] = [[4, 0], [ft_penalty, 8], [120, 0], [0, 36], [0, 32], [0, 30], [0, -1]]
    ids = np.arange(len(items), dtype=np.int32)
    bounds = _piece_bounds(items, starts, np.zeros((1, 5)))
    _, _, stats = _prep_piece_tables(items, starts, ids, ids, bounds, 0, np.zeros(1), (125, False))
    ff = stats[3]
    triples = [items[list(t), 3:5].sum(axis=0) for t in combinations(range(7, 12), 3)]
    for depth, gear in ((5, items[5:7, 3:5]), (6, np.zeros((1, 2), dtype=int))):
        totals = np.array([a + b for a, b in product(gear, triples)])
        for need in range(126):
            possible = totals[totals[:, 0] >= need, 1]
            if len(possible):
                assert ff[depth, need] >= possible.max()
                if ft_penalty == 0:
                    assert ff[depth, need] == possible.max()
            elif ft_penalty == 0:
                assert ff[depth, need] < 0
    assert ff[6, 0] == 98
    assert ff[6, 120] == 68


def test_fused_hits_keep_each_row_through_ties_and_cutoff_changes():
    from types import SimpleNamespace

    from gear_optimizer.gpu.batches import unpack_fused
    from gear_optimizer.solver.exact_fg_scoring import FgBoard

    # Two distinct loadouts can have identical totals. The middle row only ties its Base.
    pool = SimpleNamespace(frontier_offsets=np.array([0]), pattern_ids=np.array([0]),
                           pattern_words=np.zeros((1, 8), np.int32), counts=np.zeros((1, 3), np.int32))
    bundle = SimpleNamespace(pool=pool)
    ids = np.arange(16, dtype=np.int32)
    genomes = np.tile(ids[:9], (6, 1))
    genomes[:, 0] = ids[9:15]
    packed = np.zeros((6, 22), dtype=np.int32)
    packed[:, 0] = [100, 90, 100, 99, 130, 110]
    packed[:, 8] = [80, 90, 80, 70, 80, 90]
    packed[:, 15] = [1, 2, 1, 3, 4, 5]
    _, _, hits = unpack_fused(bundle, packed[:3], 100)
    assert [i for i, _, _ in hits] == [0, 2]
    empty = SimpleNamespace(genomes=genomes[:0], results=packed[:0, 8:15], base_stats=packed[:0, 15:])
    dual = SimpleNamespace(gear_rank=ids, mini_sig=ids, seed_pool=(empty.genomes, empty.results, empty.base_stats))
    floors = []

    def bulk(rows, floor):
        floors.append(floor)
        return unpack_fused(bundle, packed[rows[:, 0] - 9], floor)

    board = FgBoard(empty, FgSearchContext(dual, None, None, lambda *_: {}, bulk), 2)
    board.score(genomes[[0, 0, 1, 2]])
    assert board.cutoff == 100
    assert board.result(0).outside_loadouts[0][:, 0].tolist() == [9, 11]
    board.score(genomes[3:4])
    board.score(genomes[[0, 4, 3, 5]])
    assert floors == [0, 100, 100]
    assert board.cutoff == 110
    result = board.result(0)
    assert result.outside_loadouts[0][:, 0].tolist() == [13, 14]
    assert result.refill().outside_loadouts[0][:, 0].tolist() == [13, 14, 9, 11]


def test_fg_seed_hits_must_beat_each_rows_own_base():
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_fg_scoring import FgBoard

    ids = np.arange(10, dtype=np.int32)
    genomes = np.array([ids[:9], ids[1:]])
    results = np.zeros((2, 7), np.int32)
    results[:, 0] = [10, 20]
    stats = np.zeros_like(results)
    dual = SimpleNamespace(gear_rank=ids, mini_sig=ids, seed_pool=(genomes, results, stats))
    empty = SimpleNamespace(genomes=genomes[:0], results=results[:0], base_stats=stats[:0])

    def evaluate(rows, floors):
        np.testing.assert_array_equal(floors, [11, 21])
        return {tuple(rows[0]): SimpleNamespace(inner_row=(20,))}

    board = FgBoard(empty, FgSearchContext(dual, None, None, evaluate, None), 2)
    assert board.cutoff == 0
    np.testing.assert_array_equal(board.result(0).outside_loadouts[0], genomes[:1])


def test_fg_scoring_uses_both_floors_in_one_pass_and_skips_repeats():
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_fg_scoring import FgBoard

    inputs, rank, sig = _synthetic_inputs("Rush", "Flow", gear_counts=(3, 1, 1, 1, 1, 1), n_minis=3)
    genomes = _all_legal_genomes(inputs)
    _, stats = _cpu_eval_factory(inputs)(genomes, 0, None)
    keys = list(map(tuple, stats.tolist()))
    fg = dict(zip(keys, [150, 100, 130], strict=True))
    base = np.zeros((3, 7), np.int32)
    base[:, 0] = [110, 110, 140]
    dual = SimpleNamespace(gear_rank=rank, mini_sig=sig, seed_pool=(genomes[:0], base[:0], stats[:0]))
    empty = SimpleNamespace(genomes=genomes[:0], results=base[:0], base_stats=stats[:0])

    def run(floor):
        calls = []

        def evaluate(rows, min_floor, on_submitted):
            np.testing.assert_array_equal(rows, genomes)
            assert min_floor == 0 and on_submitted is None
            calls.append(("base", len(rows)))
            return base, stats

        def evaluate_fg(rows, floors):
            if not len(rows):
                return {}
            calls.append(("fg", list(floors)))
            return {
                tuple(row): SimpleNamespace(inner_row=(fg[tuple(row)],))
                for row, req in zip(rows.tolist(), floors, strict=True) if fg[tuple(row)] >= req
            }

        context = _reference_context(dual, None, None, evaluate, evaluate_fg)
        board = FgBoard(empty, context, 1)
        board.cutoff = floor
        board.score(np.concatenate((genomes, genomes[::-1])))
        board.score(genomes)
        assert len(board.scored) == len(genomes)
        assert board.cutoff == 150
        assert len(board.eligible) == 1
        score, key, genome, result, totals = next(iter(board.eligible.values()))
        assert key == keys[0]
        return calls, (score, key, genome, result.tobytes(), totals.tobytes())

    early, first = run(0)
    late, second = run(120)
    assert early == [("base", 3), ("fg", [111, 111, 141])]
    assert late == [("base", 3), ("fg", [120, 120, 141])]
    assert first == second


def test_base_peak_checks_every_surface_against_the_multiplier_grid():
    from gear_optimizer.solver.exact_dual import _ceiling_peak
    from gear_optimizer.rules import STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_FEVER

    # The best surface is between the sampled indices of the old coarse scan.
    rng = np.random.default_rng(220)
    slopes = rng.uniform(1, 5, (67, 4))
    slopes[1] += 5
    offsets = np.arange(len(slopes) + 1) * 2
    prices = rng.uniform(0, 5, (3, 5))
    values = rng.uniform(1900, 2300, 3)
    relief = rng.uniform(-120, 0, (offsets[-1], 3))
    curves = stat_curves().f64
    cm, fm = curves["Combo Multiplier"], curves["Fever Multiplier"]
    step = min(STAT_GEM_GAIN_NORMAL, STAT_GEM_GAIN_FEVER)
    for box in [(0, 160, 0, 160), (17, 60, 71, 92), (158, 158, 160, 160)]:
        a, b, c, d = slopes.T[:, :, None, None]
        x0, x1, y0, y1 = box
        x = np.arange(x0, x1 + 1, step)[:, None]
        y = np.arange(y0, y1 + 1, step)
        shape = (a * cm[x] + c) * fm[y] + (b * cm[x] + d)
        intercept = values + relief.reshape(len(slopes), 2, -1).max(axis=1)
        bound = np.min(intercept[:, None, None, :] - prices[:, 1] * x[..., None] - prices[:, 2] * y[:, None], axis=-1)
        scores = shape * bound
        score, u, i, j = _ceiling_peak(slopes, offsets, (cm, fm), box, (values, prices, relief))
        assert u == 1
        assert score == scores.max() == scores[u, (i - x0) // step, (j - y0) // step]


def test_pincer_frontier_preserves_crossings_ties_and_distinct_timing_cells():
    from gear_optimizer.solver.exact_regions import _pincer_frontier

    curves = stat_curves().f64
    combo, fever = curves["Combo Multiplier"], curves["Fever Multiplier"]
    # Two rows can be popped by the third. The fourth trades score for lower Great loss,
    # the fifth crosses it inside the box and the final row belongs to a separate cell.
    eff = np.array(
        [
            [0, 0, 0, 8],
            [0, 0, 0, 9],
            [0, 0, 0, 10],
            [0, 0, 0, 9],
            [1, 0, 0, 0],
            [1, 0, 0, 0],
            [0, 0, 0, 1],
        ],
        dtype=np.float32,
    )
    great = np.zeros_like(eff)
    great[:, 3] = [2, 3, 2, 1, 1, 1, 5]
    mm = np.array([[40, 40, 50, 50]] * 6 + [[40, 40, 51, 51]], dtype=np.int32)
    keep = _pincer_frontier(eff, great, mm, combo, fever, (0, 160, 0, 160), 0.0, 150.0)
    np.testing.assert_array_equal(keep, [2, 3, 4, 6])
    for i in set(range(len(mm))) - set(keep):

        def bounds(row):
            a, b, c, d = row
            return (a * combo[:, None] + c) * fever + b * combo[:, None] + d

        assert any(
            np.array_equal(mm[i], mm[k])
            and np.all(bounds(eff[k]) >= bounds(eff[i]))
            and np.all(bounds(great[k]) <= bounds(great[i]))
            for k in keep
        )


def test_pincer_tradeoff_depends_on_floor_and_largest_child_cost():
    from gear_optimizer.solver.exact_regions import _pincer_frontier

    curves = stat_curves().f64
    combo, fever = curves["Combo Multiplier"], curves["Fever Multiplier"]
    eff = np.array([[1, 0, 0, 110], [1, 0, 0, 109]], dtype=np.float32)
    great = np.array([[0, 0, 0, 2], [0, 0, 0, 1]], dtype=np.float32)
    mm = np.tile(np.array([40, 40, 50, 50], dtype=np.int32), (2, 1))
    phi = combo[:, None] * fever
    for floor, max_cost, expected in ((19000, 150, [0]), (16000, 150, [0, 1]), (19000, 173, [0, 1])):
        keep = _pincer_frontier(eff, great, mm, combo, fever, (0, 160, 0, 160), float(floor), float(max_cost))
        np.testing.assert_array_equal(keep, expected)
        # Enumerate every multiplier pair on both sides of the score crossover.
        for cost in (0, 150, max_cost):
            for power in (140, 150, 160, 173, 200):
                scores = power * (phi + eff[:, 3, None, None]) - cost * great[:, 3, None, None]
                best = scores.max(axis=0)
                live = best >= floor
                np.testing.assert_array_equal(scores[keep].max(axis=0)[live], best[live])


@pytest.mark.parametrize("is_fg", [False, True])
def test_piece_resume_one_row_matches_exhaustive_signed_stats(is_fg):
    from gear_optimizer.solver.exact_bnb import _NO_TIMING, _SUB_BINS
    from gear_optimizer.solver.exact_dfs import _walk_pieces

    starts = np.array([0, 2, 3, 4, 5, 6, 8, 13], dtype=np.int64)
    ids = np.arange(starts[-1], dtype=np.int32)
    items = np.zeros((len(ids), 6), dtype=np.int64)
    items[[0, 1, 6, 7], 1:5] = [[-5, 0, 8, 0], [3, 0, 0, 8], [0, 0, 0, 6], [0, 0, 6, 0]]
    items[8:, 1:5] = [[8, 0, 1, 0], [0, 0, 5, 3], [0, 2, 4, 9], [0, 0, 3, 4], [2, 0, -2, 8]]
    space = (items, starts, np.zeros((1, 6), dtype=np.int64), np.zeros(6, dtype=np.int64))
    prices = np.zeros((1, 5))
    cap = np.array([[160, 5, 160, 160, 160]], dtype=np.int32)
    pre = np.array([[10, 10] if is_fg else [0, 0]], dtype=np.int32)
    sub = np.full((_SUB_BINS, 1), -1.0e18)
    sub[0] = 0.0
    pieces = (
        np.zeros((1, 1)),
        cap,
        pre,
        sub,
        np.repeat(cap, _SUB_BINS, axis=0),
        np.zeros((_SUB_BINS, 4), dtype=np.int32),
        np.repeat(pre, _SUB_BINS, axis=0),
        _NO_TIMING,
    )
    expected = []
    for first, last, minis in product(range(2), (6, 7), combinations(range(8, 13), 3)):
        row = (first, 2, 3, 4, 5, last, *minis)
        stats = items[list(row)].sum(axis=0)
        if stats[1] <= cap[0, 1] and np.all(stats[3:5] >= pre[0]):
            expected.append(row)
    rows = []

    def collect(batch):
        rows.extend(map(tuple, batch.tolist()))
        return 0.0

    args = space, (ids, ids), prices, pieces, is_fg
    prefix, complete = _walk_pieces(args, 1)
    assert not complete and len(prefix) == 1
    full, complete = _walk_pieces(args, len(expected))
    assert complete
    np.testing.assert_array_equal(prefix, full[:1])
    remaining, complete = _walk_pieces(args, 1, collect)
    assert complete and remaining.shape == (0, 9)
    assert len(expected) > 1
    assert sorted(rows) == sorted(expected)
    assert sorted(map(tuple, full.tolist())) == sorted(expected)


def _one_fg_piece(slack):
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_bnb import _SUB_BINS

    starts = np.array([0, 4, 5, 6, 7, 8, 9, 12], dtype=np.int64)
    ids = np.arange(12, dtype=np.int32)
    space = np.zeros((12, 6), dtype=np.int64), starts, np.zeros((6, 6), dtype=np.int64), np.zeros(6, dtype=np.int64)
    caps = np.full((_SUB_BINS, 5), 160, dtype=np.int32)
    pre = np.zeros((_SUB_BINS, 2), dtype=np.int32)
    sub = np.full((_SUB_BINS, 1), -1.0e18)
    sub[0] = slack
    cells = np.array([[0, 0, 0, 0, 0, 0, 160, 160]], dtype=np.int32)
    bins = sub, caps, np.zeros((_SUB_BINS, 4), dtype=np.int32), pre, cells
    scan = PincerScanResult(sub[:1].copy(), None, None, None, caps[:1], pre[:1], None, None, bins)
    return SimpleNamespace(space=space, orig_ids=ids, mini_sig=ids), np.zeros((1, 5)), scan


def test_budgeted_direct_walk_leaves_proof_bounds_intact_on_overflow():
    from gear_optimizer.solver.exact_dfs import _walk_pieces
    from gear_optimizer.solver.exact_regions import _pincer_pieces

    dual, prices, scan = _one_fg_piece(300.0)
    bounds = _pincer_pieces(scan)
    dual.space[0][:4, 5] = [300, 200, 100, 0]
    args = dual.space, (dual.orig_ids, dual.mini_sig), prices, bounds, True
    # A budgeted pass stops cleanly at raw_limit without mutating proof bounds, returning all rows seen so far.
    partial, done = _walk_pieces(args, 4, raw_limit=2)
    assert not done
    np.testing.assert_array_equal(partial[:, 0], [0, 1])
    rows, done = _walk_pieces(args, 4)
    assert done
    np.testing.assert_array_equal(rows[:, 0], [0, 1, 2, 3])


def test_fg_stream_only_charges_threshold_growth_above_slab():
    from gear_optimizer.solver.exact_regions import _pincer_pieces, _stream_fg_pieces

    dual, prices, scan = _one_fg_piece(2.0)
    board = [0.0]
    updates = iter((90.0, 101.0, 103.0, 103.0))

    def score(rows):
        assert len(rows) == 1
        board.append(next(updates))

    # Raising the board to 90 costs no slack, then 101 costs one. The fourth row is already in flight when 103 excludes the remaining rows.
    args = dual.space, (dual.orig_ids, dual.mini_sig), prices, _pincer_pieces(scan), True
    _stream_fg_pieces(args, 1, lambda: max(100.0, board[-1]), score, 1.0)
    assert board == [0.0, 90.0, 101.0, 103.0, 103.0]


def test_fg_refill_requires_proof_through_the_doubled_cutoff_and_keeps_ties():
    from gear_optimizer.solver.exact_fg_scoring import _rank_fg

    # The first row is already on the Base board. The two remaining ties span rank four.
    scores = (110, 80, 90, 70, 100, 70, 60)
    elig = {bytes([i]): (v, (), (i,) * 9, (i,) * 7, (i,) * 7) for i, v in enumerate(scores)}
    base = {bytes([0])}
    first = _rank_fg({}, elig, base, limit=2, proof_floor=70)
    assert first.unsearched_score == 90
    assert first.outside_loadouts[0][:, 0].tolist() == [4, 2]
    refill = first.refill()
    assert refill.unsearched_score == 70
    assert refill.refill is None
    for rows in refill.outside_loadouts:
        assert rows[:, 0].tolist() == [4, 2, 1, 3, 5]
    assert _rank_fg({}, elig, base, limit=2, proof_floor=71).refill is None
    empty = _rank_fg({}, elig, set(elig), limit=2, proof_floor=0)
    assert [a.shape for a in empty.outside_loadouts] == [(0, 9), (0, 7), (0, 7)]


def test_reverse_timing_grid_preserves_every_gem_reachable_cell():
    from gear_optimizer.rules import GEM_BUDGET, MAX_STAT, STAT_GEM_GAIN_FEVER
    from gear_optimizer.solver.exact_dfs import _timing_grid, _timing_ok

    # Admit all the raw pairs below, including negative inputs that can saturate at 160.
    cells = np.array(
        [
            [0, 4, -10, -10, 0, 0, 10, 10],
            [4, 4, -10, -10, 0, 0, 8, 8],
            [160, 160, -10, -10, 0, 0, 160, 160],
        ],
        dtype=np.int32,
    )
    grid = _timing_grid(cells)
    raw = (-10, -3, -2, -1, 0, 1, 2, 4, 10, 22, 25, 157, 158, 159, 160, 200)
    costs = {}
    for stat in raw:
        for gems in range(GEM_BUDGET + 1):
            post = min(MAX_STAT, max(0, stat + gems * STAT_GEM_GAIN_FEVER))
            costs.setdefault((stat, post), gems)
    for ft, ff in product(raw, repeat=2):
        for t, f, _, _, _, _, cm, fm in cells:
            need = costs.get((ft, t), GEM_BUDGET + 1) + costs.get((ff, f), GEM_BUDGET + 1)
            if need <= GEM_BUDGET:
                assert _timing_ok(np.array([0, cm, fm, ft, ff]), grid)
    assert not _timing_ok(np.array([0, 0, 0, 1, 2]), grid)
    assert not _timing_ok(np.array([0, 0, 0, 22, 25]), grid)


def test_timing_grid_requires_both_pre_gem_floors_on_the_same_cell():
    from gear_optimizer.solver.exact_dfs import _timing_grid, _timing_ok

    cells = np.array([[10, 13, 7, 1, 0, 0, 5, 5], [13, 10, 1, 7, 0, 0, 8, 8]], dtype=np.int32)
    grid = _timing_grid(cells)
    assert not _timing_ok(np.array([0, 0, 0, 4, 4]), grid)
    assert not _timing_ok(np.array([0, 6, 0, 7, 4]), grid)
    assert _timing_ok(np.array([0, 5, 5, 7, 4]), grid)
    assert _timing_ok(np.array([0, 8, 8, 4, 7]), grid)


def test_fg_probe_charges_timing_rejects_but_stream_still_finds_late_winner():
    from gear_optimizer.solver.exact_regions import _pincer_pieces
    from gear_optimizer.solver.exact_dfs import _walk_pieces

    dual, prices, scan = _one_fg_piece(10.0)
    dual.space[0][:4, 5] = [4, 3, 2, 1]
    dual.space[0][3, 3:5] = [1, 1]
    scan.subboxes[4][0, :2] = [4, 4]
    args = dual.space, (dual.orig_ids, dual.mini_sig), prices, _pincer_pieces(scan), True
    # The first two raw rows cannot reach (4, 4) by adding multiples of three.
    prefix, done = _walk_pieces(args, 2, raw_limit=2)
    assert not done and len(prefix) == 0
    band, complete = _walk_pieces(args, 2)
    assert complete and band[:, 0].tolist() == [3]
    winners = []

    def collect(rows):
        winners.extend(rows[:, 0].tolist())
        return 0.0

    _walk_pieces(args, 1, collect)
    assert winners == [3]


def _reference_context(dual, pincer, extract, evaluate, evaluate_fg):
    """Adapt the independent reference implementations to the typed GPU contract."""

    def scan(r):
        d = r.dual
        tables = d.lams, d.mus, d.element_caps, d.free_caps, d.element_cost, d.free_cost
        params = (
            r.threshold,
            r.c_pp,
            r.margin,
            r.min_ft,
            r.min_ff,
            r.w_ov_m_ff,
            r.w_ov_m_ft,
            r.do_sub,
            r.want_alive,
            r.stride,
            r.do_timing,
        )
        return PincerScanResult(*pincer((r.key, r.payload), r.surfaces, tables, r.box, params, r.row_spans))

    def extract_reference(r):
        return extract(
            (r.bundle, (r.key, r.payload)), r.shortlist, r.notes, (*r.cmfm, *r.ftff), r.dual, (r.threshold, r.c_pp)
        )

    def bulk(rows, floor):
        base, stats = evaluate(rows, 0, None)
        required = np.maximum(floor, base[:, 0] + 1)
        scores = evaluate_fg(stats, required)
        hits = [(i, key, scores[key]) for i, key in enumerate(map(tuple, stats.tolist()))
                if key in scores and scores[key].inner_row[0] >= required[i]]
        return base, stats, hits

    return FgSearchContext(dual, scan, extract_reference, evaluate_fg, bulk)


@pytest.mark.parametrize("fixed_ft", [0, -200, 200])
@pytest.mark.parametrize("fixed_ff", [0, 158, 160])
def test_timing_seeds_keep_best_legal_loadout_per_bucket(fixed_ft, fixed_ff):
    from gear_optimizer.solver.exact_regions import timing_seeds

    starts = np.array([0, 2, 3, 4, 5, 6, 7, 12])
    ids = np.array([1, 2, 0, 3, 4, 5, 6, 7, 8, 9, 10, 11], dtype=np.int32)
    items = np.zeros((12, 6), dtype=np.int64)
    items[1, 3] = 5
    items[2, 1] = 3
    items[7:, 3:] = [[0, 0, 100], [5, 0, 6], [0, 3, 2], [0, 3, 4], [5, 3, 1]]
    fixed = np.array([0, 0, 0, fixed_ft, fixed_ff, 0])
    space = items[ids], starts, np.zeros((6, 6)), fixed
    seeds = timing_seeds(space, ids, np.array([1., 2., 1., 0., 0.]))

    def bucket_and_value(picks):
        _, cm, _, ft, ff, value = items[list(picks)].sum(axis=0)
        return (min(160, max(0, fixed_ft) + ft), min(160, fixed_ff + ff)), value + 2 * cm

    expected = {}
    for gear, minis in product((1, 2), combinations(range(7, 12), 3)):
        bucket, value = bucket_and_value((gear, 0, 3, 4, 5, 6, *minis))
        expected[bucket] = max(expected.get(bucket, 0), value)
    assert len(seeds) == len(expected)
    for row in seeds.tolist():
        assert row[0] in (1, 2) and row[1:6] == [0, 3, 4, 5, 6]
        assert 7 <= row[6] < row[7] < row[8] <= 11
    assert dict(map(bucket_and_value, seeds)) == expected


def test_fg_seed_order_does_not_hide_the_only_improvement():
    from types import SimpleNamespace

    from gear_optimizer.solver.exact_fg_scoring import FgBoard

    n = 1025
    ids = np.arange(n + 9, dtype=np.int32)
    genomes = np.tile(ids[:9], (n, 1))
    genomes[:, 0] += ids[:n]
    results = np.zeros((n, 7), np.int32)
    results[:, 0] = np.arange(n, 0, -1)
    stats = np.zeros_like(results)
    stats[-1, 0] = 1
    dual = SimpleNamespace(gear_rank=ids, mini_sig=ids, seed_pool=(genomes, results, stats))
    empty = SimpleNamespace(genomes=genomes[:0], results=results[:0], base_stats=stats[:0])

    def evaluate(rows, floors):
        return {tuple(row): SimpleNamespace(inner_row=(2,)) for row in rows if row[0]}

    board = FgBoard(empty, FgSearchContext(dual, None, None, evaluate, None), 1)
    np.testing.assert_array_equal(board.result(0).outside_loadouts[0], genomes[-1:])
