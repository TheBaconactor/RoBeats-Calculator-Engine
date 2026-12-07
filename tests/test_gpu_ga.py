"""The GPU GA through gpu.ga.run_ga, and its kernels' invariants. Everything here is checked to the bit: the gate proves
equality across commits, these prove what it does not (no comparison against a former self)."""

import numpy as np
import pytest
import taichi as ti

from gear_optimizer.gpu import device, fields, ga, kernels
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
from gear_optimizer.solver.ga_selection import select_ga_loadouts
from tests.gpu_support import PRIMARY, SECONDARY, ga_inputs, registry, song

pytestmark = pytest.mark.gpu


def _run(inputs, seed: int = 7) -> np.ndarray:
    return ga.run_ga(inputs, seed, lambda: False)


def test_a_table_repeats_exactly_and_holds_what_the_host_computes():
    inputs = ga_inputs(num_runs=3)
    table = _run(inputs)
    np.testing.assert_array_equal(_run(inputs), table)
    assert table.shape == (3, fields.GA_FG_CANDIDATES_PER_RUN + 1, fields.GA_FG_CANDIDATE_COLS)
    columns = [0, 1, 2, COLOR_TO_STAT_INDEX[PRIMARY], COLOR_TO_STAT_INDEX[SECONDARY], 3, 4]
    rows = table.reshape(-1, table.shape[-1])
    rows = rows[rows[:, 0] > 0]
    assert len(rows) > 3
    np.testing.assert_array_equal(rows[:, 10], rows[:, 0])  # the result row's score
    np.testing.assert_array_equal(
        rows[:, 17:24], (inputs.base_fixed_stats_arr + inputs.item_stats[rows[:, 1:10]].sum(axis=1))[:, columns]
    )
    assert np.all(np.diff(rows[:, 7:10], axis=1) >= 0), "minis sorted"
    assert np.all(rows[:, 11:17].sum(axis=1) == GEM_BUDGET), "every gem spent"
    for run in table:
        assert run[0, 0] >= run[1:, 0].max(), "row 0 is the run's best"
        assert np.all(np.diff(run[1:, 0]) <= 0), "the population rows go down in score"


def test_the_batch_width_changes_nothing(monkeypatch):
    inputs = ga_inputs(num_runs=6, n_genomes=32)
    monkeypatch.setattr(ga, "_BATCH_GENOMES", 6 * 32)
    whole = _run(inputs)
    monkeypatch.setattr(ga, "_BATCH_GENOMES", 2 * 32)
    np.testing.assert_array_equal(_run(inputs), whole)


def test_a_seed_changes_the_search():
    inputs = ga_inputs()
    assert not np.array_equal(_run(inputs, seed=1), _run(inputs, seed=2))


def test_the_memo_serves_a_repeated_population_and_ends_with_the_song():
    first, second = ga_inputs(song(name="First")), ga_inputs(song(n_notes=80, name="Second"))
    device.ensure_ready()
    fields.ga_eval_cache_results.fill(0)
    device.hard_reset("a fresh memo")
    fresh = _run(second)
    _run(first)
    np.testing.assert_array_equal(_run(second), fresh)
    flags = gpu_color_flags(second.color_flags)
    shortlist = device.upload_shortlist(second.ftff_shortlist)
    kernels.evaluate_kernel(16, flags, *shortlist)
    kernels.evaluate_kernel(16, flags, *shortlist)
    assert int(fields.ga_search_count[0]) == 0


def test_a_clone_population_breeds_children_and_keeps_its_elite():
    device.ensure_ready()
    n_genomes = 32
    row = np.asarray([1, 10, 20, 30, 40, 50, 60, 61, 62], dtype=np.int32)
    device.upload_items(
        np.zeros((128, fields.ITEM_STAT_DIM), dtype=np.int32),
        np.asarray([1, 10, 20, 30, 40, 50, 60, 60, 60], dtype=np.int32),
        np.asarray([8, 8, 8, 8, 8, 8, 20, 20, 20], dtype=np.int32),
        np.zeros(fields.ITEM_STAT_DIM, dtype=np.int32),
    )
    kernels.start_batch_kernel(0, 1, n_genomes, 123, 0)
    kernels.load_population_kernel(np.tile(row, (n_genomes, 1)), n_genomes)
    winners = np.zeros((fields.MAX_GENOMES, fields.GA_WINNER_COLS), dtype=np.int32)
    winners[:n_genomes, 0] = np.arange(n_genomes + 1, 1, -1)
    fields.chunk_best_results.from_numpy(winners)
    fields.ga_run_best.fill(0)
    kernels.next_generation_kernel(0, 1, n_genomes)
    population = fields.population_indices.to_numpy()[:n_genomes]
    np.testing.assert_array_equal(population[0], row)
    assert len({tuple(genome) for genome in population.tolist()}) > 1


def test_each_run_breeds_its_elite_from_its_own_best():
    device.ensure_ready()
    n_genomes = 32
    device.upload_items(
        np.zeros((128, fields.ITEM_STAT_DIM), dtype=np.int32),
        np.asarray([1, 10, 20, 30, 40, 50, 60, 60, 60], dtype=np.int32),
        np.asarray([8, 8, 8, 8, 8, 8, 20, 20, 20], dtype=np.int32),
        np.zeros(fields.ITEM_STAT_DIM, dtype=np.int32),
    )
    kernels.start_batch_kernel(0, 2, n_genomes, 123, 0)
    population = np.tile(np.asarray([1, 10, 20, 30, 40, 50, 60, 61, 62], dtype=np.int32), (2 * n_genomes, 1))
    population[1] = np.asarray([2, 11, 21, 31, 41, 51, 61, 62, 63], dtype=np.int32)  # run 0's best
    population[n_genomes + 2] = np.asarray([3, 12, 22, 32, 42, 52, 62, 63, 64], dtype=np.int32)  # run 1's
    kernels.load_population_kernel(population, 2 * n_genomes)
    winners = np.zeros((fields.MAX_GENOMES, fields.GA_WINNER_COLS), dtype=np.int32)
    winners[: 2 * n_genomes, 0] = 10
    winners[1, 0], winners[n_genomes + 2, 0] = 30, 20
    fields.chunk_best_results.from_numpy(winners)
    fields.ga_run_best.fill(0)
    kernels.next_generation_kernel(0, 2, n_genomes)
    bred = fields.population_indices.to_numpy()[: 2 * n_genomes]
    np.testing.assert_array_equal(bred[0], population[1])
    np.testing.assert_array_equal(bred[n_genomes], population[n_genomes + 2])


@ti.kernel
def _find_representatives(n_genomes: ti.i32):
    """The test harness's representative pass: the production stages of evaluate_kernel, on stats the test uploaded."""
    kernels._prepare_evals(n_genomes)
    for g in range(n_genomes):
        kernels._memo_lookup(g)
    kernels._resolve_representatives(n_genomes)


@ti.kernel
def _scatter_results(n_genomes: ti.i32):
    kernels._scatter_results(n_genomes)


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
    kernels._finish_lanes(n_genomes)


def test_a_tie_between_lanes_goes_to_the_lowest_combo():
    device.ensure_ready()
    fields.chunk_best_results.fill(0)
    fields.ga_survivor_count[0] = 3
    for lane, winner in enumerate(([9, 7, 1, 1, 1, 1], [9, 3, 2, 2, 2, 2], [8, 1, 3, 3, 3, 3])):
        for column, value in enumerate(winner):
            fields.ga_lane_best_results[0, lane, column] = value
    _finish_lanes(1)
    assert fields.chunk_best_results.to_numpy()[0].tolist() == [9, 3, 2, 2, 2, 2]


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


class _CountingTopk:
    """ga_init_heuristic_topk's stand-in: a from_numpy that counts its transfers, like the real field's."""

    def __init__(self, wrapped):
        self.wrapped, self.calls = wrapped, 0

    def from_numpy(self, array):
        self.calls += 1
        return self.wrapped.from_numpy(array)


def test_an_unchanged_upload_is_not_transferred_again(monkeypatch):
    device.ensure_ready()
    topk = _CountingTopk(fields.ga_init_heuristic_topk)
    monkeypatch.setattr(fields, "ga_init_heuristic_topk", topk)
    array = np.zeros((fields.MAX_SLOTS, fields.GA_INIT_HEURISTIC_K), dtype=np.int32)
    device.upload_init_topk(array)
    device.upload_init_topk(array)
    assert topk.calls == 1
    device.upload_init_topk(np.ones((fields.MAX_SLOTS, fields.GA_INIT_HEURISTIC_K), dtype=np.int32))
    assert topk.calls == 2


def test_a_failed_upload_is_not_remembered(monkeypatch):
    device.ensure_ready()
    array = np.zeros((fields.MAX_SLOTS, fields.GA_INIT_HEURISTIC_K), dtype=np.int32)
    device.upload_init_topk(array)
    real_field = fields.ga_init_heuristic_topk

    class Failing:
        def from_numpy(self, a):
            raise RuntimeError("boom")

    monkeypatch.setattr(fields, "ga_init_heuristic_topk", Failing())
    with pytest.raises(RuntimeError):
        device.upload_init_topk(np.ones((fields.MAX_SLOTS, fields.GA_INIT_HEURISTIC_K), dtype=np.int32))
    assert "topk" not in device._ga_uploads  # the miss invalidated the stale copy before the failed transfer
    topk = _CountingTopk(real_field)
    monkeypatch.setattr(fields, "ga_init_heuristic_topk", topk)
    device.upload_init_topk(array)  # the array the lost snapshot held still transfers: no false hit on undelivered data
    assert topk.calls == 1


def test_a_hard_reset_forgets_uploaded_copies():
    device.ensure_ready()
    array = np.zeros((fields.MAX_SLOTS, fields.GA_INIT_HEURISTIC_K), dtype=np.int32)
    device.upload_init_topk(array)
    assert "topk" in device._ga_uploads
    device.hard_reset("test")
    assert "topk" not in device._ga_uploads  # the reset forgot the device copies
    device.ensure_ready()
    device.upload_init_topk(array)
    assert "topk" in device._ga_uploads  # so the same upload transfers and commits again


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
        arrs = (s, c, np.ascontiguousarray(combos, dtype=np.int32))
        if readonly:
            for a in arrs:
                a.setflags(write=False)
        return FtffShortlist(*arrs)

    # Empty shortlist succeeds cleanly and allocates the reusable buffer.
    (buf0,) = device.upload_shortlist(make_sl(np.empty(0, dtype=np.int32)))
    assert buf0.shape[0] >= device._SHORTLIST_MIN_CAPACITY

    # Read-only shortlist uploads once, then skips on repeat; shrinking reuses the same device buffer.
    calls = 0
    real_kernel = kernels.upload_shortlist_kernel

    def counting_kernel(*args):
        nonlocal calls
        calls += 1
        return real_kernel(*args)

    monkeypatch.setattr(kernels, "upload_shortlist_kernel", counting_kernel)
    small = make_sl(np.arange(128, dtype=np.int32))
    (buf1,) = device.upload_shortlist(small)
    assert buf1 is buf0 and calls == 1
    (buf2,) = device.upload_shortlist(small)
    assert buf2 is buf0 and calls == 1  # read-only cache hit skipped the upload

    # Growing past capacity reallocates once; a smaller shortlist after it reuses the larger buffer.
    big_n = buf0.shape[0] + 64
    big_vals = np.arange(big_n, dtype=np.int32)
    (buf3,) = device.upload_shortlist(make_sl(big_vals))
    assert buf3 is not buf0 and buf3.shape[0] >= big_n and calls == 2
    np.testing.assert_array_equal(buf3.to_numpy()[:big_n], big_vals)

    # Mutating a writable shortlist in place never gets a false hit.
    writable = make_sl(np.array([10, 20, 30], dtype=np.int32), readonly=False)
    (buf4,) = device.upload_shortlist(writable)
    assert buf4 is buf3 and calls == 3
    writable.combos[1] = 99
    (buf5,) = device.upload_shortlist(writable)
    assert buf5 is buf3 and calls == 4
    np.testing.assert_array_equal(buf5.to_numpy()[:3], [10, 99, 30])


@ti.kernel
def _score_every_pair(n_genomes: ti.i32, n_combos: ti.i32, flags: GpuColorFlags, out: ti.types.ndarray(dtype=ti.i32, ndim=3)):
    """out[genome, combo]: [best score, PP, CM, FM, element gems] of the combo, or -1 past the genome's FT/FF gem limits, by
    scoring every (CM, FM) pair of every surface: no bound decides anything here."""
    for genome, combo in ti.ndrange(n_genomes, n_combos):
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        result = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
        ft, ff = fields.ftff_combo_ft[combo], fields.ftff_combo_ff[combo]
        if stats[5] + (ft * 3) <= MAX_STAT and stats[6] + (ff * 3) <= MAX_STAT:
            option = kernels._combo_option(combo, stats, flags)
            for pool_idx in range(option[0], option[0] + option[1]):
                ctx = search_context(option[2], stats, option[3], flags, pool_idx)
                best = ti.Vector([-1, 0, 0, 0, 0], dt=ti.i32)
                for g_cm in range(ctx.max_cm_gems + 1):
                    for g_fm in range(ti.min(ctx.max_fm_gems, ctx.budget - g_cm) + 1):
                        score = pair_score(ctx, g_cm, g_fm, 0)
                        g_pp = _best_pp_gems(ctx, ctx.budget - g_cm - g_fm)
                        if _improves(score, g_cm, g_fm, g_pp, best):
                            best = ti.Vector([score, g_pp, g_cm, g_fm, ctx.budget - g_cm - g_fm - g_pp])
                if best[0] > result[0]:
                    result = best
        for i in ti.static(range(5)):
            out[genome, combo, i] = result[i]


@ti.kernel
def _reference_bounds(n_genomes: ti.i32, n_combos: ti.i32, flags: GpuColorFlags, out: ti.types.ndarray(dtype=ti.f32, ndim=2)):
    """out[genome, combo]: the largest reference bound over the combo's surfaces."""
    w_ov: ti.i32 = gem_weights(flags)[3]
    for genome, combo in ti.ndrange(n_genomes, n_combos):
        stats = ti.cast(fields.genome_base_stats[genome], ti.i32)
        option = kernels._combo_option(combo, stats, flags)
        base = ti.cast(option[3] + (option[2] * w_ov), ti.f32)
        bound: ti.f32 = 0.0
        for pool_idx in range(option[0], option[0] + option[1]):
            bound = ti.max(bound, reference_bound(fields.ga_gem_reference[genome], base, fields.grid_frontier_shape_pool[pool_idx]))
        out[genome, combo] = bound


def _exhaustive_winners(n_genomes: int, flags, shortlist) -> np.ndarray:
    """Each genome's winner over its key's shortlist: the highest score, then the lowest combo index. The reference each
    genome was searched with must bound every combo of it, not only its winner's."""
    out = np.zeros((n_genomes, fields.MAX_FTFF_COMBOS, 5), dtype=np.int32)
    _score_every_pair(n_genomes, fields.MAX_FTFF_COMBOS, flags, out)
    bounds = np.zeros((n_genomes, fields.MAX_FTFF_COMBOS), dtype=np.float32)
    _reference_bounds(n_genomes, fields.MAX_FTFF_COMBOS, flags, bounds)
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


# Loadouts without CM or FM and with high element stats spend every gem on them: the residual budget binds.
@pytest.mark.parametrize("n_notes, multipliers, elements", [(400, 1, 1), (40, 1, 1), (400, 0, 1), (400, 0, 60), (2000, 0, 60)])
def test_the_culled_shortlist_search_finds_the_exhaustive_winners_every_time(n_notes, multipliers, elements):
    inputs = ga_inputs(song(n_notes=n_notes, name=f"Exhaustive {n_notes}"), multipliers=multipliers, elements=elements)
    n_genomes = 24
    device.ensure_ready()
    device.upload_timeline(inputs.timed_song.timeline_key, ga.build_or_load_timeline_frontier_payload(inputs.timed_song, inputs.curves).payload)
    device.upload_items(inputs.item_stats, inputs.slot_start, inputs.slot_count, inputs.base_fixed_stats_arr)
    fields.ga_init_heuristic_topk.from_numpy(np.ascontiguousarray(inputs.init_heuristic_topk, dtype=np.int32))
    kernels.start_batch_kernel(0, 1, n_genomes, 20260612, 0)
    flags = gpu_color_flags(inputs.color_flags)
    shortlist = device.upload_shortlist(inputs.ftff_shortlist)

    def search() -> np.ndarray:
        fields.ga_eval_cache_results.fill(0)
        kernels.evaluate_kernel(n_genomes, flags, *shortlist)
        return fields.chunk_best_results.to_numpy()[:n_genomes].copy()

    winners = search()
    assert np.all(winners[:, 0] > 0)
    np.testing.assert_array_equal(search(), winners)  # the shared incumbent's atomic order must not reach the winner
    np.testing.assert_array_equal(winners, _exhaustive_winners(n_genomes, flags, inputs.ftff_shortlist))


def test_a_table_selects_like_the_stored_surface_would():
    inputs = ga_inputs(num_runs=3)
    table = _run(inputs)
    from gear_optimizer.solver.ga_selection import effective_tables

    rank, sig = effective_tables(registry(), PRIMARY, SECONDARY)
    selection = select_ga_loadouts(table, rank, sig, 51)
    assert selection.best_score == selection.scores.max()
    assert len(selection.scores) == len({
        (tuple(sorted(rank[row[:6]].tolist())), tuple(sorted(sig[row[6:9]].tolist()))) for row in selection.genomes
    })


@ti.kernel
def _surface_rows(result: ti.types.ndarray(dtype=ti.i32, ndim=1)):
    stats = ti.Vector([0, 0, 0, 0, 0, 0, 0], dt=ti.i32)
    for _ in range(1):  # the search's own loops must not be the kernel's top level
        result[0] = exact_gem_search(
            ti.Vector([0, 2, 0, 0]), stats, GpuColorFlags(*[0] * 12), 0, fields.ga_gem_reference[0]
        )[0]


def test_the_score_of_a_cell_is_its_best_surface():
    """Two retained surfaces of one cell: normal head + normal body is 2 x the first's; the second's fever body wins."""
    device.ensure_ready()
    fields.song_head_len[0] = 0
    fields.grid_frontier_body_fever_pool[0] = 0
    fields.grid_frontier_body_normal_pool[0] = 1
    fields.grid_frontier_body_fever_pool[1] = 1
    fields.grid_frontier_body_normal_pool[1] = 0
    fields.grid_frontier_shape_pool[0] = [0, 1, 0, 0]
    fields.grid_frontier_shape_pool[1] = [1, 0, 0, 0]
    fields.ga_gem_reference[0] = {
        "base": 0.0, "scale": [1.0e20] * 4, "combo_lo": 1.0, "combo_hi": 1.0, "fever_lo": 1.0, "fever_hi": 1.0,
        "inverse_base_lo": 1.0, "inverse_base_hi": 1.0,
    }
    out = np.zeros(1, dtype=np.int32)
    _surface_rows(out)
    curves = ga.stat_curves().f32
    base = float(curves["Perfect Points"][0])
    combo, fever = float(curves["Combo Multiplier"][0]), float(curves["Fever Multiplier"][0])
    assert out[0] == int(np.float32(np.float32(base * combo) * fever))
