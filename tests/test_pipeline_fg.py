"""The FG stage's result rule: FG results are materialized best solve score first, at most LOADOUTS_PER_SONG_LIMIT,
and a loadout whose FG plan no legal hit timing plays goes back in line with its next best surface, until it runs out of
tries and keeps no FG result."""

from types import SimpleNamespace

import numpy as np
import pytest

from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
from gear_optimizer.pipeline.fg import FG_PLAN_TRIES, best_fg_results
from gear_optimizer.solver.base_stats import build_stats_dict, loadout_totals
from gear_optimizer.solver.item_registry import ItemRegistry
from gear_optimizer.solver.loadout_selection import LoadoutSelection
from gear_optimizer.trace.reconstruct import UnplayableTrace


def _jobs(scores):
    return [(index, SimpleNamespace(best_score=score)) for index, score in enumerate(scores)]


def _materialize(unplayable=()):
    def materialize(index, result):
        if index in unplayable:
            raise UnplayableTrace("note_graph: exact input order has no legal bounded hit for note 7's Perfect judgment")
        return SimpleNamespace(score=result.best_score)

    return materialize


def _lower_surface(_index, result):
    return SimpleNamespace(best_score=result.best_score - 10)


def test_results_come_best_first_and_stop_at_the_board_size():
    scores = [1000 + (7 * i) % 97 for i in range(LOADOUTS_PER_SONG_LIMIT + 9)]
    got = best_fg_results(_jobs(scores), _materialize(), _lower_surface, "Song")
    assert [fg.score for _index, fg in got] == sorted(scores, reverse=True)[:LOADOUTS_PER_SONG_LIMIT]


def test_an_unplayable_fg_plan_goes_back_in_line_with_its_next_best_surface():
    scores = [1000, 999, 985]

    def materialize(index, result):
        if index == 0 and result.best_score == 1000:
            raise UnplayableTrace("note_graph: note 7's input has no frame of its own at any rate")
        return SimpleNamespace(score=result.best_score)

    got = best_fg_results(_jobs(scores), materialize, _lower_surface, "Song")
    assert [(index, fg.score) for index, fg in got] == [(1, 999), (0, 990), (2, 985)]


def test_a_loadout_out_of_tries_keeps_no_fg_result_and_the_next_takes_its_place():
    scores = [1000 - 100 * i for i in range(LOADOUTS_PER_SONG_LIMIT + 1)]
    tried = []

    def next_best(index, result):
        tried.append(index)
        return _lower_surface(index, result)

    got = best_fg_results(_jobs(scores), _materialize(unplayable={1}), next_best, "Song")
    assert [index for index, _fg in got] == [0, *range(2, LOADOUTS_PER_SONG_LIMIT + 1)]
    assert tried == [1] * (FG_PLAN_TRIES - 1)


def test_any_other_materialization_error_still_fails_the_song():
    def materialize(index, result):
        raise ValueError("ForceGreats response frontier exact surface replay failed")

    with pytest.raises(ValueError, match="exact surface replay failed"):
        best_fg_results(_jobs([100, 99]), materialize, _lower_surface, "Song")


def test_finish_fg_skips_non_winning_meta_loadouts(monkeypatch):
    """Non-winning meta loadouts (`FG == Base`) must not enter best_fg_results or crowd out eligible FG winners."""
    from gear_optimizer.pipeline import fg as fg_stage
    from gear_optimizer.stats import empty_stats

    n_meta = LOADOUTS_PER_SONG_LIMIT
    # 51 high-scoring non-eligible meta loadouts (Base == FG == 200_000..200_050) + 1 lower eligible FG winner (Base 100k, FG 150k)
    surface_rows = []
    fg_rows = {}
    for i in range(n_meta):
        st = empty_stats()
        st["Perfect Points"] = i
        score = 200_000 + i
        surface_rows.append(((0, 0, 0, 0, 0, 0, 0, 0, 0), score, (score, 0, 0, 0, 0, 0, 0), ("H",) * 6 + ("M",) * 3, st))
        fg_rows[(i, 0, 0, 0, 0, 0, 0)] = SimpleNamespace(best_score=score)
    elig_st = empty_stats()
    elig_st["Perfect Points"] = 999
    surface_rows.append(((0, 0, 0, 0, 0, 0, 0, 0, 0), 100_000, (100_000, 0, 0, 0, 0, 0, 0), ("H",) * 6 + ("M",) * 3, elig_st))
    fg_rows[(999, 0, 0, 0, 0, 0, 0)] = SimpleNamespace(best_score=150_000)

    monkeypatch.setattr(fg_stage, "_selected_surface", lambda _song, _sel, _rows: surface_rows)

    def replay(*, score_row, scoring_bundle, **_kw):
        assert isinstance(scoring_bundle, fg_stage.ReplayAxes)
        return score_row

    monkeypatch.setattr(fg_stage, "response_axes", lambda *_: (None, (), (), ()))
    monkeypatch.setattr(fg_stage, "fg_solve_result", replay)
    materialized: list[int] = []

    def fake_materialize(**kw):
        materialized.append(kw["result"].best_score)
        return {
            "Score": kw["result"].best_score, "BaseScore": kw["paired_base_score"], "GemCounts": {}, "FT": 0, "FF": 0,
            "Selected Element": "Rush", "Stats": kw["base_stats"], "response_surface": tuple(range(11)),
            "ForceGreats": {"final_score": kw["result"].best_score, "frontier_trace": [{"ok": 1}]},
        }

    monkeypatch.setattr(fg_stage, "materialize_force_payload_from_response_frontier", fake_materialize)
    timed = SimpleNamespace(
        mode="precise", chart=SimpleNamespace(name="Song"),
        fg_inputs=SimpleNamespace(primary_color="Rush", secondary_color="Chill"),
    )
    gpu_inputs = SimpleNamespace(
        timed_song=timed, curves="curves", meta_primary_color="Rush",
        registry=SimpleNamespace(id_to_item={}),  # empty gear slot ids (0) must not KeyError
    )
    song = SimpleNamespace(
        gpu_inputs=gpu_inputs, config=SimpleNamespace(db_key="Song"),
        runtime=SimpleNamespace(fg=SimpleNamespace(fg_response_scoring_bundle=None)),
    )
    solved = fg_stage.finish_fg(song, fg_stage.FgCandidates(None, fg_rows, 0), fg_stage.FgTraceMaterializationCache())
    assert materialized == [150_000]
    assert [(idx, fg.score) for idx, fg in solved.fg] == [(n_meta, 150_000)]



@pytest.mark.parametrize("certified", [False, True])
@pytest.mark.parametrize("queued", [False, True])
def test_finish_fg_refills_the_board_after_an_unplayable_candidate(monkeypatch, certified, queued):
    from contextlib import contextmanager
    from gear_optimizer.pipeline import prepare, solve
    from gear_optimizer.pipeline import fg as fg_stage
    from gear_optimizer.frontier import fg_cache
    from tests.items_support import make_gear, make_song_mini

    slots = ["Hat", "Neck", "Face", "Shirt", "Back", "Pants"]
    gear_pool = {slot: [] for slot in slots}
    for i in range(LOADOUTS_PER_SONG_LIMIT + 52):
        gear_pool["Hat"].append(make_gear(f"Hat {i:03d}", slot="Hat", **{"Perfect Points": i + 1}))
    for slot in slots[1:]:
        gear_pool[slot].append(make_gear(f"{slot} Gear", slot=slot))
    minis = [make_song_mini(f"Mini {i}", **{"Perfect Points": i + 1, "Rush": i + 1}) for i in range(3)]
    registry = ItemRegistry(gear_pool, minis, slots)
    arrays = registry.to_gpu_arrays()
    other_ids = [registry.item_to_id[(i, f"{slot} Gear")] for i, slot in enumerate(slots[1:], start=1)]
    mini_ids = [registry.item_to_id[(6, mini.name)] for mini in minis]

    genomes, base_scores = [], []
    for i in range(LOADOUTS_PER_SONG_LIMIT + 52):
        hat_id = registry.item_to_id[(0, f"Hat {i:03d}")]
        genomes.append((hat_id, *other_ids, *mini_ids))
        base_scores.append(200_000 + i if i < LOADOUTS_PER_SONG_LIMIT else 100_000 + i - LOADOUTS_PER_SONG_LIMIT)
    genomes = np.asarray(genomes, dtype=np.int32)
    base_scores = np.asarray(base_scores, dtype=np.int32)
    results = np.zeros((len(genomes), 7), dtype=np.int32)
    results[:, 0] = base_scores
    selection = LoadoutSelection(
        int(base_scores[0]), genomes[0], results[0], base_scores, genomes, results,
        np.zeros((len(genomes), 7), dtype=np.int32),
    )

    fixed = np.zeros(10, dtype=np.int32)
    fg_rows = {}
    for i, (genome, base_score) in enumerate(zip(genomes, base_scores, strict=True)):
        totals = loadout_totals(build_stats_dict(fixed + arrays["item_stats"][genome].sum(axis=0)), "Rush", "Chill")
        fg_score = int(base_score) if i < LOADOUTS_PER_SONG_LIMIT else 150_000 + i - LOADOUTS_PER_SONG_LIMIT
        fg_rows[tuple(totals)] = SimpleNamespace(best_score=fg_score, surface=(fg_score,), inner_row=(fg_score,))

    monkeypatch.setattr(fg_stage, "fg_solve_result", lambda *, score_row, **_kw: score_row)
    monkeypatch.setattr(fg_stage, "bundle_without_surface", lambda bundle, exclude: bundle)
    monkeypatch.setattr(fg_stage, "score_fg_base_components", lambda **_kw: fg_rows)
    loads = []
    bundle = SimpleNamespace(cache_key="k")

    def load_bundle(*_args, bundle_key):
        assert materialized[-1][0] == 100_051
        loads.append(bundle_key)
        return bundle

    monkeypatch.setattr(fg_stage, "load_response_frontier_scoring_bundle", load_bundle)
    monkeypatch.setattr(fg_stage, "response_axes", lambda *_: (None, (), (), ()))
    releases = []
    monkeypatch.setattr(fg_cache, "release_fg_response_song_memory", releases.append)
    materialized, caches = [], []

    def fake_materialize(**kw):
        caches.append(kw["trace_cache"])
        materialized.append((kw["paired_base_score"], kw["result"].best_score))
        if kw["paired_base_score"] == 100_051:
            raise UnplayableTrace("note_graph: exact input order has no legal bounded hit")
        return {
            "Score": kw["result"].best_score, "BaseScore": kw["paired_base_score"], "GemCounts": {}, "FT": 0, "FF": 0,
            "Selected Element": "Rush", "Stats": kw["base_stats"], "response_surface": tuple(range(11)),
            "ForceGreats": {"final_score": kw["result"].best_score, "frontier_trace": [{"ok": 1}]},
        }

    monkeypatch.setattr(fg_stage, "materialize_force_payload_from_response_frontier", fake_materialize)
    timed = SimpleNamespace(
        mode="precise", chart=SimpleNamespace(name="Song"),
        fg_inputs=SimpleNamespace(primary_color="Rush", secondary_color="Chill"),
    )
    gpu_inputs = SimpleNamespace(
        timed_song=timed, curves="curves", meta_primary_color="Rush", meta_secondary_color="Chill",
        item_stats=arrays["item_stats"], base_fixed_stats_arr=fixed,
        minis_by_name={mini.name: mini for mini in minis}, registry=registry,
    )
    song = SimpleNamespace(
        gpu_inputs=gpu_inputs, config=SimpleNamespace(db_key="Song"),
        runtime=SimpleNamespace(fg=SimpleNamespace(
            fg_response_scoring_bundle=bundle if certified else None, fg_prefetch_future=None, fg_bundle_key="k",
        )),
    )

    # The exact search stopped at 51 FG candidates. The worst candidate it
    # left out becomes the last playable winner after the best plan drops out.
    lowest_fg = LOADOUTS_PER_SONG_LIMIT
    keep = np.arange(len(genomes)) != lowest_fg
    initial = selection._replace(
        scores=base_scores[keep], genomes=genomes[keep], results=results[keep],
        base_stats=selection.base_stats[keep],
    )
    expansions = []

    def refill():
        assert materialized
        assert all(base_score != 100_000 for base_score, _ in materialized)
        assert song.runtime.fg.fg_response_scoring_bundle.cache_key == "k"
        return fg_stage.FgCandidates(selection, fg_rows, 0)

    def expand(limit):
        expansions.append(limit)
        return refill()

    candidates = fg_stage.FgCandidates(initial, fg_rows, 150_001, refill if certified else None)
    if queued:
        leases = []

        @contextmanager
        def lease_slot():
            leases.append(len(materialized))
            yield

        def search(prepared, proxy, limit):
            assert prepared is song
            return (candidates if limit == LOADOUTS_PER_SONG_LIMIT else expand(limit)), None

        monkeypatch.setattr(prepare, "prepare_native_song", lambda task, **kw: song)
        monkeypatch.setattr(solve, "run_exact_search", search)
        solved = solve.solve_queued_song("Song", SimpleNamespace(lease_slot=lease_slot))
        assert len(leases) == (1 if certified else 2)
    else:
        solved = solve.finish_song(song, (candidates, expand))

    assert expansions == ([] if certified else [2 * LOADOUTS_PER_SONG_LIMIT])
    assert caches[0] is caches[-1]
    assert loads == ([] if certified else ["k"])
    assert releases == ["k"]
    assert song.runtime.fg.fg_response_scoring_bundle is None
    assert sum(1 for base_score, _score in materialized if base_score == 100_051) == 2 * FG_PLAN_TRIES
    assert materialized[-1] == (100_000, 150_000)
    assert [index for index, _fg in solved.fg] == list(range(51, 2 * LOADOUTS_PER_SONG_LIMIT))
    assert len(solved.loadouts) == 2 * LOADOUTS_PER_SONG_LIMIT
