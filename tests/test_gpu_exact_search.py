"""GPU solver operations (eval_genomes, eval_seed_and_polish, voronoi_scan) and kernel invariants.

Every test verifies exact device semantics (memo collision safety, exhaustive shortlist parity, upload caching,
CPU/GPU Voronoi soundness parity, and fused 2-wave on-device 1-swap polish).
"""

import numpy as np
import pytest
import taichi as ti

from gear_optimizer.gpu import device, fields, exact_search, base_eval_kernels, fg_eval, upload_kernels
from gear_optimizer.gpu.scoring import (
    GpuColorFlags,
    _best_pp_gems,
    _improves,
    exact_gem_search,
    gem_weights,
    gpu_color_flags,
    pair_score,
    reference_bound,
    search_context,
)
from gear_optimizer.rules import GEM_BUDGET, MAX_STAT
from gear_optimizer.solver.base_stats import COLOR_TO_STAT_INDEX
from gear_optimizer.solver.loadout_selection import effective_tables, select_top_effective
from tests.exact_bnb_support import cpu_voronoi_pincer_scanner, cpu_voronoi_scanner
from tests.gpu_support import PRIMARY, SECONDARY, search_inputs, registry, sample_genomes, song

pytestmark = pytest.mark.gpu


def test_eval_genomes_repeats_and_matches_batch_splitting(monkeypatch):
    inputs = search_inputs()
    genomes = sample_genomes(inputs, n=48, seed=17)
    res, stats = exact_search.eval_genomes(inputs, genomes, lambda: False)
    res2, stats2 = exact_search.eval_genomes(inputs, genomes, lambda: False)
    np.testing.assert_array_equal(res2, res)
    np.testing.assert_array_equal(stats2, stats)

    columns = [0, 1, 2, COLOR_TO_STAT_INDEX[PRIMARY], COLOR_TO_STAT_INDEX[SECONDARY], 3, 4]
    expected_stats = (inputs.base_fixed_stats_arr + inputs.item_stats[genomes].sum(axis=1))[:, columns]
    np.testing.assert_array_equal(stats, expected_stats)
    assert np.all(res[:, 0] > 0)
    assert np.all(res[:, 1:7].sum(axis=1) == GEM_BUDGET), "every gem spent"

    monkeypatch.setattr(exact_search, "_BATCH_GENOMES", 16)
    res_split, stats_split = exact_search.eval_genomes(inputs, genomes, lambda: False)
    np.testing.assert_array_equal(res_split, res)
    np.testing.assert_array_equal(stats_split, stats)


def test_eval_seed_and_polish_expands_two_waves_and_matches_eval_genomes():
    inputs = search_inputs()
    centers = sample_genomes(inputs, n=4, seed=99)
    seed_res, _ = exact_search.eval_genomes(inputs, centers, lambda: False)
    genomes, res, stats = exact_search.eval_seed_and_polish(inputs, centers, lambda: False, waves=(2, 3, 2))
    assert genomes.shape[0] > centers.shape[0]
    assert np.all(np.diff(genomes[:, 6:9], axis=1) >= 0), "minis sorted"
    assert int(res[:, 0].max()) >= int(seed_res[:, 0].max()), "polish cannot worsen seed best"
    ref_res, ref_stats = exact_search.eval_genomes(inputs, genomes, lambda: False)
    np.testing.assert_array_equal(res, ref_res)
    np.testing.assert_array_equal(stats, ref_stats)

    rank, sig = effective_tables(registry(), PRIMARY, SECONDARY)
    selection = select_top_effective(genomes, res, stats, rank, sig, 51)
    assert selection.best_score == selection.scores.max()
    assert len(selection.scores) == len({
        (tuple(sorted(rank[row[:6]].tolist())), tuple(sorted(sig[row[6:9]].tolist()))) for row in selection.genomes
    })


def test_voronoi_scan_bounds_cpu_reference_on_base(monkeypatch):
    curves = exact_search.stat_curves()
    rng = np.random.default_rng(20261208)
    n_u, n_j = 12, 4
    eff = np.column_stack([
        rng.uniform(80.0, 220.0, n_u),
        rng.uniform(40.0, 120.0, n_u),
        rng.uniform(0.0, 10.0, n_u),
        rng.uniform(0.0, 10.0, n_u),
    ])
    mm = np.column_stack([
        rng.integers(0, 60, n_u),
        rng.integers(80, 161, n_u),
        rng.integers(0, 60, n_u),
        rng.integers(80, 161, n_u),
    ]).astype(np.int32)
    relief = rng.uniform(-120.0, 0.0, (n_u, n_j))
    values = rng.uniform(1400.0, 1750.0, n_j)
    prices = rng.uniform(0.5, 4.0, (n_j, 5))
    box = (20, 120, 15, 115)
    params = (120_000.0, True)

    cpu_scan = cpu_voronoi_scanner(curves)
    c_sl, _c_wpt, c_cp, c_box, (cb_sl, cb_cp, cb_mn) = cpu_scan((eff, mm), relief, (values, prices), box, params)
    # Exercise multi-chunk scanning as well as normal single-chunk scanning.
    monkeypatch.setattr(exact_search, "MAX_VORONOI_SURFACES", 5)
    g_sl, _g_wpt, g_cp, g_box, (gb_sl, gb_cp, gb_mn) = exact_search.voronoi_scan(
        (eff, mm), relief, (values, prices), box, params, lambda: False
    )

    assert c_box[0] <= c_box[1], "test instance must have surviving points"
    assert g_box[0] <= c_box[0] and g_box[1] >= c_box[1]
    assert g_box[2] <= c_box[2] and g_box[3] >= c_box[3]
    for m in range(n_j):
        if c_sl[m, m] > -1.0e17:
            assert g_sl[m, m] >= c_sl[m, m] - 1.0e-3
            assert np.all(g_sl[m] >= c_sl[m] - 1.0e-3)
            assert np.all(g_cp[m] >= c_cp[m])
    active_b = cb_sl.max(axis=1) > -1.0e17
    assert np.any(active_b)
    assert np.all(gb_sl[active_b] >= cb_sl[active_b] - 1.0e-3)
    assert np.all(gb_cp[active_b] >= cb_cp[active_b])
    assert np.all(gb_mn[active_b] <= cb_mn[active_b])


def test_base_voronoi_ties_choose_first_point_across_workers_and_chunks(monkeypatch):
    n_u = 600
    eff = np.tile([0.0, 0.0, 0.0, 100.0], (n_u, 1))
    mm = np.zeros((n_u, 4), dtype=np.int32)
    relief = np.zeros((n_u, 1))
    prices = np.zeros((1, 5))
    box, params = (10, 20, 30, 40), (10_000.0, True)
    scan = exact_search.voronoi_scan
    for chunk_size in (513, n_u):
        monkeypatch.setattr(exact_search, "MAX_VORONOI_SURFACES", chunk_size)
        slacks = []
        for ceiling in (1000.0, 500.0):
            slack, witness, _, _, _ = scan(
                (eff, mm), relief, (np.array([ceiling]), prices), box, params, lambda: False
            )
            slacks.append(slack[0, 0])
            np.testing.assert_array_equal(witness, [[0, 10, 30]])
        assert slacks[0] > slacks[1] > 0


def test_voronoi_pincer_scan_bounds_cpu_reference(monkeypatch):
    """GPU `voronoi_pincer_scan` must soundly upper-bound CPU `cpu_voronoi_pincer_scanner` across chunks."""
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload

    curves = exact_search.stat_curves()
    s = song(n_notes=60, name="PincerParity")
    payload = build_timeline_payload(s, curves)
    rng = np.random.default_rng(20261209)
    n_u, n_j = 12, 4
    eff = np.column_stack([
        rng.uniform(45.0, 90.0, n_u),
        rng.uniform(10.0, 40.0, n_u),
        rng.uniform(0.0, 6.0, n_u),
        rng.uniform(0.0, 6.0, n_u),
    ])
    grt = rng.uniform(0.0, 8.0, (n_u, 4))
    ft = rng.integers(10, 130, n_u, dtype=np.int32)
    ff = rng.integers(10, 130, n_u, dtype=np.int32)
    mm = np.column_stack([ft, ft, ff, ff]).astype(np.int32)
    lams = rng.uniform(0.5, 3.0, (n_j, 5))
    lams[n_j - 1] = np.array([0.8, 0.0, 0.0, -2.0, -1.0])  # signed-lambda vertex guarded at 0/160 boundaries
    mus = np.zeros((n_j, 5), dtype=np.float64)
    mus[:, 3:] = rng.uniform(0.0, 2.0, (n_j, 2))
    base_v = rng.uniform(1500.0, 1900.0, n_j)
    k_axis = np.arange(fields.GEM_BUDGET + 1, dtype=np.float64)
    v_elem = base_v[:, None] - 4.0 * (fields.GEM_BUDGET - k_axis[None, :])
    v_free = base_v[:, None] - 5.0 * (fields.GEM_BUDGET - k_axis[None, :])
    k_max = fields.VORONOI_PINCER_K
    cost_e = np.zeros((fields.VORONOI_PINCER_COST_ROWS, k_max + 1), dtype=np.float64)
    cost_f = np.zeros((fields.VORONOI_PINCER_COST_ROWS, k_max + 1), dtype=np.float64)
    for a in range(k_max + 1):
        for b in range(k_max + 1 - a):
            cost_e[a, b] = 6.0 * a + 9.0 * b
            cost_f[a, b] = 9.0 * a + 12.0 * b
    k_st = np.arange(k_max + 1, dtype=np.float64)
    cost_e[k_max + 1], cost_e[k_max + 2] = k_st * 12.0, k_st * 12.0
    cost_f[k_max + 1], cost_f[k_max + 2] = k_st * 15.0, k_st * 15.0
    box = (20, 160, 20, 160)
    params = (40_000.0, 120.0, 64.0, 0, 0, 6.0, 6.0, True, True, 1, True)

    trace = []
    cpu_pincer = cpu_voronoi_pincer_scanner(curves, payload, trace=trace)
    c_sl, _cwpt, _cwpre, _cwk, c_cp, c_pmn, c_box, c_alive, (cb_sl, cb_cp, cb_mn, cb_pmn, _) = cpu_pincer(
        (s.timeline_key, payload), (eff, grt, mm), (lams, mus, v_elem, v_free, cost_e, cost_f), box, params
    )
    monkeypatch.setattr(exact_search, "MAX_PINCER_SURFACES", 5)
    g_sl, _gwpt, _gwpre, _gwk, g_cp, g_pmn, g_box, g_alive, (gb_sl, gb_cp, gb_mn, gb_pmn, gb_cells) = _scan(
        (s.timeline_key, payload), (eff, grt, mm), (lams, mus, v_elem, v_free, cost_e, cost_f), box, params, lambda: False
    )

    assert c_box[0] <= c_box[1], "test instance must have surviving points"
    assert np.all(g_alive[c_alive]), "GPU pincer must never drop a CPU-surviving surface"
    assert g_box[0] <= c_box[0] and g_box[1] >= c_box[1]
    assert g_box[2] <= c_box[2] and g_box[3] >= c_box[3]
    for m in range(n_j):
        if c_sl[m, m] > -1.0e17:
            assert g_sl[m, m] >= c_sl[m, m] - 1.0e-2
            assert np.all(g_sl[m] >= c_sl[m] - 1.0e-2)
            assert np.all(g_cp[m] >= c_cp[m])
            assert np.all(g_pmn[m] <= c_pmn[m])
    active_b = cb_sl.max(axis=1) > -1.0e17
    assert np.any(active_b)
    assert np.all(gb_sl[active_b] >= cb_sl[active_b] - 1.0e-2)
    assert np.all(gb_cp[active_b] >= cb_cp[active_b])
    assert np.all(gb_mn[active_b] <= cb_mn[active_b])
    assert np.all(gb_pmn[active_b] <= cb_pmn[active_b])

    # Sound tile-compacting coarse stride (`stride=4, do_sub=False`) must also enclose exact CPU `c_alive` and `c_box`.
    params_s4 = (*params[:7], False, True, 4, False)
    _s4_sl, _s4_wpt, _s4_wpre, _s4_wk, _s4_cp, _s4_pmn, g4_box, g4_alive, g4_subs = _scan(
        (s.timeline_key, payload), (eff, grt, mm), (lams, mus, v_elem, v_free, cost_e, cost_f), box, params_s4, lambda: False
    )
    # Adjacent cut rounds share a grid. The tighter scan must agree with a cold scan,
    # including witnesses and the per-surface mask across chunk boundaries.
    spans = np.full((n_u, (box[1] - box[0]) // 4 + 1), (box[2] << 8) | box[3], dtype=np.int32)
    args = ((s.timeline_key, payload), (eff, grt, mm), (lams, mus, v_elem, v_free, cost_e, cost_f), box)
    _scan(*args, (600_000.0, *params_s4[1:]), lambda: False, spans)
    assert np.any(spans != ((box[2] << 8) | box[3]))
    tighter = (610_000.0, *params_s4[1:])
    cold = _scan(*args, tighter, lambda: False)
    reused = _scan(*args, tighter, lambda: False, spans)
    for i in (0, 1, 2, 3, 6, 7):
        np.testing.assert_array_equal(reused[i], cold[i])
    # Changing chunk boundaries must not change the winning point or its paired caps.
    monkeypatch.setattr(exact_search, "MAX_PINCER_SURFACES", n_u)
    for scan_params, previous in (
        (params, (_gwpt, _gwpre, _gwk)), (params_s4, (_s4_wpt, _s4_wpre, _s4_wk)),
    ):
        again = _scan(
            (s.timeline_key, payload), (eff, grt, mm), (lams, mus, v_elem, v_free, cost_e, cost_f),
            box, scan_params, lambda: False,
        )
        for actual, expected in zip(again[1:4], previous, strict=True):
            np.testing.assert_array_equal(actual, expected)
    assert g4_subs is None
    assert np.all(g4_alive[c_alive]), "coarse stride=4 tile compaction must never drop a CPU-surviving surface"
    assert g4_box[0] <= c_box[0] and g4_box[1] >= c_box[1]
    assert g4_box[2] <= c_box[2] and g4_box[3] >= c_box[3]

    _, _, _, _, _, _, tile_box, tile_alive, (tile_sl, tile_cp, tile_mn, tile_pmn, tile_cells) = _scan(
        (s.timeline_key, payload), (eff, grt, mm),
        (lams, mus, v_elem, v_free, cost_e, cost_f), box, (*params[:-2], 2, True), lambda: False,
    )
    assert np.all(tile_alive[c_alive])
    assert tile_box[0] <= c_box[0] and tile_box[1] >= c_box[1]
    assert tile_box[2] <= c_box[2] and tile_box[3] >= c_box[3]

    # A tile and a point can choose different tightest dual vertices.
    # Each CPU survivor must be covered by one GPU sub-box across all pieces.
    points = trace[0]
    assert len(set(map(tuple, points[:, 2:4]))) > 1
    for cells, alive in ((gb_cells, g_alive), (tile_cells, tile_alive)):
        np.testing.assert_array_equal(cells[:, :2], np.unique(mm[alive][:, [0, 2]], axis=0))
        covers_timing = (
            np.all(cells[None, :, :2] == points[:, None, 2:4], axis=2)
            & np.all(cells[None, :, 2:4] <= points[:, None, 4:6], axis=2)
            & np.all(cells[None, :, 4:6] <= points[:, None, :2], axis=2)
            & np.all(cells[None, :, 6:8] >= points[:, None, :2], axis=2)
        )
        assert np.all(covers_timing.any(axis=1))
    side = fields.VORONOI_SUB_SIDE
    step_cm = (box[1] - box[0] + side) // side
    step_fm = (box[3] - box[2] + side) // side
    cm_bin = (points[:, 0].astype(int) - box[0]) // step_cm
    fm_bin = (points[:, 1].astype(int) - box[2]) // step_fm
    bins = (cm_bin * side + fm_bin)[:, None] + fields.VORONOI_SUB_BINS * np.arange(n_j)
    covered = (
        np.all(tile_cp[bins, 1:] >= points[:, None, :4], axis=2)
        & np.all(tile_mn[bins] <= points[:, None, :4], axis=2)
        & np.all(tile_pmn[bins] <= points[:, None, 4:6], axis=2)
        & np.all(tile_sl[bins] >= points[:, None, 6:] - 1.0e-2, axis=2)
    )
    assert len(points) > 0
    assert np.all(np.any(covered, axis=1))

    probe = _scan(
        (s.timeline_key, payload), (eff, grt, mm), (lams, mus, v_elem, v_free, cost_e, cost_f),
        box, (*params[:-1], False), lambda: False,
    )
    np.testing.assert_array_equal(probe[7], g_alive)
    for actual, expected in zip(probe[8][:-1], (gb_sl, gb_cp, gb_mn, gb_pmn), strict=True):
        np.testing.assert_array_equal(actual, expected)
    assert not probe[8][-1].size

    higher_floor = _scan(
        (s.timeline_key, payload), (eff, grt, mm),
        (lams, mus, v_elem, v_free, cost_e, cost_f), box, (1.0e9, *params[1:]), lambda: False,
    )
    assert not higher_floor[7].any()
    assert len(higher_floor[8][-1]) == 0


def test_pincer_voronoi_ties_choose_first_point_across_chunks(monkeypatch):
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload

    curves = exact_search.stat_curves()
    s = song(n_notes=60, name="PincerTieBreak")
    payload = build_timeline_payload(s, curves)
    n_u = 32
    eff = np.tile([0.0, 0.0, 0.0, 1000.0], (n_u, 1))
    grt = np.zeros((n_u, 4), dtype=np.float64)
    mm = np.tile([40, 40, 40, 40], (n_u, 1)).astype(np.int32)
    lams = np.zeros((1, 5), dtype=np.float64)
    mus = np.zeros((1, 5), dtype=np.float64)
    v_elem = np.full((1, fields.GEM_BUDGET + 1), 2000.0, dtype=np.float64)
    v_free = np.full((1, fields.GEM_BUDGET + 1), 2000.0, dtype=np.float64)
    k_max = fields.VORONOI_PINCER_K
    cost_e = np.zeros((fields.VORONOI_PINCER_COST_ROWS, k_max + 1), dtype=np.float64)
    cost_f = np.zeros((fields.VORONOI_PINCER_COST_ROWS, k_max + 1), dtype=np.float64)
    box = (10, 20, 30, 40)
    # Alternate point, tile and upper-corner witnesses on the same compiled kernel.
    for stride, do_sub, expected_wpt in (
        (1, False, [[0, 10, 30]]),
        (4, True, [[0, 13, 33]]),
        (3, False, [[0, 12, 32]]),
        (16, False, [[0, 20, 40]]),  # clamp a partial tile to the search box
        (1, True, [[0, 10, 30]]),
    ):
        params = (10_000.0, 0.0, 1.0e6, 0, 0, 0.0, 0.0, do_sub, False, stride, False)
        for chunk_size in (7, n_u):
            monkeypatch.setattr(exact_search, "MAX_PINCER_SURFACES", chunk_size)
            slack, witness, _, _, _, _, _, _, _ = _scan(
                (s.timeline_key, payload),
                (eff, grt, mm),
                (lams, mus, v_elem, v_free, cost_e, cost_f),
                box,
                params,
                lambda: False,
            )
            assert slack[0, 0] > 0.0
            np.testing.assert_array_equal(witness, expected_wpt)


def test_the_memo_serves_a_repeated_population_and_ends_with_the_song():
    first, second = search_inputs(song(name="First")), search_inputs(song(n_notes=80, name="Second"))
    genomes = sample_genomes(second, n=16, seed=7)
    device.ensure_ready()
    fields.ga_eval_cache_results.fill(0)
    device.hard_reset("a fresh memo")
    fresh = exact_search.eval_genomes(second, genomes, lambda: False)
    exact_search.eval_genomes(first, sample_genomes(first, n=16, seed=8), lambda: False)
    again = exact_search.eval_genomes(second, genomes, lambda: False)
    np.testing.assert_array_equal(again[0], fresh[0])
    np.testing.assert_array_equal(again[1], fresh[1])
    flags = gpu_color_flags(second.color_flags)
    items_buf = device.items_buffer(0)
    shortlist = device.upload_shortlist(second.ftff_shortlist)
    tl_bufs = device.timeline_buffers(0)
    base_eval_kernels.evaluate_kernel(0, 16, flags, items_buf, *shortlist, *tl_bufs, 0)
    base_eval_kernels.evaluate_kernel(0, 16, flags, items_buf, *shortlist, *tl_bufs, 0)
    assert int(fields.ga_search_count[0]) == 0
    # A host batch replaces the population. The next resident call must keep it.
    packed = np.empty((16, 14), dtype=np.int32)
    base_eval_kernels.evaluate_kernel(
        0, 16, flags, items_buf, *shortlist, *tl_bufs, 0, transfer=(genomes[::-1].copy(), packed),
    )
    np.testing.assert_array_equal(packed, np.column_stack(fresh)[::-1])
    base_eval_kernels.evaluate_kernel(0, 16, flags, items_buf, *shortlist, *tl_bufs, 0)
    resident = np.empty_like(packed)
    base_eval_kernels.read_evaluated_kernel(16, resident)
    np.testing.assert_array_equal(resident, packed)


def test_a_floored_evaluation_does_not_populate_the_base_memo():
    inputs = search_inputs()
    genome = sample_genomes(inputs, n=1, seed=17)
    expected = exact_search.eval_genomes(inputs, genome, lambda: False, min_floor=0)
    fields.ga_eval_cache_results.fill(0)

    floor = int(expected[0][0, 0]) + 1
    floored = exact_search.eval_genomes(inputs, genome, lambda: False, min_floor=floor)
    assert 0 <= int(floored[0][0, 0]) < floor

    after = exact_search.eval_genomes(inputs, genome, lambda: False, min_floor=0)
    np.testing.assert_array_equal(after[0], expected[0])
    np.testing.assert_array_equal(after[1], expected[1])
    assert int(fields.ga_search_count[0]) > 0


@ti.kernel
def _find_representatives(n_genomes: ti.i32):
    """The test harness's representative pass: the production stages of evaluate_kernel, on stats the test uploaded."""
    base_eval_kernels._prepare_evals(0)
    for g in range(n_genomes):
        base_eval_kernels._memo_lookup(0, g)
    base_eval_kernels._resolve_representatives(0, 0, n_genomes)


@ti.kernel
def _scatter_results(n_genomes: ti.i32):
    base_eval_kernels._scatter_results(0, 0, n_genomes, 0)


def _prepare_memo(stats):
    device.ensure_ready()
    values = np.zeros((fields.MAX_GENOMES, 7), dtype=np.int16)
    values[: len(stats)] = stats
    fields.genome_base_stats.from_numpy(values)
    fields.chunk_best_results.fill(0)
    _find_representatives(len(stats))
    return fields.ga_exact_eval_rep_idx.to_numpy()[: len(stats)]


@ti.kernel
def _finish_lanes(n_genomes: ti.i32):
    base_eval_kernels._finish_lanes(0, n_genomes)


def test_a_tie_between_lanes_goes_to_the_lowest_combo():
    device.ensure_ready()
    fields.chunk_best_results.fill(0)
    fields.ga_survivor_count[0] = 3
    for lane, winner in enumerate(([9, 7, 1, 1, 1, 1], [9, 3, 2, 2, 2, 2], [8, 1, 3, 3, 3, 3])):
        for column, value in enumerate(winner):
            fields.ga_lane_best_results[0, lane, column] = value
    _finish_lanes(1)
    assert fields.chunk_best_results.to_numpy()[0].tolist() == [9, 3, 2, 2, 2, 2]


@ti.kernel
def _read_fg_winners(out: ti.types.ndarray(dtype=ti.i32, ndim=2)):
    fg_eval._finish_winners(out.shape[0], out, 0)


def test_fg_lane_winners_prefer_score_then_ft_then_ff():
    device.ensure_ready()
    fields.fg_lane_winners.fill([-1, 0, 0, 0, 0, 0])
    fields.fg_win_row.fill([-1, 0, 0, 0, 0, 0])
    fields.fg_seed[0] = [100, 1, 0, 3, 8, 10]
    fields.fg_seed[1] = [-1, 0, 0, 0, 0, 0]
    # Lane zero's second strip has a higher FT than lane three's first strip.
    fields.fg_lane_winners[0] = [100, 2, 0, fields.FG_CELL_LANES, 0, 11]
    fields.fg_lane_winners[1] = [99, 3, 0, 1, 0, 12]
    fields.fg_lane_winners[3] = [100, 4, 0x030201, 3, 7, 13]
    fields.fg_seed[2] = [-1, 0, 0, 0, 0, 0]
    fields.fg_lane_winners[fields.FG_CELL_LANES] = [100, 5, 0, fields.FG_CELL_LANES, 0, 14]
    fields.fg_lane_winners[fields.FG_CELL_LANES + 2] = [100, 6, 0, 2, 8, 15]
    rows = np.empty((3, 8), dtype=np.int32)
    _read_fg_winners(rows)
    assert rows.tolist() == [
        [100, 4, 1, 2, 3, 3, 7, 13],
        [100, 6, 0, 0, 0, 2, 8, 15],
        [-1, 0, 0, 0, 0, 0, 0, 0],
    ]
    # A queued slice loses the first FF tie and wins the second.
    fields.fg_win_row[0] = [100, 7, 0, 3, 9, 16]
    fields.fg_win_row[1] = [100, 8, 0, 2, 7, 17]
    _read_fg_winners(rows)
    assert rows.tolist() == [
        [100, 4, 1, 2, 3, 3, 7, 13],
        [100, 8, 0, 0, 0, 2, 7, 17],
        [-1, 0, 0, 0, 0, 0, 0, 0],
    ]


def _publish(n):
    winners = np.zeros((fields.MAX_GENOMES, fields.GA_WINNER_COLS), dtype=np.int32)
    winners[:n] = np.arange(n * fields.GA_WINNER_COLS).reshape(n, fields.GA_WINNER_COLS) + 123
    fields.chunk_best_results.from_numpy(winners)
    _scatter_results(n)
    return fields.chunk_best_results.to_numpy()[:n]


def _unique_rows(n: int) -> int:
    """The rows of the population of n that the search must run: uncached representatives."""
    representatives = fields.ga_exact_eval_rep_idx.to_numpy()[:n]
    return int(np.count_nonzero((representatives == np.arange(n)) & (fields.chunk_best_results.to_numpy()[:n, 0] == 0)))


def _empty_memo():
    device.ensure_ready()
    fields.ga_eval_cache_results.fill(0)


def test_all_seven_stats_tell_misses_from_duplicates():
    _empty_memo()
    stats = np.tile(np.array([-10, 0, 160, 32767, -32768, 19, 80]), (9, 1))
    for col in range(7):
        stats[col + 1, col] += -1 if col == 3 else 1
    np.testing.assert_array_equal(_prepare_memo(stats), [0, 1, 2, 3, 4, 5, 6, 7, 0])
    winners = _publish(9)
    np.testing.assert_array_equal(winners[8], winners[0])
    _prepare_memo(stats[[0, 8]])
    assert _unique_rows(2) == 0
    np.testing.assert_array_equal(fields.chunk_best_results.to_numpy()[:2], winners[[0, 8]])


def _colliding_pair(seed: int = 0) -> tuple[list[int], list[int]]:
    """Two distinct int16 stat tuples that map to the same _memo_slot for the current GA_EVAL_CACHE_SIZE."""
    mask = fields.GA_EVAL_CACHE_SIZE - 1
    h = 2166136261
    for _ in range(5):
        h = ((h ^ 32769) * 16777619) & 0xFFFFFFFF
    h5_a = ((h ^ 32769) * 16777619) & mask
    h5_b = ((h ^ 32770) * 16777619) & mask
    target = (h5_a ^ (seed + 32769)) & mask
    u6_b = (h5_b ^ target) & mask
    v6_b = (65536 if u6_b == 0 else u6_b) - 32769
    return [0, 0, 0, 0, 0, 0, seed], [0, 0, 0, 0, 0, 1, v6_b]


def test_a_memo_collision_never_reuses_another_stat_tuple():
    _empty_memo()
    a, b = _colliding_pair()
    _prepare_memo([a])
    a_winner = _publish(1)
    _prepare_memo([b])
    assert _unique_rows(1) == 1
    assert int(fields.chunk_best_results.to_numpy()[0, 0]) == 0
    # Simultaneous colliding misses publish exactly one coherent winner.
    fields.ga_eval_cache_results.fill(0)
    _prepare_memo([a, b])
    _publish(2)
    _prepare_memo([b, a])
    assert _unique_rows(2) == 1
    assert int(fields.chunk_best_results.to_numpy()[0, 0]) == 0
    np.testing.assert_array_equal(fields.chunk_best_results.to_numpy()[1], a_winner[0])


def test_colliding_misses_register_their_slot_once():
    _empty_memo()
    a, b = _colliding_pair()
    _prepare_memo([a, b])
    assert int(fields.ga_eval_dirty_count[0]) == 1  # two misses, one slot, one registration
    _publish(2)
    _prepare_memo([b, a])
    assert int(fields.ga_eval_dirty_count[0]) == 1


def test_a_missing_winner_is_never_cached():
    _empty_memo()
    _prepare_memo([[0] * 7])
    _scatter_results(1)
    _prepare_memo([[0] * 7])
    assert _unique_rows(1) == 1


def test_a_full_population_of_collisions_keeps_scores_and_gems_together():
    _empty_memo()
    n = fields.MAX_GENOMES
    indices = np.arange(n)
    pairs = [_colliding_pair(seed) for seed in range((n + 1) // 2)]
    stats = np.asarray([pairs[i // 2][i % 2] for i in range(n)], dtype=np.int16)
    np.testing.assert_array_equal(_prepare_memo(stats), indices)
    winners = _publish(n)
    _prepare_memo(stats[::-1])
    restored = fields.chunk_best_results.to_numpy()[:n]
    hits = restored[:, 0] != 0
    assert int(hits.sum()) == (n + 1) // 2
    assert _unique_rows(n) == n // 2
    np.testing.assert_array_equal(restored[hits], winners[::-1][hits])


def test_a_runtime_reset_discards_the_memo():
    _prepare_memo([[0] * 7])
    _publish(1)
    assert np.any(fields.ga_eval_cache_results.to_numpy())
    device.hard_reset("test")
    _prepare_memo([[0] * 7])
    assert _unique_rows(1) == 1
    assert not np.any(fields.ga_eval_cache_results.to_numpy())


def _item_upload_args(fill: int = 0):
    return (
        np.full((8, fields.ITEM_STAT_DIM), fill, dtype=np.int32),
        np.zeros(fields.MAX_SLOTS, dtype=np.int32),
        np.ones(fields.MAX_SLOTS, dtype=np.int32),
        np.full(fields.ITEM_STAT_DIM, fill, dtype=np.int32),
    )


def test_an_unchanged_upload_is_not_transferred_again(monkeypatch):
    device.ensure_ready()
    st = device.slot_state(0)
    st.items_token = None
    st.items_fallback = None
    calls = 0
    real_kernel = upload_kernels.upload_items_kernel

    def counting_kernel(*args):
        nonlocal calls
        calls += 1
        return real_kernel(*args)

    monkeypatch.setattr(upload_kernels, "upload_items_kernel", counting_kernel)
    args = _item_upload_args(0)
    device.upload_items(*args)
    device.upload_items(*args)
    assert calls == 1
    device.upload_items(*_item_upload_args(1))
    assert calls == 2
    device.upload_items(*args, token=("tok", 0))
    device.upload_items(*args, token=("tok", 0))
    assert calls == 3


def test_a_failed_upload_is_not_remembered(monkeypatch):
    device.ensure_ready()
    args = _item_upload_args(0)
    device.upload_items(*args)
    real_kernel = upload_kernels.upload_items_kernel

    def failing(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(upload_kernels, "upload_items_kernel", failing)
    with pytest.raises(RuntimeError):
        device.upload_items(*_item_upload_args(1))
    assert device.slot_state(0).items_fallback is None and device.slot_state(0).items_token is None
    calls = 0

    def counting(*a):
        nonlocal calls
        calls += 1
        return real_kernel(*a)

    monkeypatch.setattr(upload_kernels, "upload_items_kernel", counting)
    device.upload_items(*args)
    assert calls == 1


def test_a_hard_reset_forgets_uploaded_copies():
    device.ensure_ready()
    args = _item_upload_args(0)
    device.upload_items(*args)
    assert device.slot_state(0).items_fallback is not None
    device.hard_reset("test")
    assert device.slot_state(0).items_fallback is None
    device.ensure_ready()
    device.upload_items(*args)
    assert device.slot_state(0).items_fallback is not None


def test_shortlist_upload_reuses_and_grows_device_buffer_and_handles_empty_and_mutations(monkeypatch):
    from gear_optimizer.frontier.timeline_producer import GRID_SIZE
    from gear_optimizer.solver.ftff_combos import FtffShortlist

    device.ensure_ready()
    device.hard_reset("fresh shortlist buffer")
    device.ensure_ready()
    n_keys = GRID_SIZE * GRID_SIZE

    def make_sl(combos: np.ndarray, *, readonly: bool = True) -> FtffShortlist:
        s = np.zeros(n_keys, dtype=np.int32)
        c = np.zeros(n_keys, dtype=np.int32)
        c[0] = len(combos)
        arrs = (s, c, np.ascontiguousarray(combos, dtype=np.int16))
        if readonly:
            for a in arrs:
                a.setflags(write=False)
        return FtffShortlist(*arrs)

    (buf0,) = device.upload_shortlist(make_sl(np.empty(0, dtype=np.int32)))
    assert buf0.shape[0] >= device._SHORTLIST_MIN_CAPACITY

    calls = 0
    real_kernel = upload_kernels.upload_shortlist_kernel

    def counting_kernel(*args):
        nonlocal calls
        calls += 1
        return real_kernel(*args)

    monkeypatch.setattr(upload_kernels, "upload_shortlist_kernel", counting_kernel)
    small = make_sl(np.arange(128, dtype=np.int32))
    with pytest.raises(TypeError, match="int16"):
        device.upload_shortlist(small._replace(combos=small.combos.astype(np.int32)))
    (buf1,) = device.upload_shortlist(small)
    assert buf1 is buf0 and calls == 1
    (buf2,) = device.upload_shortlist(small)
    assert buf2 is buf0 and calls == 1

    big_n = buf0.shape[0] + 64
    big_vals = np.arange(big_n, dtype=np.int32) % fields.MAX_FTFF_COMBOS
    (buf3,) = device.upload_shortlist(make_sl(big_vals))
    assert buf3 is not buf0 and buf3.shape[0] >= big_n and calls == 2
    assert buf3.to_numpy().dtype == np.int16
    np.testing.assert_array_equal(buf3.to_numpy()[:big_n], big_vals)

    writable = make_sl(np.array([10, 20, 30], dtype=np.int32), readonly=False)
    (buf4,) = device.upload_shortlist(writable)
    assert buf4 is buf3 and calls == 3
    writable.combos[1] = 99
    (buf5,) = device.upload_shortlist(writable)
    assert buf5 is buf3 and calls == 4
    np.testing.assert_array_equal(buf5.to_numpy()[:3], [10, 99, 30])


@ti.kernel
def _score_every_pair(
    n_genomes: ti.i32, n_combos: ti.i32, flags: GpuColorFlags,
    tl_body: ti.types.ndarray(dtype=ti.i32, ndim=2),
    tl_masks: ti.types.ndarray(dtype=ti.u32, ndim=2),
    tl_shape: ti.types.ndarray(dtype=ti.f32, ndim=2),
    out: ti.types.ndarray(dtype=ti.i32, ndim=3),
):
    """out[genome, combo]: [best score, PP, CM, FM, element gems] of the combo, or -1 past the genome's FT/FF gem limits, by
    scoring every (CM, FM) pair of every surface: no bound decides anything here."""
    for genome, combo in ti.ndrange(n_genomes, n_combos):
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        result = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
        ft, ff = fields.ftff_combo_ft[combo], fields.ftff_combo_ff[combo]
        if stats[5] + (ft * 3) <= MAX_STAT and stats[6] + (ff * 3) <= MAX_STAT:
            option = base_eval_kernels._combo_option(0, combo, stats, flags)
            for pool_idx in range(option[0], option[0] + option[1]):
                ctx = search_context(0, option[2], stats, option[3], flags, pool_idx, tl_shape)
                best = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
                for g_cm in range(ctx.max_cm_gems + 1):
                    for g_fm in range(ti.min(ctx.max_fm_gems, ctx.budget - g_cm) + 1):
                        score = pair_score(ctx, g_cm, g_fm, 0, tl_body, tl_masks)
                        g_pp = _best_pp_gems(ctx, ctx.budget - g_cm - g_fm)
                        if _improves(score, g_cm, g_fm, g_pp, best):
                            best = ti.Vector([score, g_pp, g_cm, g_fm, ctx.budget - g_cm - g_fm - g_pp])
                if best[0] > result[0]:
                    result = best
        for i in ti.static(range(5)):
            out[genome, combo, i] = result[i]


@ti.kernel
def _reference_bounds(
    n_genomes: ti.i32, n_combos: ti.i32, flags: GpuColorFlags,
    tl_shape: ti.types.ndarray(dtype=ti.f32, ndim=2),
    out: ti.types.ndarray(dtype=ti.f32, ndim=2),
):
    """out[genome, combo]: the largest reference bound over the combo's surfaces."""
    w_ov: ti.i32 = gem_weights(flags)[3]
    for genome, combo in ti.ndrange(n_genomes, n_combos):
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        option = base_eval_kernels._combo_option(0, combo, stats, flags)
        base = ti.cast(option[3] + (option[2] * w_ov), ti.f32)
        bound: ti.f32 = 0.0
        for pool_idx in range(option[0], option[0] + option[1]):
            sh = ti.Vector([tl_shape[pool_idx, i] for i in ti.static(range(4))])
            bound = ti.max(bound, reference_bound(fields.ga_gem_reference[genome], base, sh))
        out[genome, combo] = bound


def _exhaustive_winners(n_genomes: int, flags, shortlist) -> np.ndarray:
    """Each genome's winner over its key's shortlist: the highest score, then the lowest combo index."""
    tl_body, tl_masks, tl_shape = device.timeline_buffers(0)
    out = np.zeros((n_genomes, fields.MAX_FTFF_COMBOS, 5), dtype=np.int32)
    _score_every_pair(n_genomes, fields.MAX_FTFF_COMBOS, flags, tl_body, tl_masks, tl_shape, out)
    bounds = np.zeros((n_genomes, fields.MAX_FTFF_COMBOS), dtype=np.float32)
    _reference_bounds(n_genomes, fields.MAX_FTFF_COMBOS, flags, tl_shape, bounds)
    ti.sync()
    stats = fields.genome_base_stats.to_numpy()[:n_genomes]
    representatives = fields.ga_exact_eval_rep_idx.to_numpy()[:n_genomes]
    winners = np.zeros((n_genomes, fields.GA_WINNER_COLS), dtype=np.int32)
    for genome in range(n_genomes):
        key = min(int(stats[genome, 5]), MAX_STAT) * (MAX_STAT + 1) + min(int(stats[genome, 6]), MAX_STAT)
        combos = shortlist.combos[shortlist.start[key] : shortlist.start[key] + shortlist.count[key]]
        assert representatives[genome] != genome or np.all(bounds[genome, combos] >= out[genome, combos, 0]), genome
        score, combo = max((int(out[genome, combo, 0]), -int(combo)) for combo in combos)
        winners[genome] = [score + 1, -combo, *out[genome, -combo, 1:]]
    return winners


@pytest.mark.parametrize("n_notes, multipliers, elements", [(400, 1, 1), (40, 1, 1), (400, 0, 1), (400, 0, 60), (2000, 0, 60)])
def test_the_culled_shortlist_search_finds_the_exhaustive_winners_every_time(n_notes, multipliers, elements):
    inputs = search_inputs(song(n_notes=n_notes, name=f"Exhaustive {n_notes}"), multipliers=multipliers, elements=elements)
    n_genomes = 24
    device.ensure_ready()
    tl_bufs = device.upload_timeline(
        inputs.timed_song.timeline_key,
        exact_search.build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload,
    )
    items_buf = device.upload_items(inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr)
    upload_kernels.load_population_kernel(sample_genomes(inputs, n_genomes), n_genomes)
    flags = gpu_color_flags(inputs.color_flags)
    shortlist = device.upload_shortlist(inputs.ftff_shortlist)

    def search() -> np.ndarray:
        fields.ga_eval_cache_results.fill(0)
        base_eval_kernels.evaluate_kernel(0, n_genomes, flags, items_buf, *shortlist, *tl_bufs, 0)
        return fields.chunk_best_results.to_numpy()[:n_genomes].copy()

    winners = search()
    assert np.all(winners[:, 0] > 0)
    np.testing.assert_array_equal(search(), winners)  # the shared incumbent's atomic order must not reach the winner
    np.testing.assert_array_equal(winners, _exhaustive_winners(n_genomes, flags, inputs.ftff_shortlist))


@ti.kernel
def _surface_rows(
    tl_body: ti.types.ndarray(dtype=ti.i32, ndim=2),
    tl_masks: ti.types.ndarray(dtype=ti.u32, ndim=2),
    tl_shape: ti.types.ndarray(dtype=ti.f32, ndim=2),
    result: ti.types.ndarray(dtype=ti.i32, ndim=1),
):
    stats = ti.Vector([0, 0, 0, 0, 0, 0, 0], dt=ti.i32)
    for _ in range(1):
        result[0] = exact_gem_search(
            0, ti.Vector([0, 2, 0, 0]), stats, GpuColorFlags(*[0] * 12), 0, fields.ga_gem_reference[0],
            tl_body, tl_masks, tl_shape,
        )[0]


def test_the_score_of_a_cell_is_its_best_surface():
    """Two retained surfaces of one cell: normal head + normal body is 2 x the first's; the second's fever body wins."""
    device.ensure_ready()
    fields.song_head_len[0] = 0
    tl_body = np.array([[0, 1], [1, 0]], dtype=np.int32)
    tl_masks = np.zeros((2, 4), dtype=np.uint32)
    tl_shape = np.array([[0, 1, 0, 0], [1, 0, 0, 0]], dtype=np.float32)
    fields.ga_gem_reference[0] = {
        "base": 0.0, "scale": [1.0e20] * 4, "combo_lo": 1.0, "combo_hi": 1.0, "fever_lo": 1.0, "fever_hi": 1.0,
        "inverse_base_lo": 1.0, "inverse_base_hi": 1.0,
    }
    out = np.zeros(1, dtype=np.int32)
    _surface_rows(tl_body, tl_masks, tl_shape, out)
    curves = exact_search.stat_curves().f32
    base = float(curves["Perfect Points"][0])
    combo, fever = float(curves["Combo Multiplier"][0]), float(curves["Fever Multiplier"][0])
    assert out[0] == int(np.float32(np.float32(base * combo) * fever))


@pytest.mark.parametrize(
    "primary, secondary, burst_n",
    [
        ("Rush", "Chill", 140),   # 2-color non-Beat with head + body Greats
        ("Beat", "Vibe", 140),    # 2-color Beat (PP-active) with head + body Greats
        ("Vibe", "Vibe", 140),    # 1-color song (`single_color=1`)
    ],
)
def test_gpu_fg_scoring_matches_cpu_bit_exact(tmp_path, monkeypatch, primary, secondary, burst_n):
    """GPU `eval_fg_batch` must match CPU `score_fg_base_components` bit-for-bit across 1-color, 2-color, Beat
    (PP-active), unfloored, exact/above/below floors, mixed floor batches, and forced batch splitting."""
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.gpu import fg_scoring
    from gear_optimizer.solver.fg_scoring import score_fg_base_components
    from gear_optimizer.solver.gem_search import GemMemo
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle
    from tests.songs_support import make_song

    ts = np.concatenate([np.linspace(0.2, 14.0, 40), np.linspace(14.15, 22.0, burst_n - 40)])
    timed = make_song(
        tuple(np.round(ts, 3).tolist()), mode="precise", name=f"FgParity_{primary}_{secondary}",
        difficulty="Hard", primary=primary, secondary=secondary,
    )
    curves = exact_search.stat_curves()
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(timed, curves)
        bundle = load_scoring_bundle(timed, curves)

    rng = np.random.default_rng(777)
    n = 64
    pri = rng.integers(300, 1600, n)
    sec = pri.copy() if primary == secondary else rng.integers(300, 1600, n)
    stats = np.column_stack([
        rng.integers(0, 161, n), rng.integers(0, 161, n), rng.integers(0, 161, n),
        pri, sec, rng.integers(0, 161, n), rng.integers(0, 161, n),
    ]).astype(np.int32)

    cpu_u = score_fg_base_components(
        base_components=stats, song=timed, curves=curves, selected_color=primary, scoring_bundle=bundle, memo=GemMemo()
    )
    gpu_u = fg_scoring.eval_fg_batch(stats, timed, primary, bundle, abort_requested=lambda: False)
    assert gpu_u == cpu_u

    floors = np.empty(n, dtype=np.int64)
    for i, row in enumerate(stats.tolist()):
        sc = cpu_u[tuple(row)].inner_row[0]
        floors[i] = sc if i % 4 == 0 else (sc + 1 if i % 4 == 1 else max(0, sc - 2500))
    cpu_f = score_fg_base_components(
        base_components=stats, song=timed, curves=curves, selected_color=primary,
        scoring_bundle=bundle, floors=floors, memo=GemMemo(),
    )
    gpu_f = fg_scoring.eval_fg_batch(stats, timed, primary, bundle, floors=floors, abort_requested=lambda: False)
    assert gpu_f == cpu_f

    # A duplicate whose later floor is lower must still win. Zero and absent floors
    # have the same winners even though only the latter use the coarse seed.
    mixed = np.vstack((stats, stats[1::4]))
    mixed_floors = np.zeros(len(mixed), dtype=np.int64)
    mixed_floors[1:n:4] = floors[1::4]
    mixed_floors[n:] = -1
    assert fg_scoring.eval_fg_batch(
        mixed, timed, primary, bundle, floors=mixed_floors, abort_requested=lambda: False
    ) == cpu_u
    assert fg_scoring.eval_fg_batch(
        stats, timed, primary, bundle, floors=np.zeros(n, dtype=np.int64), abort_requested=lambda: False
    ) == cpu_u

    # Noncontiguous signed rows with zero and nonzero trailing bytes must stay distinct.
    signed = np.repeat(stats[:2], 3, axis=0)
    signed[:, 5] = -2
    signed[:, 6] = [0, 1, 0, 0, 1, 0]
    required = np.array([0, 0, 2_000_000_000, 2_000_000_000, 0, 0], dtype=np.int64)
    expected = score_fg_base_components(
        base_components=signed, song=timed, curves=curves, selected_color=primary,
        scoring_bundle=bundle, floors=required, memo=GemMemo(),
    )
    assert len(expected) == 4
    assert fg_scoring.eval_fg_batch(
        signed[::-1], timed, primary, bundle, floors=required[::-1], abort_requested=lambda: False
    ) == expected

    # Use uneven batches on the 2-color case.
    if primary == "Rush":
        monkeypatch.setattr(fg_scoring, "FG_MAX_BATCH", 3)
        gpu_split = fg_scoring.eval_fg_batch(stats[:16], timed, primary, bundle, floors=floors[:16], abort_requested=lambda: False)
        sub_cpu = {tuple(row): cpu_f[tuple(row)] for row in stats[:16].tolist() if tuple(row) in cpu_f}
        assert gpu_split == sub_cpu


def test_gpu_extract_fg_pincer_bounds_cpu_reference(tmp_path):
    """GPU `extract_fg_pincer_gpu` must soundly enclose every CPU-surviving FG Pincer surface and CM/FM box."""
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.gpu import fg_extract
    from tests.exact_bnb_support import cpu_fg_pincer_extractor
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle
    from tests.songs_support import make_song

    ts = np.concatenate([np.linspace(0.2, 14.0, 40), np.linspace(14.15, 22.0, 80)])
    timed = make_song(tuple(np.round(ts, 3).tolist()), mode="precise", name="ExtParity", difficulty="Hard", primary="Rush", secondary="Chill")
    curves = exact_search.stat_curves()
    inputs = search_inputs(timed)
    payload = build_timeline_payload(timed, curves)
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(timed, curves)
        bundle = load_scoring_bundle(timed, curves)

    values = np.array([2200.0, 2350.0, 2100.0], dtype=np.float64)
    prices = np.array([[0.8, 1.5, 1.5, 0.8, 0.8], [0.8, 0.0, 0.0, 0.0, 0.0], [0.8, -1.0, -1.0, -0.5, -0.5]], dtype=np.float64)
    boxes = (10, 160, 10, 160, 0, 160, 0, 160)
    notes = (100, 20)
    fg_params = (800_000.0, 120.0)
    frontiers = (bundle, (timed.timeline_key, payload))

    c_eff, c_grt, c_mm, c_box = cpu_fg_pincer_extractor(curves)(frontiers, inputs.ftff_shortlist, notes, boxes, (values, prices), fg_params)
    g_eff, g_grt, g_mm, g_box = _extract(
        frontiers, inputs.ftff_shortlist, notes, boxes, (values, prices), fg_params, lambda: False
    )
    assert c_eff.shape[0] > 0 and c_box[0] <= c_box[1]
    assert g_box[0] <= c_box[0] and g_box[1] >= c_box[1]
    assert g_box[2] <= c_box[2] and g_box[3] >= c_box[3]
    gpu_cells = {(int(r[0]), int(r[2])) for r in g_mm.tolist()}
    cpu_cells = {(int(r[0]), int(r[2])) for r in c_mm.tolist()}
    assert cpu_cells <= gpu_cells
    assert g_eff.shape[0] >= c_eff.shape[0]
    timing_keys = g_mm[:, 0] * fields.GRID_SIZE + g_mm[:, 2]
    assert np.all(timing_keys[1:] >= timing_keys[:-1])
    again = _extract(
        frontiers, inputs.ftff_shortlist, notes, boxes, (values, prices), fg_params, lambda: False
    )
    for actual, expected in zip(again[:3], (g_eff, g_grt, g_mm), strict=True):
        np.testing.assert_array_equal(actual, expected)


def _scan(timeline, surfaces, tables, box, params, abort, spans=None):
    from dataclasses import astuple, fields
    from gear_optimizer.solver.search_contracts import PincerDual, PincerScanRequest
    request = PincerScanRequest(*timeline, surfaces, PincerDual(*tables), box, *params, spans)
    result = exact_search.voronoi_pincer_scan(request, abort)
    return tuple(getattr(result, f.name) for f in fields(result))


def _extract(frontiers, shortlist, notes, boxes, dual, params, abort_requested):
    from gear_optimizer.gpu.fg_extract import extract_fg_pincer_gpu
    from gear_optimizer.solver.search_contracts import FgExtractRequest
    bundle, timeline = frontiers
    return extract_fg_pincer_gpu(FgExtractRequest(bundle, *timeline, shortlist, notes, boxes[:4], boxes[4:], dual, *params), abort_requested)


def test_fg_dispatch_rejects_inconsistent_batch_layouts():
    from gear_optimizer.gpu import fg_scoring

    rows = np.empty((2, 8), dtype=np.int32)
    with pytest.raises(ValueError, match="FG output shape"):
        fg_scoring.score_into(rows, GEM_BUDGET, {}, 0, (None, None, None), min_floor=0)
    with pytest.raises(ValueError, match="one floor per output row"):
        fg_scoring.score_into(rows, GEM_BUDGET, {}, 0, (None, None, None),
                              stats=np.zeros((2, 7), dtype=np.int32), floors=np.zeros(1, dtype=np.int32))


def test_fused_base_fg_matches_separate_dispatch_with_split_batches(tmp_path, monkeypatch):
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.gpu import fg_scoring
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle

    timed = song(n_notes=140, name="fused FG parity")
    with temporary_frontier_cache_scope(tmp_path):
        inputs = search_inputs(timed)
        ensure_cache(timed, inputs.curves)
        bundle = load_scoring_bundle(timed, inputs.curves)
        genomes = sample_genomes(inputs, n=14)
        genomes[5] = genomes[1]
        base, stats = exact_search.eval_genomes(inputs, genomes, lambda: False)
        aborted = iter((False, True))
        with pytest.raises(RuntimeError, match="aborted: before fg_score_chunk"):
            exact_search.eval_base_then_fg(inputs, genomes, bundle, 0, lambda: next(aborted))
        monkeypatch.setattr(exact_search, "_BATCH_GENOMES", 6)
        monkeypatch.setattr(fields, "FG_MAX_BATCH", 3)
        for floor in (0, int(np.median(base[:, 0]))):
            required = np.maximum(base[:, 0] + 1, floor)
            expected = fg_scoring.eval_fg_batch(stats, timed, PRIMARY, bundle,
                                                 floors=required, abort_requested=lambda: False)
            actual, totals, fg = exact_search.eval_base_then_fg(inputs, genomes, bundle, floor, lambda: False)
            np.testing.assert_array_equal(actual, base)
            np.testing.assert_array_equal(totals, stats)
            assert {key: winner for _, key, winner in fg} == expected
            assert [(i, key) for i, key, _ in fg] == [
                (i, key) for i, key in enumerate(map(tuple, stats.tolist()))
                if key in expected and expected[key].inner_row[0] >= required[i]
            ]


@pytest.mark.parametrize("chunked", [False, True])
def test_multislot_isolation_and_gpu_resident_pincer_compaction(tmp_path, monkeypatch, chunked):
    """Interleaving two distinct songs across GPU slots 0 and 1 (and compacting GPU-resident pincer surfaces
    and row spans across cut rounds) must produce bit-identical Base and FG outputs to isolated slot-0 runs."""
    from gear_optimizer.frontier.cache_scope import temporary_frontier_cache_scope
    from gear_optimizer.frontier.timeline_cache import build_timeline_payload
    from gear_optimizer.gpu import fg_extract, fg_scoring
    from gear_optimizer.solver.search_contracts import FgExtractRequest, PincerDual, PincerScanRequest, next_surface_id
    from tests.fg_cache_support import ensure_cache, load_scoring_bundle

    s0 = song(n_notes=120, name="MultiSlotA")
    s1 = song(n_notes=150, name="MultiSlotB")
    in0, in1 = search_inputs(s0), search_inputs(s1)
    p0 = build_timeline_payload(s0, in0.curves)
    p1 = build_timeline_payload(s1, in1.curves)
    g0 = sample_genomes(in0, n=16, seed=101)
    g1 = sample_genomes(in1, n=16, seed=202)
    with temporary_frontier_cache_scope(tmp_path):
        ensure_cache(s0, in0.curves)
        ensure_cache(s1, in1.curves)
        b0 = load_scoring_bundle(s0, in0.curves)
        b1 = load_scoring_bundle(s1, in1.curves)

        # Reference isolated runs on slot 0.
        ref0_base = exact_search.eval_genomes(in0, g0, lambda: False, slot=0, payload=p0)
        ref0_pol = exact_search.eval_seed_and_polish(in0, g0[:3], lambda: False, waves=(1, 2, 1), slot=0, payload=p0)
        ref0_fused = exact_search.eval_base_then_fg(in0, g0, b0, 0, lambda: False, slot=0, payload=p0)
        ref1_base = exact_search.eval_genomes(in1, g1, lambda: False, slot=0, payload=p1)
        ref1_pol = exact_search.eval_seed_and_polish(in1, g1[:3], lambda: False, waves=(1, 2, 1), slot=0, payload=p1)
        ref1_fused = exact_search.eval_base_then_fg(in1, g1, b1, 0, lambda: False, slot=0, payload=p1)

        # Interleaved multi-slot execution: slot 0 holds s0, slot 1 holds s1 concurrently.
        exact_search.eval_genomes(in0, g0[:4], lambda: False, slot=0, payload=p0)
        exact_search.eval_genomes(in1, g1[:4], lambda: False, slot=1, payload=p1)
        got0_base = exact_search.eval_genomes(in0, g0, lambda: False, slot=0, payload=None)
        got1_base = exact_search.eval_genomes(in1, g1, lambda: False, slot=1, payload=None)
        got0_pol = exact_search.eval_seed_and_polish(in0, g0[:3], lambda: False, waves=(1, 2, 1), slot=0, payload=None)
        got1_pol = exact_search.eval_seed_and_polish(in1, g1[:3], lambda: False, waves=(1, 2, 1), slot=1, payload=None)
        got0_fused = exact_search.eval_base_then_fg(in0, g0, b0, 0, lambda: False, slot=0, payload=None)
        got1_fused = exact_search.eval_base_then_fg(in1, g1, b1, 0, lambda: False, slot=1, payload=None)

        np.testing.assert_array_equal(got0_base[0], ref0_base[0])
        np.testing.assert_array_equal(got0_base[1], ref0_base[1])
        np.testing.assert_array_equal(got1_base[0], ref1_base[0])
        np.testing.assert_array_equal(got1_base[1], ref1_base[1])
        for a, b in zip(got0_pol, ref0_pol, strict=True):
            np.testing.assert_array_equal(a, b)
        for a, b in zip(got1_pol, ref1_pol, strict=True):
            np.testing.assert_array_equal(a, b)
        np.testing.assert_array_equal(got0_fused[0], ref0_fused[0])
        assert got0_fused[2] == ref0_fused[2]
        np.testing.assert_array_equal(got1_fused[0], ref1_fused[0])
        assert got1_fused[2] == ref1_fused[2]

        # Extract into slot 1 with surface_id, then run 2 consecutive GPU-resident pincer scans with compaction.
        sid0 = next_surface_id()
        values = np.array([2200.0, 2350.0], dtype=np.float64)
        prices = np.array([[0.8, 1.5, 1.5, 0.8, 0.8], [0.8, 0.0, 0.0, 0.0, 0.0]], dtype=np.float64)
        eff, grt, mm, box = fg_extract.extract_fg_pincer_gpu(
            FgExtractRequest(
                b1, s1.timeline_key, p1, in1.ftff_shortlist, (100, 50),
                (10, 160, 10, 160), (0, 160, 0, 160), (values, prices), 500_000.0, 120.0,
                surface_id=sid0,
            ),
            lambda: False,
            slot=1,
        )
        assert eff.shape[0] > 0
        mus = np.zeros_like(prices)
        k_axis = np.arange(fields.GEM_BUDGET + 1, dtype=np.float64)
        v_elem = values[:, None] - 4.0 * (fields.GEM_BUDGET - k_axis[None, :])
        v_free = values[:, None] - 5.0 * (fields.GEM_BUDGET - k_axis[None, :])
        cost = np.zeros((fields.VORONOI_PINCER_COST_ROWS, fields.VORONOI_PINCER_K + 1), dtype=np.float64)
        dual = PincerDual(prices, mus, v_elem, v_free, cost, cost)

        # Round 1 & 2 via GPU-resident surfaces + GPU-resident row_spans (passing surfaces=None on round 2!).
        if chunked:
            assert len(eff) > 1
            monkeypatch.setattr(exact_search, "MAX_PINCER_SURFACES", len(eff) // 2)
        sid1, sid2 = next_surface_id(), next_surface_id()
        r1_gpu = exact_search.voronoi_pincer_scan(
            PincerScanRequest(
                s1.timeline_key, None, None, dual, box, 500_000.0, 120.0, 154.0, 0, 0, 6.0, 6.0,
                False, True, 4, False, surface_id=sid0, next_surface_id=sid1, gpu_spans_mode=1, n_surfaces=len(eff),
            ),
            lambda: False,
            slot=1,
        )
        assert r1_gpu.alive is not None and np.any(r1_gpu.alive)
        n_alive1 = int(np.count_nonzero(r1_gpu.alive))
        r2_gpu = exact_search.voronoi_pincer_scan(
            PincerScanRequest(
                s1.timeline_key, None, None, dual, r1_gpu.box, 550_000.0, 120.0, 154.0, 0, 0, 6.0, 6.0,
                False, True, 4, False, surface_id=sid1, next_surface_id=sid2, gpu_spans_mode=2, n_surfaces=n_alive1,
            ),
            lambda: False,
            slot=1,
        )
        # Always compare against a single host-uploaded scan with explicit spans.
        monkeypatch.setattr(exact_search, "MAX_PINCER_SURFACES", len(eff))
        spans = np.full((len(eff), (box[1] - box[0]) // 4 + 1), (box[2] << 8) | box[3], dtype=np.int32)
        r1_host = exact_search.voronoi_pincer_scan(
            PincerScanRequest(
                s1.timeline_key, p1, (eff, grt, mm), dual, box, 500_000.0, 120.0, 154.0, 0, 0, 6.0, 6.0,
                False, True, 4, False, row_spans=spans,
            ),
            lambda: False,
            slot=0,
        )
        lo = (r1_host.box[0] - box[0]) // 4
        hi = (r1_host.box[1] - box[0]) // 4 + 1
        spans2 = spans[r1_host.alive, lo:hi].copy()
        r2_host = exact_search.voronoi_pincer_scan(
            PincerScanRequest(
                s1.timeline_key, p1, (eff[r1_host.alive], grt[r1_host.alive], mm[r1_host.alive]), dual,
                r1_host.box, 550_000.0, 120.0, 154.0, 0, 0, 6.0, 6.0,
                False, True, 4, False, row_spans=spans2,
            ),
            lambda: False,
            slot=0,
        )
        np.testing.assert_array_equal(r1_gpu.slacks, r1_host.slacks)
        np.testing.assert_array_equal(r1_gpu.witnesses, r1_host.witnesses)
        assert r1_gpu.box == r1_host.box
        np.testing.assert_array_equal(r1_gpu.alive, r1_host.alive)
        np.testing.assert_array_equal(r2_gpu.slacks, r2_host.slacks)
        np.testing.assert_array_equal(r2_gpu.witnesses, r2_host.witnesses)
        assert r2_gpu.box == r2_host.box
        np.testing.assert_array_equal(r2_gpu.alive, r2_host.alive)
