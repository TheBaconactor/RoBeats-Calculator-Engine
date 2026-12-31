import json
from pathlib import Path

import numpy as np
import pytest

from gear_optimizer.core.team_buff import team_buff_effect
from gear_optimizer.data.game_export import load_catalog
from gear_optimizer.gamedata import MINI_ASCENSION_VERSION, STATS, stat_curves, song_minis
from gear_optimizer.pipeline import canonical
from gear_optimizer.pipeline.canonical import canonical_rows, loadout_identity, row_order, stored_stats
from gear_optimizer.pipeline.results import SolvedFg, SolvedLoadout, SongSolve
from gear_optimizer.settings import paths
from gear_optimizer.solver.scoring.fever_solver import solve_best_fever_combination_batch
from gear_optimizer.trace.reconstruct import UnplayableTrace
from gear_optimizer.solver.song_config import baseline_fixed_stats
from gear_optimizer.stats import GEM_KINDS, gems, named_loadout_stats, total
from gear_optimizer.store.records import decode_trace
from tests.items_support import make_gear, make_mini
from tests.songs_support import make_song

SONG = "Song A"
GEARS = {
    "Helmet": make_gear("Helmet", "Hat", **{"Perfect Points": 10, "Flow": 20}),
    "Vest": make_gear("Vest", "Shirt", **{"Combo Multiplier": 7, "Vibe": 15}),
    "Cap": make_gear("Cap", "Hat", **{"Perfect Points": 9, "Flow": 21}),
}
# Chroma and Chroma Twin differ only in Rush, which this Flow/Vibe song never reads: one equivalence group.
MINIS = {
    "Chroma": make_mini(
        "Chroma", "Flow", level1={"Flow": 10}, song_targets=[SONG], **{"Fever Multiplier": 5, "Flow": 30}
    ),
    "Chroma Twin": make_mini(
        "Chroma Twin",
        "Flow",
        level1={"Flow": 10},
        song_targets=[SONG],
        **{"Fever Multiplier": 5, "Flow": 30, "Rush": 9},
    ),
    "Marie": make_mini("Marie", "Vibe", level1={"Vibe": 8}, **{"Fever Time": 4, "Vibe": 22}),
}
VIEW = {m.name: m for m in song_minis(MINIS.values(), SONG, "Flow", "Vibe")}
META_GEMS = gems(cm=10, fm=10, ft=6, ff=1, element=63)
FG_GEMS = gems(pp=1, cm=9, fm=11, ft=5, ff=2, element=60)


def _gems(allocation) -> tuple[int, ...]:
    return tuple(allocation[k] for k in GEM_KINDS)


def _stats(gear, minis, allocation) -> dict[str, int]:
    return named_loadout_stats(team_buff_effect("T5", "Flow"), gear, minis, GEARS, VIEW, allocation, "Flow")


def _loadout(gear, minis, score=0) -> SolvedLoadout:
    return SolvedLoadout(gear, minis, _gems(META_GEMS), _stats(list(gear), list(minis), META_GEMS), score)


def test_equivalent_minis_share_one_identity_with_their_group_and_representative():
    twin = loadout_identity(_loadout(("Helmet", "Vest"), ("Chroma Twin", "Marie")), VIEW, "Flow", "Vibe")
    plain = loadout_identity(_loadout(("Helmet", "Vest"), ("Chroma", "Marie")), VIEW, "Flow", "Vibe")
    assert twin == plain
    assert sorted(twin.groups) == [("Chroma", "Chroma Twin"), ("Marie",)]
    assert sorted(twin.reps) == ["Chroma", "Marie"]
    other = loadout_identity(_loadout(("Cap", "Vest"), ("Chroma", "Marie")), VIEW, "Flow", "Vibe")
    assert other.loadout_hash != twin.loadout_hash


def test_stored_stats_come_from_the_representatives_and_must_keep_the_scoring_stats():
    ident = loadout_identity(_loadout(("Helmet", "Vest"), ("Chroma Twin", "Marie")), VIEW, "Flow", "Vibe")
    solved = _stats(["Helmet", "Vest"], ["Chroma Twin", "Marie"], META_GEMS)  # the GA's names: Rush 9 from the twin
    fixed = team_buff_effect("T5", "Flow")
    got = dict(zip(STATS, stored_stats(fixed, ident, GEARS, VIEW, "Flow", _gems(META_GEMS), solved, ("Flow", "Vibe"))))
    assert got == _stats(["Helmet", "Vest"], ["Chroma", "Marie"], META_GEMS)
    solved["Flow"] += 1
    with pytest.raises(ValueError, match="change scoring stats"):
        stored_stats(fixed, ident, GEARS, VIEW, "Flow", _gems(META_GEMS), solved, ("Flow", "Vibe"))


def test_rows_are_ordered_best_then_fg_results_in_fg_order_then_the_rest():
    assert row_order(5, [3, 0, 1]) == [0, 3, 1, 2, 4]
    assert row_order(3, []) == [0, 1, 2]
    assert row_order(0, []) == []


def _solve(loadouts, fg=(), mode="precise"):
    song = make_song(np.array([1.0, 2.0, 3.0]), mode=mode, name=SONG, primary="Flow", secondary="Vibe")
    return SongSolve(SONG, "T5", song, object(), tuple(loadouts), tuple(fg))


def _fg(score, trace=None, gear=("Helmet", "Vest"), paired=1000, minis=("Chroma", "Marie")) -> SolvedFg:
    stats = _stats(list(gear), list(minis), FG_GEMS)
    return SolvedFg(
        element="Flow",
        gems=_gems(FG_GEMS),
        stats=tuple(stats[s] for s in STATS),
        surface=tuple(range(11)),
        trace=trace if trace is not None else {"frontier_trace": [{"next_state": 2}]},
        score=score,
        paired=paired,
    )


@pytest.fixture
def scored():
    """Explicit meta_scorer test double: `scored.scores` queues per-row scores (or UnplayableTrace)."""
    scores: list = []

    def scorer(stats, song, curves, perfect_time):
        outcome = scores.pop(0)
        if isinstance(outcome, UnplayableTrace):
            raise outcome
        return outcome, {"trace": len(scores) + 1}

    scorer.scores = scores
    return scorer


def test_an_fg_result_stays_attached_whether_or_not_it_beats_the_meta_score(scored):
    for meta_score, fg_score in ((1000, 1500), (1500, 1500), (1600, 1500)):
        scored.scores.append(meta_score)
        helmet = _loadout(("Helmet", "Vest"), ("Chroma", "Marie"), meta_score)
        (row,) = canonical_rows(_solve([helmet], [(0, _fg(fg_score))]), GEARS, MINIS, meta_scorer=scored)
        x = row.loadout
        assert (x.score, x.fg_score, x.mini_ascension, x.primary, x.secondary) == (
            meta_score,
            fg_score,
            MINI_ASCENSION_VERSION,
            "Flow",
            "Vibe",
        )
        assert x.meta.gems == _gems(META_GEMS) and x.fg.gems == _gems(FG_GEMS) and x.fg.surface == tuple(range(11))
        assert decode_trace(row.meta_trace) == {"trace": 1}
        assert decode_trace(row.fg_trace) == {"frontier_trace": [{"next_state": 2}]}


def test_rows_follow_the_store_order_and_a_repeated_loadout_fails_loudly(scored):
    a = _loadout(("Helmet", "Vest"), ("Chroma", "Marie"), 900)
    b = _loadout(("Cap", "Vest"), ("Chroma", "Marie"), 800)
    c = _loadout(("Helmet", "Vest"), ("Marie", "Marie"), 700)
    scored.scores.extend([900, 800, 700])
    # c's FG result does not beat the base it was solved against: c keeps its surface place.
    fg = [(1, _fg(1100, gear=c.gear, paired=1200, minis=c.minis)), (2, _fg(1000, gear=b.gear, paired=800))]
    rows = canonical_rows(_solve([a, c, b], fg), GEARS, MINIS, meta_scorer=scored)
    assert [r.loadout.loadout_hash for r in rows] == [
        loadout_identity(x, VIEW, "Flow", "Vibe").loadout_hash for x in (a, b, c)
    ]
    # Freshly allocated trace dicts per row never collide on CPython object id reuse.
    assert [decode_trace(r.meta_trace) for r in rows] == [{"trace": 3}, {"trace": 2}, {"trace": 1}]
    scored.scores.extend([900, 800])
    twin = _loadout(("Helmet", "Vest"), ("Chroma Twin", "Marie"), 800)
    with pytest.raises(ValueError, match="holds loadout"):
        canonical_rows(_solve([a, twin]), GEARS, MINIS, meta_scorer=scored)


def test_a_replay_that_misses_the_gas_score_fails_loudly(scored):
    scored.scores.append(901)
    with pytest.raises(ValueError, match="replays to 901, not the GA's 900"):
        canonical_rows(_solve([_loadout(("Helmet", "Vest"), ("Chroma", "Marie"), 900)]), GEARS, MINIS, meta_scorer=scored)


def test_a_loadout_whose_base_play_no_hit_timing_plays_keeps_no_row(scored):
    a = _loadout(("Helmet", "Vest"), ("Chroma", "Marie"), 900)
    b = _loadout(("Cap", "Vest"), ("Chroma", "Marie"), 800)
    scored.scores.extend(
        [UnplayableTrace("no float32 hit of note 594 in [102.944999695, 102.984991981] s ends its fever"), 800]
    )
    rows = canonical_rows(_solve([a, b], [(0, _fg(1500))]), GEARS, MINIS, meta_scorer=scored)
    assert [r.loadout.loadout_hash for r in rows] == [loadout_identity(b, VIEW, "Flow", "Vibe").loadout_hash]


def test_an_fg_result_without_a_replay_trace_is_rejected():
    solve = _solve([_loadout(("Helmet", "Vest"), ("Chroma", "Marie"))])
    with pytest.raises(ValueError, match="without a frontier trace"):
        canonical._fg_trace(_fg(1500, trace={"raw_fever_fill": 1.0}), solve.timed)


def test_real_song_base_result_is_the_exhaustive_gem_optimum_scored_by_exact_replay(theoretical_windows):
    x, base = _be_right_there()
    assert x.score == base["expected_score"] == 47192170
    allocation = dict(zip(GEM_KINDS, x.meta.gems))
    assert (allocation["Fever Multiplier"], allocation["Element"], allocation["Fever Fill Rate"]) == (13, 64, 13)
    assert dict(zip(STATS, x.meta.stats)) == base["details"]["Stats"]


def test_be_right_there_precise_reallocates_gems_for_frame_clearance():
    x, _ = _be_right_there()
    assert x.score == 47_087_999
    assert x.meta.gems == (0, 0, 13, 1, 14, 62)
    assert x.meta.stats == (107, 65, 74, 57, 39, 5, 3, 738, 18, 96)


def _be_right_there():
    """Be Right There (Hard), T5: the canonical meta result of a frozen loadout (the old persistence contract)."""
    from gear_optimizer.chart import load_chart
    from gear_optimizer.domain.timing_envelope import time_song
    from gear_optimizer.frontier.timeline_cache import build_or_load_timeline_frontier_payload

    frozen = json.loads(
        (Path(__file__).parent / "fixtures" / "persistence_authority_be_right_there_t5.json").read_text()
    )
    song = time_song(load_chart(Path(__file__).resolve().parents[1] / frozen["song_file_rel"]), "precise")
    curves = stat_curves()
    build_or_load_timeline_frontier_payload(song, curves)
    base = frozen["base_entry"]
    catalog = load_catalog(paths().game_export)
    view = {m.name: m for m in song_minis(catalog.minis.values(), song.chart.name, song.chart.primary, song.chart.secondary)}
    pre_gem = total(baseline_fixed_stats(song.chart), *(catalog.gears[n].stats for n in base["gear"]), *(view[n].stats for n in base["minis"]))
    (gem_solve,) = solve_best_fever_combination_batch([pre_gem], song, curves, selected_color=song.chart.primary)
    loadout = SolvedLoadout(tuple(base["gear"]), tuple(base["minis"]), gem_solve.gems, gem_solve.stats, gem_solve.score)
    (row,) = canonical_rows(SongSolve(song.chart.name, "T5", song, curves, (loadout,), ()), catalog.gears, catalog.minis)
    x = row.loadout
    assert (x.fg, x.fg_score) == (None, None)
    trace = decode_trace(row.meta_trace)
    assert trace["activation_judgment"] == "perfect"
    assert trace["frontier_trace"] and all(r["activation_judgment"] == "perfect" for r in trace["frontier_trace"])
    return x, base
