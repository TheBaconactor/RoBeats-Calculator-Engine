"""Frame-safe search, trace reconstruction and game-clock replay."""
import numpy as np
import pytest

from gear_optimizer.domain.timing_envelope import time_song
from gear_optimizer.frontier.fg_cache import _build_response_frontier_cache_payload
from gear_optimizer.frontier.timeline_cache import build_timeline_payload
from gear_optimizer.gamedata import stat_curves
from gear_optimizer.solver.scoring.exact_rescore import score_force_greats_response_surface_exact
from gear_optimizer.trace.note_graph import force_greats_plan
from gear_optimizer.trace.reconstruct import reconstruct_force_greats_response_trace
from gear_optimizer.trace.timeline import _timeline_trace_for_payload_surface
from tests.songs_support import make_chart
from tools.verify.frame_play import Plan, frame_clock, play


@pytest.mark.parametrize("fps", [60, 144, 240, 360])
def test_safe_search_and_game_replay_use_the_same_clock(fps):
    chart = make_chart(
        np.arange(1, 41) * 0.25, lanes=[1, 2, 3, 4] * 10,
        note_types=[2, 1, 1, 1, 3] + [1] * 35, long_notes=1,
    )
    curves = stat_curves()
    song = time_song(chart, "precise")
    assert song.fg_inputs.margin_seconds == pytest.approx(1 / 60 + 0.001)
    assert time_song(chart, "non-precise").fg_inputs.margin_seconds == 0
    payload = build_timeline_payload(song, curves)
    base = _timeline_trace_for_payload_surface(
        payload=payload, pool_idx=payload.grid_frontier_offset[0, 0, 0],
        ft_idx=0, ff_idx=0, song=song, curves=curves, perfect_time=0,
    )
    expected_ms = (chart.last_note_time + 1) * 150
    assert base["frontier_trace"]
    assert all(row["fever_duration_ms"] == pytest.approx(expected_ms) for row in base["frontier_trace"])

    bundle = _build_response_frontier_cache_payload(song, curves, np.array([[0, 0]], dtype=np.int32))
    surface = bundle.frontier_by_key[0, 0].first_frontier[0]
    trace = reconstruct_force_greats_response_trace(
        inputs=song.fg_inputs, non_fever_base=int(bundle.non_fever_base_by_ff[0]),
        target_surface=surface, raw_fever_fill=bundle.raw_fill_by_ff[0], real_fever_time=bundle.real_time_by_ft[0],
    )
    assert trace and all(row["fever_duration_ms"] == pytest.approx(expected_ms) for row in trace)
    plan = force_greats_plan(
        frontier_trace=trace, total_notes=chart.total_notes, timestamps=chart.timestamps,
        note_types=chart.note_types, lanes=chart.lanes, timing_mode=song.mode, perfect_time=0,
    )
    stats = {"Fever Time": 0, "Fever Fill Rate": 0, "Combo Multiplier": 0, "Perfect Points": 0,
             "Fever Multiplier": 0, "Rush": 0, "Flow": 0}
    expected = score_force_greats_response_surface_exact(stats, song, curves, surface)
    rng = np.random.default_rng(407)
    for _ in range(12):
        frames = frame_clock(rng, chart.last_note_time * 1000, fps, 0)
        played = play(chart, stats, 0, Plan(plan.delta), frames)
        assert (played.score, played.miss, played.great) == (expected, 0, plan.great.sum())
        assert len(played.fever_positions) == plan.fever.sum()
