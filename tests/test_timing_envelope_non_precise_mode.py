"""Fixed-timing (0ms) replay mode: CPU-side mode prep + base scorer (issue #51).

These tests pin the parts that need no GPU: that `time_song(chart, "non-precise")` is a chart-only
song distinct from the Perfect-window one, and that `score_stats_fixed_timing_exact[_batch]` is the
deterministic chart-time fever timeline (independent of any timing frontier payload).
"""

from __future__ import annotations

from tests.curves_support import synthetic_curves
from math import floor
from types import SimpleNamespace

import numpy as np
import pytest

from gear_optimizer.rules import MAX_STAT
from gear_optimizer.gamedata import StatCurves
from gear_optimizer.solver.scoring.exact_rescore import (
    score_stats_exact_batch,
    score_stats_fixed_timing_exact,
    score_stats_fixed_timing_exact_batch,
)
from tests.fever_extent_oracle import reference_fever_walk
from tools.verify.game_sim import _y_for_2pt_line
from gear_optimizer.domain.timing_envelope import time_song
from tests.songs_support import make_chart


def _curves() -> StatCurves:
    rows = MAX_STAT + 1
    return synthetic_curves({
        "Perfect Points": np.linspace(0.0, 10.0, rows, dtype=np.float64),
        "Combo Multiplier": np.linspace(1.0, 3.0, rows, dtype=np.float64),
        "Fever Multiplier": np.linspace(1.0, 4.0, rows, dtype=np.float64),
        "Fever Fill Rate": np.linspace(0.3, 1.0, rows, dtype=np.float64) * 0.333,
        "Fever Time": np.linspace(0.3, 1.0, rows, dtype=np.float64) * 0.15,
    })


def _chart():
    timestamps = np.round(np.arange(250, dtype=np.float32) * np.float32(0.1), 3).astype(np.float32)
    return make_chart(timestamps, primary="Rush", secondary="Flow")


def _song(mode: str = "non-precise"):
    return time_song(_chart(), mode)


def _stats() -> dict[str, int]:
    return {
        "Perfect Points": 40,
        "Combo Multiplier": 55,
        "Fever Multiplier": 30,
        "Fever Time": 70,
        "Fever Fill Rate": 90,
        "Rush": 20,
        "Flow": 10,
        "Chill": 0,
        "Beat": 0,
        "Vibe": 0,
    }


def test_non_precise_song_is_chart_only():
    song = _song()

    assert song.mode == "non-precise"
    assert song.hit_timestamps is song.chart.timestamps
    # No Perfect-window envelope streams: the FG build uses the chart timeline.
    for stream in (song.perfect_candidates, song.perfect_floor, song.great_floor, song.great_candidates):
        assert stream is None


def test_precise_mode_attaches_envelope_streams():
    song = _song("precise")

    assert song.mode == "precise"
    assert song.perfect_candidates is not None
    assert song.great_candidates is not None


def test_unknown_mode_fails_loudly():
    import pytest

    with pytest.raises(ValueError, match="unknown timing mode"):
        time_song(_chart(), "bogus")


def test_fixed_timing_base_scorer_matches_per_note_replay():
    """Walk the synthetic song in event order using PlayerScore's per-note floors."""
    stats = _stats()
    song = _song()
    curves = _curves()
    chart = song.chart
    points = {name: column[stats[name]] for name, column in curves.f64.items()}
    denominator = (chart.total_notes - chart.long_notes) * points["Fever Fill Rate"]
    duration = (chart.last_note_time + 1) * points["Fever Time"]
    fever = reference_fever_walk(
        range(chart.total_notes), np.rint(chart.timestamps * 1000), ["Perfect"] * chart.total_notes, denominator, duration,
    )
    assert any(fever[:100]) and any(fever[100:])

    base = stats["Rush"] * 2 + stats["Flow"] + points["Perfect Points"]
    gain = points["Combo Multiplier"] - 1
    # GearStats.get_continuous_combo_multiplier_for_combo at ComboThreshold 0.
    knots = [(0, 1), (25, 1 + gain / 4), (50, 1 + gain / 2), (100, 1 + gain)]
    expected = 0
    for chain, active in enumerate(fever, 1):
        combo = points["Combo Multiplier"]
        for left, right in zip(knots, knots[1:]):
            if chain <= right[0]:
                combo = _y_for_2pt_line(*left, *right, chain)
                break
        expected += floor(base * combo * (points["Fever Multiplier"] if active else 1.0))
    assert score_stats_fixed_timing_exact(stats, song, curves) == expected


def test_fixed_timing_base_scorer_is_mode_prep_invariant():
    """Base 0ms scoring reads the chart-time hit timeline only; the song's timing mode does not change it."""
    stats = _stats()
    ref = _curves()

    assert score_stats_fixed_timing_exact(stats, _song("non-precise"), ref) == score_stats_fixed_timing_exact(
        stats, _song("precise"), ref
    )


def test_fixed_timing_base_scorer_batch_matches_single():
    stats_rows = [_stats(), {**_stats(), "Fever Time": 5, "Fever Fill Rate": 5}]
    song = _song()
    ref = _curves()

    batch = score_stats_fixed_timing_exact_batch(stats_rows, song, ref)
    singles = [score_stats_fixed_timing_exact(s, song, ref) for s in stats_rows]
    assert batch == singles
    assert batch[0] != batch[1]  # different FT/FF -> different fixed timeline


def test_non_precise_singleton_payload_matches_fixed_timing_scorer_and_persists(tmp_path, monkeypatch):
    from gear_optimizer.frontier import timeline_cache

    monkeypatch.setenv("TIMELINE_FRONTIER_CACHE_DIR", str(tmp_path))
    timeline_cache._frontier_payload_memory.clear()
    song = _song()
    ref = _curves()
    stats_rows = [
        _stats(),
        {**_stats(), "Fever Time": 0, "Fever Fill Rate": 0},
        {**_stats(), "Fever Time": MAX_STAT, "Fever Fill Rate": MAX_STAT},
        {**_stats(), "Fever Time": 17, "Fever Fill Rate": 143, "Combo Multiplier": 160},
    ]

    loaded = timeline_cache.build_or_load_timeline_frontier_payload(song, ref)

    assert loaded.cache_source == "built"
    assert loaded.payload.frontier_pool_used > 0
    assert np.all(loaded.payload.grid_frontier_count == 1)
    cache_files = list(tmp_path.glob("*.npz"))
    assert len(cache_files) == 1

    timeline_cache._frontier_payload_memory.clear()
    loaded_again = timeline_cache.build_or_load_timeline_frontier_payload(song, ref)
    assert loaded_again.cache_source == "disk"
    assert score_stats_exact_batch(stats_rows, song, ref) == score_stats_fixed_timing_exact_batch(
        stats_rows, song, ref
    )


def test_fixed_timing_fg_asks_only_for_the_reachable_cells(monkeypatch):
    from gear_optimizer.trace import fixed_timing

    seen: dict[str, object] = {}
    bundle = object()

    def _covering(song, curves, stat_keys):
        seen["keys"] = stat_keys.tolist()
        return bundle

    monkeypatch.setattr("gear_optimizer.solver.fg_scoring.GEM_BUDGET", 0)
    monkeypatch.setattr(fixed_timing, "scoring_bundle_covering", _covering)
    monkeypatch.setattr(fixed_timing, "fg_solve_results", lambda *_a, **kwargs: seen.update(bundle=kwargs["scoring_bundle"]) or [])
    monkeypatch.setattr(fixed_timing, "score_base_exact_batch", lambda *_a: [])

    assert fixed_timing.build_fixed_timing_fg_replays([_stats()], _song(), _curves(), "Rush", None, []) == []
    assert seen == {"keys": [[70, 90]], "bundle": bundle}


# GearStats.get_note_times through an independent port of stat_eased_curve_extended (tools/verify/game_sim.py).
@pytest.mark.parametrize("perfect_time", [-4, -1, 0, 1, 2, 3, 6, 13])
def test_judgment_edges_are_the_games_at_every_perfect_time(perfect_time):
    from gear_optimizer.domain.timing_envelope import judgment_edges
    from tools.verify.game_sim import _note_times, _statsdict_from

    assert judgment_edges(perfect_time) == pytest.approx(_note_times(_statsdict_from({"PerfectTime": perfect_time})))


def test_perfect_time_moves_every_band_and_keeps_the_note_removal():
    from gear_optimizer.domain.timing_envelope import judgment_bounds, judgment_edges

    assert judgment_edges(0) == (430, 190, 40, -20, -95, -235)
    assert judgment_edges(2)[2:4] == pytest.approx((45.767, -22.884), abs=1e-3)
    tap, tail = judgment_bounds(1, 2), judgment_bounds(2, 2)
    assert tap == ((-22, 45), (-97, -23), (46, 195))
    assert tail == ((-45, 91), (-195, -46), (92, 200))
