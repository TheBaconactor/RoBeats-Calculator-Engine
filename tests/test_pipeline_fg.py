"""The FG stage's result rule: FG results are materialized best solve score first, at most LOADOUTS_PER_SONG_LIMIT,
and a loadout whose FG plan no legal hit timing plays goes back in line with its next best surface, until it runs out of
tries and keeps no FG result."""

from types import SimpleNamespace

import pytest

from gear_optimizer.domain.leaderboard import LOADOUTS_PER_SONG_LIMIT
from gear_optimizer.pipeline.fg import FG_PLAN_TRIES, best_fg_results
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


def test_finish_fg_skips_non_winning_meta_loadouts_and_preserves_certification(monkeypatch):
    """Non-winning meta loadouts (`FG == Base`) must not enter best_fg_results or crowd out eligible FG winners,
    and ExactCertification must survive into SongSolve."""
    from gear_optimizer.pipeline import fg as fg_stage
    from gear_optimizer.pipeline.results import ExactCertification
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
    monkeypatch.setattr(fg_stage, "fg_solve_result", lambda *, score_row, **_kw: score_row)
    monkeypatch.setattr(fg_stage, "release_fg_response_song_memory", lambda _k: None)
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
        runtime=SimpleNamespace(fg=SimpleNamespace(fg_response_scoring_bundle=SimpleNamespace(cache_key="k"))),
    )
    cert = ExactCertification(base_top1=True, base_top_k=True, fg_top1=True, fg_top_k=False)
    solved = fg_stage.finish_fg(song, (None, fg_rows, cert))
    assert materialized == [150_000]
    assert [(idx, fg.score) for idx, fg in solved.fg] == [(n_meta, 150_000)]
    assert solved.certification == cert
